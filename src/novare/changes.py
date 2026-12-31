"""Finds what a merge reaches, and what Novare cannot place."""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from ansible.errors import AnsibleError
from ansible.inventory.helpers import sort_groups
from ansible.inventory.host import Host
from ansible.inventory.manager import InventoryManager
from ansible.parsing.splitter import parse_kv
from ansible.template import is_trusted_as_template
from ansible.utils.collection_loader import AnsibleCollectionRef

from novare.check import ROLE_KEYS, block_tasks, module_name, role_entries, role_name, task_role
from novare.repo import CannotRead, Repo, has_encrypted, mappings, paths_below

TEMPLATE = re.compile(r"{{.*?}}|{%.*?%}", re.DOTALL)
VARS_LOOKUP = re.compile(
    r"""\b(?:(?:lookup|query|q)\s*\(\s*['"](?:ansible\.(?:builtin|legacy)\.)?vars['"]|varnames\b)"""
)
OTHER_HOSTS = re.compile(r"hostvars|groups|play_hosts|ansible_play_\w+")
CONDITIONS = {"when", "failed_when", "changed_when", "until", "break_when", "that"}
PLAN_SETTINGS = {"novare_policy", "novare_allow", "novare_critical"}
NO_RUN = {"operations", "docs", ".github"}
CONNECTION_KEYWORDS = ("remote_user", "port", "connection")  # that say how Ansible connects
TOP_FILES = {"README", "LICENSE", "COPYING", "CHANGELOG", ".gitignore", ".gitattributes"}
CONNECTION = "An Ansible setting changed."
FAR = "A connection setting may read the inventory or another host."
OWN_READS = {"hostvars", "vars"}  # They can name the host's own value in quotes or after a dot
# What can change a setting that's written the same: after a change elsewhere, or a move between groups
GROUPS_LOOKUP = "inventory_hostnames()"  # Not a variable's name, so no variable counts as read
FAR_READS = re.compile(rf"vars|{re.escape(GROUPS_LOOKUP)}|{OTHER_HOSTS.pattern}")
MOVE_READS = re.compile(rf"group_names|{FAR_READS.pattern}")


@dataclass(frozen=True)
class PlaybookChange:
    playbook: str
    hosts: frozenset[str]
    paths: frozenset[str]
    reasons: frozenset[str]
    impacts: frozenset[tuple[str, str, str]] = field(default=frozenset(), compare=False, repr=False)


@dataclass(frozen=True, order=True)
class UntiedChange:
    path: str
    reason: str


@dataclass(frozen=True)
class Changes:
    playbooks: tuple[PlaybookChange, ...]
    untied: tuple[UntiedChange, ...]
    left: frozenset[str] = frozenset()  # hosts that had a playbook before and have none now
    unasked: frozenset[str] = frozenset()  # hosts whose connection may change, with no run to ask with

    @property
    def hosts(self) -> frozenset[str]:
        return frozenset().union(*(change.hosts for change in self.playbooks))


@dataclass(frozen=True)
class _Role:
    includes: set[str | None]
    reads: set[str]
    defaults: list[tuple[str, set[str]]]
    unreadable: bool
    delegates: tuple[Any, ...]
    brings: list[tuple[str | None, dict, dict]]  # each call of another role, as `_role_tasks` gives it
    variables: dict[str, dict[tuple, dict]]
    sources: list[dict]  # each variables file's own values
    unreadable_variables: set[str]
    files: list[str]
    sets: set[str]


@dataclass(frozen=True)
class _Book:
    hosts: set[str]
    roles: set[str]
    reads: set[str]
    doubts: tuple[str, ...]  # why its roles may do more than Novare can see


def find_changes(before: Repo, after: Repo, paths: Iterable[str]) -> Changes:
    """Use the new playbooks and inventory to place each changed path."""
    return _Changes(before, after).find(paths)


class _Changes:
    def __init__(self, before: Repo, after: Repo):
        self.before, self.after = before, after
        self.roles = {name: read_role(after, name) for name in sorted(after.own_roles)}
        self.old_inventory, self.inventory = before.inventory, after.inventory
        self.old_hosts, _ = _inventory_state(self.old_inventory)
        self.new_hosts, _ = _inventory_state(self.inventory)
        self.old_targets = {
            path: target_hosts(self.old_inventory, before.plays(path)) for path in before.playbook_paths()
        }
        self.books = {}
        for path in after.playbook_paths():
            plays = after.plays(path)
            roles, dynamic = with_roles(after, self.roles, plays)
            doubts = ["A role name can't be followed."] if dynamic else []
            if any(self.roles[role].unreadable for role in roles & self.roles.keys()):
                doubts.append("A role can't be read.")
            self.books[path] = _Book(
                target_hosts(self.inventory, plays),
                roles,
                read_expressions(find_expressions(plays)),
                tuple(doubts),
            )
        self.targets = set().union(*(book.hosts for book in self.books.values()))
        self.values = {
            name: inventory_variables(after, host)[0] for name, host in self.inventory.hosts.items()
        }
        self.aliases = {name: list(read_aliases(values)) for name, values in self.values.items()}
        self.role_names = {key for role in self.roles.values() for key, _ in role.defaults}
        self.old_roles = {name: read_role(before, name) for name in sorted(before.own_roles)}
        self.old_host_roles = host_roles(before, self.old_inventory, self.old_roles)
        self.host_roles = host_roles(after, self.inventory, self.roles)
        self.old_keywords = host_keywords(before, self.old_inventory, self.old_roles)
        self.keywords = host_keywords(after, self.inventory, self.roles)
        self.reads = {
            (name, host): self.book_reads(book, host)
            for name, book in self.books.items()
            for host in book.hosts
        }
        self.connects = {host: self.run_connection_names(host) for host in self.targets}
        self.far_connections = {
            (name, host) for name, host in self.reads if self.reads_far_to_connect(self.books[name], host)
        }
        self.reconnects = set()  # (playbook, path, host, reason) where the path may change a connection
        self.reached = defaultdict(set)
        self.untied = set()

    def find(self, paths: Iterable[str]) -> Changes:
        for path in sorted(set(paths)):
            parts = path.split("/")
            top, *rest = parts
            if top in NO_RUN or (not rest and (top in TOP_FILES or top.lower().endswith(".md"))):
                continue
            if top == "roles" and len(rest) >= 2:
                if not _role_extra(rest[1:]):
                    self.role(path, rest[0])
                    if rest[1] in ("defaults", "vars"):
                        self.role_variables(path, rest[0])
            elif path in self.books or path in self.old_targets:
                book = self.books.get(path)
                if book and book.hosts:
                    self.add(path, path, book.hosts)
                else:
                    self.note(path, "The playbook has no hosts to run on.")
                self.without_run(path, self.old_targets.get(path, set()) - self.targets)
            elif top == "inventory" and rest:
                if rest[0] in ("group_vars", "host_vars") and len(rest) >= 2:
                    self.variables(path, rest[0], rest[1:])
                else:
                    self.source(path)
            elif path == "requirements.yml":
                self.requirements(path)
            elif path == "ansible.cfg":
                self.note(path, "Ansible settings can affect any run.")
            else:
                self.note(path, "Novare can't tell what reads this file.")
        # Only a run that's planned anyway asks: a connection by itself calls for no run
        planned = defaultdict(set)
        for name, impacts in self.reached.items():
            for host, _, reason in impacts:
                planned[name, host].add(reason)
        for name, host in planned:
            if self.swaps_connection(host) or self.rewrites_connection(host):
                planned[name, host].add(CONNECTION)
                paths = {path for member, path, _ in self.reached[name] if member == host}
                self.reached[name].update((host, path, CONNECTION) for path in paths)
        sure = {(name, host) for name, _, host, reason in self.reconnects if reason == CONNECTION}
        unasked = set()
        for name, path, host, reason in self.reconnects:
            if asks := planned.get((name, host)):  # One line is enough
                line = CONNECTION if (name, host) in sure or CONNECTION in asks else reason
                self.add(name, path, {host}, line)
            else:
                unasked.add(host)
        runs = tuple(
            PlaybookChange(
                name,
                frozenset(host for host, _, _ in impacts),
                frozenset(path for _, path, _ in impacts),
                frozenset(reason for _, _, reason in impacts if reason),
                frozenset(impacts),
            )
            for name, impacts in sorted(self.reached.items())
        )
        left = frozenset().union(*self.old_targets.values()) - self.targets
        return Changes(runs, tuple(sorted(self.untied)), left, frozenset(unasked))

    def add(self, name: str, path: str, hosts: set[str], *reasons: str) -> None:
        reasons += self.books[name].doubts
        self.reached[name].update((host, path, reason) for host in hosts for reason in reasons or ("",))

    def note(self, path: str, reason: str) -> None:
        self.untied.add(UntiedChange(path, reason))

    def without_run(self, path: str, hosts: set[str]) -> None:
        for host in hosts:
            reason = "left the inventory" if host not in self.inventory.hosts else "has no playbook"
            self.note(path, f"{host} {reason}.")

    def role(self, path: str, role: str) -> None:
        found = False
        for name, book in self.books.items():
            if book.hosts and (role in book.roles or book.doubts):
                self.add(name, path, book.hosts)
                found = True
        if not found:
            self.note(path, f"No playbook with hosts uses the role {role}.")

    def role_variables(self, path: str, role: str) -> None:
        try:
            changed = changed_keys(_vars(self.before, path), _vars(self.after, path))
        except CannotRead:
            return  # The plan already asks about a role file that can't be read
        for name, book in self.books.items():
            hosts = {host for host in book.hosts if role in self.host_roles[host]}
            self.reconnect(name, path, hosts, changed)

    def requirements(self, path: str) -> None:
        old_roles, old_collections = self.before.requirements
        new_roles, new_collections = self.after.requirements
        for role in changed_keys(old_roles, new_roles):
            self.role(path, role)
        if _value(old_collections) != _value(new_collections):
            for name, book in self.books.items():
                if book.hosts:
                    self.add(name, path, book.hosts, "A collection changed.")

    def variables(self, path: str, kind: str, parts: list[str]) -> None:
        host_file = kind == "host_vars"
        owner = re.sub(r"\.(yml|yaml|json)$", "", parts[0])
        hosts = {owner} if host_file else _group_hosts(self.inventory, owner)
        if not hosts:
            self.note(path, f"The group {owner} has no hosts.")
            return
        # A skipped file can hold a policy, so a switch asks whatever the file says
        for reason in switch_reasons(self.before, self.after, kind, owner):
            self.settings(path, hosts, reason)
        try:
            changed = changed_keys(_vars(self.before, path), _vars(self.after, path)) - PLAN_SETTINGS
        except CannotRead as err:
            reason = (
                ("" if host_file else "The group's variables file is encrypted.")
                if err.encrypted
                else "The variables file can't be read."
            )
            self.settings(path, hosts, reason)
            return
        if not changed:
            return
        for name in self.books:
            self.reconnect(name, path, hosts, changed)
        if host_file:
            self.settings(path, hosts, CONNECTION if self.connection(changed, hosts) else "")
            return
        connection = self.connection(changed, hosts)
        if connection:
            self.settings(path, hosts, CONNECTION)
        cross_host = self.other_hosts(path, hosts)
        self.group_variables(path, hosts, changed - connection, cross_host)

    def group_variables(self, path: str, hosts: set[str], keys: set[str], cross_host: bool) -> None:
        found = set()
        for (name, host), reads in self.reads.items():
            if host not in hosts:
                continue
            book = self.books[name]
            used = keys & reads
            reasons = []
            if book.roles - self.roles.keys():
                reasons.extend(f"An installed role might use {key}." for key in keys - used)
            if "vars" in reads:
                reasons.append("It can look up a variable by a name built at run time.")
            if reasons or book.doubts:
                used = keys  # It may use any of them
            if used:
                self.add(name, path, {host}, *reasons)
                found |= used
        if not cross_host:
            connecting = set().union(*(self.connects.get(host, set()) for host in hosts))
            for key in keys - found:
                if key in connecting:
                    self.note(path, f"Only a connection setting uses {key}, so it plans no run by itself.")
                else:
                    self.note(path, f"No role or play that runs on the group's hosts uses {key}.")

    def connection(self, changed: set[str], hosts: set[str]) -> set[str]:
        """The changed settings that say how Ansible connects, or that such a setting refers to."""
        used = set().union(*map(self.connection_names, hosts))
        return connection_keys(changed, used)

    def connection_names(self, host: str) -> set[str]:
        """A host's connection settings, and the names their values use."""
        return connection_reads(self.aliases.get(host, []))

    def run_connection_names(self, host: str) -> set[str]:
        """Like `connection_names`, with the host's roles, its connection keywords and the names in quotes
        or after a dot.
        """
        roles = [self.roles[role] for role in self.host_roles[host]]
        defaults = (item for role in roles for item in role.defaults)
        keywords = self.keyword_expressions(host)
        names = connection_reads([*self.aliases.get(host, []), *defaults], read_expressions(keywords))
        if not names & OWN_READS:
            return names
        own = [self.values.get(host, {}), *(values for role in roles for values in role.sources)]
        aliases = [alias for values in own for alias in word_aliases(values)]
        return names | connection_reads(aliases, _words(keywords))

    def keyword_expressions(self, host: str) -> list[str]:
        uses = self.keywords.get(host, {}).values()
        values = [value for found in uses for keywords in found.values() for value in keywords.values()]
        return list(find_expressions(values))

    def swaps_connection(self, host: str) -> bool:
        """Whether a role that sets what a connection uses came to a host, or left it."""
        old = self.old_host_roles.get(host)
        if old is None:  # It had no playbook, so it has no connection to change
            return False
        new = self.host_roles[host]
        roles = [*(self.old_roles[role] for role in old - new), *(self.roles[role] for role in new - old)]
        keys = {key for role in roles for values in role.sources for key in values}
        return bool(connection_keys(keys, self.connects[host]))

    def rewrites_connection(self, host: str) -> bool:
        """Whether the connection keywords changed that a host, or one of its roles, runs with."""
        if host not in self.old_keywords:  # It had no playbook
            return False
        old, new = self.old_keywords[host], self.keywords.get(host, {})
        if set().union(*old.values()) != set().union(*new.values()):
            return True
        return any(old[role].keys() != new[role].keys() for role in old.keys() & new.keys())  # Such as a swap

    def reconnect(self, name: str, path: str, hosts: set[str], changed: set[str]) -> None:
        """Marks the hosts whose connection may use a changed name, so that a planned run asks."""
        for host in self.books[name].hosts & hosts:
            if connection_keys(changed, self.connects[host]):
                self.reconnects.add((name, path, host, CONNECTION))

    def changed_connection(self, host: str) -> bool:
        """Whether a merge can change how Ansible connects to a host, going by its inventory settings."""
        if host not in self.new_hosts:  # A play for localhost still runs on it, by Ansible's own settings
            return True
        old, old_locked = _host_settings(self.before, self.old_inventory.hosts.get(host))
        new, new_locked = _host_settings(self.after, self.inventory.hosts[host])
        changed = changed_keys(old, new)
        names = self.connects[host]
        # What loads after a file that Novare can't read replaces what that file sets
        for path in old_locked.keys() & new_locked.keys():
            changed |= changed_keys(old_locked[path], new_locked[path])
        if host in self.old_hosts and self.old_hosts[host][2] != self.new_hosts[host][2]:
            if list(old_locked) != list(new_locked):  # A file it can't read came, went or changed places
                return True
            used = self.connection_names(host)
            if used & self.role_names or any(map(MOVE_READS.fullmatch, names)):
                return True
            installed = any(
                host in book.hosts and book.roles - self.roles.keys() for book in self.books.values()
            )
            if installed and names - self.role_names - new.keys():  # An installed role may define it
                return True
        return bool(connection_keys(changed, names))

    def settings(self, path: str, hosts: set[str], reason: str = "") -> None:
        for name, book in self.books.items():
            if reached := book.hosts & hosts:
                self.add(name, path, reached, reason)
        self.without_run(path, hosts - self.targets)
        self.other_hosts(path, hosts)

    def other_hosts(self, path: str, changed: set[str], *, inventory: bool = False) -> bool:
        found = False
        for (name, host), reads in self.reads.items():
            if not (inventory or changed - {host}):
                continue
            if (name, host) in self.far_connections:
                self.reconnects.add((name, path, host, FAR))
            if any(map(OTHER_HOSTS.fullmatch, reads)):
                self.add(name, path, {host}, "It reads settings from the inventory or another host.")
                found = True
        return found

    def book_roles(self, book: _Book) -> list[_Role]:
        return [self.roles[role] for role in book.roles & self.roles.keys()]

    def book_aliases(self, book: _Book, host: str) -> list[tuple[str, set[str]]]:
        defaults = (item for role in self.book_roles(book) for item in role.defaults)
        return [*self.aliases.get(host, []), *defaults]

    def book_reads(self, book: _Book, host: str) -> set[str]:
        reads = book.reads.union(*(role.reads for role in self.book_roles(book)))
        return follow_aliases(reads, self.book_aliases(book, host))

    def reads_far_to_connect(self, book: _Book, host: str) -> bool:
        keywords = read_expressions(self.keyword_expressions(host))
        return any(map(FAR_READS.fullmatch, connection_reads(self.book_aliases(book, host), keywords)))

    def source(self, path: str) -> None:
        if path not in {*self.before.inventory_sources, *self.after.inventory_sources}:
            self.note(path, "Novare can't tell what this inventory file affects.")
            return
        old_hosts, old_groups = _source(self.before, path)
        new_hosts, new_groups = _source(self.after, path)
        changed_hosts = changed_keys(old_hosts, new_hosts)
        changed_groups = changed_keys(old_groups, new_groups)
        if not changed_hosts and not changed_groups:
            # A new order of a group's hosts changes what `groups['web'] | first` finds
            if self.old_inventory.get_groups_dict() != self.inventory.get_groups_dict():
                self.reconnects.update((name, path, host, FAR) for name, host in self.far_connections)
            return
        for group in changed_groups:
            old_vars, old_children = old_groups.get(group, ({}, []))
            new_vars, new_children = new_groups.get(group, ({}, []))
            scope = set(old_children) ^ set(new_children)
            if changed_keys(old_vars, new_vars):
                scope.add(group)
            for member in scope:
                changed_hosts |= _group_hosts(self.old_inventory, member) | _group_hosts(
                    self.inventory, member
                )
        hosts = changed_hosts & changed_keys(self.old_hosts, self.new_hosts)
        for name, book in self.books.items():
            if affected := book.hosts & hosts:
                reason = CONNECTION if any(map(self.changed_connection, affected)) else ""
                self.add(name, path, affected, reason)
        self.without_run(path, hosts - self.targets)
        cross_host = self.other_hosts(path, hosts, inventory=True)
        if not hosts and not cross_host:
            self.note(path, "The inventory changed without a change to a host's groups or settings.")


def switch_reasons(before: Repo, after: Repo, kind: str, owner: str) -> Iterator[str]:
    """The files on both sides of a merge that Ansible reads on only one of them."""
    old, new = (set(repo.variable_files(kind, owner)) for repo in (before, after))
    for path in sorted(old ^ new):
        skipped = path in old
        if ((after if skipped else before).root / path).is_file():
            yield (
                f"Ansible now skips {path}, which is still there."
                if skipped
                else f"Ansible now reads {path}, which it skipped before."
            )


def target_hosts(inventory: InventoryManager, plays: list[dict]) -> set[str]:
    if not inventory.hosts:
        return set()
    return {host.name for play in plays if play.get("hosts") for host in inventory.get_hosts(play["hosts"])}


def _role_extra(parts: list[str]) -> bool:
    first = parts[0]
    return first in ("molecule", "tests") or (
        len(parts) == 1 and (first.upper() in {"README", "LICENSE"} or first.lower().endswith(".md"))
    )


def read_role(repo: Repo, role: str) -> _Role:
    folder = repo.root / "roles" / role
    includes, defaults, expressions, delegates, sources, brings = set(), [], [], [], [], []
    unreadable = False
    variables, unreadable_variables, files = {"defaults": {}, "vars": {}}, set(), []
    sets = set()
    for file in sorted(paths_below(folder)):
        parts = list(file.relative_to(folder).parts)
        if not file.is_file() or _role_extra(parts):
            continue
        path = file.relative_to(repo.root).as_posix()
        files.append(path)
        section = parts[0]
        try:
            if section in variables:
                values = _vars(repo, path)
                # A folder such as defaults/main/ counts as one file
                variables[section].setdefault(tuple(parts[1:2]), {}).update(values)
                defaults.extend(read_aliases(values))
                sources.append(values)
            elif section in ("tasks", "handlers", "meta"):
                value = repo.load(path)
                if has_encrypted(value):
                    unreadable = True
                    continue
                calls_of_roles = list(_role_tasks(value, {}))
                includes.update(name for name, _, _ in calls_of_roles)
                brings.extend(calls_of_roles)
                sets.update(_sets(value))
                delegates.extend(
                    place["delegate_to"] for _, place in mappings(value) if "delegate_to" in place
                )
                if isinstance(value, dict):  # meta/main.yml
                    needed = role_entries({"roles": value.get("dependencies")})
                    includes.update(map(role_name, needed))
                    sets.update(*(entry.keys() - ROLE_KEYS for entry in needed))  # its parameters
                    brings.extend((role_name(entry), entry, _keywords(entry)) for entry in needed)
                expressions.extend(find_expressions(value))
            else:
                expressions.extend(find_expressions(file.read_text(errors="replace")))
        except CannotRead as err:
            unreadable_variables.add(path)
            unreadable |= not err.encrypted or section not in variables
        except (AttributeError, TypeError, UnicodeError):
            unreadable = True
    return _Role(
        includes,
        read_expressions(expressions),
        defaults,
        unreadable,
        tuple(delegates),
        brings,
        variables,
        sources,
        unreadable_variables,
        files,
        sets,
    )


def calls(task: dict) -> Iterator[tuple[str, list]]:
    """Each key of a task as a module it may call, with the places its settings can be, `args:` last."""
    for key, setting in task.items():
        settings = [setting]  # for a key that's the module
        if key in ("action", "local_action"):
            settings = []
            if isinstance(setting, dict):  # action: {module: include_role, name: web}
                settings = [setting, setting.get("args")]
                setting = setting.get("module")
            if isinstance(setting, str):  # include_role name=web
                key, *inline = setting.split(maxsplit=1) or [""]
                settings += inline
        if isinstance(key, str):
            yield module_name(key), [*settings, task.get("args")]


def _sets(tasks: Any) -> Iterator[str]:
    """The names that a role sets as it runs, which win over what the inventory or its defaults hold."""
    for _, item in mappings(tasks):
        if isinstance(item.get("vars"), dict):
            yield from item["vars"]
        control = item.get("loop_control")
        looped = [control.get("loop_var"), control.get("index_var")] if isinstance(control, dict) else []
        yield from (name for name in (item.get("register"), *looped) if isinstance(name, str))
        for module, settings in calls(item):
            if module != "set_fact":
                continue
            for given in settings:
                if isinstance(given, str):
                    with suppress(AnsibleError):  # Ansible would stop at this task
                        yield from parse_kv(given)
                elif isinstance(given, dict):
                    yield from given


def _role_tasks(tasks: Any, inherited: dict) -> Iterator[tuple[str | None, dict, dict]]:
    """Each task that brings in a role: the role's name, the task, and the connection keywords it runs with,
    which are its own, its blocks' and the ones it applies. Other data that looks like such a task doesn't.
    """
    for task in tasks if isinstance(tasks, list) else []:
        if not isinstance(task, dict):
            continue
        keywords = inherited | _keywords(task)
        for inner in (block_tasks(task), *map(task.get, ("pre_tasks", "tasks", "post_tasks", "handlers"))):
            yield from _role_tasks(inner, keywords)
        for module, settings in calls(task):
            if module in ("include_role", "import_role"):
                # It can be named inline and under `args:`. Two different names ask.
                named = {task_role({module: each}) for each in settings} - {None}
                applied = {}
                for each in settings:
                    if isinstance(each, dict) and isinstance(each.get("apply"), dict):
                        applied |= _keywords(each["apply"])
                yield named.pop() if len(named) == 1 else None, task, keywords | applied


def _keywords(place: dict) -> dict:
    # Plain keys: one read from a file carries a mark that would make two equal mappings differ
    return {str(key): value for key, value in place.items() if key in CONNECTION_KEYWORDS}


def with_roles(repo: Repo, roles: dict[str, _Role], plays: list[dict]) -> tuple[set[str], bool]:
    """The roles these plays bring in, and whether there may be more that Novare can't name."""
    names = [role_name(entry) for play in plays for entry in role_entries(play)]
    names += [name for name, _, _ in _role_tasks(plays, {})]
    found = set()
    dynamic = False
    while names:
        name = names.pop()
        plain = isinstance(name, str) and not re.search("[/{]", name)  # Not a path or a template
        if not plain or (name not in repo.roles and not AnsibleCollectionRef.is_valid_fqcr(name, "role")):
            dynamic = True
        elif name not in found:
            found.add(name)
            if name in roles:
                names.extend(roles[name].includes)
    return found, dynamic


def host_roles(repo: Repo, inventory: InventoryManager, roles: dict[str, _Role]) -> dict[str, set[str]]:
    """The repo's own roles that each host's plays bring in."""
    found = defaultdict(set)
    for path in repo.playbook_paths():
        for play in repo.plays(path):
            names = with_roles(repo, roles, [play])[0] & roles.keys()
            for host in target_hosts(inventory, [play]):
                found[host] |= names
    return dict(found)


def host_keywords(repo: Repo, inventory: InventoryManager, roles: dict[str, _Role]) -> dict[str, dict]:
    """For each host, the connection keywords that its plays, and each role in them, run with.

    A role is filed under its name, and under its name with the call that brings it in, so that two calls
    that swap their keywords show. Each has its different settings, keyed by what they compare as.
    """
    found = defaultdict(lambda: defaultdict(dict))
    for path in repo.playbook_paths():
        for play in repo.plays(path):
            uses = list(_keyword_uses(roles, play))
            for host in target_hosts(inventory, [play]):
                for role, settings in uses:
                    found[host][role][_value(settings)] = settings
    return found


def _keyword_uses(roles: dict[str, _Role], play: dict) -> Iterator[tuple[Any, dict]]:
    """The connection keywords of a play itself, as None, and of each role it runs.

    A role that another brings in runs with that one's keywords and parameters too.
    """
    own = _keywords(play)
    if "user" in play:  # A play's older name for `remote_user`, which is a parameter anywhere else
        own["remote_user"] = play["user"]
    yield None, own
    todo = [(role_name(entry), entry, own | _keywords(entry), {}) for entry in role_entries(play)]
    for key in ("pre_tasks", "post_tasks"):
        todo += [(*call, {}) for call in _role_tasks(play.get(key), own)]
    seen = set()
    while todo:
        name, call, keywords, inherited = todo.pop()
        name = name if isinstance(name, str) else None  # An older commit's playbooks aren't checked
        given = call.get("vars")
        parameters = inherited | {
            key: value for key, value in call.items() if key not in (*ROLE_KEYS, "vars")
        }
        parameters |= given if isinstance(given, dict) else {}
        settings = dict(keywords)
        if any(find_expressions(list(keywords.values()))):  # A parameter can fill a template in
            settings["parameters"] = parameters
        this_call = name, _value(_without_keywords(call))
        if (seen_as := (this_call, _value(settings), _value(parameters))) in seen:  # Roles can go in circles
            continue
        seen.add(seen_as)
        yield name, settings
        yield this_call, settings
        for other, its_call, its_keywords in roles[name].brings if name in roles else ():
            todo.append((other, its_call, keywords | its_keywords, parameters))


def _without_keywords(value: Any) -> Any:
    """A call of a role without the connection keywords it sets, which tells one call from another."""
    if not isinstance(value, dict):
        return value
    left_out = (*CONNECTION_KEYWORDS, "apply")
    return {key: _without_keywords(item) for key, item in value.items() if key not in left_out}


def find_expressions(value: Any, bare: bool = False) -> Iterator[str]:
    if isinstance(value, str):
        if bare:
            yield value
        # Also inside another one's quotes or a condition's, where Ansible still fills it in
        for template in TEMPLATE.findall(value):
            yield template
            yield from TEMPLATE.findall(template[2:])
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from find_expressions(key)
            yield from find_expressions(item, key in CONDITIONS)
    elif isinstance(value, list):
        for item in value:
            yield from find_expressions(item, bare)


def read_expressions(expressions: Iterable[str]) -> set[str]:
    """The names they use, `vars` for a lookup by name, and a marker for the lookup that reads the groups."""
    names = set()
    for expression in expressions:
        if VARS_LOOKUP.search(expression):
            names.add("vars")
        if "inventory_hostnames" in expression:  # A lookup that reads the groups, named in quotes
            names.add(GROUPS_LOOKUP)
        unquoted = re.sub(r"""(['"])(?:\\.|(?!\1)[^\\])*\1""", "", expression, flags=re.DOTALL)
        names.update(re.findall(r"(?<![\w.])[^\W\d]\w*", unquoted))
    return names


def read_aliases(values: dict) -> Iterator[tuple[str, set[str]]]:
    for key, value in values.items():
        yield key, read_expressions(find_expressions(value))


def word_aliases(values: dict) -> Iterator[tuple[str, set[str]]]:
    """Every word of each value, so also one in quotes or after a dot."""
    for key, value in values.items():
        if isinstance(key, str):
            plain = not key.startswith("ansible_")  # A plain value can name another variable
            yield key, _words(find_expressions(value, plain))


def _words(expressions: Iterable[str]) -> set[str]:
    return set(re.findall(r"[^\W\d]\w*", " ".join(expressions)))


def follow_aliases(names: set[str], aliases: list[tuple[str, set[str]]]) -> set[str]:
    """These names, and the ones their own values use."""
    while True:
        found = names.union(*(reads for key, reads in aliases if key in names))
        if found == names:
            return names
        names = found


def connection_reads(aliases: list[tuple[str, set[str]]], keywords: set[str] = frozenset()) -> set[str]:
    """The connection settings, the names that connection keywords use, and the names behind both."""
    return follow_aliases(keywords | {key for key, _ in aliases if key.startswith("ansible_")}, aliases)


def connection_keys(changed: set[str], used: set[str]) -> set[str]:
    return {key for key in changed if key.startswith("ansible_") or key in used}


def _vars(repo: Repo, path: str) -> dict:
    value = repo.load(path) if (repo.root / path).is_file() else {}
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise CannotRead(path, "doesn't hold variable names and values")
    return value


def inventory_variables(
    repo: Repo, host: Host | None, later: dict[str, dict] | None = None
) -> tuple[dict, dict[str, CannotRead]]:
    """A host's settings, and the files that can't be read. `later` gets what loads after each of those."""
    later = {} if later is None else later
    if host is None:
        return {}, {}
    # Ansible loads every group's inline values before any of the groups' files.
    groups = sort_groups(host.get_groups())
    values, unreadable = {}, {}
    for group in groups:
        values.update(group.vars)
    for kind, entity in [*(("group_vars", group) for group in groups), ("host_vars", host)]:
        if entity is host:
            for loaded in (values, *later.values()):
                loaded.update(host.vars)
        for path in repo.variable_files(kind, entity.name):
            try:
                found = _vars(repo, path)
            except CannotRead as err:
                unreadable[path], later[path] = err, {}
            else:
                for loaded in (values, *later.values()):
                    loaded.update(found)
    return values, unreadable


def _value(value: Any) -> tuple:
    # repr on a vault value uses its ciphertext. Equality would try to decrypt it.
    if isinstance(value, dict):
        return "mapping", frozenset((_value(key), _value(item)) for key, item in value.items())
    if isinstance(value, (tuple, list)):
        return type(value).__name__, tuple(map(_value, value))
    # The same text marked `!unsafe` is no longer a template
    return "scalar", repr(value), is_trusted_as_template(value)


def changed_keys(old: dict, new: dict) -> set[str]:
    return {
        key
        for key in old.keys() | new.keys()
        if key not in old or key not in new or _value(old[key]) != _value(new[key])
    }


def _group_hosts(inventory: InventoryManager, name: str) -> set[str]:
    group = inventory.groups.get(name)
    return {host.name for host in group.get_hosts()} if group else set()


def comparable_variables(values: dict) -> dict:
    """These variables without Novare's own, and without the ones that differ between two checkouts."""
    return {
        key: value
        for key, value in values.items()
        if key not in PLAN_SETTINGS | {"inventory_file", "inventory_dir"}
    }


def _inventory_state(inventory: InventoryManager) -> tuple[dict, dict]:
    groups = {}
    for name, group in inventory.groups.items():
        values = comparable_variables(group.vars)
        if group.priority != 1:
            values["ansible_group_priority"] = group.priority
        groups[name] = values, sorted(child.name for child in group.child_groups)
    hosts = {}
    for name, host in inventory.hosts.items():
        # The order says which group wins when two of them set the same variable
        order = [group.name for group in sort_groups(host.get_groups())]
        hosts[name] = comparable_variables(host.vars), {group: groups[group][0] for group in order}, order
    return hosts, groups


def _host_settings(repo: Repo, host: Host | None) -> tuple[dict, dict[str, dict]]:
    """A host's inventory settings, and for each group file that can't be read, the ones loaded after it."""
    later = {}
    values, _ = inventory_variables(repo, host, later)
    locked = {
        path: comparable_variables(found)
        for path, found in later.items()
        if path.startswith("inventory/group_vars/")
    }
    return comparable_variables(values), locked


def _source(repo: Repo, path: str) -> tuple[dict, dict]:
    if not (repo.root / path).is_file():
        return {}, {}
    return _inventory_state(repo.read_inventory(path))

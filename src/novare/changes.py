"""Finds what a merge reaches, and what Novare cannot place."""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from ansible.inventory.helpers import sort_groups
from ansible.inventory.host import Host
from ansible.inventory.manager import InventoryManager
from ansible.template import is_trusted_as_template
from ansible.utils.collection_loader import AnsibleCollectionRef

from novare.check import block_tasks, module_name, role_entries, role_name, task_role
from novare.repo import CannotRead, Repo, has_encrypted, mappings, paths_below

TEMPLATE = re.compile(r"{{.*?}}|{%.*?%}", re.DOTALL)
# Stepping over an escaped quote outside quotes keeps a long run of them from being slow
QUOTED = re.compile(r"""\\.|(['"])(?:\\.|(?!\1)[^\\])*\1""", re.DOTALL)
# A template that sets its own markers hides its expressions from the patterns above
OWN_MARKERS = re.compile(r"(?:variable|block)_(?:start|end)_string|line_statement_prefix")
VARS_LOOKUP = re.compile(
    r"""\b(?:(?:lookup|query|q)\s*\(\s*['"](?:ansible\.(?:builtin|legacy)\.)?vars['"]|varnames\b)"""
)
OTHER_HOSTS = re.compile(r"hostvars|groups|play_hosts|ansible_play_(?:hosts(?:_all)?|batch)")
CONDITIONS = {"when", "failed_when", "changed_when", "until", "break_when", "that"}
PLAN_SETTINGS = {"novare_policy", "novare_allow", "novare_critical"}
NO_RUN = {"operations", "docs", ".github"}
TOP_FILES = {"README", "LICENSE", "COPYING", "CHANGELOG", ".gitignore", ".gitattributes"}


@dataclass(frozen=True)
class PlaybookChange:
    playbook: str
    hosts: frozenset[str]
    paths: frozenset[str]
    impacts: frozenset[tuple[str, str]] = field(default=frozenset(), compare=False, repr=False)


@dataclass(frozen=True, order=True)
class UntiedChange:
    path: str
    reason: str


@dataclass(frozen=True)
class Changes:
    playbooks: tuple[PlaybookChange, ...]
    untied: tuple[UntiedChange, ...]
    left: frozenset[str] = frozenset()  # hosts that had a playbook before and have none now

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


@dataclass(frozen=True)
class _Book:
    hosts: set[str]
    roles: set[str]
    reads: set[str]
    unsure: bool  # Novare can't follow all its roles, so they may bring in and use anything


def find_changes(before: Repo, after: Repo, paths: Iterable[str]) -> Changes:
    """Use the new playbooks and inventory to place each changed path."""
    return _Changes(before, after).find(paths)


class _Changes:
    def __init__(self, before: Repo, after: Repo):
        self.before, self.after = before, after
        self.roles = {name: read_role(after, name) for name in sorted(after.own_roles)}
        self.old_inventory, self.inventory = before.inventory, after.inventory
        self.reordered = _new_order(self.old_inventory, self.inventory)
        # The hosts whose groups or settings changed
        self.moved = changed_keys(
            _inventory_state(self.old_inventory)[0], _inventory_state(self.inventory)[0]
        )
        self.old_targets = {
            path: target_hosts(self.old_inventory, before.plays(path)) for path in before.playbook_paths()
        }
        self.books = {}
        for path in after.playbook_paths():
            plays = after.plays(path)
            roles, unsure = with_roles(after, self.roles, plays)
            self.books[path] = _Book(
                target_hosts(self.inventory, plays), roles, read_expressions(find_expressions(plays)), unsure
            )
        self.targets = set().union(*(book.hosts for book in self.books.values()))
        self.aliases = {
            name: list(read_aliases(inventory_variables(after, host)[0]))
            for name, host in self.inventory.hosts.items()
        }
        self.reads = {
            (name, host): self.book_reads(book, host)
            for name, book in self.books.items()
            for host in book.hosts
        }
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
        runs = tuple(
            PlaybookChange(
                name,
                frozenset(host for host, _ in impacts),
                frozenset(path for _, path in impacts),
                frozenset(impacts),
            )
            for name, impacts in sorted(self.reached.items())
        )
        left = frozenset().union(*self.old_targets.values()) - self.targets
        return Changes(runs, tuple(sorted(self.untied)), left)

    def add(self, name: str, path: str, hosts: set[str]) -> None:
        self.reached[name].update((host, path) for host in hosts)

    def note(self, path: str, reason: str) -> None:
        self.untied.add(UntiedChange(path, reason))

    def without_run(self, path: str, hosts: set[str]) -> None:
        for host in hosts:
            reason = "left the inventory" if host not in self.inventory.hosts else "has no playbook"
            self.note(path, f"{host} {reason}.")

    def role(self, path: str, role: str) -> None:
        found = False
        for name, book in self.books.items():
            if book.hosts and (role in book.roles or book.unsure):
                self.add(name, path, book.hosts)
                found = True
        if not found:
            self.note(path, f"No playbook with hosts uses the role {role}.")

    def requirements(self, path: str) -> None:
        old_roles, old_collections = self.before.requirements
        new_roles, new_collections = self.after.requirements
        for role in changed_keys(old_roles, new_roles):
            self.role(path, role)
        if _value(old_collections) != _value(new_collections):
            for name, book in self.books.items():
                if book.hosts:
                    self.add(name, path, book.hosts)

    def variables(self, path: str, kind: str, parts: list[str]) -> None:
        host_file = kind == "host_vars"
        owner = re.sub(r"\.(yml|yaml|json)$", "", parts[0])
        hosts = {owner} if host_file else _group_hosts(self.inventory, owner)
        if not hosts:
            self.note(path, f"The group {owner} has no hosts.")
            return
        # What Ansible now skips, or newly reads, can set anything, whatever this file says
        if any(switch_reasons(self.before, self.after, kind, owner)):
            self.settings(path, hosts)
            return
        try:
            changed = changed_keys(_vars(self.before, path), _vars(self.after, path)) - PLAN_SETTINGS
        except CannotRead:  # It can set anything
            self.settings(path, hosts)
            return
        if not changed:
            return
        if host_file:
            self.settings(path, hosts)
            return
        ansible = self.ansible_keys(changed, hosts)  # They matter to the host even when no role reads them
        if ansible:
            self.settings(path, hosts)
        cross_host = self.other_hosts(path, hosts)
        self.group_variables(path, hosts, changed - ansible, cross_host)

    def group_variables(self, path: str, hosts: set[str], keys: set[str], cross_host: bool) -> None:
        found = set()
        for (name, host), reads in self.reads.items():
            if host not in hosts:
                continue
            book = self.books[name]
            # An installed role, or a read through `vars` or `hostvars`, may use any of them
            unsure = book.unsure or reads & {"vars", "hostvars"} or book.roles - self.roles.keys()
            used = keys if unsure else keys & reads
            if used:
                self.add(name, path, {host})
                found |= used
        if not cross_host:
            for key in keys - found:
                self.note(path, f"No task, template or play on the group's hosts uses {key}.")

    def ansible_keys(self, changed: set[str], hosts: set[str]) -> set[str]:
        """The changed `ansible_*` settings, and the changed names that the hosts' and roles' ones use."""
        used = set()
        for host in hosts:
            aliases = list(self.aliases.get(host, []))
            for book in self.books.values():
                if host in book.hosts:
                    aliases += self.role_defaults(book)
            used |= follow_aliases({key for key, _ in aliases if key.startswith("ansible_")}, aliases)
        return {key for key in changed if key.startswith("ansible_") or key in used}

    def settings(self, path: str, hosts: set[str]) -> None:
        for name, book in self.books.items():
            if reached := book.hosts & hosts:
                self.add(name, path, reached)
        self.without_run(path, hosts - self.targets)
        self.other_hosts(path, hosts)

    def other_hosts(self, path: str, changed: set[str], *, inventory: bool = False) -> bool:
        found = False
        for (name, host), reads in self.reads.items():
            may_read = self.books[name].unsure or any(map(OTHER_HOSTS.fullmatch, reads))
            if (inventory or changed - {host}) and may_read:
                self.add(name, path, {host})
                found = True
        return found

    def book_reads(self, book: _Book, host: str) -> set[str]:
        reads = book.reads.union(*(self.roles[role].reads for role in book.roles & self.roles.keys()))
        return follow_aliases(reads, [*self.aliases.get(host, []), *self.role_defaults(book)])

    def role_defaults(self, book: _Book) -> Iterator[tuple[str, set[str]]]:
        """What the values in its roles' defaults and vars use."""
        for role in book.roles & self.roles.keys():
            yield from self.roles[role].defaults

    def source(self, path: str) -> None:
        if path not in {*self.before.inventory_sources, *self.after.inventory_sources}:
            self.note(path, "Novare can't tell what this inventory file affects.")
            return
        old_hosts, old_groups = _source(self.before, path)
        new_hosts, new_groups = _source(self.after, path)
        changed_hosts = changed_keys(old_hosts, new_hosts)
        changed_groups = changed_keys(old_groups, new_groups)
        if not changed_hosts and not changed_groups and not self.reordered:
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
        hosts = changed_hosts & self.moved
        for name, book in self.books.items():
            if affected := book.hosts & hosts:
                self.add(name, path, affected)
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
    includes, defaults, expressions, delegates = set(), [], [], []
    unreadable = False
    for file in sorted(paths_below(folder)):
        parts = list(file.relative_to(folder).parts)
        if not file.is_file() or _role_extra(parts):
            continue
        path = file.relative_to(repo.root).as_posix()
        section = parts[0]
        try:
            if section in ("defaults", "vars"):
                defaults.extend(read_aliases(_vars(repo, path)))
            elif section in ("tasks", "handlers", "meta"):
                value = repo.load(path)
                # A vaulted value elsewhere in the file mustn't hide where it delegates
                delegates.extend(place["delegate_to"] for place in mappings(value) if "delegate_to" in place)
                if has_encrypted(value):
                    unreadable = True
                    continue
                includes.update(_role_tasks(value))
                if isinstance(value, dict):  # meta/main.yml
                    includes.update(map(role_name, role_entries({"roles": value.get("dependencies")})))
                expressions.extend(find_expressions(value))
            else:
                expressions.extend(find_expressions(file.read_text(errors="replace")))
        except CannotRead as err:
            unreadable |= not err.encrypted or section not in ("defaults", "vars")
        except (AttributeError, TypeError, UnicodeError):
            unreadable = True
    return _Role(
        includes,
        read_expressions(expressions),
        defaults,
        unreadable,
        tuple(delegates),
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


def _role_tasks(tasks: Any) -> Iterator[str | None]:
    """The role each task brings in, or None when the name can't be told.

    Other data that looks like such a task doesn't bring one in.
    """
    for task in tasks if isinstance(tasks, list) else []:
        if not isinstance(task, dict):
            continue
        for inner in (block_tasks(task), *map(task.get, ("pre_tasks", "tasks", "post_tasks", "handlers"))):
            yield from _role_tasks(inner)
        for module, settings in calls(task):
            if module in ("include_role", "import_role"):
                # It can be named inline and under `args:`. Two different names give none.
                named = {task_role({module: each}) for each in settings} - {None}
                yield named.pop() if len(named) == 1 else None


def with_roles(repo: Repo, roles: dict[str, _Role], plays: list[dict]) -> tuple[set[str], bool]:
    """The roles these plays bring in, and whether Novare can't follow all of them."""
    names = [role_name(entry) for play in plays for entry in role_entries(play)]
    names += _role_tasks(plays)
    found = set()
    unsure = False
    while names:
        name = names.pop()
        plain = isinstance(name, str) and not re.search("[/{]", name)  # Not a path or a template
        if not plain or (name not in repo.roles and not AnsibleCollectionRef.is_valid_fqcr(name, "role")):
            unsure = True
        elif name not in found:
            found.add(name)
            if name in roles:
                names.extend(roles[name].includes)
                unsure |= roles[name].unreadable
    return found, unsure


def find_expressions(value: Any, bare: bool = False) -> Iterator[str]:
    if isinstance(value, str):
        if bare:
            yield value
        if OWN_MARKERS.search(value):
            yield "hostvars"  # So it may read anything
        # Also inside another one's quotes or a condition's, where Ansible still fills it in
        for template in TEMPLATE.findall(value):
            yield template
            yield from TEMPLATE.findall(template[2:])
        # A nested mapping or a quoted marker can end a match early, so also read from each opener to the
        # last closer before the next one. Without the quoted text too, in case it holds an opener.
        for text in (value, QUOTED.sub("", value)):
            for opener, closer in (("{{", "}}"), ("{%", "%}")):
                for part in text.split(opener)[1:]:
                    if (end := part.rfind(closer)) >= 0:
                        yield opener + part[: end + 2]
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from find_expressions(key)
            yield from find_expressions(item, key in CONDITIONS)
    elif isinstance(value, list):
        for item in value:
            yield from find_expressions(item, bare)


def read_expressions(expressions: Iterable[str]) -> set[str]:
    """The names they use, and `vars` for a lookup by name."""
    names = set()
    for expression in set(expressions):
        if VARS_LOOKUP.search(expression):
            names.add("vars")
        found = re.findall(r"(?<![\w.])[^\W\d]\w*", QUOTED.sub("", expression))
        if "hostvars" in found:  # A setting read through it is named after a dot or in quotes
            found = re.findall(r"[^\W\d]\w*", expression)
        names.update(found)
    return names


def read_aliases(values: dict) -> Iterator[tuple[str, set[str]]]:
    for key, value in values.items():
        yield key, read_expressions(find_expressions(value))


def follow_aliases(names: set[str], aliases: list[tuple[str, set[str]]]) -> set[str]:
    """These names, and the ones their own values use."""
    while True:
        found = names.union(*(reads for key, reads in aliases if key in names))
        if found == names:
            return names
        names = found


def _vars(repo: Repo, path: str) -> dict:
    value = repo.load(path) if (repo.root / path).is_file() else {}
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise CannotRead(path, "doesn't hold variable names and values")
    return value


def inventory_variables(repo: Repo, host: Host | None) -> tuple[dict, dict[str, CannotRead]]:
    """A host's settings, and the files that can't be read."""
    if host is None:
        return {}, {}
    # Ansible loads every group's inline values before any of the groups' files.
    groups = sort_groups(host.get_groups())
    values, unreadable = {}, {}
    for group in groups:
        values.update(group.vars)
    for kind, entity in [*(("group_vars", group) for group in groups), ("host_vars", host)]:
        if entity is host:
            values.update(host.vars)
        for path in repo.variable_files(kind, entity.name):
            try:
                values.update(_vars(repo, path))
            except CannotRead as err:
                unreadable[path] = err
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


def _new_order(old: InventoryManager, new: InventoryManager) -> bool:
    """Whether a group's hosts come in another order, which a role that picks one by its place can see.

    `all` is left out, because its order only follows how the groups are written.
    """
    for name, group in new.groups.items():
        if name != "all" and name in old.groups:
            before, after = ([host.name for host in each.get_hosts()] for each in (old.groups[name], group))
            kept = set(before) & set(after)
            if [host for host in before if host in kept] != [host for host in after if host in kept]:
                return True
    return False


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


def _source(repo: Repo, path: str) -> tuple[dict, dict]:
    if not (repo.root / path).is_file():
        return {}, {}
    return _inventory_state(repo.read_inventory(path))

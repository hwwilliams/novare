"""Finds what a merge reaches, and what Novare cannot place."""

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG
from typing import Any

from ansible.errors import AnsibleError
from ansible.inventory.helpers import sort_groups
from ansible.inventory.host import Host
from ansible.inventory.manager import InventoryManager
from ansible.parsing.splitter import parse_kv
from ansible.parsing.vault import EncryptedString
from ansible.template import is_trusted_as_template
from ansible.utils.collection_loader import AnsibleCollectionRef

from novare.check import _module, _role, _role_entries, _task_role
from novare.repo import CannotRead, Repo, _has_encrypted, _mode, _paths, mappings

YAML = {"", ".yml", ".yaml", ".json"}
TEMPLATE = re.compile(r"{{(.*?)}}|{%(.*?)%}", re.DOTALL)
DYNAMIC_VARS = re.compile(
    r"""\b(?:(?:lookup|query|q)\s*\(\s*['"](?:ansible\.(?:builtin|legacy)\.)?vars['"]|varnames\b)|(?<![\w.'"])vars\b"""
)
OTHER_HOSTS = re.compile(r"""(?<![\w.'"])(?:hostvars|groups|play_hosts|ansible_play_\w+)\b""")
CONDITIONS = {"when", "failed_when", "changed_when", "until", "break_when", "that", "var"}
PLAN_SETTINGS = {"novare_policy", "novare_allow", "novare_critical"}
NO_RUN = {"operations", "docs", ".github"}
TOP_FILES = {"README", "LICENSE", "COPYING", "CHANGELOG", ".gitignore", ".gitattributes", "novare.yml"}
UNKNOWN_ROLE = "A role name can't be followed."
UNREADABLE_ROLE = "A role can't be read."
CONNECTION = "An Ansible setting changed."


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

    @property
    def hosts(self) -> frozenset[str]:
        return frozenset().union(*(change.hosts for change in self.playbooks))


@dataclass(frozen=True)
class _Reads:
    names: frozenset[str]
    dynamic: bool
    other_hosts: bool


@dataclass(frozen=True)
class _Role:
    includes: set[str | None]
    reads: _Reads
    defaults: list[tuple[str, _Reads]]
    unreadable: bool
    delegates: tuple[Any, ...]
    variables: dict[str, dict[str, dict]]
    unreadable_variables: set[str]
    files: list[str]


@dataclass(frozen=True)
class _Book:
    hosts: set[str]
    roles: set[str]
    reads: _Reads
    dynamic_role: bool
    unreadable_role: bool


def find_changes(before: Repo, after: Repo, paths: Iterable[str]) -> Changes:
    """Use the new playbooks and inventory to place each changed path."""
    return _Changes(before, after).find(paths)


class _Changes:
    def __init__(self, before: Repo, after: Repo):
        self.before, self.after = before, after
        self.roles = {name: _read_role(after, name) for name in sorted(after.own_roles)}
        self.old_inventory = before.read_inventory(allow_empty=True)
        self.inventory = after.read_inventory(allow_empty=True)
        self.old_hosts, _ = _inventory_state(self.old_inventory)
        self.new_hosts, _ = _inventory_state(self.inventory)
        self.old_targets = {
            path: _hosts(self.old_inventory, before.playbook(path).plays) for path in before.playbook_paths()
        }
        self.books = {}
        for path in after.playbook_paths():
            plays = after.playbook(path).plays
            names = [_role(entry) for play in plays for entry in _role_entries(play)]
            roles, dynamic = _with_roles(after, self.roles, [*names, *_includes(plays)])
            self.books[path] = _Book(
                _hosts(self.inventory, plays),
                roles,
                _read_expressions(_expressions(plays)),
                dynamic,
                any(self.roles[role].unreadable for role in roles & self.roles.keys()),
            )
        self.targets = set().union(*(book.hosts for book in self.books.values()))
        self.aliases = _inventory_aliases(after, self.inventory)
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
                frozenset(host for host, _, _ in impacts),
                frozenset(path for _, path, _ in impacts),
                frozenset(reason for _, _, reason in impacts if reason),
                frozenset(impacts),
            )
            for name, impacts in sorted(self.reached.items())
        )
        return Changes(runs, tuple(sorted(self.untied)))

    def add(self, name: str, path: str, hosts: set[str], *reasons: str) -> None:
        book = self.books[name]
        if book.dynamic_role:
            reasons += (UNKNOWN_ROLE,)
        if book.unreadable_role:
            reasons += (UNREADABLE_ROLE,)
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
            if book.hosts and (role in book.roles or book.dynamic_role or book.unreadable_role):
                self.add(name, path, book.hosts)
                found = True
        if not found:
            self.note(path, f"No playbook with hosts uses the role {role}.")

    def requirements(self, path: str) -> None:
        old_roles, old_collections = self.before.requirements
        new_roles, new_collections = self.after.requirements
        for role in _changed_keys(old_roles, new_roles):
            self.role(path, role)
        if _value(old_collections or []) != _value(new_collections or []):
            for name, book in self.books.items():
                if book.hosts:
                    self.add(name, path, book.hosts, "A collection changed.")
            if not self.targets:
                self.note(path, "A collection changed, and no playbook has hosts.")

    def variables(self, path: str, kind: str, parts: list[str]) -> None:
        host_file = kind == "host_vars"
        known = self.inventory.hosts if host_file else self.inventory.groups
        old_known = self.old_inventory.hosts if host_file else self.old_inventory.groups
        owner = _vars_owner(parts, known.keys() | old_known.keys())
        hosts = {owner} if host_file else _group_hosts(self.inventory, owner)
        try:
            changed = _changed_keys(_vars(self.before, path), _vars(self.after, path)) - PLAN_SETTINGS
        except CannotRead as err:
            reason = (
                ("" if host_file else "The group's variables file is encrypted.")
                if str(err) == f"{path} is encrypted"
                else "The variables file can't be read."
            )
            self.settings(path, hosts, reason)
            return
        if not changed:
            return
        if host_file:
            self.settings(path, hosts, CONNECTION if self.connection(changed, hosts) else "")
            return
        if not hosts:
            self.note(path, f"The group {owner} has no hosts.")
            return
        connection = self.connection(changed, hosts)
        if connection:
            self.settings(path, hosts, CONNECTION)
        else:
            self.without_run(path, hosts - self.targets)
        cross_host = self.other_hosts(path, hosts)
        self.group_variables(path, hosts, changed - connection, cross_host)

    def group_variables(self, path: str, hosts: set[str], keys: set[str], cross_host: bool) -> None:
        if not keys:
            return
        found = set()
        for (name, host), reads in self.reads.items():
            if host not in hosts:
                continue
            book = self.books[name]
            direct = keys & reads.names
            installed = keys - direct if book.roles - self.roles.keys() else set()
            reasons = [f"An installed role might use {key}." for key in installed]
            if reads.dynamic:
                reasons.append("It can look up a variable by a name built at run time.")
            if reads.dynamic or book.dynamic_role or book.unreadable_role:
                found.update(keys)
            if direct or installed or reasons or book.dynamic_role or book.unreadable_role:
                self.add(name, path, {host}, *reasons)
                found.update(direct | installed)
        if not cross_host:
            for key in keys - found:
                self.note(path, f"No role or play that runs on the group's hosts uses {key}.")

    def connection(self, changed: set[str], hosts: set[str]) -> set[str]:
        """The changed settings that say how Ansible connects, or that such a setting refers to."""
        used = set()
        for host in hosts:
            aliases = self.aliases.get(host, [])
            names = frozenset(key for key, _ in aliases if key.startswith("ansible_"))
            used |= _through(_Reads(names, False, False), aliases).names
        return {key for key in changed if key.startswith("ansible_") or key in used}

    def moved_connection(self, host: str) -> bool:
        """Whether a host's place in the inventory changed while its files hold connection settings."""
        old, new = self.old_hosts.get(host), self.new_hosts.get(host)
        moved = old is None or new is None or old[2] != new[2]
        return moved and any(key.startswith("ansible_") for key, _ in self.aliases.get(host, []))

    def settings(self, path: str, hosts: set[str], reason: str = "") -> None:
        for name, book in self.books.items():
            if reached := book.hosts & hosts:
                self.add(name, path, reached, reason)
        self.without_run(path, hosts - self.targets)
        if not hosts:
            self.note(path, "The variables file has no hosts.")
        self.other_hosts(path, hosts)

    def other_hosts(self, path: str, changed: set[str], *, inventory: bool = False) -> bool:
        found = False
        for (name, host), read in self.reads.items():
            if read.other_hosts and (inventory or changed - {host}):
                self.add(name, path, {host}, "It reads settings from the inventory or another host.")
                found = True
        return found

    def book_reads(self, book: _Book, host: str) -> _Reads:
        roles = [self.roles[role] for role in book.roles & self.roles.keys()]
        reads = [book.reads, *(role.reads for role in roles)]
        aliases = [*self.aliases.get(host, []), *(item for role in roles for item in role.defaults)]
        return _through(
            _Reads(
                frozenset().union(*(read.names for read in reads)),
                any(read.dynamic for read in reads),
                any(read.other_hosts for read in reads),
            ),
            aliases,
        )

    def source(self, path: str) -> None:
        if Path(path).suffix not in YAML or not (
            path in self.before.inventory_sources or path in self.after.inventory_sources
        ):
            self.note(path, "Novare can't tell what this inventory file affects.")
            return
        try:
            if _value(self.before.load(path)) == _value(self.after.load(path)):
                return
        except CannotRead:
            pass  # One side can be missing.
        try:
            old, new = (_source(repo, path) for repo in (self.before, self.after))
        except CannotRead:
            self.note(path, "Novare can't tell what this inventory file affects.")
            return
        old_hosts, old_groups = old
        new_hosts, new_groups = new
        changed_hosts = _changed_keys(old_hosts, new_hosts)
        changed_groups = _changed_keys(old_groups, new_groups)
        if not changed_hosts and not changed_groups:
            return
        for group in changed_groups:
            old_vars, old_children = old_groups.get(group, ({}, []))
            new_vars, new_children = new_groups.get(group, ({}, []))
            scope = set(old_children) ^ set(new_children)
            if _changed_keys(old_vars, new_vars):
                scope.add(group)
            for member in scope:
                changed_hosts |= _group_hosts(self.old_inventory, member) | _group_hosts(
                    self.inventory, member
                )
        hosts = changed_hosts & _changed_keys(self.old_hosts, self.new_hosts)
        for name, book in self.books.items():
            if affected := book.hosts & hosts:
                reason = (
                    CONNECTION
                    if any(
                        self.moved_connection(host)
                        or self.connection(_changed_settings(self.old_hosts, self.new_hosts, host), {host})
                        for host in affected
                    )
                    else ""
                )
                self.add(name, path, affected, reason)
        self.without_run(path, hosts - self.targets)
        cross_host = self.other_hosts(path, hosts, inventory=True)
        if not hosts and not cross_host:
            self.note(path, "The inventory changed without a change to a host's groups or settings.")


def _hosts(inventory: InventoryManager, plays: list[dict]) -> set[str]:
    if not inventory.hosts:
        return set()
    return {host.name for play in plays if play.get("hosts") for host in inventory.get_hosts(play["hosts"])}


def _role_extra(parts: list[str]) -> bool:
    first = parts[0]
    return first in ("molecule", "tests") or (
        len(parts) == 1 and (first.upper() in {"README", "LICENSE"} or first.lower().endswith(".md"))
    )


def _read_role(repo: Repo, role: str) -> _Role:
    folder = repo.root / "roles" / role
    includes, defaults, expressions, delegates = set(), [], [], []
    unreadable = not folder.resolve().is_relative_to(repo.root)
    variables, unreadable_variables, files = (
        {"defaults": defaultdict(dict), "vars": defaultdict(dict)},
        set(),
        [],
    )
    for file in () if unreadable else sorted(_paths(folder)):
        parts = list(file.relative_to(folder).parts)
        if not S_ISREG(_mode(file)) or _role_extra(parts):
            continue
        if file.is_symlink() and not file.resolve().is_relative_to(repo.root):
            unreadable = True
            continue
        path = file.relative_to(repo.root).as_posix()
        files.append(path)
        section = parts[0]
        try:
            if section in variables and len(parts) > 1:
                values = _vars(repo, path)
                variables[section][parts[1]].update(values)
                defaults.extend(_aliases(values))
                continue
            if section in ("tasks", "handlers", "meta"):
                value = repo.load(path)
                if _has_encrypted(value):
                    unreadable = True
                    continue
                includes.update(_includes(value))
                delegates.extend(
                    place["delegate_to"] for _, place in mappings(value) if "delegate_to" in place
                )
                if section == "meta" and isinstance(value, dict):
                    includes.update(
                        _role(e) for e in _role_entries({"roles": value.get("dependencies") or []})
                    )
                expressions.extend(_expressions(value))
            else:
                expressions.extend(_expressions(file.read_text(errors="replace")))
        except CannotRead as err:
            if section in variables:
                unreadable_variables.add(path)
            unreadable |= str(err) != f"{path} is encrypted" or section not in variables
        except (AnsibleError, AttributeError, TypeError, UnicodeError):
            unreadable = True
    return _Role(
        includes,
        _read_expressions(expressions),
        defaults,
        unreadable,
        tuple(delegates),
        variables,
        unreadable_variables,
        files,
    )


def _includes(value: Any) -> Iterator[str | None]:
    if isinstance(value, list):
        for item in value:
            yield from _includes(item)
    elif isinstance(value, dict):
        actions = {"include_role", "import_role"}
        for key, setting in value.items():
            if not isinstance(key, str):
                continue
            if _module(key) in actions:
                args = value.get("args")
                yield _task_role({key: setting}) or (args.get("name") if isinstance(args, dict) else None)
            elif key in ("action", "local_action"):
                if isinstance(setting, str):
                    module, _, args = setting.partition(" ")
                    if _module(module) in actions:
                        yield parse_kv(args).get("name")
                elif isinstance(setting, dict):
                    module = setting.get("module")
                    if isinstance(module, str) and _module(module) in actions:
                        args = setting.get("args")
                        yield setting.get("name") or (args.get("name") if isinstance(args, dict) else None)
        for key in ("block", "rescue", "always", "tasks", "handlers", "pre_tasks", "post_tasks"):
            yield from _includes(value.get(key))


def _with_roles(repo: Repo, roles: dict[str, _Role], names: list[str | None]) -> tuple[set[str], bool]:
    found = set()
    dynamic = False
    while names:
        name = names.pop()
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or "/" in name
            or TEMPLATE.search(name)
            or (name not in repo.roles and not AnsibleCollectionRef.is_valid_fqcr(name, "role"))
        ):
            dynamic = True
        elif name not in found:
            found.add(name)
            if name in roles:
                names.extend(roles[name].includes)
    return found, dynamic


def _expressions(value: Any, bare: bool = False) -> Iterator[str]:
    if type(value) is EncryptedString:
        return
    if isinstance(value, str):
        if bare:
            yield value
        else:
            yield from (match[0] for match in TEMPLATE.finditer(value))
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _expressions(key)
            yield from _expressions(item, isinstance(key, str) and key in CONDITIONS)
            if isinstance(key, str) and _module(key) == "debug" and isinstance(item, str):
                yield from _expressions(parse_kv(item).get("var"), bare=True)
    elif isinstance(value, list):
        for item in value:
            yield from _expressions(item, bare)


def _read_expressions(expressions: Iterable[str]) -> _Reads:
    names = set()
    dynamic = other_hosts = False
    for expression in expressions:
        dynamic |= bool(DYNAMIC_VARS.search(expression))
        other_hosts |= bool(OTHER_HOSTS.search(expression))
        unquoted = re.sub(r"""(['"])(?:\\.|(?!\1)[^\\])*\1""", "", expression, flags=re.DOTALL)
        names.update(re.findall(r"(?<![\w.])[^\W\d]\w*", unquoted))
    return _Reads(frozenset(names), dynamic, other_hosts)


def _aliases(values: dict) -> Iterator[tuple[str, _Reads]]:
    for key, value in values.items():
        if isinstance(key, str):
            yield key, _read_expressions(_expressions(value))


def _through(read: _Reads, aliases: list[tuple[str, _Reads]]) -> _Reads:
    names = set(read.names)
    dynamic, other_hosts = read.dynamic, read.other_hosts
    while True:
        added = set()
        for key, value in aliases:
            if key in names:
                added.update(value.names)
                dynamic |= value.dynamic
                other_hosts |= value.other_hosts
        if added <= names:
            return _Reads(frozenset(names), dynamic, other_hosts)
        names.update(added)


def _inventory_aliases(repo: Repo, inventory: InventoryManager) -> dict[str, list[tuple[str, _Reads]]]:
    aliases = {host.name: list(_aliases(host.vars)) for host in inventory.hosts.values()}
    for group in inventory.groups.values():
        values = list(_aliases(group.vars))
        for host in group.get_hosts():
            aliases[host.name].extend(values)
    for kind in ("group_vars", "host_vars"):
        folder = repo.root / "inventory" / kind
        known = inventory.groups if kind == "group_vars" else inventory.hosts
        for file in sorted(_paths(folder)):
            parts = list(file.relative_to(folder).parts)
            if not S_ISREG(_mode(file)) or any(part.startswith(".") or part.endswith("~") for part in parts):
                continue
            if len(parts) > 1 and file.suffix not in YAML:
                continue
            owner = _vars_owner(parts, known)
            if owner not in known:
                continue
            try:
                values = list(_aliases(_vars(repo, file.relative_to(repo.root).as_posix())))
            except CannotRead:
                continue
            hosts = _group_hosts(inventory, owner) if kind == "group_vars" else {owner}
            for host in hosts:
                aliases[host].extend(values)
    return aliases


def _vars_owner(parts: list[str], known: Iterable[str]) -> str:
    owner = parts[0]
    if len(parts) == 1 and owner not in known:
        for extension in (".yml", ".yaml", ".json"):
            owner = owner.removesuffix(extension)
    return owner


def _vars(repo: Repo, path: str) -> dict:
    value = repo.load(path) if S_ISREG(_mode(repo.root / path)) else {}
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise CannotRead(path, "doesn't hold variable names and values")
    return value


def _inventory_variables(repo: Repo, host: Host | None) -> tuple[dict, dict[str, CannotRead]]:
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
        try:
            for path in repo.variable_files(kind, entity.name):
                try:
                    values.update(_vars(repo, path))
                except CannotRead as err:
                    unreadable[path] = err
        except CannotRead as err:
            unreadable[err.path] = err
    return values, unreadable


def _value(value: Any) -> tuple:
    # repr on a vault value uses its ciphertext. Equality would try to decrypt it.
    if isinstance(value, dict):
        return "mapping", frozenset((_value(key), _value(item)) for key, item in value.items())
    if isinstance(value, (tuple, list)):
        return type(value).__name__, tuple(map(_value, value))
    if isinstance(value, set):
        return "set", frozenset(map(_value, value))
    # The same text marked `!unsafe` is no longer a template
    return "scalar", repr(value), is_trusted_as_template(value)


def _changed_keys(old: dict, new: dict) -> set[str]:
    return {
        key
        for key in old.keys() | new.keys()
        if key not in old or key not in new or _value(old[key]) != _value(new[key])
    }


def _group_hosts(inventory: InventoryManager, name: str) -> set[str]:
    group = inventory.groups.get(name)
    return {host.name for host in group.get_hosts()} if group else set()


def _settings(values: dict) -> dict:
    return {
        key: value
        for key, value in values.items()
        if key not in PLAN_SETTINGS | {"inventory_file", "inventory_dir"}
    }


def _inventory_state(inventory: InventoryManager) -> tuple[dict, dict]:
    groups = {}
    for name, group in inventory.groups.items():
        values = _settings(group.vars)
        if group.priority != 1:
            values["ansible_group_priority"] = group.priority
        groups[name] = values, sorted(child.name for child in group.child_groups)
    hosts = {}
    for name, host in inventory.hosts.items():
        # The order says which group wins when two of them set the same variable
        order = [group.name for group in sort_groups(host.get_groups())]
        hosts[name] = _settings(host.vars), {group: groups[group][0] for group in order}, order
    return hosts, groups


def _changed_settings(old: dict, new: dict, host: str) -> set[str]:
    old_vars, old_groups, _ = old.get(host, ({}, {}, []))
    new_vars, new_groups, _ = new.get(host, ({}, {}, []))
    return _changed_keys(old_vars, new_vars) | set().union(
        *(
            _changed_keys(old_groups.get(group, {}), new_groups.get(group, {}))
            for group in old_groups.keys() | new_groups.keys()
        )
    )


def _source(repo: Repo, path: str) -> tuple[dict, dict]:
    if not S_ISREG(_mode(repo.root / path)):
        return {}, {}
    return _inventory_state(repo.read_inventory(path))

"""Finds where a repo breaks the layout in docs/layout.md."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ansible.errors import AnsibleError
from ansible.inventory.manager import split_host_pattern
from ansible.parsing.splitter import parse_kv
from ansible.playbook.role.include import RoleInclude
from ansible.utils.collection_loader import AnsibleCollectionRef

from novare.repo import CannotRead, Repo, is_list_of

MODULE_PREFIXES = ("ansible.builtin.", "ansible.legacy.")
# What a play can hold that belongs in a role or in the inventory
PLAY_TASKS = ("tasks", "handlers")
ROLE_SETTINGS = ("vars", "environment", "module_defaults")
PLAY_SETTINGS = (*ROLE_SETTINGS, "vars_files", "vars_prompt")
ROLE_KEYS = RoleInclude.fattributes.keys() - ROLE_SETTINGS  # what an entry in `roles` can hold

Plays = list[tuple[str, dict[str, Any]]]  # Each play with the path of its playbook


@dataclass(frozen=True)
class Problem:
    where: str
    what: str
    fix: str


def check(repo: Repo) -> list[Problem]:
    """Every place where the repo breaks the layout. The repo can be deployed when there are none."""
    problems = list(_folders(repo))
    plays: Plays = []
    for path in repo.playbook_paths():
        try:
            plays += [(path, play) for play in repo.plays(path)]
        except CannotRead as err:
            problems.append(Problem(path, f"{err}.", "Correct the file."))
    for part in (_targets, _contents, _roles):
        try:
            problems += part(repo, plays)
        except CannotRead as err:
            problems.append(Problem(err.path, f"{err}.", "Correct the file."))
    problems = [Problem(_utf8(p.where), _utf8(p.what), p.fix) for p in problems]
    return sorted(problems, key=lambda problem: problem.where)


def _utf8(text: str) -> str:
    """Writes out what UTF-8 can't hold, such as a byte of a file's name, so the text can be saved."""
    return text.encode(errors="backslashreplace").decode()


def reads_as_pattern(host: str) -> bool:
    """Whether a run limited to this host could reach others, as Ansible reads `!` and `&` as operators."""
    return host.startswith(("!", "&"))


def _folders(repo: Repo) -> Iterator[Problem]:
    if not repo.playbook_paths():
        yield Problem("playbooks/", "There are no playbooks here.", "Add a playbook for each kind of host.")
    for path in repo.playbook_paths():
        if _utf8(path) != path:  # A run is saved with its playbook's name
            yield Problem(path, "Its name isn't UTF-8.", "Rename the playbook.")
    for path in repo.missed_in_playbooks():
        yield Problem(
            path,
            "Novare only reads the .yml and .yaml files directly in playbooks/ whose names don't start "
            "with a dot, so it would miss this.",
            "Rename a playbook or move it up, and move anything else out of playbooks/.",
        )


def _targets(repo: Repo, plays: Plays) -> Iterator[Problem]:
    """Rule 1: each host belongs to exactly one playbook, which targets a group."""
    inventory = repo.inventory  # A repo without playbooks still needs one
    if not repo.inventory_sources:
        raise CannotRead("inventory/", "has no inventory file")
    # Novare can't follow `.`, `..` or a slash to a name's own variables files, so a host's `ask` could be
    # lost. A name with a character that can't be printed is refused too.
    for kind, names in (("host", inventory.hosts), ("group", inventory.groups)):
        for name in names:
            if name in (".", ".."):
                what = "is `.` or `..`"
            elif "/" in name:
                what = "has a slash"
            elif not name.isprintable():
                what = "has a character that can't be printed"
            elif kind == "host" and reads_as_pattern(name):
                what = "starts with `!` or `&`, which Ansible reads as a pattern"
            else:
                continue
            yield Problem("inventory/", f"The {kind} name {name!r} {what}.", f"Rename the {kind}.")
    used_by = defaultdict(set)
    for path, play in plays:
        if _import_playbook(play):
            continue
        pattern = play.get("hosts")
        if not pattern:
            yield Problem(path, f"{_name(play)} has no `hosts`.", "Name the group it's for.")
            continue
        if "{{" in str(pattern):
            yield Problem(path, f"{_name(play)} only knows its hosts once it runs.", "Name a group.")
            continue
        parts = split_host_pattern(pattern)
        unknown = [part for part in parts if part.lstrip("!&") not in inventory.groups]
        for part in unknown:
            yield Problem(
                path,
                f"{_name(play)} targets `{part}`, which isn't a group in the inventory.",
                "Put the hosts in a group, and target the group.",
            )
        if unknown:
            continue
        for part in parts:
            if part in inventory.hosts:
                yield Problem(
                    path,
                    f"{_name(play)} targets `{part}`, a group and also a host. Ansible picks the host.",
                    "Rename the host or the group.",
                )
        for host in inventory.get_hosts(pattern):
            used_by[host.name].add(path)
    for host in sorted(used_by):
        # Ansible strips each line of the list of hosts a run is limited to, so `all ` would mean `all`.
        if host != host.strip(" "):  # The other kinds of space are refused above
            yield Problem(
                "inventory/",
                f"The host name {host!r} has a space at its start or end.",
                "Remove the space.",
            )
    shared = defaultdict(list)
    for host, paths in used_by.items():
        if len(paths) > 1:
            shared[tuple(sorted(paths))].append(host)
    for paths, hosts in shared.items():
        yield Problem(
            paths[0],
            f"It shares {', '.join(sorted(hosts))} with {', '.join(paths[1:])}.",
            "Keep each host in one playbook, and list the roles of both there.",
        )


def _contents(repo: Repo, plays: Plays) -> Iterator[Problem]:
    """Rule 2: playbooks only list roles."""
    to_role = "Move them to a role."
    to_inventory = "Move them to the inventory, or to a role's defaults."
    for path, play in plays:
        if _import_playbook(play):
            yield Problem(
                path,
                "It imports another playbook, but Novare runs each playbook in playbooks/ by itself.",
                "Take out the import. A playbook that only imports others can go outside playbooks/.",
            )
            continue
        for key in PLAY_TASKS:
            if play.get(key):
                yield Problem(path, f"{_name(play)} has its own `{key}`.", to_role)
        for key in PLAY_SETTINGS:
            if play.get(key):
                yield Problem(path, f"{_name(play)} has settings in `{key}`.", to_inventory)
        for key in ("pre_tasks", "post_tasks"):
            tasks = _tasks(play, key)
            if not is_list_of(dict, tasks):  # Repo.plays doesn't test the keys of tasks in blocks
                what = f"{_name(play)} has a task in `{key}` with a key that isn't text."
                yield Problem(path, what, "Correct the key.")
                continue
            if any(map(_has_settings, tasks)):
                yield Problem(path, f"{_name(play)} gives a role in `{key}` settings.", to_inventory)
            if any(task_role(task) is None and not block_tasks(task) for task in tasks):
                yield Problem(
                    path,
                    f"{_name(play)} has a task in `{key}` that doesn't bring in a role.",
                    to_role,
                )
        for entry in role_entries(play):
            extra = sorted(entry.keys() - ROLE_KEYS)
            if extra:
                names = ", ".join(f"`{key}`" for key in extra)
                yield Problem(
                    path,
                    f"{_name(play)} gives the role `{role_name(entry)}` settings: {names}.",
                    to_inventory,
                )


def _roles(repo: Repo, plays: Plays) -> Iterator[Problem]:
    known = repo.roles  # Reads requirements.yml, even when no play names a role
    for path, play in plays:
        names = [role_name(entry) for entry in role_entries(play)]
        if not all(isinstance(name, str) and name for name in names):
            yield Problem(path, f"{_name(play)} has a role without a name.", "Name the role with `role`.")
            continue
        names += [task_role(task) for key in ("pre_tasks", "post_tasks") for task in _tasks(play, key)]
        for name in dict.fromkeys(names):
            # Ansible finds a role in a collection by itself
            if name and name not in known and not AnsibleCollectionRef.is_valid_fqcr(name, "role"):
                yield Problem(
                    path,
                    f"{_name(play)} uses the role `{name}`, which isn't in roles/ or requirements.yml.",
                    "Add the role, or correct its name.",
                )


def _import_playbook(play: dict[str, Any]) -> bool:
    return any(module_name(key) == "import_playbook" for key in play)


def role_entries(play: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"role": e} if isinstance(e, str) else e for e in play.get("roles") or []]


def role_name(entry: dict[str, Any]) -> str:
    return entry.get("role") or entry.get("name") or ""


def _tasks(play: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """A play's tasks, and the ones inside their blocks."""
    tasks = list(play.get(key) or [])
    for task in tasks:
        tasks += block_tasks(task)
    return tasks


def block_tasks(task: dict[str, Any]) -> list[dict[str, Any]]:
    parts = [task.get(part) or [] for part in ("block", "rescue", "always")]
    return [t for part in parts if isinstance(part, list) for t in part if isinstance(t, dict)]


def _has_settings(task: dict[str, Any]) -> bool:
    """Whether a task gives a role settings."""
    applied = [value.get("apply") for value in task.values() if isinstance(value, dict)]
    places = [task, *(each for each in applied if isinstance(each, dict))]
    return any(key in place for place in places for key in ROLE_SETTINGS)


def task_role(task: dict[str, Any]) -> str | None:
    """The role a task brings in, or None when it does something else."""
    for key, value in task.items():
        if isinstance(key, str) and module_name(key) in ("import_role", "include_role"):
            try:
                settings = parse_kv(value) if isinstance(value, str) else value
            except AnsibleError:
                return None
            name = (settings.get("name") or settings.get("role")) if isinstance(settings, dict) else None
            return name if isinstance(name, str) else None
    return None


def module_name(key: str) -> str:
    for prefix in MODULE_PREFIXES:
        key = key.removeprefix(prefix)
    return key


def _name(play: dict[str, Any]) -> str:
    return f"The play `{play['name']}`" if play.get("name") else "A play without a name"

"""Finds where a repo breaks the layout in docs/layout.md."""

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ansible.errors import AnsibleError
from ansible.parsing.splitter import parse_kv
from ansible.playbook.role.include import RoleInclude
from ansible.utils.collection_loader import AnsibleCollectionRef

from novare.repo import CannotRead, Playbook, Repo

LAYOUT = 1
MODULE_PREFIXES = ("ansible.builtin.", "ansible.legacy.")
# What a play can hold that belongs in a role or in the inventory
PLAY_TASKS = ("tasks", "handlers")
ROLE_SETTINGS = ("vars", "environment", "module_defaults")
PLAY_SETTINGS = (*ROLE_SETTINGS, "vars_files", "vars_prompt")
ROLE_KEYS = RoleInclude.fattributes.keys() - ROLE_SETTINGS  # what an entry in `roles` can hold


@dataclass(frozen=True)
class Problem:
    where: str
    what: str
    fix: str


def check(repo: Repo) -> list[Problem]:
    """Every place where the repo breaks the layout. The repo can be deployed when there are none."""
    problems = [*_marker(repo), *_folders(repo)]
    playbooks = []
    for path in repo.playbook_paths():
        try:
            playbooks.append(repo.playbook(path))
        except CannotRead as err:
            problems.append(Problem(path, f"{err}.", "Correct the file."))
    for part in (_targets, _contents, _roles):
        try:
            problems += part(repo, playbooks)
        except CannotRead as err:
            problems.append(Problem(err.path, f"{err}.", "Correct the file."))
    return sorted(problems, key=lambda problem: problem.where)


def _marker(repo: Repo) -> Iterator[Problem]:
    fix = f"Write `layout: {LAYOUT}` in novare.yml at the top of the repo."
    try:
        settings = repo.load("novare.yml")
    except CannotRead as err:
        yield Problem("novare.yml", f"{err}.", fix)
        return
    layout = settings.get("layout") if isinstance(settings, dict) else None
    # In Python, true equals 1
    if isinstance(layout, bool) or layout != LAYOUT:
        yield Problem(
            "novare.yml", f"The layout is {layout!r}, and this version of Novare reads {LAYOUT}.", fix
        )


def _folders(repo: Repo) -> Iterator[Problem]:
    if not repo.playbook_paths():
        yield Problem("playbooks/", "There are no playbooks here.", "Add a playbook for each kind of host.")
    for folder in repo.folders_in_playbooks():
        yield Problem(
            f"{folder}/",
            "Novare only reads the playbooks directly in playbooks/, so it would miss what's in this folder.",
            "Move finished playbooks up, settings to inventory/, and unfinished work to a branch.",
        )

    for path in repo.ignored_in_playbooks():
        yield Problem(
            path,
            "Novare can't read this as a playbook, so it would miss it.",
            "Give it a name that ends in .yml, or move it out of playbooks/.",
        )


def _targets(repo: Repo, playbooks: list[Playbook]) -> Iterator[Problem]:
    """Rule 1: each host belongs to exactly one playbook, which targets a group."""
    _ = repo.inventory  # a repo without playbooks still needs one
    used_by = defaultdict(set)
    for playbook in playbooks:
        for play in playbook.plays:
            if _import_playbook(play):
                continue
            pattern = play.get("hosts")
            if not pattern:
                yield Problem(playbook.path, f"{_name(play)} has no `hosts`.", "Name the group it's for.")
                continue
            if "{{" in str(pattern):
                yield Problem(
                    playbook.path, f"{_name(play)} only knows its hosts once it runs.", "Name a group."
                )
                continue
            unknown = repo.unknown_groups(pattern)
            for part in unknown:
                yield Problem(
                    playbook.path,
                    f"{_name(play)} targets `{part}`, which isn't a group in the inventory.",
                    "Put the hosts in a group, and target the group.",
                )
            for part in repo.hosts_named_like_groups(pattern) if not unknown else []:
                yield Problem(
                    playbook.path,
                    f"{_name(play)} targets `{part}`, a group and also a host. Ansible picks the host.",
                    "Rename the host or the group.",
                )
            if unknown:
                continue
            for host in repo.hosts(pattern):
                used_by[host].add(playbook.path)
    for host in sorted(used_by):
        # Ansible strips each line of the list of hosts a run is limited to, so `all ` would mean `all`.
        if host != host.strip() or len(host.splitlines()) != 1:
            yield Problem(
                "inventory/",
                f"The host name {host!r} has a space or a line break around or inside it.",
                "Remove it from the name.",
            )
    shared = defaultdict(list)
    for host, paths in used_by.items():
        if len(paths) > 1:
            shared[tuple(sorted(paths))].append(host)
    for paths, hosts in shared.items():
        yield Problem(
            paths[0],
            f"{_listed(sorted(hosts))} {'is' if len(hosts) == 1 else 'are'} also in {_listed(paths[1:])}.",
            "Keep each host in one playbook, and list the roles of both there.",
        )


def _contents(repo: Repo, playbooks: list[Playbook]) -> Iterator[Problem]:
    """Rule 2: playbooks only list roles."""
    to_role = "Move them to a role."
    to_inventory = "Move them to the inventory, or to a role's defaults."
    for playbook in playbooks:
        for play in playbook.plays:
            if _import_playbook(play):
                yield Problem(
                    playbook.path,
                    "It imports another playbook, but Novare runs each playbook in playbooks/ by itself.",
                    "Take out the import. A playbook that only imports others can go outside playbooks/.",
                )
                continue
            for key in PLAY_TASKS:
                if play.get(key):
                    yield Problem(playbook.path, f"{_name(play)} has its own `{key}`.", to_role)
            for key in PLAY_SETTINGS:
                if play.get(key):
                    yield Problem(playbook.path, f"{_name(play)} has settings in `{key}`.", to_inventory)
            for key in ("pre_tasks", "post_tasks"):
                tasks = _tasks(play, key)
                if any(_has_settings(task) for task in play.get(key) or []):
                    yield Problem(
                        playbook.path, f"{_name(play)} gives a role in `{key}` settings.", to_inventory
                    )
                if any(_task_role(task) is None for task in tasks):
                    yield Problem(
                        playbook.path,
                        f"{_name(play)} has a task in `{key}` that doesn't bring in a role.",
                        to_role,
                    )
            for entry in _role_entries(play):
                extra = sorted(entry.keys() - ROLE_KEYS)
                if extra:
                    names = ", ".join(f"`{key}`" for key in extra)
                    yield Problem(
                        playbook.path,
                        f"{_name(play)} gives the role `{_role(entry)}` settings: {names}.",
                        to_inventory,
                    )


def _roles(repo: Repo, playbooks: list[Playbook]) -> Iterator[Problem]:
    for playbook in playbooks:
        for play in playbook.plays:
            names = [_role(entry) for entry in _role_entries(play)]
            if not all(isinstance(name, str) and name for name in names):
                yield Problem(
                    playbook.path, f"{_name(play)} has a role without a name.", "Name the role with `role`."
                )
                continue
            names += [_task_role(task) for key in ("pre_tasks", "post_tasks") for task in _tasks(play, key)]
            for name in dict.fromkeys(names):
                # Ansible finds a role in a collection by itself
                in_collection = AnsibleCollectionRef.is_valid_fqcr(name or "", "role")
                if name and not in_collection and name not in repo.roles:
                    yield Problem(
                        playbook.path,
                        f"{_name(play)} uses the role `{name}`, which isn't in roles/ or requirements.yml.",
                        "Add the role, or correct its name.",
                    )


def _import_playbook(play: dict[str, Any]) -> bool:
    return any(_module(key) == "import_playbook" for key in play)


def _role_entries(play: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"role": e} if isinstance(e, str) else e for e in play.get("roles") or []]


def _role(entry: dict[str, Any]) -> str:
    return entry.get("role") or entry.get("name") or ""


def _tasks(play: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """A play's tasks, with the ones inside a block on their own."""
    found, waiting = [], list(play.get(key) or [])
    while waiting:
        task = waiting.pop(0)
        inside = _inside(task)
        waiting = inside + waiting
        if not inside:
            found.append(task)
    return found


def _inside(task: dict[str, Any]) -> list[dict[str, Any]]:
    parts = [task.get(part) or [] for part in ("block", "rescue", "always")]
    return [t for part in parts if isinstance(part, list) for t in part if isinstance(t, dict)]


def _has_settings(task: dict[str, Any]) -> bool:
    """Whether a task, or one inside it, gives a role settings."""
    applied = [value.get("apply") for value in task.values() if isinstance(value, dict)]
    places = [task, *(each for each in applied if isinstance(each, dict))]
    return any(key in place for place in places for key in ROLE_SETTINGS) or any(
        map(_has_settings, _inside(task))
    )


def _task_role(task: dict[str, Any]) -> str | None:
    """The role a task brings in, or None when it does something else."""
    for key, value in task.items():
        if _module(key) in ("import_role", "include_role"):
            try:
                settings = parse_kv(value) if isinstance(value, str) else value
            except AnsibleError:
                return None
            name = (settings.get("name") or settings.get("role")) if isinstance(settings, dict) else None
            return name if isinstance(name, str) else None
    return None


def _module(key: str) -> str:
    for prefix in MODULE_PREFIXES:
        key = key.removeprefix(prefix)
    return key


def _name(play: dict[str, Any]) -> str:
    return f"The play `{play['name']}`" if play.get("name") else "A play without a name"


def _listed(names: list[str] | tuple[str, ...]) -> str:
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]

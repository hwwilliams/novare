"""Decides which runs can start without approval."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache

from ansible.inventory.helpers import sort_groups
from ansible.parsing.vault import EncryptedString

from novare.changes import TEMPLATE, Changes, _hosts, _includes, _read_role, _vars, _with_roles
from novare.check import _role, _role_entries
from novare.repo import CannotRead, Repo, mappings
from novare.versions import VERSION_REASONS, Versions, VersionStep

DELEGATED = "another host"
ALLOW_REASONS = VERSION_REASONS | {DELEGATED}


@dataclass(frozen=True)
class Run:
    playbook: str
    hosts: tuple[str, ...]
    policy: str
    reasons: tuple[str, ...]
    steps: tuple[VersionStep, ...]


def _policy(repo: Repo, name: str) -> tuple[set[str], dict[str, list[str]]]:
    host = repo.inventory.hosts.get(name)
    if host is None:
        return {"The host is missing from the inventory."}, {}
    # Ansible's order: every group's inline values, then every group's files, then the host's own
    groups = sort_groups(host.get_groups())
    values, errors = {}, set()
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
                    # Most hosts have an encrypted file, so docs/layout.md says to keep these settings out of it
                    if str(err) != f"{path} is encrypted":
                        errors.add(f"{path} can't be read and may set the policy or approvals.")
        except CannotRead as err:
            errors.add(str(err))
    policy = values.get("novare_policy", "ask")
    if isinstance(policy, EncryptedString):
        errors.add("novare_policy is encrypted.")
    elif isinstance(policy, str) and TEMPLATE.search(policy):
        errors.add("novare_policy is a template.")
    elif not isinstance(policy, str) or policy not in ("auto", "ask"):
        errors.add("novare_policy must be auto or ask.")
    elif policy == "ask":
        errors.add("The host's policy is ask.")
    allow = values.get("novare_allow", {})
    if not isinstance(allow, dict) or any(
        not isinstance(name, str)
        or not isinstance(reasons, list)
        or any(not isinstance(reason, str) or reason not in ALLOW_REASONS for reason in reasons)
        for name, reasons in allow.items()
    ):
        errors.add("novare_allow must map names to lists of known reasons.")
        allow = {}
    return errors, allow


def _roles(repo: Repo) -> dict:
    return {role: _read_role(repo, role) for role in sorted(repo.own_roles)}


def _play_details(repo, roles, path):
    if path not in repo.playbook_paths():
        return []
    inventory = repo.inventory if repo.inventory_sources else repo.read_inventory(allow_empty=True)
    return [
        (
            _hosts(inventory, [play]),
            _with_roles(roles, [*map(_role, _role_entries(play)), *_includes(play)])[0],
            [place["delegate_to"] for _, place in mappings(play) if "delegate_to" in place],
            "serial" in play,
        )
        for play in repo.playbook(path).plays
    ]


def _delegates(host, targets, policy):
    for target in targets:
        if not isinstance(target, str) or not target or TEMPLATE.search(target):
            yield "another host (delegate_to isn't a literal host)"
        elif target not in (host, "localhost", "127.0.0.1") and policy(target)[0]:
            yield f"another host ({target})"


def make_plan(before: Repo, after: Repo, changes: Changes) -> tuple[Run, ...]:
    if not changes.playbooks:
        return ()
    versions = Versions(before, after)
    old_roles, roles = _roles(before), _roles(after)
    policy = cache(lambda name: _policy(after, name))
    runs = []
    for change in changes.playbooks:
        old = _play_details(before, old_roles, change.playbook)
        new = _play_details(after, roles, change.playbook)
        serial = any(serial for _, _, _, serial in new)
        groups = defaultdict(list)
        for host in sorted(change.hosts):
            plays = [(names, targets) for hosts, names, targets, _ in new if host in hosts]
            used = set().union(*(names for names, _ in plays))
            old_used = set().union(*(names for hosts, names, _, _ in old if host in hosts))
            errors, allow = policy(host)
            reasons = set(errors)
            if change.impacts:
                paths = {path for member, path, _ in change.impacts if member == host}
                reasons.update(reason for member, _, reason in change.impacts if member == host and reason)
            else:
                paths = set(change.paths)
                reasons.update(change.reasons)
            steps = versions.steps(paths, host, used | old_used, reasons)
            for step in steps:
                lifted = set(allow.get("all", [])) | set(allow.get(step.name, []))
                reasons.update(f"{step.name}: {reason}" for reason in step.reasons if reason not in lifted)
            if DELEGATED not in allow.get("all", []):
                targets = [target for _, targets in plays for target in targets]
                targets.extend(target for role in used & roles.keys() for target in roles[role].delegates)
                reasons.update(_delegates(host, targets, policy))
            groups[None if serial else bool(reasons)].append((host, reasons, steps))
        for batch in groups.values():
            reasons = tuple(sorted(set().union(*(reason for _, reason, _ in batch))))
            steps = tuple(sorted(set().union(*(step for _, _, step in batch))))
            runs.append(
                Run(
                    change.playbook,
                    tuple(item[0] for item in batch),
                    "ask" if reasons else "auto",
                    reasons,
                    steps,
                )
            )
    return tuple(runs)

"""Decides which runs can start without approval."""

from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cache

from novare.changes import Changes, inventory_variables, read_role, switch_reasons, target_hosts, with_roles
from novare.repo import Repo, is_list_of, mappings
from novare.versions import VERSION_REASONS, Versions, VersionStep

DELEGATED = "another host"
SERIAL = "This playbook uses serial and one of its runs needs approval."
ALLOW_REASONS = VERSION_REASONS | {DELEGATED}


@dataclass(frozen=True)
class Run:
    playbook: str
    hosts: tuple[str, ...]
    reasons: tuple[str, ...]
    steps: tuple[VersionStep, ...]

    @property
    def plan_reasons(self) -> tuple[str, ...]:
        """Why the plan asks for approval. A queued run can carry more lines than these."""
        return self.reasons

    @property
    def policy(self) -> str:
        return "ask" if self.plan_reasons else "auto"

    def _asking(self, step: VersionStep) -> tuple[str, ...]:
        """The reasons this version change asks for. `novare_allow` can lift some or all of them."""
        return tuple(reason for reason in step.reasons if f"{step.name}: {reason}" in self.reasons)

    @property
    def why(self) -> tuple[str, ...]:
        """The reasons to print, where each version change that asks is one line with its versions.

        `reasons` keeps a "name: reason" line for each, which is what a merge compares.
        """
        covered = {f"{step.name}: {reason}" for step in self.steps for reason in step.reasons}
        return (
            *(reason for reason in self.reasons if reason not in covered),
            *(str(replace(step, reasons=asked)) for step in self.steps if (asked := self._asking(step))),
        )

    @property
    def other_versions(self) -> tuple[str, ...]:
        """The version changes that `why` leaves out."""
        return tuple(str(step) for step in self.steps if not self._asking(step))


def _policy(before: Repo, repo: Repo, name: str) -> tuple[set[str], dict[str, list[str]]]:
    host = repo.inventory.hosts.get(name)
    values, unreadable = inventory_variables(repo, host)
    errors = {
        f"{path} can't be read and may set the policy or approvals."
        for path, err in unreadable.items()
        if not err.encrypted
    }
    # A file Ansible now skips may have said `ask`, which matters to a run that delegates here.
    # A host missing from the inventory asks anyway, because it has no policy.
    if host is not None:
        for kind, owner in [("host_vars", name), *(("group_vars", g.name) for g in host.get_groups())]:
            errors.update(switch_reasons(before, repo, kind, owner))
    policy = values.get("novare_policy", "ask")
    if not isinstance(policy, str) or policy not in ("auto", "ask"):
        errors.add("novare_policy must be auto or ask, in plain text.")
    elif policy == "ask":
        errors.add("The host's policy is ask.")
    allow = values.get("novare_allow", {})
    if not isinstance(allow, dict) or not all(
        isinstance(name, str) and is_list_of(str, reasons) and ALLOW_REASONS.issuperset(reasons)
        for name, reasons in allow.items()
    ):
        errors.add("novare_allow must map names to lists of known reasons.")
        allow = {}
    return errors, allow


def _roles(repo: Repo) -> dict:
    return {role: read_role(repo, role) for role in sorted(repo.own_roles)}


def _play_details(repo, roles, path):
    if path not in repo.playbook_paths():
        return []
    return [
        (
            target_hosts(repo.inventory, [play]),
            with_roles(repo, roles, [play])[0],
            [place["delegate_to"] for _, place in mappings(play) if "delegate_to" in place],
            "serial" in play,
        )
        for play in repo.plays(path)
    ]


def _delegates(host, targets, policy):
    for target in map(str, targets):
        if target not in (host, "localhost", "127.0.0.1") and policy(target)[0]:
            yield f"another host ({target})"


def make_plan(before: Repo, after: Repo, changes: Changes) -> tuple[Run, ...]:
    if not changes.playbooks:
        return ()
    old_roles, roles = _roles(before), _roles(after)
    versions = Versions(before, after, old_roles, roles)
    policy = cache(lambda name: _policy(before, after, name))
    runs = []
    for change in changes.playbooks:
        old = _play_details(before, old_roles, change.playbook)
        new = _play_details(after, roles, change.playbook)
        serial = any(serial for _, _, _, serial in new)
        groups = defaultdict(list)
        for host in sorted(change.hosts):
            plays = [(names, targets) for hosts, names, targets, _ in new if host in hosts]
            used = set().union(*(names for names, _ in plays))
            old_plays = [names for hosts, names, _, _ in old if host in hosts]
            old_used = set().union(*old_plays)
            errors, allow = policy(host)
            paths = {path for member, path, _ in change.impacts if member == host}
            reasons = errors | {reason for member, _, reason in change.impacts if member == host and reason}
            roles_used = (old_used, used)
            steps = versions.steps(
                paths, host, change.playbook, roles_used, reasons, had_play=bool(old_plays)
            )
            for step in steps:
                lifted = set(allow.get("all", [])) | set(allow.get(step.name, []))
                reasons.update(f"{step.name}: {reason}" for reason in step.reasons if reason not in lifted)
            if DELEGATED not in allow.get("all", []):
                targets = [target for _, targets in plays for target in targets]
                targets.extend(target for role in used & roles.keys() for target in roles[role].delegates)
                reasons.update(_delegates(host, targets, policy))
            groups[bool(reasons) and not serial].append((host, reasons, steps))
        for batch in groups.values():
            hosts, reasons, steps = zip(*batch, strict=True)
            # Only a serial run mixes hosts with and without a reason. The latter wait for the former.
            if any(reasons) and not all(reasons):
                reasons += ({SERIAL},)
            reasons = tuple(sorted(set().union(*reasons)))
            steps = tuple(sorted(set().union(*steps)))
            runs.append(Run(change.playbook, hosts, reasons, steps))
    return tuple(runs)

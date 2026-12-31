"""Decides which runs can start without approval."""

from collections import defaultdict
from dataclasses import dataclass
from functools import cache

from novare.changes import Changes, inventory_variables, read_role, switch_reasons, target_hosts, with_roles
from novare.repo import Repo, has_encrypted, is_list_of, mappings

DELEGATED = "another host"
SERIAL = "This playbook uses serial and one of its runs needs approval."


@dataclass(frozen=True)
class Run:
    playbook: str
    hosts: tuple[str, ...]
    reasons: tuple[str, ...]

    @property
    def plan_reasons(self) -> tuple[str, ...]:
        """Why the plan asks for approval. A queued run can carry more lines than these."""
        return self.reasons

    @property
    def policy(self) -> str:
        return "ask" if self.plan_reasons else "auto"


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
    else:
        encrypted = {path for path, err in unreadable.items() if err.encrypted}
        errors.update(_hidden_policy(before, name, encrypted))
    allow = values.get("novare_allow", {})
    if not isinstance(allow, dict) or not all(
        name == "all" and is_list_of(str, reasons) and set(reasons) <= {DELEGATED}
        for name, reasons in allow.items()
    ):
        errors.add("novare_allow only takes {all: [another host]}.")
        allow = {}
    return errors, allow


def _hidden_policy(before: Repo, name: str, encrypted: set[str]) -> set[str]:
    """A file that this merge encrypted can hold the `ask` that the host had before."""
    host = before.inventory.hosts.get(name)
    if not encrypted or host is None:
        return set()
    values, unreadable = inventory_variables(before, host)
    if values.get("novare_policy") != "ask":
        return set()
    hidden = encrypted - set(unreadable)
    return {f"{path} is now encrypted, and the host's policy was ask." for path in hidden}


def _roles(repo: Repo) -> dict:
    return {role: read_role(repo, role) for role in sorted(repo.own_roles)}


def _play_roles(repo, roles, play):
    """The roles a play may bring in: all of your own when Novare can't follow them."""
    found, unsure = with_roles(repo, roles, [play])
    return set(roles) if unsure else found


def _play_details(repo, roles, path):
    return [
        (
            target_hosts(repo.inventory, [play]),
            _play_roles(repo, roles, play),
            [place["delegate_to"] for place in mappings(play) if "delegate_to" in place],
            "serial" in play,
        )
        for play in repo.plays(path)
    ]


def _delegates(host, targets, policy):
    for target in targets:
        if has_encrypted(target):
            yield "another host (an encrypted name)"
            continue
        target = str(target)
        if target not in (host, "localhost", "127.0.0.1") and policy(target)[0]:
            yield f"another host ({target})"


def make_plan(before: Repo, after: Repo, changes: Changes) -> tuple[Run, ...]:
    if not changes.playbooks:
        return ()
    roles = _roles(after)
    policy = cache(lambda name: _policy(before, after, name))
    runs = []
    for change in changes.playbooks:
        details = _play_details(after, roles, change.playbook)
        serial = any(serial for _, _, _, serial in details)
        groups = defaultdict(list)
        for host in sorted(change.hosts):
            plays = [(names, targets) for hosts, names, targets, _ in details if host in hosts]
            used = set().union(*(names for names, _ in plays))
            errors, allow = policy(host)
            reasons = set(errors)  # A copy, because the policy is cached
            if DELEGATED not in allow.get("all", []):
                targets = [target for _, targets in plays for target in targets]
                targets.extend(target for role in used & roles.keys() for target in roles[role].delegates)
                reasons.update(_delegates(host, targets, policy))
            groups[bool(reasons) and not serial].append((host, reasons))
        for batch in groups.values():
            hosts, reasons = zip(*batch, strict=True)
            # Only a serial run mixes hosts with and without a reason. The latter wait for the former.
            if any(reasons) and not all(reasons):
                reasons += ({SERIAL},)
            reasons = tuple(sorted(set().union(*reasons)))
            runs.append(Run(change.playbook, hosts, reasons))
    return tuple(runs)

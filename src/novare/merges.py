"""Fetches the branch and saves its newest deploy plan."""

import os
import re
from collections import defaultdict
from collections.abc import Callable, Collection
from contextlib import ExitStack
from dataclasses import replace
from functools import cache
from pathlib import Path
from shlex import quote

from novare.changes import Changes, find_changes, inventory_variables, target_hosts
from novare.check import check
from novare.commands import plain
from novare.commits import changed_paths, read_commit, run_git
from novare.messages import how_to_approve
from novare.plan import SERIAL, Run, make_plan
from novare.queue import INTERRUPTED, LEFT, STOPPED, OpenRun, PlannedRun, Queue
from novare.repo import CannotRead, Repo
from novare.settings import Settings

BRANCH_REF = "refs/novare/branch"
REWRITTEN = "The branch history was rewritten."
REVERTED = "A failed run may have changed this host before its change was reverted."
SKIPPED = "It includes a change you skipped."
UNKNOWN_END = "Novare doesn't know how an earlier run on this host ended."
# Git's general line after a failure over SSH or a local path
NO_ACCESS = "fatal: Could not read from remote repository."
# The login in an address, even one with an unescaped slash. SSH names its own without the "//".
LOGIN = re.compile(r"(?<=//)\S*@|(?<![^\s'])[^\s'/]*:(?!//)[^\s']*@")
# The query of an address, which can hold a token
QUERY = re.compile(r"(//[^\s'?]*)\?[^\s']*")


def _fetch(settings: Settings) -> tuple[Path, str]:
    root = settings.data / "repo.git"
    if not (root / "objects").exists():  # Also finishes one that was cut short
        run_git(root, "init", "--bare", "--template=", error="Can't open Novare's Git repo.")

    ssh = "ssh -o BatchMode=yes"
    if settings.ssh_key is not None:
        options = f"-F {os.devnull} -o IdentityAgent=none -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes"
        ssh += f" {options} -i {quote(str(settings.ssh_key))}"
    run_git(
        root,
        "fetch",
        "--force",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
        "--",
        settings.repo,
        f"refs/heads/{settings.branch}:{BRANCH_REF}",
        error="Can't fetch the branch.",
        explain=lambda output: _why(output, settings.repo),
        env={
            "LC_ALL": "C",  # So Git's messages are the ones _why knows
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
            "GIT_SSH_COMMAND": ssh,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            "SSH_ASKPASS": "/bin/false",
        },
    )
    tip = run_git(root, "rev-parse", "--verify", BRANCH_REF, error="Can't read the branch tip.")
    return root, tip.decode().strip()


def _why(output: str, address: str) -> str:
    """What Git and SSH said about a failed fetch, without a login or a token."""
    # A server can frame its message with rows such as "remote: ====".
    lines = [line for line in output.splitlines() if re.search(r"\w", line.removeprefix("remote:"))]
    if NO_ACCESS in lines[1:]:  # What's before it says why, and what follows is general advice
        del lines[lines.index(NO_ACCESS) :]
    reason = "\n".join(lines)
    # A space or a query can split a secret where the patterns don't look, so leave the address out.
    if "://" in address and re.search(r"[?\s]", address):
        reason = reason.replace(address, "<repo>")
    reason = QUERY.sub(r"\1", LOGIN.sub("", reason))
    # curl's timing changes at every try, and the service repeats a problem whose text changes.
    return re.sub(r" after \d+ (?:ms|milliseconds)", "", reason)


def shown_address(address: str) -> str:
    """The repo's address as a fetch error shows it, with no password or token."""
    return _why(address, address)


def _rewritten(root: Path, commit: str) -> bool:
    """Whether the fetched branch no longer holds this commit."""
    return not run_git(
        root, "for-each-ref", f"--contains={commit}", BRANCH_REF, error="Can't read the branch history."
    )


def _critical(repo: Repo) -> set[str]:
    critical = set()
    for host in repo.inventory.hosts.values():
        values, unreadable = inventory_variables(repo, host)
        if values.get("novare_critical", False) is not False or any(
            not err.encrypted for err in unreadable.values()
        ):
            critical.add(host.name)
    return critical


def check_merges(settings: Settings, queue: Queue, say: Callable[[str], None] = lambda line: None) -> bool:
    """Save the newest plan if the branch has moved, and report a merge's plan through `say`.

    Returns whether to check again: a plan was saved, or the queue changed while it was being made.
    """
    state = queue.snapshot()
    root, tip = _fetch(settings)
    planned, problem, opened = state.planned, state.problem, state.opened
    # A host that moved past a run's base no longer has that run's change waiting.
    skipped, dropped = (
        {host: run for host, run in runs.items() if state.deployed.get(host, run.base) == run.base}
        for runs in (state.skipped, state.dropped)
    )
    # Nor does the host of a dropped run once the branch is back where that run started.
    dropped = {host: run for host, run in dropped.items() if run.base != planned}
    if tip == planned:
        if problem is not None:  # The branch went back to the commit that's already planned
            queue.clear_problem()
        return False
    if problem is not None and tip == problem.commit:
        return False

    with ExitStack() as files:
        try:
            repo = files.enter_context(read_commit(root, tip))
            problems = check(repo)
        except CannotRead as err:
            trouble = str(err)
        else:
            # A name from the repo can hold a line break, which would start a line of the Telegram message.
            # Writing it out also writes a byte that isn't UTF-8, which couldn't be saved.
            trouble = "\n".join(plain(part) for p in problems for part in (p.where, p.what, p.fix))
        if trouble:
            return not queue.set_problem(tip, trouble, revision=state.revision)
        if planned is None:
            queue.set_first_commit(tip, repo.inventory.hosts)
            say(f"Commit {tip[:12]} counts as already deployed, so only later merges deploy.")
            return True
        rewritten = _rewritten(root, planned)
        bases = state.pending | state.deployed
        plan = _plan(
            root, repo, planned, tip, bases, opened, skipped.keys(), dropped, state.failed_paths, rewritten
        )
        saved = queue.add_merge(
            tip,
            critical_hosts=_critical(repo),
            revision=state.revision,
            ask_kept=REWRITTEN if rewritten else None,  # Their commits may have left the branch
            **plan,
        )
        if saved:
            say(f"Planned {tip[:12]}.")
            for note in plan["notes"]:
                say(plain(f"No run covers a change in {note.path}. {note.reason}"))  # One line each
            _say_waiting(queue, opened, say)
        return True


def _say_waiting(queue: Queue, before: tuple[OpenRun, ...], say: Callable[[str], None]) -> None:
    """Name each run that this plan made wait for approval."""
    known = {item.run.id for item in before}  # A run only starts to wait as a new one
    for item in queue.snapshot().opened:
        run = item.run
        if run.status == "waiting" and run.id not in known:
            say(plain(f"Run #{run.id} needs your approval: {run.target}. {how_to_approve(run)}"))


def _plan(
    root, repo, planned, tip, bases, opened: tuple[OpenRun, ...], skipped, dropped, failed_paths, rewritten
) -> dict:
    """What `Queue.add_merge` saves for the new tip."""
    groups = defaultdict(set, {planned: set()})  # The planned commit is compared even without hosts
    for host in repo.inventory.hosts:
        groups[bases.get(host, planned)].add(host)

    @cache
    def changed(base):
        return set(changed_paths(root, base, tip))

    paths = defaultdict(set)
    candidates = []
    for base, hosts in sorted(groups.items()):
        with read_commit(root, base) as before:
            changes = find_changes(before, repo, changed(base))
            if base == planned:
                latest = changes
            playbooks = tuple(
                replace(change, hosts=change.hosts & hosts)
                for change in changes.playbooks
                if change.hosts & hosts
            )
            for change in playbooks:
                for host, path in change.impacts:
                    if host in hosts:
                        paths[host].add(path)
            candidates.extend((run, base) for run in make_plan(before, repo, Changes(playbooks, ())))

    reached = {host for run, _ in candidates for host in run.hosts}
    targets, serial = {}, set()
    for book in repo.playbook_paths():
        plays = repo.plays(book)
        targets.update(dict.fromkeys(target_hosts(repo.inventory, plays), book))
        if any("serial" in play for play in plays):
            serial.add(book)
    reverted = {
        host
        for host in reached & failed_paths.keys()
        if failed_paths[host] - changed(bases.get(host, planned))
    }
    candidates = _ask(candidates, reverted, REVERTED)
    for host in sorted((failed_paths.keys() & targets.keys()) - reached):
        candidates.append((Run(targets[host], (host,), (REVERTED,)), bases.get(host, planned)))
        paths[host].update(failed_paths[host])

    # Such a run may have deployed a newer commit than the one recorded, so any plan could be a downgrade.
    cut_short = (INTERRUPTED, STOPPED)
    unknown = {host for item in opened for failed, host in item.failures if failed.failure in cut_short}
    candidates = _ask(candidates, unknown, UNKNOWN_END)

    # A skipped change or revert comes back only when a later merge reaches the same host.
    again = skipped & latest.hosts
    again |= {host for item in opened if SKIPPED in item.run.plan_reasons for host in item.run.hosts}
    left = skipped & (reached | failed_paths.keys()) - again
    candidates = [
        (replace(run, hosts=tuple(host for host in run.hosts if host not in left)), base)
        for run, base in candidates
    ]
    candidates = _ask(candidates, again, SKIPPED)

    # An unrelated merge must not lift approval for a rewrite still waiting to deploy.
    rewritten_hosts = {
        host for item in opened if REWRITTEN in item.run.plan_reasons for host in item.run.hosts
    }
    # A host that left the inventory lost its run, and comparing again may not find why it asked.
    rewritten_hosts |= {host for host, run in dropped.items() if REWRITTEN in run.plan_reasons}
    candidates = _ask(candidates, repo.inventory.hosts if rewritten else rewritten_hosts, REWRITTEN)

    # Once the run that needed approval is over, comparing again finds no reason for the ones it held.
    serial_hosts = {host for item in opened if SERIAL in item.run.plan_reasons for host in item.run.hosts}
    waiting = {host for item in opened if item.run.status == "waiting" for host in item.run.hosts}
    lost = {host for host, run in dropped.items() if SERIAL in run.plan_reasons and not run.approved_by}
    candidates = _ask(candidates, serial_hosts & waiting | lost, SERIAL)

    asking = {run.playbook for run, _ in candidates if run.policy == "ask"} & serial
    candidates = [
        (replace(run, reasons=(SERIAL,)) if run.policy == "auto" and run.playbook in asking else run, base)
        for run, base in candidates
    ]

    planned_for = {host: run for run, _ in candidates for host in run.hosts}
    keep = set()
    if not rewritten:
        for item in opened:
            old = item.run
            # A merge that reaches a host replaces its run, so only the newest one is left to check.
            for host in set(old.hosts) & planned_for.keys() - latest.hosts:
                run = planned_for[host]
                new, queued = set(run.reasons), set(old.plan_reasons)
                # Not knowing how it ended is no reason to replace the repeat of an interrupted run.
                # While the new plan asks anyway, nor is a SERIAL or LEFT that only the queued run has.
                spare = {UNKNOWN_END, SERIAL, LEFT} if new else {UNKNOWN_END}
                # A failed run's approval was for that run alone, so no new run may take its place.
                failed = old.status == "failed" and SERIAL in queued
                if (
                    run.playbook == old.playbook
                    and new - queued <= {UNKNOWN_END}
                    and (failed or queued - new <= spare)
                ):
                    keep.add(host)

    runs = []
    for run, base in candidates:
        hosts = tuple(host for host in run.hosts if host not in keep)
        if hosts:
            tied = set().union(*(paths[host] for host in hosts))
            runs.append(PlannedRun(replace(run, hosts=hosts), base, tuple(sorted(tied))))
    queued = {host for item in opened for host in item.run.hosts}
    # Comparing again can't bring back a skipped change, a rewrite or a SERIAL wait, so their runs stay.
    held = again | ((queued if rewritten else rewritten_hosts | serial_hosts) & repo.inventory.hosts.keys())
    return {
        "runs": runs,
        "notes": latest.untied,
        "unchanged_hosts": (repo.inventory.hosts.keys() | queued) - (planned_for.keys() | left),
        "held_hosts": held - targets.keys(),
        # A host that's behind stays behind while no playbook can deploy it, so comparing from there finds
        # what it never got.
        "behind_hosts": {host for host, base in bases.items() if base != planned} - targets.keys(),
        "left_hosts": latest.left,
    }


def _ask(candidates: list[tuple[Run, str]], chosen: Collection[str], reason: str) -> list[tuple[Run, str]]:
    """Make the chosen hosts ask for approval, in runs of their own."""
    asked = []
    for run, base in candidates:
        asking = tuple(host for host in run.hosts if host in chosen)
        rest = tuple(host for host in run.hosts if host not in chosen)
        if asking:
            reasons = tuple(dict.fromkeys((*run.reasons, reason)))  # The plan may give it already
            asked.append((replace(run, hosts=asking, reasons=reasons), base))
        if rest:
            asked.append((replace(run, hosts=rest), base))
    return asked

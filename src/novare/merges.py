"""Fetches the branch and saves its newest deploy plan."""

import os
import re
from collections import defaultdict
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from shlex import join
from subprocess import TimeoutExpired

from novare.changes import Changes, _hosts, _inventory_variables, find_changes
from novare.check import check
from novare.commits import _changed_paths, _run_git, read_commit
from novare.plan import Run, make_plan
from novare.queue import OpenRun, PlannedRun, Queue
from novare.repo import CannotRead, Repo
from novare.settings import Settings

BRANCH_REF = "refs/novare/branch"
KEEP_REFS = "refs/novare/keep/"
REWRITTEN = "The branch history was rewritten."
REVERTED = "A failed run may have changed this host before its change was reverted."
SKIPPED = "It includes a change you skipped."
SERIAL = "This playbook uses serial and one of its runs needs approval."


class MergeError(Exception):
    """The service couldn't fetch or plan a merge."""


def _git(root, *args, error, allowed=(0,), stdin=b"", env=None):
    settings = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        **(env or {}),
    }
    try:
        result = _run_git(root, *args, stdin=stdin, env=settings)
    except TimeoutExpired:
        raise MergeError(f"{error} Git took too long.") from None
    except (OSError, ValueError):
        raise MergeError(error) from None
    if result.returncode not in allowed:
        raise MergeError(error)
    return result


def _fetch(settings: Settings) -> tuple[Path, str, str]:
    settings.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = settings.data / "repo.git"
    error = "Can't open Novare's Git repo."
    if not root.exists():
        _git(settings.data, "init", "--bare", "--template=", str(root.absolute()), error=error)
    if root.is_symlink() or _git(root, "rev-parse", "--is-bare-repository", error=error).stdout != b"true\n":
        raise MergeError(error)

    previous = _git(root, "for-each-ref", "--format=%(objectname)", BRANCH_REF, error=error)
    source = f"refs/heads/{settings.branch}"
    _git(root, "check-ref-format", source, error="The branch setting must name a Git branch.")
    ssh = ["ssh", "-o", "BatchMode=yes"]
    if settings.ssh_key is not None:
        ssh += [
            "-F",
            os.devnull,
            "-o",
            "IdentityAgent=none",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-i",
            str(settings.ssh_key.absolute()),
        ]
    _git(
        root,
        "fetch",
        "--force",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        "--no-auto-maintenance",
        "--",
        settings.repo,
        f"{source}:{BRANCH_REF}",
        error="Can't fetch the branch.",
        env={
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
            "GIT_SSH_COMMAND": join(ssh),
            "SSH_ASKPASS": "/bin/false",
        },
    )
    tip = _git(root, "rev-parse", "--verify", BRANCH_REF, error="Can't read the branch tip.")
    return root, previous.stdout.decode().strip(), tip.stdout.decode().strip()


def _pin(root: Path, commits: set[str]) -> None:
    error = "Can't keep the commits the queue needs."
    if any(not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) for commit in commits):
        raise MergeError(error)
    refs = _git(root, "for-each-ref", "--format=%(refname)", KEEP_REFS, error=error)
    old = set(refs.stdout.decode().splitlines())
    needed = {f"{KEEP_REFS}{commit}": commit for commit in commits}
    commands = [f"delete {ref}" for ref in sorted(old - needed.keys())]
    commands.extend(f"update {ref} {needed[ref]}" for ref in sorted(needed.keys() - old))
    if commands:
        _git(root, "update-ref", "--stdin", stdin=("\n".join(commands) + "\n").encode(), error=error)


def _critical(repo: Repo) -> set[str]:
    critical = set()
    for host in repo.inventory.hosts.values():
        values, unreadable = _inventory_variables(repo, host)
        if values.get("novare_critical", False) is not False or any(
            str(err) != f"{path} is encrypted" for path, err in unreadable.items()
        ):
            critical.add(host.name)
    return critical


def check_merges(settings: Settings, queue: Queue) -> bool:
    """Save the newest plan if the service is idle and the branch has moved."""
    queue._require_service()
    if queue.running():
        return False
    root, previous, tip = _fetch(settings)
    planned = queue.planned_commit()
    problem = queue.problem()
    deployed, pending = queue.deployed_commits(), queue.undeployed_bases()
    opened = queue.open_runs()
    # A host that moved past the skipped run's base, such as after a revert, no longer has the change waiting
    skipped = {
        host: run.commit
        for host, run in queue.skipped_runs().items()
        if deployed.get(host, run.base) == run.base
    }
    needed = {tip, *deployed.values(), *pending.values(), *skipped.values()}
    needed.update(commit for item in opened for commit in (item.run.commit, item.run.base))
    if planned is not None:
        needed.add(planned)
    _pin(root, needed)
    if tip == planned or (tip == previous and problem is not None and tip == problem.commit):
        return False

    with ExitStack() as files:
        try:
            repo = files.enter_context(read_commit(root, tip, scratch=settings.data))
            problems = check(repo)
        except CannotRead as err:
            trouble = str(err)
        else:
            trouble = "\n".join(f"{p.where}\n{p.what}\n{p.fix}" for p in problems)
        if not trouble:
            hosts = tuple(repo.inventory.hosts)
            if planned is not None:
                critical = _critical(repo)
                ancestry = _git(
                    root,
                    "merge-base",
                    "--is-ancestor",
                    planned,
                    tip,
                    error="Can't read the branch history.",
                    allowed=(0, 1),
                )
                runs, unchanged, notes = _plan(
                    root, repo, planned, tip, pending | deployed, opened, skipped, ancestry.returncode == 1
                )

    if trouble:
        queue.set_problem(tip, trouble)
        return False
    if planned is None:
        queue.set_first_commit(tip, hosts)
        return True
    return queue.add_merge(tip, runs, notes=notes, critical_hosts=critical, unchanged_hosts=unchanged)


def _plan(root, repo, planned, tip, bases, opened: tuple[OpenRun, ...], skipped, rewritten):
    groups = defaultdict(set)
    for host in repo.inventory.hosts:
        groups[bases.get(host, planned)].add(host)

    comparisons = {}
    paths = defaultdict(set)
    candidates = []
    for base, hosts in sorted(groups.items()):
        with read_commit(root, base, scratch=root.parent) as before:
            changes = find_changes(before, repo, _changed_paths(root, base, tip))
            comparisons[base] = changes
            playbooks = tuple(
                replace(change, hosts=change.hosts & hosts)
                for change in changes.playbooks
                if change.hosts & hosts
            )
            for change in playbooks:
                for host, path, _ in change.impacts:
                    if host in hosts:
                        paths[host].add(path)
            candidates.extend((run, base) for run in make_plan(before, repo, Changes(playbooks, ())))

    def compare(base):
        if base not in comparisons:
            with read_commit(root, base, scratch=root.parent) as before:
                comparisons[base] = find_changes(before, repo, _changed_paths(root, base, tip))
        return comparisons[base]

    reached = {host for run, _ in candidates for host in run.hosts}
    targets, serial = {}, set()
    for book in repo.playbook_paths():
        plays = repo.playbook(book).plays
        targets.update(dict.fromkeys(_hosts(repo.inventory, plays), book))
        if any("serial" in play for play in plays):
            serial.add(book)
    for item in opened:
        for host in sorted(item.failure_hosts - reached):
            if host not in targets:
                continue  # The failed run stays open until the user skips it
            candidates.append(
                (Run(targets[host], (host,), "ask", (REVERTED,), ()), bases.get(host, item.run.base))
            )
            paths[host].update(item.run.paths)

    # A skipped change comes back only when a later one reaches the same host
    again = {host for host, commit in skipped.items() if host in compare(commit).hosts}
    again |= {host for item in opened if SKIPPED in item.run.plan_reasons for host in item.run.hosts}
    left = skipped.keys() & reached - again
    candidates = [
        (_ask(batch, SKIPPED) if asks else batch, base)
        for run, base in candidates
        for batch, asks in _split(replace(run, hosts=tuple(h for h in run.hosts if h not in left)), again)
    ]

    # An unrelated merge must not lift approval for a rewrite still waiting to deploy.
    rewritten_hosts = {
        host for item in opened if REWRITTEN in item.run.plan_reasons for host in item.run.hosts
    }
    if rewritten:
        candidates = [(_ask(run, REWRITTEN), base) for run, base in candidates]
    elif rewritten_hosts:
        candidates = [
            (_ask(batch, REWRITTEN) if asks else batch, base)
            for run, base in candidates
            for batch, asks in _split(run, rewritten_hosts)
        ]
    critical_failure_hosts = frozenset().union(*(item.critical_failure_hosts for item in opened))
    serial_asks = {
        run.playbook
        for run, _ in candidates
        if run.policy == "ask" or critical_failure_hosts.intersection(run.hosts)
    } & serial
    counts = defaultdict(int)
    for run, _ in candidates:
        counts[run.playbook] += 1
    candidates = [
        (_ask(run, SERIAL) if run.playbook in serial_asks and counts[run.playbook] > 1 else run, base)
        for run, base in candidates
    ]

    planned_for = {host: (run, base) for run, base in candidates for host in run.hosts}
    keep = set()
    if not rewritten:
        for item in opened:
            old = item.run
            for host in set(old.hosts) - compare(old.commit).hosts:
                if host in planned_for:
                    run, base = planned_for[host]
                    if base == old.base and _signature(run, run.reasons) == _signature(old, old.plan_reasons):
                        keep.add(host)

    runs = []
    for run, base in candidates:
        hosts = tuple(host for host in run.hosts if host not in keep)
        if hosts:
            tied = set().union(*(paths[host] for host in hosts))
            runs.append(PlannedRun(replace(run, hosts=hosts), base, tuple(sorted(tied))))
    unchanged = (repo.inventory.hosts.keys() | {host for item in opened for host in item.run.hosts}) - (
        planned_for.keys() | left
    )
    return runs, unchanged, compare(planned).untied


def _split(run: Run, chosen: set[str]) -> Iterator[tuple[Run, bool]]:
    """The run's hosts that are chosen, and the rest, as runs of their own."""
    for asks in (True, False):
        if hosts := tuple(host for host in run.hosts if (host in chosen) == asks):
            yield replace(run, hosts=hosts), asks


def _ask(run: Run, reason: str) -> Run:
    return replace(run, policy="ask", reasons=(*run.reasons, reason))


def _signature(run, reasons):
    return run.playbook, run.policy, reasons, run.steps

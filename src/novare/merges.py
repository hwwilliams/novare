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
FETCH_REF = "refs/novare/fetched"
REWRITE_REF = "refs/novare/rewrite"
KEEP_REFS = "refs/novare/keep/"
REWRITTEN = "The branch history was rewritten."
REVERTED = "A failed run may have changed this host before its change was reverted."
SKIPPED = "It includes a change you skipped."
SERIAL = "This playbook uses serial and one of its runs needs approval."


class MergeError(Exception):
    """The service couldn't fetch or plan a merge."""


def _git(root, *args, error, allowed=(0,), stdin=b"", env=None, git_dir=None):
    settings = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        **(env or {}),
    }
    try:
        result = _run_git(root, *args, stdin=stdin, env=settings, git_dir=git_dir or root)
    except TimeoutExpired:
        raise MergeError(f"{error} Git took too long.") from None
    except (OSError, ValueError):
        raise MergeError(error) from None
    if result.returncode not in allowed:
        raise MergeError(error)
    return result


def _fetch(settings: Settings) -> tuple[Path, str, str, str | None]:
    settings.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = settings.data / "repo.git"
    error = "Can't open Novare's Git repo."
    if root.is_symlink():
        raise MergeError(error)
    if not root.exists():
        _git(settings.data, "init", "--bare", "--template=", error=error, git_dir=root)
    if not root.is_dir() or _git(root, "rev-parse", "--is-bare-repository", error=error).stdout != b"true\n":
        raise MergeError(error)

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
        f"{source}:{FETCH_REF}",
        error="Can't fetch the branch.",
        env={
            "GIT_ALLOW_PROTOCOL": "https:ssh:file",
            "GIT_SSH_COMMAND": join(ssh),
            "SSH_ASKPASS": "/bin/false",
        },
    )
    refs = _git(
        root,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        BRANCH_REF,
        FETCH_REF,
        REWRITE_REF,
        error="Can't read the branch tip.",
    )
    saved = dict(line.split() for line in refs.stdout.decode().splitlines())
    previous, tip, rewrite = saved.get(BRANCH_REF, ""), saved.get(FETCH_REF), saved.get(REWRITE_REF)
    if tip is None:
        raise MergeError("Can't read the branch tip.")
    if tip != previous:
        commands = [f"update {BRANCH_REF} {tip}"]
        if previous and _rewritten(root, previous, tip):
            # Link this rewrite to the previous one so a saved plan can identify it.
            record = f"{rewrite or ''} {previous} {tip}\n".encode()
            rewrite = _git(root, "hash-object", "-w", "--stdin", stdin=record, error=error).stdout
            rewrite = rewrite.decode().strip()
            commands.append(f"update {REWRITE_REF} {rewrite}")
        _git(root, "update-ref", "--stdin", stdin=("\n".join(commands) + "\n").encode(), error=error)
    return root, previous, tip, rewrite


def _rewritten(root: Path, before: str, after: str) -> bool:
    ancestry = _git(
        root,
        "merge-base",
        "--is-ancestor",
        before,
        after,
        error="Can't read the branch history.",
        allowed=(0, 1),
    )
    return ancestry.returncode == 1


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


def check_merges(settings: Settings, queue: Queue) -> bool | None:
    """Save the newest plan if the service is idle and the branch has moved.

    Returns None when the queue changed during planning, so the newest commit still isn't planned.
    """
    queue._require_service()
    state = queue.planning_state()
    if state is None:
        return False
    root, previous, tip, rewrite = _fetch(settings)
    planned, problem, opened = state.planned, state.problem, state.opened
    # A host that moved past the skipped run's base no longer has the change waiting.
    skipped = {
        host: run.commit
        for host, run in state.skipped.items()
        if state.deployed.get(host, run.base) == run.base
    }
    needed = {tip, *state.deployed.values(), *state.pending.values(), *skipped.values()}
    needed.update(commit for item in opened for commit in (item.run.commit, item.run.base))
    if planned is not None:
        needed.add(planned)
    _pin(root, needed)
    if tip == planned:
        if problem is not None:  # The branch went back to the commit that's already planned
            queue.clear_problem()
        return False
    if tip == previous and problem is not None and tip == problem.commit:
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
                rewritten = rewrite != state.rewrite or (
                    previous != planned and _rewritten(root, planned, tip)
                )
                runs, unchanged, notes, missing = _plan(
                    root, repo, planned, tip, state.pending | state.deployed, opened, skipped, rewritten
                )

    if trouble:
        return False if queue.set_problem(tip, trouble, revision=state.revision) else None
    if planned is None:
        saved = queue.set_first_commit(tip, hosts, revision=state.revision, rewrite=rewrite)
    else:
        saved = queue.add_merge(
            tip,
            runs,
            notes=notes,
            critical_hosts=critical,
            unchanged_hosts=unchanged,
            missing_playbooks=missing,
            revision=state.revision,
            rewrite=rewrite,
        )
    return saved or None


def _plan(root, repo, planned, tip, bases, opened: tuple[OpenRun, ...], skipped, rewritten):
    groups = defaultdict(set)
    for host in repo.inventory.hosts:
        groups[bases.get(host, planned)].add(host)

    comparisons = {}
    diffs = {}

    def changed(base):
        if base not in diffs:
            diffs[base] = set(_changed_paths(root, base, tip, git_dir=root))
        return diffs[base]

    paths = defaultdict(set)
    candidates = []
    for base, hosts in sorted(groups.items()):
        with read_commit(root, base, scratch=root.parent) as before:
            changes = find_changes(before, repo, changed(base))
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
                comparisons[base] = find_changes(before, repo, changed(base))
        return comparisons[base]

    reached = {host for run, _ in candidates for host in run.hosts}
    targets, serial = {}, set()
    for book in repo.playbook_paths():
        plays = repo.playbook(book).plays
        targets.update(dict.fromkeys(_hosts(repo.inventory, plays), book))
        if any("serial" in play for play in plays):
            serial.add(book)
    failed_paths = defaultdict(set)
    for item in opened:
        for failed, host in item.failures:
            failed_paths[host].update(failed.paths)
    reverted = {
        host
        for host in reached & failed_paths.keys()
        if failed_paths[host] - changed(bases.get(host, planned))
    }
    if reverted:
        candidates = [
            (_ask(batch, REVERTED) if asks else batch, base)
            for run, base in candidates
            for batch, asks in _split(run, reverted)
        ]
    for host in sorted((failed_paths.keys() & targets.keys()) - reached):
        candidates.append((Run(targets[host], (host,), "ask", (REVERTED,), ()), bases.get(host, planned)))
        paths[host].update(failed_paths[host])

    # A skipped change comes back only when a later one reaches the same host.
    latest = compare(planned)
    later_hosts = latest.hosts
    again = {host for host, commit in skipped.items() if host in later_hosts or host in compare(commit).hosts}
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
    return runs, unchanged, latest.untied, failed_paths.keys() - targets.keys()


def _split(run: Run, chosen: set[str]) -> Iterator[tuple[Run, bool]]:
    """The run's hosts that are chosen, and the rest, as runs of their own."""
    for asks in (True, False):
        if hosts := tuple(host for host in run.hosts if (host in chosen) == asks):
            yield replace(run, hosts=hosts), asks


def _ask(run: Run, reason: str) -> Run:
    return replace(run, policy="ask", reasons=(*run.reasons, reason))


def _signature(run, reasons):
    return run.playbook, run.policy, reasons, run.steps

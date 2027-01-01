"""Stores deploy runs and decides which one can start."""

import fcntl
import json
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from functools import cache
from pathlib import Path

from novare import NovareError
from novare.changes import UntiedChange
from novare.plan import Run

VERSION = 9
OPEN = ("waiting", "ready", "failed")
SCHEMA = """
CREATE TABLE state (
    id INTEGER PRIMARY KEY CHECK (id = 1), planned TEXT, paused INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0, problem_commit TEXT, problem_text TEXT
);
INSERT INTO state (id) VALUES (1);
-- Nothing reads commit_id or created_at yet. Keep them for the web page's history of merges.
CREATE TABLE merges (
    id INTEGER PRIMARY KEY, commit_id TEXT NOT NULL, created_at REAL NOT NULL, notes TEXT NOT NULL
);
CREATE TABLE deployed (host TEXT PRIMARY KEY, commit_id TEXT NOT NULL);
CREATE TABLE runs (
    id INTEGER PRIMARY KEY, position INTEGER, merge_id INTEGER NOT NULL REFERENCES merges,
    commit_id TEXT NOT NULL,
    base TEXT NOT NULL, playbook TEXT NOT NULL, hosts TEXT NOT NULL, critical_hosts TEXT NOT NULL,
    reasons TEXT NOT NULL, paths TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('waiting', 'ready', 'running', 'done', 'failed', 'skipped', 'replaced')),
    follows INTEGER REFERENCES runs,
    approved_by TEXT, approved_at REAL,
    created_at REAL NOT NULL, started_at REAL, ended_at REAL, failure TEXT, log_file TEXT
);
CREATE UNIQUE INDEX one_running ON runs (status) WHERE status = 'running';
CREATE TABLE failures (
    failed_id INTEGER NOT NULL REFERENCES runs, host TEXT NOT NULL,
    PRIMARY KEY (failed_id, host)
);
CREATE TABLE sent (
    run_id INTEGER NOT NULL REFERENCES runs, kind TEXT NOT NULL, PRIMARY KEY (run_id, kind)
);
"""
# An older failure isn't news, such as when messages are first turned on.
NEWS_FOR = 24 * 60 * 60
INTERRUPTED = "Novare couldn't record how this run ended."
STOPPED = "Novare was stopped during this run."
CRITICAL = "failed on a critical host, so this needs your approval."
LEFT = "It includes a host that no playbook reaches any more."
DEPLOYED = """
INSERT INTO deployed VALUES (?, ?) ON CONFLICT (host) DO UPDATE SET commit_id = excluded.commit_id
"""


# The failures that still hold runs back. A skip leaves the records, so a later revert still asks, but one
# holds nothing once a run of its number or higher that has its host is skipped. Nothing is planned while a
# run runs, so such a skip always comes after the failure.
OPEN_FAILURES = """
(SELECT failed_id, host FROM failures WHERE NOT EXISTS (
    SELECT 1 FROM runs, json_each(runs.hosts)
    WHERE status = 'skipped' AND runs.id >= failed_id AND value = host
))
"""


class QueueError(NovareError):
    """The queue can't be opened or the requested change can't be made."""


class NoSuchRun(QueueError):
    """No run has this number."""


@dataclass(frozen=True)
class PlannedRun:
    run: Run
    base: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class QueuedRun(Run):
    id: int
    commit: str
    merge_id: int
    base: str
    paths: tuple[str, ...]
    critical_hosts: tuple[str, ...]
    status: str
    created_at: float
    follows: int | None = None
    approved_by: str | None = None
    approved_at: float | None = None
    started_at: float | None = None
    ended_at: float | None = None
    failure: str | None = None
    log_file: str | None = None

    @property
    def plan_reasons(self) -> tuple[str, ...]:
        return tuple(reason for reason in self.reasons if not reason.endswith(CRITICAL))

    @property
    def target(self) -> str:
        """What runs where, for a line that describes the run."""
        return f"{self.playbook} on {', '.join(self.hosts)} ({self.commit[:12]})"

    @property
    def critical(self) -> bool:
        return bool(self.critical_hosts)


class RunChanged(QueueError):
    """The run isn't in a state for this change, or isn't the run the caller saw."""

    def __init__(self, message: str, run: QueuedRun):
        super().__init__(message)
        self.run = run  # As the change found it


@dataclass(frozen=True)
class OpenRun:
    run: QueuedRun
    blocking_reason: str | None
    failures: tuple[tuple[QueuedRun, str], ...] = ()


@dataclass(frozen=True)
class PlanningProblem:
    commit: str
    text: str

    @property
    def message(self) -> str:
        return f"Nothing will deploy until {self.commit[:12]} is fixed:\n{self.text}"


@dataclass(frozen=True)
class Snapshot:
    """What the queue holds at one moment."""

    paused: bool
    revision: int
    planned: str | None
    problem: PlanningProblem | None
    deployed: dict[str, str]
    pending: dict[str, str]
    running: QueuedRun | None
    opened: tuple[OpenRun, ...]
    skipped: dict[str, QueuedRun]
    dropped: dict[str, QueuedRun]  # By host, the last run it lost with none in its place
    failed_paths: dict[str, set[str]]  # By host, from skipped failures too


def _snapshot(db: sqlite3.Connection, *, history: bool = True) -> Snapshot:
    state = db.execute("SELECT * FROM state").fetchone()
    commit, problem = state["problem_commit"], state["problem_text"]
    running = db.execute("SELECT * FROM runs WHERE status = 'running'").fetchone()
    return Snapshot(
        paused=bool(state["paused"]),
        revision=state["revision"],
        planned=state["planned"],
        problem=PlanningProblem(commit, problem) if commit is not None else None,
        deployed=dict(db.execute("SELECT host, commit_id FROM deployed")),
        pending=_undeployed_bases(db),
        running=_run(running) if running is not None else None,
        opened=tuple(_open_runs(db)),
        # Each goes through every run, and only planning reads them
        skipped=_newest_runs(db, "skipped", ignore="replaced") if history else {},
        dropped=_newest_runs(db, "replaced") if history else {},
        failed_paths=_failed_paths(db),
    )


@contextmanager
def _connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, autocommit=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise QueueError(f"The queue at {path} needs a newer Novare.")
            if version != VERSION:
                raise QueueError(f"The queue at {path} is damaged.")
            yield db
            if write and db.total_changes:
                db.execute("UPDATE state SET revision = revision + 1")
            db.execute("COMMIT")
    except sqlite3.Error as err:
        raise QueueError(f"Can't read or write the queue at {path}.") from err


def _run(row: sqlite3.Row) -> QueuedRun:
    fields = dict(row)
    del fields["position"]
    fields["commit"] = fields.pop("commit_id")
    for name in ("hosts", "critical_hosts", "reasons", "paths"):
        fields[name] = tuple(json.loads(fields[name]))
    return QueuedRun(**fields)


def _save(db: sqlite3.Connection, run: QueuedRun, position: int | None = None) -> QueuedRun:
    fields = asdict(run)
    del fields["id"]
    fields["commit_id"] = fields.pop("commit")
    fields["position"] = position
    for name in ("hosts", "critical_hosts", "reasons", "paths"):
        fields[name] = json.dumps(fields[name])
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    cursor = db.execute(f"INSERT INTO runs ({columns}) VALUES ({placeholders})", tuple(fields.values()))
    return replace(run, id=cursor.lastrowid)


def _find(db: sqlite3.Connection, run_id: int, *allowed: str, commit: str | None = None) -> QueuedRun:
    known = -(2**63) <= run_id < 2**63  # SQLite refuses any other integer
    row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone() if known else None
    if row is None:
        raise NoSuchRun(f"Run #{run_id} doesn't exist.")
    run = _run(row)
    if commit is not None and run.commit != commit:
        raise RunChanged(f"Run #{run_id} isn't at commit {commit[:12]}.", run)
    if allowed and run.status not in allowed:
        raise RunChanged(f"Run #{run_id} is {run.status}. It must be {' or '.join(allowed)}.", run)
    return run


def _open(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM runs WHERE status IN ('waiting', 'ready', 'failed') "
        "ORDER BY coalesce(position, id), id"
    ).fetchall()


def _open_runs(db: sqlite3.Connection) -> Iterator[OpenRun]:
    """Every open run in the order it would start, with what holds it."""
    held = defaultdict(set)
    origins = defaultdict(set)
    records = defaultdict(list)
    # A host is in at most one open or running run, and that run holds the host's failures.
    for failed_id, holder_id, host in db.execute(
        f"""SELECT failed_id, runs.id, host FROM {OPEN_FAILURES}, runs, json_each(runs.hosts)
            WHERE status IN ('waiting', 'ready', 'running', 'failed') AND value = host"""
    ):
        held[failed_id].add(holder_id)
        origins[holder_id].add(failed_id)
        records[holder_id].append((failed_id, host))
    stored = {run_id: _find(db, run_id) for run_id in held.keys() | origins.keys()}
    latest_critical = max((run_id for run_id in held if stored[run_id].critical), default=None)
    holders = sorted(origins, key=lambda run_id: (not stored[run_id].critical, run_id))

    def reason(run: QueuedRun) -> str | None:
        own = origins.get(run.id, set())
        if latest_critical is not None and latest_critical not in own:
            return _failure_reason(latest_critical, held[latest_critical])
        for holder_id in holders:
            if holder_id == run.id:
                break  # The rest come after this run
            holder, other = stored[holder_id], origins[holder_id]
            if latest_critical in own and latest_critical not in other:
                continue  # It waits for this run, so waiting for it too would never end
            handling = holder.status != "failed"  # A failed run can't start by itself
            if holder.critical:
                if handling:
                    return f"Run #{holder_id} is handling a failure on a critical host."
                if not own & other:  # Its broken host still holds everything but a fix for that failure
                    return _failure_reason(max(other), held[max(other)])
            for failed_id in sorted(other - own, reverse=True):
                if _shares_change(stored[failed_id], run):
                    return _failure_reason(failed_id, held[failed_id])
            if handling and _shares_change(holder, run):
                return f"Run #{holder_id} is handling the failure in run #{max(other)}."
        return None

    for run in map(_run, _open(db)):
        failures = tuple((stored[failed_id], host) for failed_id, host in records.get(run.id, ()))
        yield OpenRun(run, reason(run), failures)


def _failure_reason(failed_id: int, holders: set[int]) -> str:
    if failed_id in holders:
        return f"Run #{failed_id} has an open failure."
    return f"Run #{min(holders)} still has an open failure from run #{failed_id}."


def _shares_change(left: QueuedRun, right: QueuedRun) -> bool:
    return bool(set(left.paths).intersection(right.paths))


def _follow(db: sqlite3.Connection, run: QueuedRun, links: set[int]) -> QueuedRun:
    critical = max((failed_id for failed_id in links if _find(db, failed_id).critical), default=None)
    reasons = run.plan_reasons
    # The line explains an approval, so a retried or failed run that never had one goes without.
    if critical is not None and (run.status == "waiting" or run.approved_by is not None):
        reasons += (f"Run #{critical} {CRITICAL}",)
    status = run.status
    if status == "waiting" and run.policy == "auto" and critical is None:
        status = "ready"
    return replace(run, follows=max(links, default=None), reasons=reasons, status=status)


def _clear_failures(db: sqlite3.Connection, run: QueuedRun) -> None:
    db.executemany("DELETE FROM failures WHERE host = ?", ((host,) for host in run.hosts))


def _failed_paths(db: sqlite3.Connection) -> dict[str, set[str]]:
    paths = defaultdict(set)
    # Python unpacks the list. SQLite can't give back a name from Git that isn't UTF-8.
    for host, stored in db.execute("SELECT host, paths FROM failures, runs WHERE runs.id = failed_id"):
        for path in json.loads(stored):
            paths[host].add(path)
    return dict(paths)


def _save_plan(db: sqlite3.Connection, commit: str) -> None:
    db.execute("UPDATE state SET planned = ?, problem_commit = NULL, problem_text = NULL", (commit,))


def _undeployed_bases(db: sqlite3.Connection) -> dict[str, str]:
    """Keep the starting commit of a change that a new host never got."""
    return dict(
        db.execute(
            """SELECT host.value, runs.base FROM runs, json_each(runs.hosts) AS host
               WHERE NOT EXISTS (SELECT 1 FROM deployed WHERE deployed.host = host.value)
               ORDER BY runs.id"""
        )
    )


def _newest_runs(db: sqlite3.Connection, status: str, *, ignore: str = "") -> dict[str, QueuedRun]:
    """By host, its newest run where that run has this status. Runs with the ignored one don't count."""
    rows = db.execute(
        """SELECT host.value AS host, max(runs.id) AS id, runs.status
           FROM runs, json_each(runs.hosts) AS host
           WHERE runs.status != ? GROUP BY host.value""",
        (ignore,),
    )
    find = cache(lambda run_id: _find(db, run_id))  # One run can be the newest for many hosts
    return {row["host"]: find(row["id"]) for row in rows if row["status"] == status}


class Queue:
    def __init__(self, path: str | Path, *, create: bool = True, clock: Callable[[], float] = time.time):
        self.path = Path(path).absolute()
        self._clock = clock
        try:
            self.path.lstat()
        except FileNotFoundError:
            if not create:
                raise QueueError(f"There's no queue at {self.path}. `novare serve` creates it.") from None
            # Built in memory, so an empty file that's already there is never taken for a new queue,
            # which would count the newest commit as deployed.
            with closing(sqlite3.connect(":memory:")) as db:
                db.executescript(f"{SCHEMA} PRAGMA user_version = {VERSION};")
                self.path.touch(0o600, exist_ok=False)
                self.path.write_bytes(db.serialize())
        with _connect(self.path):
            pass  # Refuses a file it can't use

    @contextmanager
    def service(self) -> Iterator[int]:
        """Hold the service lock. Pass the descriptor to the playbook with pass_fds."""
        # Only close it, never unlock: a surviving playbook can still hold this open file description.
        lock = self.path.with_name(f"{self.path.name}.lock")
        lock.touch(0o600)  # Another user who can open it could take the lock
        with lock.open("a") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as err:
                raise QueueError("Another service holds the queue lock.") from err
            yield file.fileno()

    def set_first_commit(self, commit: str, hosts: Iterable[str]) -> None:
        with _connect(self.path, write=True) as db:
            db.executemany(DEPLOYED, ((host, commit) for host in hosts))
            _save_plan(db, commit)

    def add_merge(
        self,
        commit: str,
        runs: Collection[PlannedRun],
        *,
        notes: Iterable[UntiedChange] = (),
        critical_hosts: Collection[str] = (),
        unchanged_hosts: Iterable[str] = (),
        held_hosts: Collection[str] = (),
        behind_hosts: Collection[str] = (),
        revision: int | None = None,
        ask_kept: str | None = None,
        left_hosts: Collection[str] = (),
    ) -> bool:
        """Save a new branch tip and replace the runs for the affected hosts.

        An unchanged host leaves its queued run and counts as deployed at the commit. One in
        held_hosts does neither. One in behind_hosts leaves its run but keeps its deployed commit.
        With ask_kept, a queued run for a host that gets no new run asks again, for that reason.
        A queued run for a host in left_hosts, which this merge takes from every playbook, asks too.
        """
        with _connect(self.path, write=True) as db:
            current = db.execute("SELECT revision FROM state").fetchone()[0]
            if revision is not None and revision != current:
                return False

            incoming = {host for item in runs for host in item.run.hosts}
            now = self._clock()
            packed_notes = json.dumps(list(map(asdict, notes)))
            merge_id = db.execute(
                "INSERT INTO merges (commit_id, created_at, notes) VALUES (?, ?, ?)",
                (commit, now, packed_notes),
            ).lastrowid
            failures = defaultdict(set)
            for host, failed_id in db.execute(f"SELECT host, failed_id FROM {OPEN_FAILURES}"):
                failures[host].add(failed_id)
            unchanged = set(unchanged_hosts)
            missing = unchanged & failures.keys()  # no playbook reaches them, or they left the repo
            unchanged -= incoming | failures.keys() | set(held_hosts)
            taken = incoming | unchanged  # open runs lose these hosts to this merge
            for row in _open(db):
                old = _run(row)
                # Removing a host or its playbook must not end the stop from its critical failure.
                still_critical = set(critical_hosts) | set(old.critical_hosts) & missing
                rest = tuple(host for host in old.hosts if host not in taken)
                critical = tuple(host for host in rest if host in still_critical)
                why = [ask_kept] if ask_kept else []
                if set(rest).intersection(left_hosts):
                    why.append(LEFT)
                ask = bool(why) and old.status in ("waiting", "ready") and bool(rest)
                if rest == old.hosts and not ask:
                    db.execute(
                        "UPDATE runs SET critical_hosts = ? WHERE id = ?", (json.dumps(critical), old.id)
                    )
                    continue
                db.execute(
                    "UPDATE runs SET status = 'replaced', ended_at = coalesce(ended_at, ?) WHERE id = ?",
                    (now, old.id),
                )
                if rest:
                    remainder = replace(old, hosts=rest, critical_hosts=critical)
                    if ask:
                        remainder = replace(
                            remainder,
                            reasons=tuple(dict.fromkeys((*old.plan_reasons, *why))),
                            status="waiting",
                            approved_by=None,
                            approved_at=None,
                        )
                    links = set().union(*(failures[host] for host in rest))
                    kept = _save(db, _follow(db, remainder, links), row["position"] or old.id)
                    if old.status == "failed":  # Its failure isn't a new one
                        db.execute("INSERT INTO sent VALUES (?, 'failure')", (kept.id,))

            for item in runs:
                run = item.run
                links = set().union(*(failures[host] for host in run.hosts))
                planned = QueuedRun(
                    **vars(run),
                    id=0,
                    commit=commit,
                    merge_id=merge_id,
                    base=item.base,
                    paths=item.paths,
                    critical_hosts=tuple(host for host in run.hosts if host in critical_hosts),
                    status="waiting",
                    created_at=now,
                )
                _save(db, _follow(db, planned, links))

            db.executemany(DEPLOYED, ((host, commit) for host in unchanged - set(behind_hosts)))
            _save_plan(db, commit)
            return True

    # A `commit` is the one the caller saw. The change is made only if the run is still at it.
    def approve(self, run_id: int, who: str, *, commit: str | None = None) -> QueuedRun:
        with _connect(self.path, write=True) as db:
            _find(db, run_id, "waiting", commit=commit)
            db.execute(
                "UPDATE runs SET status = 'ready', approved_by = ?, approved_at = ? WHERE id = ?",
                (who, self._clock(), run_id),
            )
            return _find(db, run_id)

    def start_next(self) -> QueuedRun | None:
        with _connect(self.path, write=True) as db:
            if (
                db.execute("SELECT paused FROM state").fetchone()[0]
                or db.execute("SELECT 1 FROM runs WHERE status = 'running'").fetchone()
            ):
                return None
            for item in _open_runs(db):
                if item.run.status == "ready" and item.blocking_reason is None:
                    run = item.run
                    db.execute(
                        "UPDATE runs SET status = 'running', started_at = ?, log_file = ? WHERE id = ?",
                        (self._clock(), f"{run.id}.log", run.id),
                    )
                    return _find(db, run.id)
            return None

    def finish(self, run_id: int, exit_code: int | None, *, failure: str | None = None) -> QueuedRun:
        with _connect(self.path, write=True) as db:
            if exit_code != 0:
                failure = failure or f"The playbook exited with code {exit_code}."
            return self._finish(db, _find(db, run_id, "running"), failure)

    def _finish(self, db: sqlite3.Connection, run: QueuedRun, failure: str | None) -> QueuedRun:
        if failure is None:
            status = "done"
            db.executemany(DEPLOYED, ((host, run.commit) for host in run.hosts))
            _clear_failures(db, run)
        else:
            status = "failed"
            db.executemany(
                "INSERT INTO failures (failed_id, host) VALUES (?, ?)",
                ((run.id, host) for host in run.hosts),
            )
        db.execute(
            "UPDATE runs SET status = ?, ended_at = ?, failure = ? WHERE id = ?",
            (status, self._clock(), failure, run.id),
        )
        return _find(db, run.id)

    def recover(self) -> QueuedRun | None:
        """Fail a run whose end was never recorded, and queue it again the first time that happens."""
        with _connect(self.path, write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE status = 'running'").fetchone()
            if row is None:
                return None
            run = self._finish(db, _run(row), INTERRUPTED)
            previous = _find(db, run.follows) if run.follows is not None else None
            if previous is None or (previous.commit, previous.failure) != (run.commit, INTERRUPTED):
                self._retry(db, run)
            return run

    def retry(self, run_id: int, *, commit: str | None = None) -> QueuedRun:
        with _connect(self.path, write=True) as db:
            return self._retry(db, _find(db, run_id, "failed", commit=commit))

    def _retry(self, db: sqlite3.Connection, run: QueuedRun) -> QueuedRun:
        db.execute("UPDATE runs SET status = 'replaced' WHERE id = ?", (run.id,))
        return _save(
            db,
            replace(
                run,
                status="ready",
                reasons=run.plan_reasons,
                created_at=self._clock(),
                follows=run.id,
                approved_by=None,
                approved_at=None,
                started_at=None,
                ended_at=None,
                failure=None,
                log_file=None,
            ),
        )

    def skip(self, run_id: int, *, commit: str | None = None, allowed: tuple[str, ...] = OPEN) -> QueuedRun:
        """A caller that saw the run can narrow `allowed`, so that a run which has since failed stays."""
        with _connect(self.path, write=True) as db:
            _find(db, run_id, *allowed, commit=commit)
            db.execute(
                "UPDATE runs SET status = 'skipped', ended_at = coalesce(ended_at, ?) WHERE id = ?",
                (self._clock(), run_id),
            )
            return _find(db, run_id)

    def set_paused(self, paused: bool) -> None:
        with _connect(self.path, write=True) as db:
            db.execute("UPDATE state SET paused = ?", (paused,))

    def set_problem(self, commit: str, text: str, *, revision: int | None = None) -> bool:
        """Returns False when the queue changed after that revision, so nothing was saved."""
        with _connect(self.path, write=True) as db:
            saved = db.execute(
                "UPDATE state SET problem_commit = ?, problem_text = ? "
                "WHERE revision = coalesce(?, revision)",
                (commit, text, revision),
            )
            return saved.rowcount > 0

    def clear_problem(self) -> None:
        with _connect(self.path, write=True) as db:
            db.execute("UPDATE state SET problem_commit = NULL, problem_text = NULL")

    def snapshot(self) -> Snapshot:
        """Read it all at once, so a run that starts meanwhile is never missed or listed twice."""
        with _connect(self.path) as db:
            return _snapshot(db)

    def overview(self, limit: int) -> tuple[Snapshot, tuple[QueuedRun, ...]]:
        """A snapshot and the runs that finished last, read at once too."""
        with _connect(self.path) as db:
            finished = db.execute(
                """SELECT * FROM runs WHERE status IN ('done', 'skipped', 'replaced')
                   ORDER BY ended_at DESC, id DESC LIMIT ?""",
                (limit,),
            )
            return _snapshot(db), tuple(map(_run, finished))

    def deploys(self) -> tuple[Snapshot, dict[str, QueuedRun | None]]:
        """A snapshot and, by host, the run that last deployed it, read at once too.

        It has every host the queue has counted as deployed or saved a run for, so a host that has left
        the inventory stays. The snapshot leaves skipped and dropped empty.
        """
        with _connect(self.path) as db:
            now = _snapshot(db, history=False)
            hosts = dict.fromkeys((*now.deployed, *now.pending))  # Pending: saved in a run, never deployed
            latest = {}
            # The later one wins, and "later" is when it finished, as the page says
            done = db.execute("SELECT id, hosts FROM runs WHERE status = 'done' ORDER BY ended_at, id")
            for run_id, stored in done:
                latest.update(dict.fromkeys(json.loads(stored), run_id))
            find = cache(lambda run_id: _find(db, run_id))  # One run can be the last for many hosts
            return now, hosts | {host: find(run_id) for host, run_id in latest.items()}

    def unsent(self) -> tuple[QueuedRun, ...]:
        """Each run that waits for approval or failed lately, and hasn't had that message.

        A run that a stop failed counts however long ago that was, because no service was there to send it.
        """
        with _connect(self.path) as db:
            rows = db.execute(
                """SELECT * FROM runs
                   WHERE (status = 'waiting'
                          OR (status IN ('failed', 'replaced') AND failure IS NOT NULL AND ended_at >= ?)
                          OR (status = 'failed' AND failure = ?))
                   AND NOT EXISTS (SELECT 1 FROM sent WHERE run_id = runs.id AND sent.kind =
                       CASE WHEN runs.status = 'waiting' THEN 'approval' ELSE 'failure' END)
                   ORDER BY id""",
                (self._clock() - NEWS_FOR, STOPPED),
            )
            return tuple(map(_run, rows))

    def mark_sent(self, run_id: int, kind: str) -> None:
        with _connect(self.path, write=True) as db:
            db.execute("INSERT OR IGNORE INTO sent VALUES (?, ?)", (run_id, kind))

    def find_run(self, run_id: int) -> QueuedRun:
        with _connect(self.path) as db:
            return _find(db, run_id)

    def merge_notes(self, merge_id: int) -> tuple[UntiedChange, ...]:
        """What a merge changed that no run covers."""
        with _connect(self.path) as db:
            row = db.execute("SELECT notes FROM merges WHERE id = ?", (merge_id,)).fetchone()
            return tuple(UntiedChange(**note) for note in json.loads(row["notes"]))

    def history(self, limit: int = 20) -> tuple[QueuedRun, ...]:
        if limit < 0:  # SQLite would list every run
            raise QueueError("The history limit must be zero or more.")
        with _connect(self.path) as db:
            return tuple(map(_run, db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))))

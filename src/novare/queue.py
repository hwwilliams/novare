"""Stores deploy runs and decides which one can start."""

import fcntl
import json
import os
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import get_ident

from novare.changes import UntiedChange
from novare.plan import Run
from novare.versions import VersionStep

VERSION = 4
OPEN = ("waiting", "ready", "failed")
SCHEMA = """
CREATE TABLE state (
    id INTEGER PRIMARY KEY CHECK (id = 1), planned TEXT, paused INTEGER NOT NULL DEFAULT 1,
    revision INTEGER NOT NULL DEFAULT 0, rewrite TEXT, problem_commit TEXT, problem_text TEXT
);
INSERT INTO state (id) VALUES (1);
CREATE TABLE merges (
    id INTEGER PRIMARY KEY, commit_id TEXT NOT NULL, created_at REAL NOT NULL, notes TEXT NOT NULL
);
CREATE TABLE deployed (host TEXT PRIMARY KEY, commit_id TEXT NOT NULL);
CREATE TABLE runs (
    id INTEGER PRIMARY KEY, position INTEGER, merge_id INTEGER NOT NULL REFERENCES merges,
    commit_id TEXT NOT NULL,
    base TEXT NOT NULL, playbook TEXT NOT NULL, hosts TEXT NOT NULL, critical_hosts TEXT NOT NULL,
    policy TEXT NOT NULL CHECK (policy IN ('auto', 'ask')),
    reasons TEXT NOT NULL, steps TEXT NOT NULL, paths TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('waiting', 'ready', 'running', 'done', 'failed', 'skipped', 'replaced')),
    follows INTEGER REFERENCES runs, critical_failures TEXT NOT NULL,
    failure_origin INTEGER REFERENCES runs, approved_by TEXT, approved_at REAL,
    created_at REAL NOT NULL, started_at REAL, ended_at REAL, exit_code INTEGER, failure TEXT, log_file TEXT
);
CREATE UNIQUE INDEX one_running ON runs (status) WHERE status = 'running';
CREATE INDEX run_status ON runs (status, id);
CREATE TABLE failures (
    failed_id INTEGER NOT NULL REFERENCES runs, host TEXT NOT NULL,
    holder_id INTEGER NOT NULL REFERENCES runs,
    missing_playbook INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (failed_id, host)
);
CREATE INDEX failure_holder ON failures (holder_id);
CREATE TABLE sent (
    run_id INTEGER NOT NULL REFERENCES runs, kind TEXT NOT NULL, PRIMARY KEY (run_id, kind)
);
"""
# An older failure isn't news, such as when messages are first turned on.
NEWS_FOR = 24 * 60 * 60
INTERRUPTED = "Novare stopped during this run."
MISSING_PLAYBOOK = "A host with an open failure has no playbook at the latest planned commit."
DEPLOYED = """
INSERT INTO deployed VALUES (?, ?) ON CONFLICT (host) DO UPDATE SET commit_id = excluded.commit_id
"""


class QueueError(Exception):
    """The queue can't be opened or the requested change can't be made."""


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
    critical_failures: tuple[int, ...] = ()
    approved_by: str | None = None
    approved_at: float | None = None
    started_at: float | None = None
    ended_at: float | None = None
    exit_code: int | None = None
    failure: str | None = None
    failure_origin: int | None = None
    log_file: str | None = None

    @property
    def plan_reasons(self) -> tuple[str, ...]:
        return self.reasons[: len(self.reasons) - len(self.critical_failures)]

    @property
    def target(self) -> str:
        """What runs where, for a line that describes the run."""
        return f"{self.playbook} on {', '.join(self.hosts)} ({self.commit[:12]})"

    @property
    def critical(self) -> bool:
        return bool(self.critical_hosts)


@dataclass(frozen=True)
class OpenRun:
    run: QueuedRun
    blocking_reason: str | None
    failures: tuple[tuple[QueuedRun, str], ...] = ()

    @property
    def failure_hosts(self) -> frozenset[str]:
        return frozenset(host for _, host in self.failures)

    @property
    def critical_failure_hosts(self) -> frozenset[str]:
        return frozenset(host for failed, host in self.failures if failed.critical)


@dataclass(frozen=True)
class Merge:
    id: int
    commit: str
    created_at: float
    notes: tuple[UntiedChange, ...]


@dataclass(frozen=True)
class PlanningProblem:
    commit: str
    text: str

    @property
    def message(self) -> str:
        return f"Nothing will deploy until {self.commit[:12]} is fixed:\n{self.text}"


@dataclass(frozen=True)
class PlanningState:
    revision: int
    planned: str | None
    rewrite: str | None
    problem: PlanningProblem | None
    deployed: dict[str, str]
    pending: dict[str, str]
    opened: tuple[OpenRun, ...]
    skipped: dict[str, QueuedRun]


@dataclass(frozen=True)
class Snapshot:
    """What the queue holds at one moment."""

    paused: bool
    problem: PlanningProblem | None
    running: QueuedRun | None
    opened: tuple[OpenRun, ...]


@contextmanager
def _connect(path: Path, *, write: bool = False, creating: bool = False) -> Iterator[sqlite3.Connection]:
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=5, autocommit=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if not creating:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > VERSION:
                    raise QueueError(f"The queue at {path} needs a newer Novare.")
                if version != VERSION:
                    raise QueueError(f"The queue at {path} is damaged.")
            yield db
            if write and not creating and db.total_changes:
                db.execute("UPDATE state SET revision = revision + 1")
            db.execute("COMMIT")
    except sqlite3.Error as err:
        raise QueueError(f"Can't read or write the queue at {path}.") from err


def _run(row: sqlite3.Row) -> QueuedRun:
    fields = dict(row)
    del fields["position"]
    fields["commit"] = fields.pop("commit_id")
    try:
        for name in ("hosts", "critical_hosts", "reasons", "paths", "critical_failures"):
            items = json.loads(fields[name])
            if not isinstance(items, list) or any(
                type(item) is not (int if name == "critical_failures" else str) for item in items
            ):
                raise ValueError(name)
            fields[name] = tuple(items)
        if not fields["hosts"] or not set(fields["critical_hosts"]).issubset(fields["hosts"]):
            raise ValueError("hosts")
        fields["steps"] = tuple(
            VersionStep(step["name"], step["old"], step["new"], tuple(step["reasons"]))
            for step in json.loads(fields["steps"])
        )
        return QueuedRun(**fields)
    except (ValueError, TypeError, KeyError) as err:
        raise QueueError("Can't read a run in the queue.") from err


def _save(db: sqlite3.Connection, run: QueuedRun, position: int | None = None) -> QueuedRun:
    fields = asdict(run)
    del fields["id"]
    fields["commit_id"] = fields.pop("commit")
    fields["position"] = position
    for name in ("hosts", "critical_hosts", "reasons", "steps", "paths", "critical_failures"):
        fields[name] = json.dumps(fields[name])
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    cursor = db.execute(f"INSERT INTO runs ({columns}) VALUES ({placeholders})", tuple(fields.values()))
    return replace(run, id=cursor.lastrowid)


def _find(db: sqlite3.Connection, run_id: int, *allowed: str) -> QueuedRun:
    row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise QueueError(f"Run #{run_id} doesn't exist.")
    if allowed and row["status"] not in allowed:
        raise QueueError(f"Run #{run_id} is {row['status']}. It must be {' or '.join(allowed)}.")
    return _run(row)


def _open(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM runs WHERE status IN ('waiting', 'ready', 'failed') "
        "ORDER BY coalesce(position, id), id"
    ).fetchall()


def _blockers(db: sqlite3.Connection, runs: Iterable[QueuedRun]) -> Iterator[OpenRun]:
    held = defaultdict(set)
    origins = defaultdict(set)
    records = defaultdict(list)
    missing = set()
    for failed_id, holder_id, host, missing_playbook in db.execute(
        "SELECT failed_id, holder_id, host, missing_playbook FROM failures"
    ):
        held[failed_id].add(holder_id)
        origins[holder_id].add(failed_id)
        records[holder_id].append((failed_id, host))
        if missing_playbook:
            missing.add(holder_id)
    stored = {run_id: _find(db, run_id) for run_id in held.keys() | origins.keys()}
    critical = {run_id for run_id in held if stored[run_id].critical}
    latest_critical = max(critical, default=None)
    priority = {run_id: (not stored[run_id].critical, run_id) for run_id in origins}
    holders = sorted(origins, key=priority.__getitem__)
    for run in runs:
        reason = None
        own = origins.get(run.id, set())
        if run.id in missing:
            reason = MISSING_PLAYBOOK
        elif latest_critical is not None and latest_critical not in own:
            reason = _failure_reason(latest_critical, held[latest_critical])
        else:
            for holder_id in holders:
                if run.id in priority and priority[holder_id] >= priority[run.id]:
                    continue
                holder = stored[holder_id]
                other = origins[holder_id]
                if latest_critical in own and latest_critical not in other:
                    continue
                if holder.critical and holder_id not in held:
                    reason = f"Run #{holder_id} is handling a failure on a critical host."
                    break
                for failed_id in sorted(other - own, reverse=True):
                    failed = stored[failed_id]
                    if set(failed.hosts).intersection(run.hosts) or _shares_change(failed, run):
                        reason = _failure_reason(failed_id, held[failed_id])
                        break
                if reason:
                    break
                if holder_id not in other and _shares_change(holder, run):
                    reason = f"Run #{holder_id} is handling the failure in run #{max(other)}."
                    break
        yield OpenRun(
            run, reason, tuple((stored[failed_id], host) for failed_id, host in records.get(run.id, ()))
        )


def own_failure(run_id: int) -> str:
    """The reason a failed run has when nothing but its own failure holds it."""
    return f"Run #{run_id} has an open failure."


def _failure_reason(failed_id: int, holders: set[int]) -> str:
    if failed_id in holders:
        return own_failure(failed_id)
    return f"Run #{min(holders)} still has an open failure from run #{failed_id}."


def _shares_change(left: QueuedRun, right: QueuedRun) -> bool:
    return bool(set(left.paths).intersection(right.paths))


def _follow(db: sqlite3.Connection, run: QueuedRun, links: set[int]) -> QueuedRun:
    critical = tuple(failed_id for failed_id in sorted(links) if _find(db, failed_id).critical)
    reasons = run.plan_reasons + tuple(
        f"Critical failure in run #{failed_id} needs approval." for failed_id in critical
    )
    status = run.status
    if status == "waiting" and run.policy == "auto" and not critical:
        status = "ready"
    elif status == "ready" and critical and not run.approved_by and run.follows is None:
        status = "waiting"
    return replace(
        run, follows=max(links, default=None), reasons=reasons, critical_failures=critical, status=status
    )


def _move_failures(db: sqlite3.Connection, old_id: int, run: QueuedRun) -> None:
    db.executemany(
        "UPDATE failures SET holder_id = ? WHERE holder_id = ? AND host = ?",
        ((run.id, old_id, host) for host in run.hosts),
    )


def _valid_failures(db: sqlite3.Connection) -> bool:
    recorded = defaultdict(set)
    runs = {}
    for failed_id, host, holder_id in db.execute("SELECT failed_id, host, holder_id FROM failures"):
        for run_id in (failed_id, holder_id):
            if run_id not in runs:
                runs[run_id] = _find(db, run_id)
        failed, holder = runs[failed_id], runs[holder_id]
        if (
            failed.status not in ("failed", "replaced")
            or failed.failure is None
            or host not in failed.hosts
            or holder.status not in (*OPEN, "running")
            or host not in holder.hosts
        ):
            return False
        recorded[holder_id, failed_id].add(host)
    failed_runs = map(_run, db.execute("SELECT * FROM runs WHERE status = 'failed'"))
    return all(set(run.hosts) == recorded[run.id, run.failure_origin or run.id] for run in failed_runs)


def _save_plan(db: sqlite3.Connection, commit: str, rewrite: str | None) -> None:
    db.execute(
        "UPDATE state SET planned = ?, rewrite = ?, problem_commit = NULL, problem_text = NULL",
        (commit, rewrite),
    )


def _undeployed_bases(db: sqlite3.Connection) -> dict[str, str]:
    return dict(
        db.execute(
            """SELECT host.value, runs.base FROM runs, json_each(runs.hosts) AS host
               WHERE runs.status IN ('waiting', 'ready', 'running', 'failed', 'skipped')
               AND NOT EXISTS (SELECT 1 FROM deployed WHERE deployed.host = host.value)
               ORDER BY runs.id"""
        )
    )


def _skipped_runs(db: sqlite3.Connection) -> dict[str, QueuedRun]:
    rows = db.execute(
        """SELECT host.value AS host, max(runs.id) AS id, runs.status
           FROM runs, json_each(runs.hosts) AS host
           WHERE runs.status != 'replaced' GROUP BY host.value"""
    )
    return {row["host"]: _find(db, row["id"]) for row in rows if row["status"] == "skipped"}


class Queue:
    def __init__(self, path: str | Path, *, create: bool = True, clock: Callable[[], float] = time.time):
        self.path = Path(path).absolute()
        self._clock = clock
        self._service_owner: tuple[int, int] | None = None
        try:
            self.path.lstat()
        except FileNotFoundError:
            if not create:
                raise QueueError(f"There's no queue at {self.path}. `novare serve` creates it.") from None
            self._create()
        except OSError as err:
            raise QueueError(f"Can't read the queue at {self.path}.") from err
        try:
            self.path.chmod(0o600)
        except OSError as err:
            raise QueueError(f"Can't protect the queue at {self.path}.") from err
        with _connect(self.path) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
            if (
                not {"state", "merges", "deployed", "runs", "failures", "sent"} <= tables
                or db.execute("SELECT id FROM state WHERE id = 1").fetchone() is None
                or db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or db.execute("PRAGMA foreign_key_check").fetchone() is not None
                or not _valid_failures(db)
            ):
                raise QueueError(f"The queue at {self.path} is damaged.")

    @contextmanager
    def service(self) -> Iterator[int]:
        """Hold the service lock. Pass the descriptor to the playbook with pass_fds."""
        lock = self.path.with_name(f"{self.path.name}.lock")
        try:
            fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError as err:
            raise QueueError(f"Can't open the service lock at {lock}.") from err
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as err:
                raise QueueError("Another service holds the queue lock.") from err
            except OSError as err:
                raise QueueError(f"Can't take the service lock at {lock}.") from err
            self._service_owner = os.getpid(), get_ident()
            try:
                yield fd
            finally:
                self._service_owner = None
        finally:
            # A surviving playbook can still hold this open file description.
            os.close(fd)

    def _require_service(self) -> None:
        if self._service_owner != (os.getpid(), get_ident()):
            raise QueueError("This change needs the queue's service lock.")

    def _create(self) -> None:
        # Publish a complete file so an empty existing file always counts as damaged.
        try:
            with NamedTemporaryFile(dir=self.path.parent, delete_on_close=False) as file:
                with _connect(Path(file.name), write=True, creating=True) as db:
                    db.executescript(SCHEMA)
                    db.execute(f"PRAGMA user_version = {VERSION}")
                with suppress(FileExistsError):
                    os.link(file.name, self.path)
        except (OSError, QueueError) as err:
            raise QueueError(f"Can't create the queue at {self.path}.") from err

    def set_first_commit(
        self, commit: str, hosts: Iterable[str], *, revision: int | None = None, rewrite: str | None = None
    ) -> bool:
        with _connect(self.path, write=True) as db:
            planned, current = db.execute("SELECT planned, revision FROM state").fetchone()
            if planned == commit or (revision is not None and revision != current):
                return False
            if planned is not None:
                raise QueueError("The queue already has a planned commit.")
            db.executemany(DEPLOYED, ((host, commit) for host in hosts))
            _save_plan(db, commit, rewrite)
            return True

    def add_merge(
        self,
        commit: str,
        runs: Iterable[PlannedRun],
        *,
        notes: Iterable[UntiedChange] = (),
        critical_hosts: Collection[str] = (),
        unchanged_hosts: Iterable[str] = (),
        missing_playbooks: Collection[str] = (),
        revision: int | None = None,
        rewrite: str | None = None,
    ) -> bool:
        """Save a new branch tip and replace the runs for the affected hosts."""
        self._require_service()
        with _connect(self.path, write=True) as db:
            planned, current = db.execute("SELECT planned, revision FROM state").fetchone()
            if planned == commit or (revision is not None and revision != current):
                return False
            if db.execute("SELECT 1 FROM runs WHERE status = 'running'").fetchone():
                raise QueueError("Can't add a merge while a run is in progress.")

            runs = tuple(runs)
            incoming = set()
            for item in runs:
                hosts = item.run.hosts
                if not hosts or len(set(hosts)) != len(hosts) or incoming.intersection(hosts):
                    raise QueueError("Each run needs at least one host. A host can be in only one run.")
                if item.run.policy not in ("auto", "ask"):
                    raise QueueError("A run's policy must be auto or ask.")
                incoming.update(hosts)

            now = self._clock()
            packed_notes = json.dumps(list(map(asdict, notes)))
            merge_id = db.execute(
                "INSERT INTO merges (commit_id, created_at, notes) VALUES (?, ?, ?)",
                (commit, now, packed_notes),
            ).lastrowid
            failures = defaultdict(set)
            for host, failed_id in db.execute("SELECT host, failed_id FROM failures"):
                failures[host].add(failed_id)
            unchanged = set(unchanged_hosts) - incoming - failures.keys()
            replaced = {}
            for row in _open(db):
                old = _run(row)
                # Removing a host or its playbook must not end the stop from its critical failure.
                still_critical = set(critical_hosts) | set(old.critical_hosts).intersection(missing_playbooks)
                overlap = (incoming | unchanged).intersection(old.hosts)
                if not overlap:
                    critical = tuple(host for host in old.hosts if host in still_critical)
                    if critical != old.critical_hosts:
                        db.execute(
                            "UPDATE runs SET critical_hosts = ? WHERE id = ?", (json.dumps(critical), old.id)
                        )
                    continue
                replaced.update(dict.fromkeys(overlap, old))
                db.execute(
                    "UPDATE runs SET status = 'replaced', ended_at = coalesce(ended_at, ?) WHERE id = ?",
                    (now, old.id),
                )
                rest = tuple(host for host in old.hosts if host not in overlap)
                if rest:
                    critical = tuple(host for host in rest if host in still_critical)
                    remainder = replace(old, hosts=rest, critical_hosts=critical)
                    if old.status == "failed":
                        remainder = replace(remainder, failure_origin=old.failure_origin or old.id)
                    links = set().union(*(failures[host] for host in rest))
                    kept = _save(db, _follow(db, remainder, links), row["position"] or old.id)
                    _move_failures(db, old.id, kept)

            for item in runs:
                run = item.run
                links = set().union(*(failures[host] for host in run.hosts))
                planned = QueuedRun(
                    playbook=run.playbook,
                    hosts=run.hosts,
                    policy=run.policy,
                    reasons=run.reasons,
                    steps=run.steps,
                    id=0,
                    commit=commit,
                    merge_id=merge_id,
                    base=item.base,
                    paths=item.paths,
                    critical_hosts=tuple(host for host in run.hosts if host in critical_hosts),
                    status="waiting" if run.policy == "ask" else "ready",
                    created_at=now,
                )
                saved = _save(db, _follow(db, planned, links))
                for old_id in {replaced[host].id for host in run.hosts if host in replaced}:
                    _move_failures(db, old_id, saved)

            db.executemany(DEPLOYED, ((host, commit) for host in unchanged))
            db.execute("UPDATE failures SET missing_playbook = 0 WHERE missing_playbook")
            db.executemany(
                "UPDATE failures SET missing_playbook = 1 WHERE host = ?",
                ((host,) for host in missing_playbooks),
            )
            _save_plan(db, commit, rewrite)
            return True

    def approve(self, run_id: int, commit: str, who: str) -> QueuedRun:
        with _connect(self.path, write=True) as db:
            run = _find(db, run_id, "waiting")
            if run.commit != commit:
                raise QueueError(f"Run #{run_id} is for a different commit.")
            db.execute(
                "UPDATE runs SET status = 'ready', approved_by = ?, approved_at = ? WHERE id = ?",
                (who, self._clock(), run_id),
            )
            return _find(db, run_id)

    def start_next(self) -> QueuedRun | None:
        self._require_service()
        with _connect(self.path, write=True) as db:
            if (
                db.execute("SELECT paused FROM state").fetchone()[0]
                or db.execute("SELECT 1 FROM runs WHERE status = 'running'").fetchone()
            ):
                return None
            ready = (_run(row) for row in _open(db) if row["status"] == "ready")
            for item in _blockers(db, ready):
                if item.blocking_reason is None:
                    run = item.run
                    db.execute(
                        "UPDATE runs SET status = 'running', started_at = ?, log_file = ? WHERE id = ?",
                        (self._clock(), f"{run.id}.log", run.id),
                    )
                    return _find(db, run.id)
            return None

    def finish(
        self, run_id: int, exit_code: int | None, *, failure: str | None = None, log_file: str | None = None
    ) -> QueuedRun:
        self._require_service()
        with _connect(self.path, write=True) as db:
            run = _find(db, run_id, "running")
            if exit_code == 0:
                db.executemany(DEPLOYED, ((host, run.commit) for host in run.hosts))
                db.execute("DELETE FROM failures WHERE holder_id = ?", (run_id,))
            else:
                failure = failure or f"The playbook exited with code {exit_code}."
            return self._finish(db, run, exit_code, failure, log_file)

    def _finish(
        self,
        db: sqlite3.Connection,
        run: QueuedRun,
        exit_code: int | None,
        failure: str | None,
        log_file: str | None = None,
    ) -> QueuedRun:
        status = "done" if exit_code == 0 else "failed"
        if status == "failed":
            db.executemany(
                "INSERT INTO failures (failed_id, host, holder_id) VALUES (?, ?, ?)",
                ((run.id, host, run.id) for host in run.hosts),
            )
        db.execute(
            """UPDATE runs SET status = ?, ended_at = ?, exit_code = ?, failure = ?,
               log_file = coalesce(?, log_file) WHERE id = ?""",
            (status, self._clock(), exit_code, failure if status == "failed" else None, log_file, run.id),
        )
        return _find(db, run.id)

    def recover(self) -> QueuedRun | None:
        """Fail a run that was interrupted, and queue it again if this was its first interruption."""
        self._require_service()
        with _connect(self.path, write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE status = 'running'").fetchone()
            if row is None:
                return None
            run = self._finish(db, _run(row), None, INTERRUPTED)
            previous = _find(db, run.follows) if run.follows is not None else None
            if previous is None or (previous.commit, previous.failure) != (run.commit, INTERRUPTED):
                self._retry(db, run)
            return run

    def retry(self, run_id: int) -> QueuedRun:
        with _connect(self.path, write=True) as db:
            run = _find(db, run_id, "failed")
            if db.execute(
                "SELECT 1 FROM failures WHERE holder_id = ? AND missing_playbook", (run_id,)
            ).fetchone():
                raise QueueError(MISSING_PLAYBOOK)
            return self._retry(db, run)

    def _retry(self, db: sqlite3.Connection, run: QueuedRun) -> QueuedRun:
        db.execute("UPDATE runs SET status = 'replaced' WHERE id = ?", (run.id,))
        retry = _save(
            db,
            replace(
                run,
                status="ready",
                created_at=self._clock(),
                follows=run.id,
                approved_by=None,
                approved_at=None,
                started_at=None,
                ended_at=None,
                exit_code=None,
                failure=None,
                failure_origin=None,
                log_file=None,
            ),
        )
        _move_failures(db, run.id, retry)
        return retry

    def skip(self, run_id: int) -> QueuedRun:
        with _connect(self.path, write=True) as db:
            _find(db, run_id, *OPEN)
            db.execute(
                "UPDATE runs SET status = 'skipped', ended_at = coalesce(ended_at, ?) WHERE id = ?",
                (self._clock(), run_id),
            )
            db.execute("DELETE FROM failures WHERE holder_id = ?", (run_id,))
            return _find(db, run_id)

    def set_paused(self, paused: bool) -> None:
        with _connect(self.path, write=True) as db:
            db.execute("UPDATE state SET paused = ?", (paused,))

    def paused(self) -> bool:
        with _connect(self.path) as db:
            return bool(db.execute("SELECT paused FROM state").fetchone()[0])

    def planned_commit(self) -> str | None:
        with _connect(self.path) as db:
            return db.execute("SELECT planned FROM state").fetchone()[0]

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

    def problem(self) -> PlanningProblem | None:
        with _connect(self.path) as db:
            commit, text = db.execute("SELECT problem_commit, problem_text FROM state").fetchone()
            return PlanningProblem(commit, text) if commit is not None else None

    def snapshot(self) -> Snapshot:
        """Read it all at once, so a run that starts meanwhile is never missed or listed twice."""
        with _connect(self.path) as db:
            paused, commit, text = db.execute(
                "SELECT paused, problem_commit, problem_text FROM state"
            ).fetchone()
            row = db.execute("SELECT * FROM runs WHERE status = 'running'").fetchone()
            return Snapshot(
                bool(paused),
                PlanningProblem(commit, text) if commit is not None else None,
                _run(row) if row is not None else None,
                tuple(_blockers(db, map(_run, _open(db)))),
            )

    def deployed_commits(self) -> dict[str, str]:
        with _connect(self.path) as db:
            return dict(db.execute("SELECT host, commit_id FROM deployed").fetchall())

    def undeployed_bases(self) -> dict[str, str]:
        """Keep the starting commit of a new host's pending or skipped change."""
        with _connect(self.path) as db:
            return _undeployed_bases(db)

    def skipped_runs(self) -> dict[str, QueuedRun]:
        """The skipped run of each host whose newest change was skipped."""
        with _connect(self.path) as db:
            return _skipped_runs(db)

    def planning_state(self) -> PlanningState | None:
        """Read the whole planning input in one transaction while the service is idle."""
        with _connect(self.path) as db:
            if db.execute("SELECT 1 FROM runs WHERE status = 'running'").fetchone():
                return None
            revision, planned, rewrite, commit, text = db.execute(
                "SELECT revision, planned, rewrite, problem_commit, problem_text FROM state"
            ).fetchone()
            return PlanningState(
                revision,
                planned,
                rewrite,
                PlanningProblem(commit, text) if commit is not None else None,
                dict(db.execute("SELECT host, commit_id FROM deployed")),
                _undeployed_bases(db),
                tuple(_blockers(db, map(_run, _open(db)))),
                _skipped_runs(db),
            )

    def get_run(self, run_id: int) -> QueuedRun | None:
        with _connect(self.path) as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return _run(row) if row is not None else None

    def unsent(self) -> tuple[QueuedRun, ...]:
        """Each run that waits for approval or failed lately, and hasn't had that message."""
        with _connect(self.path) as db:
            rows = db.execute(
                """SELECT * FROM runs
                   WHERE (status = 'waiting'
                          OR (status IN ('failed', 'replaced') AND failure IS NOT NULL
                              AND failure_origin IS NULL AND ended_at >= ?))
                   AND NOT EXISTS (SELECT 1 FROM sent WHERE run_id = runs.id AND sent.kind =
                       CASE WHEN runs.status = 'waiting' THEN 'approval' ELSE 'failure' END)
                   ORDER BY id""",
                (self._clock() - NEWS_FOR,),
            )
            return tuple(map(_run, rows))

    def mark_sent(self, run_id: int, kind: str) -> None:
        with _connect(self.path, write=True) as db:
            db.execute("INSERT OR IGNORE INTO sent VALUES (?, ?)", (run_id, kind))

    def find_run(self, run_id: int) -> QueuedRun:
        with _connect(self.path) as db:
            return _find(db, run_id)

    def get_merge(self, commit: str | int) -> Merge | None:
        """Get a merge by ID, or the latest one for a commit."""
        with _connect(self.path) as db:
            column = "id" if isinstance(commit, int) else "commit_id"
            row = db.execute(
                f"SELECT * FROM merges WHERE {column} = ? ORDER BY id DESC LIMIT 1", (commit,)
            ).fetchone()
            if row is None:
                return None
            try:
                notes = tuple(UntiedChange(**note) for note in json.loads(row["notes"]))
                return Merge(row["id"], row["commit_id"], row["created_at"], notes)
            except (ValueError, TypeError) as err:
                raise QueueError("Can't read a merge in the queue.") from err

    def open_runs(self) -> tuple[OpenRun, ...]:
        with _connect(self.path) as db:
            return tuple(_blockers(db, map(_run, _open(db))))

    def history(self, limit: int = 20) -> tuple[QueuedRun, ...]:
        if limit < 0:
            raise QueueError("The history limit must be zero or more.")
        with _connect(self.path) as db:
            return tuple(map(_run, db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))))

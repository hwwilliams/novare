"""Stores deploy runs and decides which one can start."""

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

from novare.changes import UntiedChange
from novare.plan import Run
from novare.versions import VersionStep

VERSION = 1
OPEN = ("waiting", "ready", "failed")
SCHEMA = """
CREATE TABLE state (
    id INTEGER PRIMARY KEY CHECK (id = 1), planned TEXT, paused INTEGER NOT NULL DEFAULT 0
);
INSERT INTO state (id) VALUES (1);
CREATE TABLE merges (commit_id TEXT PRIMARY KEY, created_at REAL NOT NULL, notes TEXT NOT NULL);
CREATE TABLE deployed (host TEXT PRIMARY KEY, commit_id TEXT NOT NULL);
CREATE TABLE runs (
    id INTEGER PRIMARY KEY, position INTEGER, commit_id TEXT NOT NULL REFERENCES merges,
    base TEXT NOT NULL, playbook TEXT NOT NULL, hosts TEXT NOT NULL, critical_hosts TEXT NOT NULL,
    policy TEXT NOT NULL CHECK (policy IN ('auto', 'ask')),
    reasons TEXT NOT NULL, steps TEXT NOT NULL, paths TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('waiting', 'ready', 'running', 'done', 'failed', 'skipped', 'replaced')),
    follows INTEGER REFERENCES runs, approved_by TEXT, approved_at REAL,
    created_at REAL NOT NULL, started_at REAL, ended_at REAL, exit_code INTEGER, failure TEXT, log_file TEXT
);
CREATE UNIQUE INDEX one_running ON runs (status) WHERE status = 'running';
CREATE INDEX run_status ON runs (status, id);
CREATE TABLE failures (
    failed_id INTEGER NOT NULL REFERENCES runs, host TEXT NOT NULL,
    holder_id INTEGER NOT NULL REFERENCES runs,
    PRIMARY KEY (failed_id, host)
);
CREATE INDEX failure_holder ON failures (holder_id);
"""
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
    exit_code: int | None = None
    failure: str | None = None
    log_file: str | None = None

    @property
    def critical(self) -> bool:
        return bool(self.critical_hosts)


@dataclass(frozen=True)
class OpenRun:
    run: QueuedRun
    blocking_reason: str | None


@dataclass(frozen=True)
class Merge:
    commit: str
    created_at: float
    notes: tuple[UntiedChange, ...]


@contextmanager
def _connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=5, autocommit=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.execute("COMMIT")
    except sqlite3.Error as err:
        raise QueueError(f"Can't read or write the queue at {path}.") from err


def _run(row: sqlite3.Row) -> QueuedRun:
    fields = dict(row)
    del fields["position"]
    fields["commit"] = fields.pop("commit_id")
    try:
        for name in ("hosts", "critical_hosts", "reasons", "paths"):
            items = json.loads(fields[name])
            if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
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
    for name in ("hosts", "critical_hosts", "reasons", "steps", "paths"):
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
    for failed_id, holder_id in db.execute("SELECT DISTINCT failed_id, holder_id FROM failures"):
        held[failed_id].add(holder_id)
    sources = set(held).union(*held.values())
    stored = {run_id: _find(db, run_id) for run_id in sources}
    failures = sorted(held.items(), reverse=True)
    for run in runs:
        reason = None
        for failed_id, holders in failures:
            if run.id in holders:
                continue
            failed = stored[failed_id]
            if failed.critical or set(failed.hosts).intersection(run.hosts) or _shares_change(failed, run):
                if failed_id in holders:
                    reason = f"Run #{failed_id} has an open failure."
                else:
                    reason = f"Run #{min(holders)} still has an open failure from run #{failed_id}."
                break
            for holder_id in sorted(holders):
                if holder_id != failed_id and _shares_change(stored[holder_id], run):
                    reason = f"Run #{holder_id} is handling the failure in run #{failed_id}."
                    break
            if reason:
                break
        yield OpenRun(run, reason)


def _shares_change(left: QueuedRun, right: QueuedRun) -> bool:
    return left.commit == right.commit and bool(set(left.paths).intersection(right.paths))


def _move_failures(db: sqlite3.Connection, old_id: int, run: QueuedRun) -> None:
    db.executemany(
        "UPDATE failures SET holder_id = ? WHERE holder_id = ? AND host = ?",
        ((run.id, old_id, host) for host in run.hosts),
    )


class Queue:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path).absolute()
        self._clock = clock
        try:
            self.path.lstat()
        except FileNotFoundError:
            self._create()
        except OSError as err:
            raise QueueError(f"Can't read the queue at {self.path}.") from err
        with _connect(self.path) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise QueueError(f"The queue at {self.path} needs a newer Novare.")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
            if (
                version != VERSION
                or not {"state", "merges", "deployed", "runs", "failures"} <= tables
                or db.execute("SELECT id FROM state WHERE id = 1").fetchone() is None
                or db.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or db.execute("PRAGMA foreign_key_check").fetchone() is not None
            ):
                raise QueueError(f"The queue at {self.path} is damaged.")

    def _create(self) -> None:
        # Publish a complete file so an empty existing file always counts as damaged.
        try:
            with NamedTemporaryFile(dir=self.path.parent, delete_on_close=False) as file:
                with _connect(Path(file.name), write=True) as db:
                    db.executescript(SCHEMA)
                    db.execute(f"PRAGMA user_version = {VERSION}")
                with suppress(FileExistsError):
                    os.link(file.name, self.path)
        except (OSError, QueueError) as err:
            raise QueueError(f"Can't create the queue at {self.path}.") from err

    def set_first_commit(self, commit: str, hosts: Iterable[str]) -> None:
        with _connect(self.path, write=True) as db:
            planned = db.execute("SELECT planned FROM state").fetchone()[0]
            if planned == commit:
                return
            if planned is not None:
                raise QueueError("The queue already has a planned commit.")
            db.executemany(DEPLOYED, ((host, commit) for host in hosts))
            db.execute("UPDATE state SET planned = ?", (commit,))

    def add_merge(
        self,
        commit: str,
        runs: Iterable[PlannedRun],
        *,
        notes: Iterable[UntiedChange] = (),
        critical_hosts: Collection[str] = (),
        unchanged_hosts: Iterable[str] = (),
    ) -> bool:
        """Save a merge once. Unchanged hosts have no change since their deployed commit."""
        with _connect(self.path, write=True) as db:
            if db.execute("SELECT 1 FROM merges WHERE commit_id = ?", (commit,)).fetchone():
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
            db.execute("INSERT INTO merges VALUES (?, ?, ?)", (commit, now, packed_notes))
            old_hosts, replaced = set(), {}
            for row in _open(db):
                old = _run(row)
                old_hosts.update(old.hosts)
                overlap = incoming.intersection(old.hosts)
                if not overlap:
                    continue
                replaced.update(dict.fromkeys(overlap, old))
                db.execute(
                    "UPDATE runs SET status = 'replaced', ended_at = coalesce(ended_at, ?) WHERE id = ?",
                    (now, old.id),
                )
                rest = tuple(host for host in old.hosts if host not in overlap)
                if rest:
                    critical = tuple(host for host in old.critical_hosts if host in rest)
                    remainder = replace(old, hosts=rest, critical_hosts=critical)
                    kept = _save(db, remainder, row["position"] or old.id)
                    _move_failures(db, old.id, kept)

            # Keep each failure's original scope until every affected host is done or skipped.
            failures = defaultdict(set)
            for host, failed_id in db.execute("SELECT host, failed_id FROM failures"):
                failures[host].add(failed_id)
            busy_hosts = old_hosts | incoming
            for item in runs:
                run = item.run
                old_runs = {replaced[host] for host in run.hosts if host in replaced}
                links = set().union(*(failures[host] for host in run.hosts))
                critical = [failed_id for failed_id in sorted(links) if _find(db, failed_id).critical]
                reasons = run.reasons + tuple(
                    f"Critical failure in run #{failed_id} needs approval." for failed_id in critical
                )
                follows = max(links | {old.id for old in old_runs if old.status == "failed"}, default=None)
                saved = _save(
                    db,
                    QueuedRun(
                        playbook=run.playbook,
                        hosts=run.hosts,
                        policy=run.policy,
                        reasons=reasons,
                        steps=run.steps,
                        id=0,
                        commit=commit,
                        base=item.base,
                        paths=item.paths,
                        critical_hosts=tuple(host for host in run.hosts if host in critical_hosts),
                        status="waiting" if critical or run.policy == "ask" else "ready",
                        created_at=now,
                        follows=follows,
                    ),
                )
                for old in old_runs:
                    _move_failures(db, old.id, saved)

            db.executemany(DEPLOYED, ((host, commit) for host in unchanged_hosts if host not in busy_hosts))
            db.execute("UPDATE state SET planned = ?", (commit,))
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
        self, run_id: int, exit_code: int, *, failure: str | None = None, log_file: str | None = None
    ) -> QueuedRun:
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
                "INSERT INTO failures VALUES (?, ?, ?)", ((run.id, host, run.id) for host in run.hosts)
            )
        db.execute(
            """UPDATE runs SET status = ?, ended_at = ?, exit_code = ?, failure = ?,
               log_file = coalesce(?, log_file) WHERE id = ?""",
            (status, self._clock(), exit_code, failure if status == "failed" else None, log_file, run.id),
        )
        return _find(db, run.id)

    def recover(self) -> QueuedRun | None:
        with _connect(self.path, write=True) as db:
            row = db.execute("SELECT * FROM runs WHERE status = 'running'").fetchone()
            if row is not None:
                return self._finish(db, _run(row), None, "Novare stopped during this run.")
            return None

    def retry(self, run_id: int) -> QueuedRun:
        with _connect(self.path, write=True) as db:
            run = _find(db, run_id, "failed")
            db.execute("UPDATE runs SET status = 'replaced' WHERE id = ?", (run_id,))
            retry = _save(
                db,
                replace(
                    run,
                    status="ready",
                    created_at=self._clock(),
                    follows=run_id,
                    approved_by=None,
                    approved_at=None,
                    started_at=None,
                    ended_at=None,
                    exit_code=None,
                    failure=None,
                    log_file=None,
                ),
            )
            _move_failures(db, run_id, retry)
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

    def deployed_commits(self) -> dict[str, str]:
        with _connect(self.path) as db:
            return dict(db.execute("SELECT host, commit_id FROM deployed").fetchall())

    def get_run(self, run_id: int) -> QueuedRun | None:
        with _connect(self.path) as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return _run(row) if row is not None else None

    def get_merge(self, commit: str) -> Merge | None:
        with _connect(self.path) as db:
            row = db.execute("SELECT * FROM merges WHERE commit_id = ?", (commit,)).fetchone()
            if row is None:
                return None
            try:
                notes = tuple(UntiedChange(**note) for note in json.loads(row["notes"]))
                return Merge(commit, row["created_at"], notes)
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

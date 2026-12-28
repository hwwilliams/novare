import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import count
from threading import Barrier

import pytest

from novare.changes import UntiedChange
from novare.plan import Run
from novare.queue import PlannedRun, Queue, QueueError
from novare.versions import VersionStep

APP, WEB, DNS, API = ("app.example.com", "web.example.com", "dns.example.com", "api.example.com")
SHARED = "roles/base/tasks/main.yml"


def plan(*hosts, policy="auto", playbook="playbooks/app.yml", paths=(SHARED,), steps=()):
    reasons = ("The host's policy is ask.",) if policy == "ask" else ()
    return PlannedRun(Run(playbook, hosts, policy, reasons, steps), "base", paths)


@pytest.fixture
def queue(tmp_path):
    return Queue(tmp_path / "queue.db", clock=count(100).__next__)


def test_replacement_keeps_the_rest_and_its_approval(queue):
    queue.add_merge("first", [plan(APP, WEB, policy="ask"), plan(DNS)])
    original = queue.history()[-1]
    assert original.status == "waiting"
    with pytest.raises(QueueError, match="different commit"):
        queue.approve(original.id, "other", "operator")
    approved = queue.approve(original.id, "first", "operator")
    assert (approved.status, approved.approved_by, approved.approved_at) == ("ready", "operator", 101)
    queue.add_merge("second", [plan(APP, policy="ask", playbook="playbooks/new.yml")])
    rest, other, new = (item.run for item in queue.open_runs())
    assert (rest.hosts, rest.commit, rest.created_at) == ((WEB,), "first", original.created_at)
    assert (rest.approved_by, rest.approved_at) == (approved.approved_by, approved.approved_at)
    assert (new.hosts, new.playbook, new.status, new.approved_by) == (
        (APP,),
        "playbooks/new.yml",
        "waiting",
        None,
    )
    assert other.hosts == (DNS,)
    assert queue.get_run(original.id).status == "replaced"
    with pytest.raises(QueueError, match="must be waiting"):
        queue.approve(original.id, "first", "operator")
    assert queue.start_next().id == rest.id


def test_pause_and_only_one_start_across_connections(queue):
    queue.add_merge("first", [plan(APP), plan(WEB)])
    queue.set_paused(True)
    assert Queue(queue.path).paused()
    assert queue.start_next() is None
    queue.set_paused(False)
    gate = Barrier(2)

    def start():
        connection = Queue(queue.path)
        gate.wait(timeout=5)
        run = connection.start_next()
        return run.hosts if run else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start(), range(2)))
    assert results.count(None) == 1
    assert (APP,) in results
    assert queue.start_next() is None


def test_shared_failure_stays_open_through_a_failing_fix(queue):
    queue.add_merge("first", [plan(APP), plan(WEB), plan(DNS, paths=("inventory/hosts.yml",))])
    first = queue.start_next()
    failed = queue.finish(first.id, 1, failure="The playbook failed.")
    assert (failed.status, failed.exit_code, failed.failure) == ("failed", 1, "The playbook failed.")
    assert queue.open_runs()[1].blocking_reason == f"Run #{first.id} has an open failure."
    unrelated = queue.start_next()
    assert unrelated.hosts == (DNS,)
    queue.finish(unrelated.id, 0)
    assert queue.start_next() is None

    queue.add_merge("fix", [plan(APP, paths=("playbooks/app.yml",)), plan(API, paths=("playbooks/app.yml",))])
    fix = queue.start_next()
    assert (fix.hosts, fix.follows, fix.status) == ((APP,), first.id, "running")
    api = next(item for item in queue.open_runs() if item.run.hosts == (API,))
    assert f"#{fix.id}" in api.blocking_reason
    queue.finish(fix.id, 2)
    assert queue.start_next() is None
    web = next(item for item in queue.open_runs() if item.run.hosts == (WEB,))
    assert f"#{fix.id}" in web.blocking_reason

    queue.add_merge("repair", [plan(APP, paths=("roles/app/tasks/main.yml",))])
    repair = queue.start_next()
    assert repair.follows == fix.id
    queue.finish(repair.id, 0)
    assert queue.start_next().hosts == (WEB,)


def test_critical_failure_holds_until_every_host_finishes_or_is_skipped(queue):
    queue.set_first_commit("base", (APP, WEB, DNS))
    queue.add_merge("first", [plan(APP, WEB), plan(DNS, paths=("playbooks/dns.yml",))], critical_hosts=(APP,))
    first = queue.start_next()
    assert first.critical
    queue.finish(first.id, 1)
    assert queue.start_next() is None
    queue.add_merge("fix", [plan(APP, paths=("playbooks/app.yml",))])
    rest, other, fix = queue.open_runs()
    assert (rest.run.hosts, rest.run.status, rest.run.critical) == ((WEB,), "failed", False)
    assert (fix.run.status, fix.run.follows, fix.blocking_reason) == ("waiting", first.id, None)
    assert "Critical failure" in fix.run.reasons[-1]
    assert f"#{first.id}" in other.blocking_reason
    queue.approve(fix.run.id, "fix", "operator")
    queue.finish(queue.start_next().id, 0)
    assert queue.start_next() is None
    queue.skip(rest.run.id)
    assert queue.deployed_commits() == {APP: "fix", WEB: "base", DNS: "base"}
    assert queue.start_next().hosts == (DNS,)


def test_one_run_can_repair_two_failures(queue):
    queue.add_merge("first", [plan(APP), plan(WEB, paths=("playbooks/web.yml",))])
    first = queue.finish(queue.start_next().id, 1)
    second = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP, WEB)])
    fix = queue.start_next()
    assert (fix.hosts, fix.follows) == ((APP, WEB), second.id)
    assert queue.get_run(first.id).status == "replaced"
    queue.finish(fix.id, 0)
    assert queue.deployed_commits() == {APP: "fix", WEB: "fix"}


def test_retry_and_skip(queue):
    queue.add_merge("first", [plan(APP, policy="ask"), plan(DNS), plan(WEB, policy="ask")])
    waiting, ready, other = (item.run for item in queue.open_runs())
    with pytest.raises(QueueError, match="must be failed"):
        queue.retry(waiting.id)
    queue.approve(waiting.id, "first", "operator")
    queue.finish(queue.start_next().id, 1)
    retry = queue.retry(waiting.id)
    assert (retry.status, retry.commit, retry.hosts, retry.follows, retry.approved_at) == (
        "ready",
        "first",
        (APP,),
        waiting.id,
        None,
    )
    assert queue.get_run(waiting.id).status == "replaced"
    assert queue.skip(retry.id).status == "skipped"
    assert queue.skip(other.id).status == "skipped"
    assert queue.start_next().id == ready.id
    with pytest.raises(QueueError, match="is running"):
        queue.skip(ready.id)
    assert queue.deployed_commits() == {}


def test_finish_records_deployed_commit_and_run_details(queue):
    step = VersionStep("app_version", "1.0", "2.0", ("major version",))
    queue.add_merge("first", [plan(APP, WEB, steps=(step,))])
    run = queue.start_next()
    assert (run.base, run.paths, run.steps, run.started_at, run.log_file) == (
        "base",
        (SHARED,),
        (step,),
        101,
        f"{run.id}.log",
    )
    with pytest.raises(QueueError, match="doesn't exist"):
        queue.finish(run.id + 1, 0)
    finished = queue.finish(run.id, 0, log_file="example.log")
    assert (finished.status, finished.exit_code, finished.ended_at, finished.log_file) == (
        "done",
        0,
        102,
        "example.log",
    )
    assert queue.deployed_commits() == {APP: "first", WEB: "first"}
    with pytest.raises(QueueError, match="must be running"):
        queue.finish(run.id, 1)


def test_recover_after_service_stops(queue):
    queue.add_merge("first", [plan(APP), plan(WEB)])
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys; from novare.queue import Queue; "
            "run = Queue(sys.argv[1]).start_next(); os._exit(1 if run else 2)",
            str(queue.path),
        ],
        check=False,
    )
    assert result.returncode == 1
    reopened = Queue(queue.path)
    assert reopened.start_next() is None
    failed = reopened.recover()
    assert (failed.status, failed.failure, failed.exit_code, failed.log_file) == (
        "failed",
        "Novare stopped during this run.",
        None,
        f"{failed.id}.log",
    )
    assert reopened.recover() is None
    assert reopened.start_next() is None


def test_merge_is_saved_once_and_waits_for_a_running_playbook(queue):
    notes = (UntiedChange("README.md", "This file needs no deploy."),)
    assert queue.add_merge("first", [plan(APP, policy="ask")], notes=notes)
    waiting = queue.history(1)[0]
    queue.approve(waiting.id, "first", "operator")
    queue.start_next()
    assert not queue.add_merge("first", [plan(WEB)])
    with pytest.raises(QueueError, match="while a run is in progress"):
        queue.add_merge("second", [plan(APP)])
    assert queue.get_merge("second") is None
    assert queue.planned_commit() == "first"
    assert queue.get_merge("first").notes == notes


def test_merge_rolls_back_if_it_stops_partway(queue):
    queue.add_merge("first", [plan(APP, WEB)])
    original = queue.history()[0]

    def interrupted():
        yield DNS
        raise RuntimeError("Stopped")

    with pytest.raises(RuntimeError, match="Stopped"):
        queue.add_merge("second", [plan(APP)], unchanged_hosts=interrupted())
    reopened = Queue(queue.path)
    assert reopened.history() == (original,)
    assert reopened.get_merge("second") is None
    assert reopened.deployed_commits() == {}
    assert reopened.planned_commit() == "first"
    with pytest.raises(QueueError, match="only one run"):
        queue.add_merge("second", [plan(APP), plan(APP)])


def test_private_file_and_unreadable_or_newer_file(queue, tmp_path):
    assert queue.path.stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(queue.path)) as db:
        db.execute("PRAGMA user_version = 999")
    with pytest.raises(QueueError, match="newer Novare"):
        Queue(queue.path)
    for contents in (b"", b"broken"):
        other = tmp_path / "other.db"
        other.write_bytes(contents)
        with pytest.raises(QueueError, match="queue"):
            Queue(other)
        assert other.read_bytes() == contents
    with pytest.raises(QueueError, match="queue"):
        Queue(tmp_path / "missing" / "queue.db")


def test_first_commit_unchanged_hosts_and_history(queue):
    assert queue.planned_commit() is None
    queue.set_first_commit("base", (APP, WEB, DNS))
    queue.set_first_commit("base", (API,))
    with pytest.raises(QueueError, match="already has a planned commit"):
        queue.set_first_commit("other", ())
    queue.add_merge("first", [plan(APP, policy="ask")], unchanged_hosts=(WEB,))
    queue.add_merge("second", [plan(DNS)], unchanged_hosts=(APP, WEB, DNS))
    assert queue.planned_commit() == "second"
    assert queue.deployed_commits() == {APP: "base", WEB: "second", DNS: "base"}
    assert [run.commit for run in queue.history(2)] == ["second", "first"]
    assert queue.history(0) == ()
    assert queue.get_run(999) is None

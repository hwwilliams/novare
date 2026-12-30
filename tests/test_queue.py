import random
import re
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
    queue = Queue(tmp_path / "queue.db", clock=count(100).__next__)
    queue.set_paused(False)
    with queue.service():
        yield queue


def test_replacement_keeps_the_rest_and_its_approval(queue):
    queue.add_merge("first", [plan(APP, WEB, policy="ask"), plan(DNS)])
    original = queue.history()[-1]
    assert original.status == "waiting"
    with pytest.raises(QueueError, match="different commit"):
        queue.approve(original.id, "other", "operator")
    approved = queue.approve(original.id, "first", "operator")
    assert (approved.status, approved.approved_by, approved.approved_at) == ("ready", "operator", 101)
    queue.add_merge("second", [plan(APP, policy="ask", playbook="playbooks/new.yml")], critical_hosts=(WEB,))
    rest, other, new = (item.run for item in queue.open_runs())
    assert (rest.hosts, rest.commit, rest.created_at) == ((WEB,), "first", original.created_at)
    assert (rest.approved_by, rest.approved_at) == (approved.approved_by, approved.approved_at)
    assert rest.critical_hosts == (WEB,)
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


def test_pause_and_only_one_start_across_connections(tmp_path):
    queue = Queue(tmp_path / "queue.db")
    with queue.service():
        queue.add_merge("first", [plan(APP), plan(WEB)])
        queue.set_paused(True)
        assert Queue(queue.path).paused()
        assert queue.start_next() is None
        queue.set_paused(False)
    gate = Barrier(2)

    def start():
        connection = Queue(queue.path)
        gate.wait(timeout=5)
        try:
            with connection.service():
                run = connection.start_next()
                return run.hosts if run else None
        except QueueError as err:
            assert str(err) == "Another service holds the queue lock."
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: start(), range(2)))
    assert results.count(None) == 1
    assert (APP,) in results
    with queue.service():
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
    assert {host: run.id for host, run in queue.skipped_runs().items()} == {APP: retry.id, WEB: other.id}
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


def test_recover_after_service_stops(tmp_path):
    queue = Queue(tmp_path / "queue.db")
    with queue.service():
        queue.set_paused(False)
        queue.add_merge("first", [plan(APP), plan(WEB)])
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys; from novare.queue import Queue\n"
            "queue = Queue(sys.argv[1])\n"
            "with queue.service():\n"
            "    run = queue.start_next()\n"
            "    os._exit(1 if run else 2)\n",
            str(queue.path),
        ],
        check=False,
        timeout=5,
    )
    assert result.returncode == 1
    reopened = Queue(queue.path)
    with reopened.service():
        assert reopened.start_next() is None
        failed = reopened.recover()
        assert (failed.status, failed.failure, failed.exit_code, failed.log_file) == (
            "failed",
            "Novare stopped during this run.",
            None,
            f"{failed.id}.log",
        )
        assert reopened.recover() is None

        retry = reopened.start_next()
        assert (retry.playbook, retry.commit, retry.follows) == (failed.playbook, "first", failed.id)
        again = reopened.recover()
        assert again.id == retry.id
        assert reopened.recover() is None
        assert reopened.start_next() is None
        assert sorted(item.run.status for item in reopened.open_runs()) == ["failed", "ready"]


def test_service_lock_outlives_the_service(tmp_path):
    queue = Queue(tmp_path / "queue.db")
    second = Queue(queue.path)
    for change in (
        queue.recover,
        queue.start_next,
        lambda: queue.finish(1, 0),
        lambda: queue.add_merge("a", []),
    ):
        with pytest.raises(QueueError, match="needs the queue's service lock"):
            change()

    with queue.service() as fd:
        queue.set_paused(False)
        queue.add_merge("first", [plan(APP), plan(WEB, policy="ask")])
        run = queue.start_next()
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            pass_fds=(fd,),
        )
    try:
        with pytest.raises(QueueError, match="Another service holds"), second.service():
            pytest.fail("The child still holds the lock")
        waiting = second.open_runs()[0].run
        assert second.approve(waiting.id, "first", "operator").status == "ready"
        assert second.get_run(run.id).status == "running"
    finally:
        child.communicate(timeout=5)
    with second.service():
        assert second.recover().id == run.id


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
    assert queue.deployed_commits() == {APP: "second", WEB: "second", DNS: "base"}
    assert queue.history(2)[1].status == "replaced"
    assert [run.commit for run in queue.history(2)] == ["second", "first"]
    assert queue.history(0) == ()
    assert queue.get_run(999) is None


def test_repairs_that_share_a_change_start_in_order(queue):
    queue.add_merge("first", [plan(APP), plan(WEB, paths=("playbooks/web.yml",))])
    queue.finish(queue.start_next().id, 1)
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(WEB), plan(APP)])
    first, second = (item.run for item in queue.open_runs())
    assert queue.start_next().id == first.id
    queue.finish(first.id, 0)
    assert queue.start_next().id == second.id


def test_critical_repair_holds_unrelated_runs(queue):
    queue.add_merge("first", [plan(APP)])
    queue.finish(queue.start_next().id, 1)
    queue.add_merge(
        "fix", [plan(WEB, paths=("playbooks/web.yml",)), plan(APP, policy="ask")], critical_hosts=(APP,)
    )
    other, repair = queue.open_runs()
    assert str(repair.run.id) in other.blocking_reason
    assert queue.start_next() is None
    queue.approve(repair.run.id, "fix", "operator")
    queue.finish(queue.start_next().id, 0)
    assert queue.start_next().id == other.run.id


def test_a_critical_repair_can_pass_an_older_repair_of_the_same_change(queue):
    queue.add_merge("first", [plan(APP), plan(WEB, paths=("playbooks/web.yml",))])
    queue.finish(queue.start_next().id, 1)
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP), plan(WEB)], critical_hosts=(WEB,))
    assert queue.start_next().hosts == (WEB,)


def test_repair_failure_must_have_its_own_failure_records(queue):
    queue.add_merge("first", [plan(APP)])
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP)])
    failed = queue.finish(queue.start_next().id, 1)
    with closing(sqlite3.connect(queue.path)) as db, db:
        db.execute("DELETE FROM failures WHERE failed_id = ?", (failed.id,))
    with pytest.raises(QueueError, match="is damaged"):
        Queue(queue.path)


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM failures",
        "UPDATE failures SET holder_id = (SELECT max(id) FROM runs)",
        "UPDATE runs SET status = 'done' WHERE status = 'failed'",
    ],
)
def test_invalid_failure_records_are_damaged(queue, damage):
    queue.add_merge("first", [plan(APP), plan(WEB)])
    queue.finish(queue.start_next().id, 1)
    with closing(sqlite3.connect(queue.path)) as db, db:
        db.execute(damage)
    with pytest.raises(QueueError, match="is damaged"):
        Queue(queue.path)


def test_version_is_checked_in_later_transactions(queue):
    with closing(sqlite3.connect(queue.path)) as db:
        db.execute("PRAGMA user_version = 999")
    with pytest.raises(QueueError, match="newer Novare"):
        queue.planned_commit()
    with pytest.raises(QueueError, match="newer Novare"):
        queue.set_paused(True)


def test_split_repair_gets_only_its_own_failure_links_and_reasons(queue):
    queue.add_merge("first", [plan(APP)], critical_hosts=(APP,))
    first = queue.finish(queue.start_next().id, 1)
    queue.add_merge("second", [plan(APP, WEB)], critical_hosts=(WEB,))
    repair = queue.open_runs()[0].run
    queue.approve(repair.id, "second", "operator")
    second = queue.finish(queue.start_next().id, 1)
    queue.add_merge("third", [plan(APP, WEB)])
    repair = queue.open_runs()[0].run
    assert repair.follows == second.id
    assert repair.critical_failures == (first.id, second.id)
    queue.add_merge("fourth", [plan(WEB)])
    app, web = queue.open_runs()
    assert app.run.follows == second.id
    assert app.run.critical_failures == (first.id, second.id)
    assert web.run.follows == second.id
    assert web.run.critical_failures == (second.id,)
    assert all(f"#{first.id}" not in reason for reason in web.run.reasons)

    queue.skip(web.run.id)
    queue.add_merge("fifth", [plan(WEB, paths=("playbooks/web.yml",))])
    assert queue.open_runs()[0].run.id == app.run.id
    Queue(queue.path)


def test_split_auto_remainder_drops_approval_for_other_hosts_failure(queue):
    queue.add_merge("first", [plan(APP)], critical_hosts=(APP,))
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP, WEB)])
    queue.add_merge("replacement", [plan(APP)])
    rest, new = queue.open_runs()
    assert (rest.run.hosts, rest.run.follows, rest.run.reasons, rest.run.status) == (
        (WEB,),
        None,
        (),
        "ready",
    )
    assert (new.run.follows, new.run.critical_failures) == (failed.id, (failed.id,))


def test_open_restores_private_permissions(queue):
    queue.path.chmod(0o666)
    Queue(queue.path)
    assert queue.path.stat().st_mode & 0o777 == 0o600


def test_return_to_an_earlier_commit_is_a_distinct_merge(queue):
    queue.set_first_commit("base", [])
    assert not queue.add_merge("base", [plan(APP)])
    queue.add_merge("first", [plan(APP)])
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("second", [])
    assert queue.add_merge("first", [plan(WEB, paths=("playbooks/web.yml",))])
    assert not queue.add_merge("first", [])
    web = queue.start_next()
    assert web.commit == failed.commit
    assert web.merge_id != failed.merge_id
    assert queue.get_merge(failed.merge_id).id == failed.merge_id
    assert queue.get_merge("first").id == web.merge_id


def test_unchanged_hosts_replace_ready_runs_but_keep_failures(queue):
    queue.add_merge("first", [plan(APP), plan(WEB), plan(DNS, policy="ask")])
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("second", [], unchanged_hosts=(APP, WEB, DNS))
    assert queue.deployed_commits() == {WEB: "second", DNS: "second"}
    assert [item.run for item in queue.open_runs()] == [failed]


def test_merge_keeps_untouched_approval_and_commit(queue):
    queue.add_merge("first", [plan(APP, policy="ask")])
    approved = queue.approve(queue.open_runs()[0].run.id, "first", "operator")
    queue.add_merge("second", [plan(WEB)], unchanged_hosts=(DNS,))
    assert queue.get_run(approved.id) == approved
    assert queue.deployed_commits() == {DNS: "second"}


def test_planning_problem_stays_until_a_merge_is_saved(queue):
    queue.add_merge("first", [])
    assert queue.problem() is None
    queue.set_problem("broken", "The layout is missing.")
    problem = Queue(queue.path).problem()
    assert (problem.commit, problem.text) == ("broken", "The layout is missing.")
    assert not queue.add_merge("first", [])
    assert queue.problem() == problem
    queue.add_merge("fixed", [])
    assert queue.problem() is None


def test_pending_and_skipped_new_hosts_keep_their_initial_base(queue):
    queue.set_first_commit("base", (APP,))
    queue.add_merge("first", [plan(APP), plan(WEB), plan(DNS)])
    web, dns = queue.open_runs()[1:]
    queue.skip(dns.run.id)
    assert queue.undeployed_bases() == {WEB: "base", DNS: "base"}
    queue.finish(queue.start_next().id, 0)
    assert queue.start_next().id == web.run.id
    queue.finish(web.run.id, 0)
    assert queue.undeployed_bases() == {DNS: "base"}


def test_rewritten_history_reason_is_saved(queue):
    reason = "The branch history was rewritten."
    queue.add_merge("first", [PlannedRun(Run("playbooks/app.yml", (APP,), "ask", (reason,), ()), "base", ())])
    assert queue.open_runs()[0].run.reasons == (reason,)


def test_seeded_queue_sequences(queue):
    randomizer = random.Random(8221)
    hosts = (APP, WEB, DNS, API)
    for turn in range(400):
        open_runs = queue.open_runs()
        open_hosts = [host for item in open_runs for host in item.run.hosts]
        assert len(open_hosts) == len(set(open_hosts))
        ready = {item.run.id for item in open_runs if item.run.status == "ready"}
        blockers = {
            item.run.id: int(re.search(r"#(\d+)", item.blocking_reason)[1])
            for item in open_runs
            if item.run.id in ready and item.blocking_reason
        }
        for run_id in blockers:
            seen = set()
            while run_id in blockers:
                assert run_id not in seen
                seen.add(run_id)
                run_id = blockers[run_id]

        action = randomizer.choice(("merge", "merge", "start", "start", "approve", "retry", "skip"))
        if action == "merge":
            chosen = randomizer.sample(hosts, randomizer.randrange(len(hosts) + 1))
            head, tail = chosen[:2], chosen[2:]
            runs = [plan(*part, policy=randomizer.choice(("auto", "ask"))) for part in (head, tail) if part]
            unchanged = randomizer.sample(hosts, randomizer.randrange(len(hosts) + 1))
            critical = randomizer.sample(hosts, randomizer.randrange(3))
            queue.add_merge(str(turn), runs, unchanged_hosts=unchanged, critical_hosts=critical)
        elif action == "start":
            with closing(sqlite3.connect(queue.path)) as db:
                critical = db.execute(
                    """SELECT max(failed_id) FROM failures JOIN runs ON id = failed_id
                       WHERE critical_hosts != '[]'"""
                ).fetchone()[0]
                allowed = set(
                    row[0]
                    for row in db.execute("SELECT holder_id FROM failures WHERE failed_id = ?", (critical,))
                )
            run = queue.start_next()
            if run is not None:
                assert run.id in ready - blockers.keys()
                assert queue.start_next() is None
                assert critical is None or run.id in allowed
                queue.finish(run.id, randomizer.choice((0, 1, 1)))
            else:
                assert ready <= blockers.keys()
        elif open_runs:
            run = randomizer.choice(open_runs).run
            if action == "approve" and run.status == "waiting":
                queue.approve(run.id, run.commit, "operator")
            elif action == "retry" and run.status == "failed":
                queue.retry(run.id)
            elif action == "skip":
                queue.skip(run.id)
        Queue(queue.path)

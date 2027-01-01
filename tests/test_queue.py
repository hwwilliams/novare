import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict
from itertools import count

import pytest

from novare.changes import UntiedChange
from novare.plan import Run
from novare.queue import CRITICAL, PlannedRun, Queue, QueueError, RunChanged

APP, WEB, DNS, API = ("app.example.com", "web.example.com", "dns.example.com", "api.example.com")
SHARED = "roles/base/tasks/main.yml"


def plan(*hosts, policy="auto", playbook="playbooks/app.yml", paths=(SHARED,)):
    reasons = ("The host's policy is ask.",) if policy == "ask" else ()
    return PlannedRun(Run(playbook, hosts, reasons), "base", paths)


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
    approved = queue.approve(original.id, "operator")
    assert (approved.status, approved.approved_by, approved.approved_at) == ("ready", "operator", 101)
    queue.add_merge("second", [plan(APP, policy="ask", playbook="playbooks/new.yml")], critical_hosts=(WEB,))
    rest, other, new = (item.run for item in queue.snapshot().opened)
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
    assert queue.find_run(original.id).status == "replaced"
    with pytest.raises(QueueError, match="must be waiting"):
        queue.approve(original.id, "operator")
    assert queue.start_next().id == rest.id


def test_pause_and_only_one_run_at_a_time(tmp_path):
    queue = Queue(tmp_path / "queue.db")
    with queue.service():
        queue.add_merge("first", [plan(APP), plan(WEB)])
        queue.set_paused(True)
        assert Queue(queue.path).snapshot().paused
        assert queue.start_next() is None
        queue.set_paused(False)
        assert queue.start_next().hosts == (APP,)
        assert queue.start_next() is None


def test_shared_failure_stays_open_through_a_failing_fix(queue):
    queue.add_merge("first", [plan(APP), plan(WEB), plan(DNS, paths=("inventory/hosts.yml",))])
    first = queue.start_next()
    failed = queue.finish(first.id, 1, failure="The playbook failed.")
    assert (failed.status, failed.failure) == ("failed", "The playbook failed.")
    assert queue.snapshot().opened[1].blocking_reason == f"Run #{first.id} has an open failure."
    unrelated = queue.start_next()
    assert unrelated.hosts == (DNS,)
    queue.finish(unrelated.id, 0)
    assert queue.start_next() is None

    queue.add_merge("fix", [plan(APP, paths=("playbooks/app.yml",)), plan(API, paths=("playbooks/app.yml",))])
    fix = queue.start_next()
    assert (fix.hosts, fix.follows, fix.status) == ((APP,), first.id, "running")
    api = next(item for item in queue.snapshot().opened if item.run.hosts == (API,))
    assert f"#{fix.id}" in api.blocking_reason
    queue.finish(fix.id, 2)
    assert queue.start_next() is None
    web = next(item for item in queue.snapshot().opened if item.run.hosts == (WEB,))
    assert f"#{fix.id}" in web.blocking_reason

    queue.add_merge("repair", [plan(APP, paths=("roles/app/tasks/main.yml",))])
    repair = queue.start_next()
    assert repair.follows == fix.id
    queue.finish(repair.id, 0)
    assert queue.start_next().hosts == (WEB,)


@pytest.mark.parametrize("critical", [(), (WEB,)], ids=["neither critical", "the broken host critical"])
def test_fix_for_one_host_of_a_failed_run_starts_while_the_other_stays_failed(queue, critical):
    queue.add_merge("first", [plan(APP, WEB)], critical_hosts=critical)
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP)])
    rest, fix = queue.snapshot().opened
    assert (rest.run.hosts, rest.run.status, fix.blocking_reason) == ((WEB,), "failed", None)
    if critical:
        queue.approve(fix.run.id, "operator")
    started = queue.start_next()
    assert (started.hosts, started.follows) == ((APP,), failed.id)


@pytest.mark.parametrize(
    ("path", "critical", "held"),
    [("playbooks/app.yml", (), False), (SHARED, (), True), ("playbooks/app.yml", (WEB,), True)],
    ids=["another change", "a change the failed run had", "the broken host critical"],
)
def test_a_repaired_host_takes_new_changes_while_the_other_stays_failed(queue, path, critical, held):
    queue.add_merge("first", [plan(APP, WEB)], critical_hosts=critical)
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP)])
    _, fix = queue.snapshot().opened
    if critical:
        queue.approve(fix.run.id, "operator")
    queue.finish(queue.start_next().id, 0)
    queue.add_merge("later", [plan(APP, paths=(path,))])
    rest, later = queue.snapshot().opened
    reason = f"Run #{rest.run.id} still has an open failure from run #{failed.id}." if held else None
    assert later.blocking_reason == reason


@pytest.mark.parametrize("by_the_fix", [True, False], ids=["by the fix's merge", "by a later merge"])
def test_host_marked_critical_after_its_run_failed_still_holds_unrelated_runs(queue, by_the_fix):
    queue.add_merge("first", [plan(APP, WEB)])
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP)], critical_hosts=(WEB,) if by_the_fix else ())
    queue.add_merge("other", [plan(DNS, paths=("playbooks/dns.yml",))], critical_hosts=(WEB,))
    rest, fix, other = queue.snapshot().opened
    assert (rest.run.hosts, rest.run.status, fix.blocking_reason) == ((WEB,), "failed", None)
    assert other.blocking_reason == f"Run #{rest.run.id} still has an open failure from run #{failed.id}."
    assert queue.start_next().hosts == (APP,)


def test_critical_failure_holds_until_every_host_finishes_or_is_skipped(queue):
    queue.set_first_commit("base", (APP, WEB, DNS))
    queue.add_merge("first", [plan(APP, WEB), plan(DNS, paths=("playbooks/dns.yml",))], critical_hosts=(APP,))
    first = queue.start_next()
    assert first.critical
    queue.finish(first.id, 1)
    assert queue.start_next() is None
    queue.add_merge("fix", [plan(APP, paths=("playbooks/app.yml",))])
    rest, other, fix = queue.snapshot().opened
    assert (rest.run.hosts, rest.run.status, rest.run.critical) == ((WEB,), "failed", False)
    assert rest.run.reasons == ()
    assert (fix.run.status, fix.run.follows, fix.blocking_reason) == ("waiting", first.id, None)
    assert fix.run.reasons == (f"Run #{first.id} {CRITICAL}",)
    assert fix.run.policy == "auto"  # The line about the failure isn't the host's policy
    assert f"#{first.id}" in other.blocking_reason
    queue.approve(fix.run.id, "operator")
    queue.finish(queue.start_next().id, 0)
    assert queue.start_next() is None
    queue.skip(rest.run.id)
    assert queue.snapshot().deployed == {APP: "fix", WEB: "base", DNS: "base"}
    assert queue.start_next().hosts == (DNS,)


def test_one_run_can_repair_two_failures(queue):
    queue.add_merge("first", [plan(APP), plan(WEB, paths=("playbooks/web.yml",))])
    first = queue.finish(queue.start_next().id, 1)
    second = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP, WEB)])
    fix = queue.start_next()
    assert (fix.hosts, fix.follows) == ((APP, WEB), second.id)
    assert queue.find_run(first.id).status == "replaced"
    queue.finish(fix.id, 0)
    assert queue.snapshot().deployed == {APP: "fix", WEB: "fix"}


@pytest.mark.parametrize("interrupted", [False, True])
def test_a_retried_repair_asks_for_no_approval(queue, interrupted):
    queue.add_merge("first", [plan(APP, WEB)], critical_hosts=(APP,))
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP, WEB, policy="ask")], critical_hosts=(APP,))
    repair = queue.snapshot().opened[0].run
    queue.approve(repair.id, "operator")
    queue.start_next()
    if interrupted:
        queue.recover()
    else:
        queue.finish(repair.id, 1)
        queue.retry(repair.id)
    retry = queue.snapshot().opened[0].run
    assert (retry.status, retry.reasons) == ("ready", ("The host's policy is ask.",))

    queue.add_merge("third", [plan(WEB)], critical_hosts=(APP,))
    rest = queue.snapshot().opened[0].run
    assert (rest.hosts, rest.status, rest.reasons) == ((APP,), "ready", retry.reasons)


def test_a_failure_ends_when_a_run_succeeds_or_is_skipped(queue):
    queue.add_merge("first", [plan(APP, WEB)])
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP)])
    rest = queue.snapshot().opened[0].run
    assert (rest.hosts, rest.status) == ((WEB,), "failed")
    queue.skip(rest.id)
    queue.finish(queue.start_next().id, 0)
    queue.add_merge("next", [plan(APP), plan(WEB)])
    assert [item.run.follows for item in queue.snapshot().opened] == [None, None]


def test_a_skipped_failure_holds_nothing_back(queue):
    queue.add_merge("first", [plan(APP)], critical_hosts=(APP,))
    queue.skip(queue.finish(queue.start_next().id, 1).id)
    queue.add_merge("next", [plan(APP), plan(WEB)])
    app, web = queue.snapshot().opened
    assert (app.run.follows, app.blocking_reason, web.blocking_reason) == (None, None, None)


def test_a_skip_leaves_another_hosts_failure_open(queue):
    queue.add_merge("first", [plan(APP)])
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("next", [plan(WEB)])
    queue.skip(queue.snapshot().opened[1].run.id)
    [item] = queue.snapshot().opened
    assert item.failures == ((failed, APP),)


def test_a_success_forgets_a_skipped_failure(queue):
    queue.add_merge("first", [plan(APP)])
    queue.skip(queue.finish(queue.start_next().id, 1).id)
    assert queue.snapshot().failed_paths == {APP: {SHARED}}
    queue.add_merge("next", [plan(APP)])
    queue.finish(queue.start_next().id, 0)
    assert queue.snapshot().failed_paths == {}


def test_retry_and_skip(queue):
    queue.add_merge("first", [plan(APP, policy="ask"), plan(DNS), plan(WEB, policy="ask")])
    waiting, ready, other = (item.run for item in queue.snapshot().opened)
    with pytest.raises(QueueError, match="must be failed"):
        queue.retry(waiting.id)
    revision = queue.snapshot().revision
    queue.approve(waiting.id, "operator")
    assert queue.snapshot().revision == revision + 1  # So a merge planned meanwhile isn't saved
    queue.finish(queue.start_next().id, 1)
    revision = queue.snapshot().revision
    retry = queue.retry(waiting.id)
    assert queue.snapshot().revision == revision + 1
    assert (retry.status, retry.commit, retry.hosts, retry.follows, retry.approved_at) == (
        "ready",
        "first",
        (APP,),
        waiting.id,
        None,
    )
    assert queue.find_run(waiting.id).status == "replaced"
    assert queue.skip(retry.id).status == "skipped"
    assert queue.skip(other.id).status == "skipped"
    assert {host: run.id for host, run in queue.snapshot().skipped.items()} == {APP: retry.id, WEB: other.id}
    assert queue.start_next().id == ready.id
    with pytest.raises(QueueError, match="is running"):
        queue.skip(ready.id)
    assert queue.snapshot().deployed == {}


def test_finish_records_deployed_commit_and_run_details(queue):
    queue.add_merge("first", [plan(APP, WEB)])
    run = queue.start_next()
    assert (run.base, run.paths, run.started_at, run.log_file) == (
        "base",
        (SHARED,),
        101,
        f"{run.id}.log",
    )
    with pytest.raises(QueueError, match="doesn't exist"):
        queue.finish(run.id + 1, 0)
    finished = queue.finish(run.id, 0)
    assert (finished.status, finished.ended_at, finished.log_file) == ("done", 102, f"{run.id}.log")
    assert queue.snapshot().deployed == {APP: "first", WEB: "first"}
    with pytest.raises(QueueError, match="must be running"):
        queue.finish(run.id, 1)


def test_recover_after_service_stops(tmp_path):
    queue = Queue(tmp_path / "queue.db")
    with queue.service():
        queue.set_paused(False)
        queue.add_merge("first", [plan(APP), plan(WEB)])
        assert queue.start_next()
    reopened = Queue(queue.path)
    with reopened.service():
        assert reopened.start_next() is None
        failed = reopened.recover()
        assert (failed.status, failed.failure, failed.log_file) == (
            "failed",
            "Novare couldn't record how this run ended.",
            f"{failed.id}.log",
        )
        assert reopened.recover() is None

        retry = reopened.start_next()
        assert (retry.playbook, retry.commit, retry.follows) == (failed.playbook, "first", failed.id)
        again = reopened.recover()
        assert again.id == retry.id
        assert reopened.recover() is None
        assert reopened.start_next() is None
        assert sorted(item.run.status for item in reopened.snapshot().opened) == ["failed", "ready"]


def test_service_lock_outlives_the_service(tmp_path):
    queue = Queue(tmp_path / "queue.db")
    second = Queue(queue.path)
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
        waiting = second.snapshot().opened[0].run
        assert second.approve(waiting.id, "operator").status == "ready"
        assert second.find_run(run.id).status == "running"
    finally:
        child.communicate(timeout=5)
    with second.service():
        assert second.recover().id == run.id


def test_a_merge_keeps_its_notes(queue):
    notes = (UntiedChange("README.md", "This file needs no deploy."),)
    queue.add_merge("first", [plan(APP)], notes=notes)
    assert queue.merge_notes(queue.history()[0].merge_id) == notes


def test_a_merge_without_runs_keeps_its_commit_and_time(queue):
    note = UntiedChange("ansible.cfg", "No run covers this change.")
    queue.add_merge("first", [], notes=(note,))
    with closing(sqlite3.connect(queue.path)) as db:
        commit, created_at, notes = db.execute("SELECT commit_id, created_at, notes FROM merges").fetchone()
    assert (commit, created_at, json.loads(notes)) == ("first", 100, [asdict(note)])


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
    assert reopened.snapshot().deployed == {}
    assert reopened.snapshot().planned == "first"


def test_private_file_and_unreadable_or_newer_file(queue, tmp_path):
    for name in ("queue.db", "queue.db.lock"):  # Another user who can open the lock could take it
        assert queue.path.with_name(name).stat().st_mode & 0o777 == 0o600
    for version, message in ((8, "queue"), (999, "newer Novare")):  # Version 8 also saved version changes
        with closing(sqlite3.connect(queue.path)) as db:
            db.execute(f"PRAGMA user_version = {version}")
        with pytest.raises(QueueError, match=message):
            Queue(queue.path)
    for use in (queue.snapshot, lambda: queue.set_paused(True)):  # A queue already open checks it too
        with pytest.raises(QueueError, match="newer Novare"):
            use()
    for contents in (b"", b"broken"):
        other = tmp_path / "other.db"
        other.write_bytes(contents)
        with pytest.raises(QueueError, match="queue"):
            Queue(other)
        assert other.read_bytes() == contents


def test_first_commit_unchanged_hosts_and_history(queue):
    assert queue.snapshot().planned is None
    queue.set_first_commit("base", (APP, WEB, DNS))
    queue.add_merge("first", [plan(APP, policy="ask")], unchanged_hosts=(WEB,))
    queue.add_merge("second", [plan(DNS)], unchanged_hosts=(APP, WEB, DNS))
    assert queue.snapshot().planned == "second"
    assert queue.snapshot().deployed == {APP: "second", WEB: "second", DNS: "base"}
    assert queue.history(2)[1].status == "replaced"
    assert [run.commit for run in queue.history(2)] == ["second", "first"]
    assert queue.history(0) == ()


def test_repairs_that_share_a_change_start_in_order(queue):
    queue.add_merge("first", [plan(APP), plan(WEB, paths=("playbooks/web.yml",))])
    queue.finish(queue.start_next().id, 1)
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(WEB), plan(APP)])
    first, second = (item.run for item in queue.snapshot().opened)
    assert queue.start_next().id == first.id
    queue.finish(first.id, 0)
    assert queue.start_next().id == second.id


def test_critical_repair_holds_unrelated_runs(queue):
    queue.add_merge("first", [plan(APP)])
    queue.finish(queue.start_next().id, 1)
    queue.add_merge(
        "fix", [plan(WEB, paths=("playbooks/web.yml",)), plan(APP, policy="ask")], critical_hosts=(APP,)
    )
    other, repair = queue.snapshot().opened
    assert str(repair.run.id) in other.blocking_reason
    assert queue.start_next() is None
    queue.approve(repair.run.id, "operator")
    queue.finish(queue.start_next().id, 0)
    assert queue.start_next().id == other.run.id


def test_a_critical_repair_can_pass_an_older_repair_of_the_same_change(queue):
    queue.add_merge("first", [plan(APP), plan(WEB, paths=("playbooks/web.yml",))])
    queue.finish(queue.start_next().id, 1)
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP), plan(WEB)], critical_hosts=(WEB,))
    assert queue.start_next().hosts == (WEB,)


def test_a_critical_repair_does_not_wait_for_a_repair_it_holds(queue):
    queue.add_merge(
        "first", [plan(APP, paths=("a.yml",)), plan(WEB, paths=("b.yml",))], critical_hosts=(WEB,)
    )
    queue.finish(queue.start_next().id, 1)
    queue.finish(queue.start_next().id, 1)
    # The repairs share a change, and only one of them is for the critical failure
    queue.add_merge("fix", [plan(APP), plan(WEB)])
    web = queue.snapshot().opened[1].run
    queue.approve(web.id, "operator")
    assert queue.start_next().id == web.id


def test_split_repair_gets_only_its_own_failure_links_and_reasons(queue):
    queue.add_merge("first", [plan(APP)], critical_hosts=(APP,))
    queue.finish(queue.start_next().id, 1)
    queue.add_merge("second", [plan(APP, WEB)], critical_hosts=(WEB,))
    repair = queue.snapshot().opened[0].run
    queue.approve(repair.id, "operator")
    second = queue.finish(queue.start_next().id, 1)
    queue.add_merge("third", [plan(APP, WEB)])
    repair = queue.snapshot().opened[0].run
    # One line, about the newest critical failure
    assert (repair.follows, repair.reasons) == (second.id, (f"Run #{second.id} {CRITICAL}",))
    queue.add_merge("fourth", [plan(WEB)])
    app, web = queue.snapshot().opened
    for item in (app, web):
        assert (item.run.follows, item.run.reasons) == (second.id, (f"Run #{second.id} {CRITICAL}",))

    queue.skip(web.run.id)
    queue.add_merge("fifth", [plan(WEB, paths=("playbooks/web.yml",))])
    assert queue.snapshot().opened[0].run.id == app.run.id


def test_split_auto_remainder_drops_approval_for_other_hosts_failure(queue):
    queue.add_merge("first", [plan(APP)], critical_hosts=(APP,))
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP, WEB)])
    queue.add_merge("replacement", [plan(APP)])
    rest, new = queue.snapshot().opened
    assert (rest.run.hosts, rest.run.follows, rest.run.reasons, rest.run.status) == (
        (WEB,),
        None,
        (),
        "ready",
    )
    assert (new.run.follows, new.run.reasons) == (failed.id, (f"Run #{failed.id} {CRITICAL}",))


def test_a_split_failed_run_is_reported_once(queue):
    queue.add_merge("first", [plan(APP, WEB)])
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("fix", [plan(APP)])
    queue.add_merge("another", [plan(APP)])
    assert [run.id for run in queue.unsent()] == [failed.id]


def test_a_run_split_before_it_ran_still_reports_its_failure(queue):
    queue.add_merge("first", [plan(APP, WEB)])
    queue.add_merge("fix", [plan(APP)])
    rest = queue.start_next()
    assert rest.hosts == (WEB,)
    queue.finish(rest.id, 1)
    assert [run.id for run in queue.unsent()] == [rest.id]


def test_a_critical_repair_goes_before_the_rest_of_its_failure(queue):
    queue.add_merge("first", [plan(APP, WEB)], critical_hosts=(APP,))
    queue.finish(queue.start_next().id, 1)
    # Queued last and with no change in common, so only the critical host holds the other run
    repairs = [plan(WEB, paths=("web",)), plan(APP, paths=("app",))]
    queue.add_merge("fix", repairs, critical_hosts=(APP,))
    [rest] = [item.run for item in queue.snapshot().opened if item.run.hosts == (WEB,)]
    queue.approve(rest.id, "operator")
    assert queue.start_next() is None  # The critical host's repair still waits for approval


def test_return_to_an_earlier_commit_is_a_distinct_merge(queue):
    queue.add_merge("first", [plan(APP)])
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("second", [])
    assert queue.add_merge("first", [plan(WEB, paths=("playbooks/web.yml",))])
    web = queue.start_next()
    assert web.commit == failed.commit
    assert web.merge_id != failed.merge_id


def test_unchanged_hosts_replace_ready_runs_but_keep_failures(queue):
    queue.add_merge("first", [plan(APP), plan(WEB), plan(DNS, policy="ask")])
    failed = queue.finish(queue.start_next().id, 1)
    queue.add_merge("second", [], unchanged_hosts=(APP, WEB, DNS))
    assert queue.snapshot().deployed == {WEB: "second", DNS: "second"}
    assert [item.run for item in queue.snapshot().opened] == [failed]


def test_merge_keeps_untouched_approval_and_commit(queue):
    queue.add_merge("first", [plan(APP, policy="ask")])
    approved = queue.approve(queue.snapshot().opened[0].run.id, "operator")
    queue.add_merge("second", [plan(WEB)], unchanged_hosts=(DNS,))
    assert queue.find_run(approved.id) == approved
    assert queue.snapshot().deployed == {DNS: "second"}


def test_planning_problem_stays_until_a_merge_is_saved(queue):
    queue.add_merge("first", [])
    assert queue.snapshot().problem is None
    queue.set_problem("broken", "The layout is missing.")
    problem = Queue(queue.path).snapshot().problem
    assert (problem.commit, problem.text) == ("broken", "The layout is missing.")
    queue.add_merge("fixed", [])
    assert queue.snapshot().problem is None


def test_pending_and_skipped_new_hosts_keep_their_initial_base(queue):
    queue.set_first_commit("base", (APP,))
    queue.add_merge("first", [plan(APP), plan(WEB), plan(DNS)])
    web, dns = queue.snapshot().opened[1:]
    queue.skip(dns.run.id)
    assert queue.snapshot().pending == {WEB: "base", DNS: "base"}
    queue.finish(queue.start_next().id, 0)
    assert queue.start_next().id == web.run.id
    queue.finish(web.run.id, 0)
    assert queue.snapshot().pending == {DNS: "base"}


def test_a_change_can_name_the_commit_it_saw(queue):
    queue.add_merge("first", [plan(APP, policy="ask"), plan(DNS)])
    for change in (lambda: queue.approve(1, "operator", commit="other"), lambda: queue.skip(2, commit="")):
        with pytest.raises(RunChanged, match="isn't at commit"):
            change()
    assert [run.status for run in queue.history()] == ["ready", "waiting"]
    assert queue.approve(1, "operator", commit="first").status == "ready"
    assert queue.skip(2, commit="first").status == "skipped"
    queue.finish(queue.start_next().id, 1)
    with pytest.raises(RunChanged, match="isn't at commit"):
        queue.retry(1, commit="other")
    with pytest.raises(RunChanged, match="must be waiting or ready"):
        queue.skip(1, commit="first", allowed=("waiting", "ready"))
    assert queue.retry(1, commit="first").status == "ready"

import subprocess
import tempfile
from dataclasses import replace
from itertools import count
from pathlib import Path
from shlex import split

import pytest
from conftest import CHANGE, FILES, git, put

from novare import NovareError, merges
from novare.merges import RECONNECTED, REVERTED, REWRITTEN, SERIAL, SKIPPED, UNKNOWN_END, check_merges
from novare.queue import LEFT, Queue
from novare.repo import CannotRead

WIKI, WIKI2, DNS, DNS2 = (
    "wiki-01.example.com",
    "wiki-02.example.com",
    "dns-01.example.com",
    "dns-02.example.com",
)
HOSTS = "inventory/hosts.yml"
WIKI_TASKS = "roles/wiki/tasks/main.yml"
WIKI_VARS = f"inventory/host_vars/{WIKI}.yml"
WIKI2_VARS = f"inventory/host_vars/{WIKI2}.yml"
DNS_VARS = f"inventory/host_vars/{DNS}.yml"
DNS2_VARS = f"inventory/host_vars/{DNS2}.yml"
DNS_BOOK = "playbooks/dns.yml"
WIKI_BOOK = "playbooks/wiki.yml"
WIKI_VERSION = "roles/wiki/defaults/main.yml"
WIKI3 = "wiki-03.example.com"
SERIAL_WIKI = "- {hosts: wiki, serial: 1, roles: [wiki]}"
POLICY = "inventory/group_vars/all.yml"
NO_DNS = {HOSTS: FILES[HOSTS].replace(DNS, DNS2)}
LEFT_REPO = {"host": NO_DNS, "playbook": {DNS_BOOK: None}}  # Two ways DNS can leave the repo
NO_WIKI = {HOSTS: FILES[HOSTS].replace(f"{WIKI}: , {WIKI2}: ", "")}
NO_WIKI_BOOK = {WIKI_BOOK: None}
# The second wiki host moves to a group that no playbook targets.
SPARE_WIKI2 = {HOSTS: FILES[HOSTS].replace(f", {WIKI2}: ", "") + f"spare: {{hosts: {{{WIKI2}: }}}}\n"}


@pytest.fixture
def repo(write_repo, history):
    root, save = history
    write_repo({POLICY: "novare_policy: auto"})
    return root, save


@pytest.fixture
def queue(settings):
    queue = Queue(settings.queue_file, clock=count(100).__next__)
    queue.set_paused(False)
    with queue.service():
        yield queue


@pytest.fixture
def merge(repo, settings, queue):
    """Commits changed files on top of the planned commit, and plans the result."""
    root, save = repo

    def run(files, on=queue):
        put(root, files)
        commit = save(on.snapshot().planned)
        assert check_merges(settings, on)
        return commit

    return run


def runs(queue):
    return [item.run for item in queue.snapshot().opened]


def test_first_start_fetches_one_branch_and_adopts_its_newest_tip(repo, settings, queue, monkeypatch):
    root, save = repo
    first = save()
    git(root, "branch", "stable", first)
    git(root, "tag", "example", first)
    put(root, {WIKI_TASKS: "- debug: {msg: ready}"})
    newest = save(first)
    key = root / "a key"
    settings = replace(settings, ssh_key=key)
    bare = settings.data / "repo.git"
    real_run = subprocess.run

    def run(command, env, **options):
        assert f"--git-dir={bare}" in command
        if "fetch" in command:
            assert {"--no-recurse-submodules", "--no-tags", "--no-auto-maintenance"} <= set(command)
            assert env["GIT_TERMINAL_PROMPT"] == "0"
            assert env["GIT_ASKPASS"] == env["SSH_ASKPASS"] == "/bin/false"
            ssh = split(env["GIT_SSH_COMMAND"])
            assert {"IdentityAgent=none", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes"} <= set(ssh)
            assert ssh[-2:] == ["-i", str(key)]
        return real_run(command, env=env, **options)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", run)
        assert check_merges(settings, queue)
        assert not check_merges(settings, queue)
    assert queue.snapshot().planned == newest
    assert queue.snapshot().deployed == dict.fromkeys((WIKI, WIKI2, DNS), newest)
    assert queue.history() == ()
    assert git(bare, "rev-parse", "--is-bare-repository") == "true"
    assert git(bare, "for-each-ref", "--format=%(refname)", "refs/tags", "refs/heads") == ""


def test_fetch_uses_the_configured_branch_without_running_hooks(repo, settings, queue):
    root, save = repo
    first = save()
    git(root, "branch", "stable", first)
    settings = replace(settings, branch="stable")
    put(root, {WIKI_TASKS: "- debug: {msg: ready}"})
    second = save(first)
    check_merges(settings, queue)
    assert queue.snapshot().planned == first
    bare = settings.data / "repo.git"
    hooks = bare / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "reference-transaction"
    hook.write_text("#!/bin/sh\ntouch hook-ran\nexit 1\n")
    hook.chmod(0o700)
    git(root, "update-ref", "refs/heads/stable", second)
    assert check_merges(settings, queue)
    assert queue.snapshot().planned == second
    assert not (bare / "hook-ran").exists()


def test_skips_intermediate_commits(repo, settings, queue, merge):
    root, save = repo
    first = merge({})
    put(root, {WIKI_TASKS: "- debug: {msg: second}"})
    second = save(first)
    put(root, {WIKI_TASKS: "- debug: {msg: third}"})
    third = save(second)
    assert check_merges(settings, queue)
    assert queue.snapshot().planned == third
    assert [run.commit for run in queue.history()] == [third]
    assert not check_merges(settings, queue)
    assert queue.start_next().commit == third


@pytest.mark.parametrize("unreadable", [False, True])
def test_bad_tip_is_reported_once_until_the_branch_moves(
    repo, settings, queue, merge, monkeypatch, unreadable
):
    root, save = repo
    read = merges.read_commit
    attempted = []

    def snapshot(root, revision, **kwargs):
        attempted.append(revision)
        return read(root, revision, **kwargs)

    monkeypatch.setattr(merges, "read_commit", snapshot)
    first = merge({})
    broken = root / "playbooks/wiki.yml"
    broken.unlink()
    if unreadable:
        broken.symlink_to("../README.md")
    else:
        broken.write_text("[]")
    bad = save(first)
    assert not check_merges(settings, queue)
    assert not check_merges(settings, queue)
    assert queue.snapshot().planned == first
    assert queue.snapshot().problem.commit == bad
    assert "playbooks/wiki.yml" in queue.snapshot().problem.text
    assert attempted.count(bad) == 1
    git(root, "update-ref", "HEAD", first)
    assert not check_merges(settings, queue)
    git(root, "update-ref", "HEAD", bad)
    assert not check_merges(settings, queue)
    assert attempted.count(bad) == 2
    broken.unlink()
    put(root, {"playbooks/wiki.yml": FILES["playbooks/wiki.yml"]})
    fixed = save(bad)
    assert check_merges(settings, queue)
    assert queue.snapshot().planned == fixed
    assert queue.snapshot().problem is None


def test_each_host_uses_its_own_deployed_commit_and_notes_use_last_plan(queue, merge):
    merge({})
    second = merge({WIKI_TASKS: "- debug: {msg: new}", "ansible.cfg": "[defaults]"})
    wiki = queue.start_next()
    assert wiki.hosts == (WIKI, WIKI2)
    queue.finish(wiki.id, 0)
    third = merge({DNS_VARS: "dns_value: a"})
    queue.skip(runs(queue)[0].id)
    # Keep a deployed commit older than the last plan for DNS.
    merge({WIKI_TASKS: "- debug: {msg: newer}", DNS_VARS: "dns_value: b", "extra.txt": "example"})
    assert {(run.hosts, run.base) for run in runs(queue)} == {((DNS,), second), ((WIKI, WIKI2), third)}
    latest = queue.merge_notes(runs(queue)[0].merge_id)
    assert [note.path for note in latest] == ["extra.txt"]
    assert [note.path for note in queue.merge_notes(wiki.merge_id)] == ["ansible.cfg"]


def test_new_host_keeps_its_base_through_waiting_and_skipping(queue, merge):
    first = merge({})
    more_hosts = FILES[HOSTS].replace(f"{WIKI2}: ", f"{WIKI2}: , wiki-03.example.com: ")
    merge({HOSTS: more_hosts, POLICY: "novare_policy: ask"})
    (original,) = runs(queue)
    assert (original.hosts, original.base) == (("wiki-03.example.com",), first)
    merge({"README.md": "An unrelated change"})
    assert runs(queue) == [original]
    queue.skip(original.id)
    merge({"inventory/host_vars/wiki-03.example.com.yml": "wiki_value: new"})
    (new,) = runs(queue)
    assert (new.hosts, new.base) == (original.hosts, first)


def test_keeps_an_approval_until_its_hosts_policy_changes(queue, merge):
    merge({POLICY: "novare_policy: ask"})
    merge({WIKI_TASKS: "- debug: {msg: change}"})
    approved = queue.approve(runs(queue)[0].id, "operator")
    merge({DNS_VARS: "dns_value: new"})
    assert queue.find_run(approved.id) == approved
    newest = merge({POLICY: "novare_policy: auto"})
    current = next(run for run in runs(queue) if WIKI in run.hosts)
    assert queue.find_run(approved.id).status == "replaced"
    assert (current.commit, current.policy, current.approved_by) == (newest, "auto", None)


def test_failed_change_comes_back_and_a_reverted_failure_asks(queue, merge):
    first = merge({})
    merge({WIKI_TASKS: "- debug: {msg: change}", DNS_VARS: "dns_value: new"})
    for _ in range(2):
        queue.finish(queue.start_next().id, 1)
    third = merge({WIKI_TASKS: "[]", DNS_VARS: "dns_value: fix"})
    wiki = next(run for run in runs(queue) if WIKI in run.hosts)
    dns = next(run for run in runs(queue) if DNS in run.hosts)
    assert (wiki.commit, wiki.base, wiki.status, wiki.reasons) == (third, first, "waiting", (REVERTED,))
    assert wiki.follows is not None
    assert (dns.base, dns.status) == (first, "ready")


def test_serial_propagates_approval_across_bases(queue, merge):
    merge({HOSTS: FILES[HOSTS].replace(f"{DNS}: ", f"{DNS}: , {DNS2}: ")})
    second = merge({DNS2_VARS: "novare_policy: ask\ndns_value: new"})
    approved = queue.approve(runs(queue)[0].id, "operator")
    merge({DNS_VARS: "dns_value: new"})
    # The run that asks for itself keeps its reasons, and with them its approval.
    assert queue.find_run(approved.id) == approved
    other = next(run for run in runs(queue) if run.hosts == (DNS,))
    assert (other.base, other.status, other.reasons) == (second, "waiting", (SERIAL,))


def hold_for_serial(queue, merge):
    """Leave the second wiki host waiting for the first one's approval, and return the first one's run."""
    merge({WIKI_BOOK: SERIAL_WIKI})
    merge({WIKI_VARS: "novare_policy: ask\nvalue: second"})
    [first] = runs(queue)
    merge({WIKI2_VARS: "value: second"})
    return first


@pytest.mark.parametrize("other", ["done", "skipped"])
def test_a_host_waiting_for_serial_still_waits_once_the_other_run_is_over(queue, merge, other):
    first = hold_for_serial(queue, merge)
    if other == "done":
        queue.approve(first.id, "me")
        queue.finish(queue.start_next().id, 0)
    else:
        queue.skip(first.id)

    for files in ({"README.md": "An unrelated change"}, {WIKI2_VARS: "value: third"}):
        merge(files)
        [run] = runs(queue)
        assert (run.hosts, run.status, run.reasons) == ((WIKI2,), "waiting", (SERIAL,))
    queue.approve(run.id, "me")
    merge({WIKI2_VARS: "value: fourth"})
    assert [(run.hosts, run.status) for run in runs(queue)] == [((WIKI2,), "ready")]


def test_a_host_waiting_for_serial_still_waits_after_leaving_its_playbook(queue, merge):
    first = hold_for_serial(queue, merge)
    queue.skip(first.id)
    merge(SPARE_WIKI2)
    merge({HOSTS: FILES[HOSTS]})
    [run] = [run for run in runs(queue) if WIKI2 in run.hosts]
    assert run.status == "waiting"
    assert SERIAL in run.reasons


def test_an_approved_serial_run_stays_after_its_host_left_its_playbook(queue, merge):
    queue.skip(hold_for_serial(queue, merge).id)
    merge(SPARE_WIKI2)
    [run] = runs(queue)
    queue.approve(run.id, "me")
    merge({"README.md": "An unrelated change"})
    assert queue.find_run(run.id).status == "ready"


def test_a_serial_host_that_shares_a_run_with_the_one_that_asks_keeps_waiting(queue, merge):
    merge({WIKI_BOOK: SERIAL_WIKI, WIKI_VARS: "novare_policy: ask"})
    merge({WIKI_TASKS: "- debug: {msg: change}"})
    [run] = runs(queue)
    assert run.hosts == (WIKI, WIKI2)
    assert SERIAL in run.reasons
    merge({HOSTS: FILES[HOSTS].replace(f"{WIKI}: , ", "")})
    [run] = runs(queue)
    assert (run.hosts, run.status, run.reasons) == ((WIKI2,), "waiting", (SERIAL,))


def test_a_host_waiting_for_serial_loses_its_run_once_it_leaves_the_inventory(queue, merge):
    queue.skip(hold_for_serial(queue, merge).id)
    merge({HOSTS: FILES[HOSTS].replace(f", {WIKI2}: ", "")})
    assert runs(queue) == []


def test_an_unrelated_merge_keeps_the_repeat_of_an_interrupted_serial_run(queue, merge):
    merge({"playbooks/wiki.yml": SERIAL_WIKI})
    merge({WIKI_VARS: "novare_policy: ask\nvalue: second"})
    merge({WIKI2_VARS: "value: second"})
    [run] = [run for run in runs(queue) if run.hosts == (WIKI2,)]
    assert run.reasons == (SERIAL,)
    queue.approve(run.id, "me")
    queue.start_next()
    queue.recover()
    [repeat] = [run for run in runs(queue) if run.hosts == (WIKI2,)]
    merge({"README.md": "An unrelated change"})
    assert queue.find_run(repeat.id) == repeat
    assert repeat.status == "ready"


def test_an_unrelated_merge_keeps_an_approved_run_that_holds_a_removed_host(queue, merge):
    merge({})
    merge({WIKI_TASKS: "- debug: {msg: change}"})
    queue.start_next()
    queue.recover()
    merge({HOSTS: FILES[HOSTS].replace(f"{WIKI}: , ", "")})
    [run] = runs(queue)
    assert (run.hosts, run.status, run.reasons) == ((WIKI, WIKI2), "waiting", (LEFT,))
    queue.approve(run.id, "me")
    merge({"README.md": "An unrelated change"})
    assert queue.find_run(run.id).status == "ready"


def test_serial_starts_applying_to_a_queued_run_and_stays(queue, merge):
    merge({"playbooks/wiki.yml": SERIAL_WIKI})
    merge({WIKI_VARS: "value: second"})

    def second_wiki(files):
        merge(files)
        [run] = [run for run in runs(queue) if run.hosts == (WIKI2,)]
        return run.status, run.reasons

    assert second_wiki({WIKI2_VARS: "value: third"}) == ("ready", ())
    assert second_wiki({WIKI_VARS: "novare_policy: ask\nvalue: fourth"}) == ("waiting", (SERIAL,))
    assert second_wiki({WIKI_VARS: "value: auto again"}) == ("waiting", (SERIAL,))


def test_rewritten_history_asks(repo, settings, queue, merge):
    root, save = repo
    first = merge({})
    second = merge({WIKI_TASKS: "- debug: {msg: change}", DNS_VARS: "dns_value: change"})
    queue.skip(runs(queue)[0].id)
    queue.finish(queue.start_next().id, 0)
    put(root, {WIKI_TASKS: "- debug: {msg: rewrite}", DNS_VARS: "dns_value: rewrite"})
    newest = save()
    check_merges(settings, queue)
    assert {run.commit for run in runs(queue)} == {newest}
    assert {run.base for run in runs(queue)} == {first, second}
    assert all(run.status == "waiting" and REWRITTEN in run.reasons for run in runs(queue))
    approved = queue.approve(runs(queue)[0].id, "operator")
    merge({"README.md": "An unrelated change"})
    assert queue.find_run(approved.id) == approved
    assert len(runs(queue)) == 2


def test_critical_setting_is_metadata_and_uses_inventory_precedence(queue, merge):
    merge({})
    merge({POLICY: "novare_policy: auto\nnovare_critical: invalid", DNS_VARS: "novare_critical: false"})
    assert not runs(queue)
    merge({WIKI_TASKS: "- debug: {msg: wiki}", DNS_VARS: "novare_critical: false\ndns_value: new"})
    assert {run.hosts: run.critical_hosts for run in runs(queue)} == {
        (WIKI, WIKI2): (WIKI, WIKI2),
        (DNS,): (),
    }


@pytest.mark.parametrize(("text", "critical"), [("$ANSIBLE_VAULT;1.1;AES256\n6162", ()), ("[", (DNS,))])
def test_a_broken_variables_file_makes_a_host_critical_but_an_encrypted_one_does_not(
    queue, merge, text, critical
):
    merge({})
    merge({DNS_VARS: text})
    [run] = runs(queue)
    assert (run.hosts, run.critical_hosts) == ((DNS,), critical)


def test_fetch_timeout_hides_password_and_leaves_queue_unchanged(settings, queue, merge, monkeypatch):
    merge({})
    second = merge({WIKI_TASKS: "- debug: {msg: new}"})
    before = queue.history(), queue.snapshot().deployed, queue.snapshot().problem
    real_run = subprocess.run

    def timeout(command, **options):
        if "fetch" in command:
            raise subprocess.TimeoutExpired(command, 30)
        return real_run(command, **options)

    address = "https://git:fake-password@example.com/source"
    with monkeypatch.context() as patch, pytest.raises(NovareError, match="took too long") as error:
        patch.setattr(subprocess, "run", timeout)
        check_merges(replace(settings, repo=address), queue)
    assert "fake-password" not in str(error.value)
    assert (queue.history(), queue.snapshot().deployed, queue.snapshot().problem) == before
    assert queue.snapshot().planned == second


def test_cancelled_run_for_a_removed_host_cannot_start(queue, merge):
    merge({})
    merge({WIKI_TASKS: "- debug: {msg: changed}"})
    (original,) = runs(queue)
    merge({HOSTS: FILES[HOSTS].replace(f"{WIKI}: , ", "")})
    assert queue.find_run(original.id).status == "replaced"
    assert queue.start_next().hosts == (WIKI2,)


def test_a_skipped_change_waits_for_a_merge_that_reaches_its_host(queue, merge):
    first = merge({})
    merge({DNS_VARS: "setting: skipped"})
    [run] = runs(queue)
    queue.skip(run.id)

    merge({WIKI_TASKS: "- debug: {msg: unrelated}"})
    [run] = runs(queue)
    assert (set(run.hosts), run.policy) == ({WIKI, WIKI2}, "auto")
    assert queue.snapshot().deployed[DNS] == first

    merge({DNS_VARS: "setting: newer"})
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert (run.policy, run.base, run.status) == ("ask", first, "waiting")
    assert SKIPPED in run.reasons

    merge({WIKI_VARS: "setting: unrelated"})  # It still asks after a merge that doesn't reach it
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert (run.status, run.reasons) == ("waiting", (SKIPPED,))
    queue.skip(run.id)

    newest = merge({DNS_VARS: None})
    assert DNS not in {host for run in runs(queue) for host in run.hosts}
    assert queue.snapshot().deployed[DNS] == newest

    merge({DNS_VARS: "setting: after the skipped change is gone"})
    assert {run.policy for run in runs(queue)} == {"auto"}


@pytest.mark.parametrize("then", ["restore", "unrelated merge", "revert"])
def test_a_skipped_change_is_remembered_while_no_playbook_reaches_its_host(queue, merge, then):
    first = merge({})
    merge({DNS_VARS: "setting: skipped"})
    [run] = runs(queue)
    queue.skip(run.id)

    merge(LEFT_REPO["playbook"])
    if then == "unrelated merge":
        merge({WIKI_TASKS: "- debug: {msg: unrelated}"})
    elif then == "revert":
        merge({DNS_VARS: None})
    merge({DNS_BOOK: FILES[DNS_BOOK]})
    dns = [run for run in runs(queue) if DNS in run.hosts]
    if then == "revert":
        assert not dns
        assert queue.snapshot().deployed[DNS] == queue.snapshot().planned
    else:
        [run] = dns
        assert (run.base, run.status) == (first, "waiting")
        assert SKIPPED in run.reasons


@pytest.mark.parametrize("reverted", [False, True])
@pytest.mark.parametrize("first_came", ["a restore", "a later change"])
def test_a_skipped_change_is_remembered_when_its_playbook_is_removed_again(
    queue, merge, first_came, reverted
):
    first = merge({})
    merge({DNS_VARS: "setting: skipped"})
    [run] = runs(queue)
    queue.skip(run.id)
    if first_came == "a restore":
        merge(LEFT_REPO["playbook"])
        merge({DNS_BOOK: FILES[DNS_BOOK]})
    else:
        merge({DNS_VARS: "setting: newer"})

    restarted = Queue(queue.path)  # Novare restarts
    merge(LEFT_REPO["playbook"], restarted)
    [held] = runs(restarted)
    assert held.status == "waiting"
    assert {SKIPPED, LEFT} <= set(held.reasons)
    if reverted:
        merge({DNS_VARS: None}, restarted)
    newest = merge({DNS_BOOK: FILES[DNS_BOOK]}, restarted)
    if reverted:
        assert not runs(restarted)
        assert restarted.snapshot().deployed[DNS] == newest
    else:
        [run] = runs(restarted)
        assert (run.hosts, run.base, run.status) == ((DNS,), first, "waiting")
        assert SKIPPED in run.reasons


def test_operator_change_during_planning_rejects_the_stale_merge(repo, settings, queue, merge, monkeypatch):
    root, save = repo
    merge({})
    second = merge({DNS_VARS: "value: second"})
    [old] = runs(queue)
    put(root, {DNS_VARS: "value: third"})
    third = save(second)
    make_plan = merges.make_plan

    def plan(*args):
        if queue.find_run(old.id).status == "ready":
            Queue(queue.path).skip(old.id)
        return make_plan(*args)

    revision = queue.snapshot().revision
    with monkeypatch.context() as patch:
        patch.setattr(merges, "make_plan", plan)
        assert check_merges(settings, queue)  # Check again
    assert queue.snapshot().revision == revision + 1  # Only the skip was saved
    assert check_merges(settings, queue)
    [new] = runs(queue)
    assert (new.commit, new.status) == (third, "waiting")
    assert SKIPPED in new.reasons


@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_a_failed_host_that_left_the_repo_still_holds_and_can_be_retried(queue, merge, removed):
    merge({})
    merge({"roles/base/tasks/main.yml": "- debug: {msg: shared}"})
    failed = queue.finish(queue.start_next().id, 1)
    assert failed.hosts == (DNS,)

    merge({**LEFT_REPO[removed], WIKI_VARS: "value: later"})
    held = next(item for item in queue.snapshot().opened if WIKI in item.run.hosts)
    assert held.blocking_reason == f"Run #{failed.id} has an open failure."
    while run := queue.start_next():
        assert WIKI not in run.hosts
        queue.finish(run.id, 0)
    retry = queue.retry(failed.id)
    assert retry.hosts == (DNS,)
    assert queue.finish(queue.start_next().id, 0).id == retry.id
    started = []
    while run := queue.start_next():
        started.extend(queue.finish(run.id, 0).hosts)
    assert WIKI in started


@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_an_interrupted_run_on_a_host_that_left_asks(queue, merge, removed):
    merge({})
    second = merge({DNS_VARS: "value: second"})
    queue.start_next()
    queue.recover()  # Novare was stopped during the run, and the host left before it started again
    merge(LEFT_REPO[removed])
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert (run.commit, run.status, run.reasons) == (second, "waiting", (LEFT,))
    while other := queue.start_next():
        assert DNS not in other.hosts
        queue.finish(other.id, 0)

    queue.approve(run.id, "me")
    merge({WIKI_TASKS: "- debug: {msg: unrelated}"})
    assert queue.find_run(run.id).status == "ready"
    assert queue.start_next().id == run.id

    # A retry after the host left is the user's own request, so it doesn't ask
    queue.finish(run.id, 1)
    retried = queue.retry(run.id)
    merge({WIKI_TASKS: "- debug: {msg: another}"})
    assert queue.find_run(retried.id).status == "ready"


@pytest.mark.parametrize("rewritten", [False, True])
@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_a_queued_fix_for_a_removed_host_asks_again(repo, settings, queue, merge, removed, rewritten):
    root, save = repo
    first = merge({})
    merge({"roles/base/tasks/main.yml": "- debug: {msg: shared}"})
    queue.finish(queue.start_next().id, 1)
    third = merge({DNS_VARS: "value: fix"})
    fix = next(run for run in runs(queue) if run.commit == third and DNS in run.hosts)
    assert fix.status == "ready"

    put(root, LEFT_REPO[removed])
    save(first if rewritten else third)
    check_merges(settings, queue)
    kept = next(run for run in runs(queue) if run.commit == third and DNS in run.hosts)
    assert (kept.status, kept.policy) == ("waiting", "ask")
    assert LEFT in kept.reasons
    assert (REWRITTEN in kept.reasons) == rewritten  # Its commit left the branch
    while run := queue.start_next():
        assert DNS not in run.hosts
        queue.finish(run.id, 0)
    queue.approve(kept.id, "me")
    started = []
    while run := queue.start_next():
        started.append(queue.finish(run.id, 0).id)
    assert kept.id in started


@pytest.mark.parametrize(
    ("left", "back"),
    [
        pytest.param(NO_WIKI_BOOK, [[WIKI_BOOK]], id="playbook"),
        pytest.param(NO_WIKI, [[HOSTS]], id="host"),
        pytest.param(NO_WIKI | NO_WIKI_BOOK, [[HOSTS], [WIKI_BOOK]], id="host, then playbook"),
    ],
)
def test_a_waiting_change_still_asks_after_its_host_left_and_came_back(queue, merge, left, back):
    first = merge({WIKI_VERSION: "wiki_version: 1.0.0"})
    merge({WIKI_VERSION: "wiki_version: 2.0.0"})
    [waiting] = runs(queue)
    assert waiting.status == "waiting"

    merge(left)
    merge({"README.md": "An unrelated change"})
    assert not runs(queue)  # So nobody can approve a change that may be reverted meanwhile
    for paths in back:
        merge({path: FILES[path] for path in paths})
    [run] = runs(queue)
    assert (run.hosts, run.base) == ((WIKI, WIKI2), first)
    assert (run.status, run.reasons) == ("waiting", waiting.reasons)


def test_a_new_host_keeps_where_its_change_started_when_it_leaves_and_comes_back(queue, merge):
    added = {HOSTS: FILES[HOSTS].replace(f"{WIKI2}: ", f"{WIKI2}: , {WIKI3}: ")}
    first = merge({})
    merge({**added, "requirements.yml": FILES["requirements.yml"].replace("1.0.0", "2.0.0")})
    merge({HOSTS: FILES[HOSTS]})
    merge(added)
    [run] = [run for run in runs(queue) if WIKI3 in run.hosts]
    assert (run.base, run.status) == (first, "waiting")


@pytest.mark.parametrize("at_once", [False, True])
def test_a_rewrite_still_asks_after_its_playbook_is_removed(repo, settings, queue, merge, at_once):
    root, save = repo
    first = merge({})
    merge({DNS_VARS: "value: planned"})
    put(root, {DNS_VARS: "value: rewritten", **(LEFT_REPO["playbook"] if at_once else {})})
    save(first)
    assert check_merges(settings, queue)
    if not at_once:
        merge(LEFT_REPO["playbook"])
    merge({DNS_BOOK: FILES[DNS_BOOK]})
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert run.status == "waiting"
    assert REWRITTEN in run.reasons


@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_a_failed_host_that_comes_back_gets_a_new_run(queue, merge, removed):
    merge({})
    merge({DNS_VARS: "value: second"})
    failed = queue.finish(queue.start_next().id, 1)

    merge(LEFT_REPO[removed])
    newest = merge({path: FILES[path] for path in (HOSTS, DNS_BOOK)})
    new = next(run for run in runs(queue) if DNS in run.hosts)
    assert queue.find_run(failed.id).status == "replaced"
    assert (new.commit, new.follows, new.status) == (newest, failed.id, "ready")


@pytest.mark.parametrize("skipped", [False, True])
def test_removing_a_critical_failed_host_still_stops_every_run(queue, merge, skipped):
    merge({DNS_VARS: "value: first\nnovare_critical: true"})
    merge({DNS_VARS: "value: second\nnovare_critical: true"})
    if skipped:  # The next run then includes the skipped change
        queue.skip(runs(queue)[0].id)
        merge({DNS_VARS: "value: third\nnovare_critical: true"})
        queue.approve(runs(queue)[0].id, "me")
    failed = queue.finish(queue.start_next().id, 1)
    assert failed.critical

    merge({**NO_DNS, WIKI_TASKS: "- debug: {msg: unrelated}"})
    assert queue.find_run(failed.id).critical
    assert queue.start_next() is None
    queue.skip(failed.id)
    assert queue.start_next() is not None


def test_new_merge_cannot_deploy_a_shared_path_with_an_open_failure(queue, merge):
    merge({})
    merge({"roles/base/tasks/main.yml": "- debug: {msg: shared}"})
    failed = queue.finish(queue.start_next().id, 1)
    assert failed.hosts == (DNS,)
    third = merge({WIKI_VARS: "value: later"})
    wiki = next(item for item in queue.snapshot().opened if item.run.hosts == (WIKI,))
    assert wiki.run.commit == third
    assert wiki.run.merge_id != failed.merge_id
    assert wiki.blocking_reason == f"Run #{failed.id} has an open failure."
    assert queue.start_next() is None
    queue.skip(failed.id)
    assert queue.start_next() is not None


def test_partial_revert_of_a_failure_asks_alongside_other_changes(queue, merge):
    merge({})
    merge({DNS_VARS: "value: second"})
    failed = queue.finish(queue.start_next().id, 1)
    assert failed.hosts == (DNS,)

    third = merge({DNS_VARS: None, "roles/base/tasks/main.yml": "- debug: {msg: third}"})
    repair = next(run for run in runs(queue) if DNS in run.hosts)
    assert (repair.commit, repair.status, repair.follows) == (third, "waiting", failed.id)
    assert REVERTED in repair.reasons
    assert queue.start_next() is None
    queue.approve(repair.id, "operator")
    queue.finish(queue.start_next().id, 0)
    assert queue.start_next().hosts == (WIKI, WIKI2)


def test_kept_approval_gets_the_latest_critical_hosts(queue, merge):
    merge({WIKI_VARS: "novare_policy: ask"})
    merge({WIKI_TASKS: "- debug: {msg: change}"})
    waiting = next(run for run in runs(queue) if WIKI in run.hosts)
    approved = queue.approve(waiting.id, "operator")

    third = merge({WIKI_VARS: "novare_policy: ask\nnovare_critical: true"})
    assert queue.snapshot().planned == third
    assert queue.find_run(approved.id) == replace(approved, critical_hosts=(WIKI,))


@pytest.mark.parametrize("back", [False, True])
def test_dropping_a_commit_that_was_never_planned_does_not_ask(repo, settings, queue, merge, back):
    root, save = repo
    first = merge({})
    put(root, {DNS_BOOK: "[]"})
    save(first)
    assert not check_merges(settings, queue)  # Broken, so it's never planned
    if back:
        git(root, "update-ref", "HEAD", first)
        assert not check_merges(settings, queue)
    put(root, {DNS_BOOK: FILES[DNS_BOOK], DNS_VARS: "value: new"})
    save(first)
    assert check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("ready", ())


@pytest.mark.parametrize("rewrite", ["amend", "drop", "another branch"])
def test_a_rewrite_of_a_planned_commit_asks(repo, settings, queue, merge, rewrite):
    root, save = repo
    first = merge({})
    planned = merge({DNS_VARS: "value: planned"})
    queue.finish(queue.start_next().id, 0)
    put(root, {DNS_VARS: "value: rewritten"})
    if rewrite == "amend":
        save(first)
    elif rewrite == "drop":
        git(root, "update-ref", "HEAD", first)
    else:
        git(root, "update-ref", "refs/heads/other", save(first))
        git(root, "update-ref", "HEAD", planned)
        settings = replace(settings, branch="other")
    assert check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("waiting", (REWRITTEN,))


def test_a_rewrite_is_still_found_after_a_failed_save(repo, settings, queue, merge, monkeypatch):
    root, save = repo
    first = merge({})
    merge({DNS_VARS: "value: planned"})
    queue.finish(queue.start_next().id, 0)
    put(root, {DNS_BOOK: "[]"})
    bad = save(first)
    assert not check_merges(settings, queue)
    put(root, {DNS_BOOK: FILES[DNS_BOOK], DNS_VARS: "value: rewritten"})
    save(bad)  # An ordinary push on top of the rewrite
    plan = merges.make_plan

    def interrupted(*args):
        Queue(queue.path).set_paused(True)
        return plan(*args)

    with monkeypatch.context() as patch:
        patch.setattr(merges, "make_plan", interrupted)
        before = queue.history()
        assert check_merges(settings, queue)  # Check again
        assert queue.history() == before
    assert check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("waiting", (REWRITTEN,))


def test_snapshot_io_failure_leaves_queue_unchanged_and_retries_tip(
    repo, settings, queue, merge, monkeypatch
):

    def run(command, **options):
        if "ls-tree" in command:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, 30)
            if failure == "git":
                return subprocess.CompletedProcess(command, 128, b"", b"can't read tree")
        if "cat-file" in command and failure == "blob":
            blob = options["input"].splitlines()[0]
            return subprocess.CompletedProcess(command, 0, blob + b" missing\n", b"")
        return real_run(command, **options)

    def open_file(path, mode="r", *args, **kwargs):
        if failure == "reopen" and path.name == "hosts.yml" and mode == "rb":
            if path in opened:  # Ansible's own read, after Novare's
                raise OSError("Too many open files.")
            opened.add(path)
        if path.is_relative_to(settings.data) and (
            (failure == "write" and mode == "xb")
            or (failure == "playbook" and mode == "rb" and path.name == "wiki.yml")
            or (failure == "inventory" and mode == "rb" and path.name == "hosts.yml")
        ):
            raise OSError("The disk couldn't read or write the file.")
        return real_open(path, mode, *args, **kwargs)

    def fail(*args):
        raise CannotRead("roles/wiki", "can't be read")

    real_run, real_open = subprocess.run, Path.open
    opened = set()
    root, save = repo
    first = merge({})
    put(root, {WIKI_TASKS: "- debug: {msg: new}"})
    second = save(first)
    before = queue.snapshot(), queue.history()
    for failure in ("timeout", "git", "blob", "write", "playbook", "inventory", "reopen", "planning"):
        with monkeypatch.context() as patch:
            patch.setattr(tempfile, "tempdir", str(settings.data))  # So the files to fail are under it
            patch.setattr(subprocess, "run", run)
            patch.setattr(Path, "open", open_file)
            if failure == "planning":
                patch.setattr(merges, "make_plan", fail)
            error = NovareError if failure in ("timeout", "git", "blob", "planning") else OSError
            with pytest.raises(error):
                check_merges(settings, queue)
        assert (queue.snapshot(), queue.history()) == before
    assert check_merges(settings, queue)
    assert runs(queue)[0].commit == second


def test_merges_ask_while_it_is_unknown_how_a_run_ended(queue, merge):
    merge({})
    second = merge({DNS_VARS: "value: second"})
    queue.start_next()
    queue.recover()  # As when its result couldn't be saved
    [repeat] = runs(queue)
    assert (repeat.commit, repeat.status) == (second, "ready")
    merge({WIKI_TASKS: "- debug: {msg: first}"})
    assert repeat in runs(queue)  # This merge left its host alone

    for value in ("older", "older still"):
        newest = merge({DNS_VARS: f"value: {value}"})
        [run] = [run for run in runs(queue) if DNS in run.hosts]
        assert (run.commit, run.status, run.reasons) == (newest, "waiting", (UNKNOWN_END,))
        queue.approve(run.id, "me")  # It covers this merge, not the next one

    merge({WIKI_TASKS: "- debug: {msg: unrelated}"})
    assert queue.find_run(run.id).status == "ready"


def test_skipped_change_asks_when_an_identical_host_returns(queue, merge):
    merge({})
    merge({DNS_VARS: "value: skipped"})
    [run] = runs(queue)
    queue.skip(run.id)

    merge(NO_DNS)
    while replacement := queue.start_next():
        assert DNS not in replacement.hosts
        queue.finish(replacement.id, 0)

    newest = merge({HOSTS: FILES[HOSTS]})
    [run] = runs(queue)
    assert (run.hosts, run.commit, run.status) == ((DNS,), newest, "waiting")
    assert SKIPPED in run.reasons


def test_fetches_after_the_folder_it_started_in_is_deleted(settings, queue, merge, tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    merge({})
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert not check_merges(settings, queue)


def test_finishes_a_clone_that_was_cut_short_without_using_an_outer_repo(repo, settings, queue):
    root, save = repo
    tip = save()
    outer = root / ".git" / "outer.git"
    git(root, "init", "--bare", str(outer))
    (outer / "repo.git").mkdir()
    (outer / "repo.git" / "HEAD").write_text("ref: refs/heads/main\n")
    assert check_merges(replace(settings, data=outer), queue)
    assert queue.snapshot().planned == tip
    assert git(outer, "for-each-ref") == ""


JUMP_HOSTS = "app: {hosts: {app-01.example.com: }}\njump: {hosts: {jump-01.example.com: }}"
FOLLOWS_JUMP = {
    HOSTS: JUMP_HOSTS,
    "inventory/group_vars/app.yml": "novare_policy: auto\nansible_host: \"{{ groups['jump'] | first }}\"",
}
JUMP_MOVED = {HOSTS: JUMP_HOSTS.replace("jump-01", "jump-02")}


def move_jump(commit, settings, queue):
    """Change only what the connection finds. Returns the files and their commit."""
    first = commit(FOLLOWS_JUMP)
    check_merges(settings, queue)
    files = {**FOLLOWS_JUMP, **JUMP_MOVED}
    moved = commit(files, first)
    check_merges(settings, queue)
    assert not runs(queue)  # The connection alone calls for no run
    return files, moved


def test_a_connection_change_that_planned_no_run_asks_with_the_next_run(commit, settings, queue):
    moved_files, moved = move_jump(commit, settings, queue)

    commit({**moved_files, **CHANGE}, moved)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert run.status == "waiting"
    assert run.reasons == (RECONNECTED,)


def test_a_connection_change_is_done_asking_once_a_run_deploys_it(commit, settings, queue):
    moved_files, moved = move_jump(commit, settings, queue)
    changed = commit({**moved_files, **CHANGE}, moved)
    check_merges(settings, queue)
    queue.approve(runs(queue)[0].id, "me")
    queue.finish(queue.start_next().id, 0)

    commit({**moved_files, "roles/app/tasks/main.yml": "- debug: {msg: third}"}, changed)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("ready", ())


def test_skipping_the_run_that_asks_about_a_connection_does_not_end_the_asking(commit, settings, queue):
    moved_files, moved = move_jump(commit, settings, queue)
    changed = commit({**moved_files, **CHANGE}, moved)
    check_merges(settings, queue)
    queue.skip(runs(queue)[0].id)

    commit({**moved_files, "roles/app/tasks/main.yml": "- debug: {msg: third}"}, changed)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert run.reasons == (SKIPPED, RECONNECTED)


def test_an_older_approved_run_does_not_answer_for_a_newer_connection_change(commit, settings, queue):
    first = commit(FOLLOWS_JUMP)
    check_merges(settings, queue)
    moved_files = {**FOLLOWS_JUMP, **JUMP_MOVED, **CHANGE}
    moved = commit(moved_files, first)
    check_merges(settings, queue)
    queue.approve(runs(queue)[0].id, "me")

    again_files = {**moved_files, HOSTS: JUMP_HOSTS.replace("jump-01", "jump-03")}
    again = commit(again_files, moved)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.commit, run.status) == (moved, "ready")  # It deploys what was approved
    queue.finish(queue.start_next().id, 0)

    commit({**again_files, "roles/app/tasks/main.yml": "- debug: {msg: third}"}, again)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert run.status == "waiting"
    assert RECONNECTED in run.reasons


def test_a_connection_change_merged_with_the_revert_of_a_queued_run_asks_later(commit, settings, queue):
    first = commit(FOLLOWS_JUMP)
    check_merges(settings, queue)
    changed = commit({**FOLLOWS_JUMP, **CHANGE}, first)
    check_merges(settings, queue)
    assert [run.status for run in runs(queue)] == ["ready"]

    # From the queued run's commit this asks, and from the deployed one it plans no run
    reverted_files = {**FOLLOWS_JUMP, **JUMP_MOVED, "roles/app/tasks/main.yml": "- debug: {msg: first}"}
    reverted = commit(reverted_files, changed)
    check_merges(settings, queue)
    assert not runs(queue)

    commit({**reverted_files, **CHANGE}, reverted)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("waiting", (RECONNECTED,))


def test_undoing_only_the_connection_replaces_an_approved_run(commit, settings, queue):
    first = commit(FOLLOWS_JUMP)
    check_merges(settings, queue)
    moved = commit({**FOLLOWS_JUMP, **JUMP_MOVED, **CHANGE}, first)
    check_merges(settings, queue)
    queue.approve(runs(queue)[0].id, "me")

    back = commit({**FOLLOWS_JUMP, **CHANGE}, moved)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.commit, run.approved_by) == (back, None)


def test_a_host_that_already_deployed_a_change_is_not_marked_for_it(commit, settings, queue):
    hosts = JUMP_HOSTS.replace("app-01.example.com: ", "app-01.example.com: , app-02.example.com: ")
    asks = {"inventory/host_vars/app-02.example.com.yml": "novare_policy: ask"}
    files = {**FOLLOWS_JUMP, HOSTS: hosts, **asks}
    first = commit(files)
    check_merges(settings, queue)
    changed = commit({**files, **CHANGE}, first)
    check_merges(settings, queue)
    queue.finish(queue.start_next().id, 0)  # Only app-01 deploys it

    reverted = {
        HOSTS: hosts.replace("jump-01", "jump-02"),
        "roles/app/tasks/main.yml": "- debug: {msg: first}",
    }
    commit({**files, **reverted}, changed)
    check_merges(settings, queue)
    assert queue.snapshot().unasked == {"app-02.example.com"}


def test_a_change_to_what_a_roles_connection_setting_reads_asks_with_the_next_run(commit, settings, queue):
    group = "inventory/group_vars/app.yml"
    files = {
        "roles/app/defaults/main.yml": "ansible_host: '{{ jump_address }}'",
        group: "novare_policy: auto\njump_address: 192.0.2.1",
    }
    first = commit(files)
    check_merges(settings, queue)
    moved_files = {**files, group: "novare_policy: auto\njump_address: 192.0.2.2"}
    moved = commit(moved_files, first)
    check_merges(settings, queue)
    assert not runs(queue)

    commit({**moved_files, **CHANGE}, moved)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("waiting", (RECONNECTED,))


def test_an_unrelated_merge_keeps_an_approved_run_from_before_a_connection_change(commit, settings, queue):
    first = commit(FOLLOWS_JUMP)
    check_merges(settings, queue)
    moved_files = {**FOLLOWS_JUMP, **JUMP_MOVED, **CHANGE}
    moved = commit(moved_files, first)
    check_merges(settings, queue)
    approved = queue.approve(runs(queue)[0].id, "me")
    again_files = {**moved_files, HOSTS: JUMP_HOSTS.replace("jump-01", "jump-03")}
    again = commit(again_files, moved)
    check_merges(settings, queue)

    commit({**again_files, "README.md": "Unrelated"}, again)
    check_merges(settings, queue)
    assert runs(queue) == [approved]


def test_a_run_for_a_reverted_change_also_says_that_the_connection_changed(commit, settings, queue):
    first = commit(FOLLOWS_JUMP)
    check_merges(settings, queue)
    changed = commit({**FOLLOWS_JUMP, **CHANGE}, first)
    check_merges(settings, queue)
    queue.finish(queue.start_next().id, 1)

    reverted_files = {**FOLLOWS_JUMP, **JUMP_MOVED, "roles/app/tasks/main.yml": "- debug: {msg: first}"}
    commit(reverted_files, changed)
    check_merges(settings, queue)
    [run] = runs(queue)
    assert run.reasons == (REVERTED, RECONNECTED)

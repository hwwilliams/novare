from dataclasses import replace
from itertools import count
from json import dumps
from pathlib import Path
from random import Random
from shlex import split
from subprocess import CompletedProcess, TimeoutExpired

import pytest
from conftest import git

from novare import commits, merges
from novare.commits import GitReadError
from novare.merges import REVERTED, REWRITTEN, SERIAL, SKIPPED, MergeError, check_merges
from novare.queue import Queue, QueueError
from novare.repo import CannotRead
from novare.settings import Settings

WIKI, WIKI2, DNS, DNS2 = (
    "wiki-01.example.com",
    "wiki-02.example.com",
    "dns-01.example.com",
    "dns-02.example.com",
)
WIKI_TASKS = "roles/wiki/tasks/main.yml"
DNS_VARS = f"inventory/host_vars/{DNS}.yml"
DNS2_VARS = f"inventory/host_vars/{DNS2}.yml"
POLICY = "inventory/group_vars/all.yml"


@pytest.fixture
def remote(write_repo, history):
    root, save = history
    git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    write_repo({POLICY: "novare_policy: auto"})
    data = root / ".git" / "novare"
    data.mkdir()
    queue = Queue(data / "queue.db", clock=count(100).__next__)
    queue.set_paused(False)
    return root, save, Settings(str(root), data), queue


def put(root, **files):
    for name, value in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)


def runs(queue):
    return [item.run for item in queue.open_runs()]


def test_first_start_fetches_one_branch_and_adopts_its_newest_tip(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    git(root, "branch", "stable", first)
    git(root, "tag", "example", first)
    put(root, **{WIKI_TASKS: "- debug: {msg: ready}"})
    newest = save(first)
    key = root / "a key"
    settings = replace(settings, ssh_key=key)
    run_git = merges._run_git

    def fetch(root, *args, env, **kwargs):
        assert kwargs["git_dir"] == settings.data / "repo.git"
        if args[0] == "fetch":
            assert {"--no-recurse-submodules", "--no-tags", "--no-auto-maintenance"} <= set(args)
            assert env["GIT_TERMINAL_PROMPT"] == "0"
            command = split(env["GIT_SSH_COMMAND"])
            assert {"IdentityAgent=none", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes"} <= set(command)
            assert command[-2:] == ["-i", str(key)]
        return run_git(root, *args, env=env, **kwargs)

    monkeypatch.setattr(merges, "_run_git", fetch)
    with queue.service():
        assert check_merges(settings, queue)
        assert not check_merges(settings, queue)
    assert queue.planned_commit() == newest
    assert queue.deployed_commits() == dict.fromkeys((WIKI, WIKI2, DNS), newest)
    assert queue.history() == ()
    bare = settings.data / "repo.git"
    assert git(bare, "rev-parse", "--is-bare-repository") == "true"
    assert git(bare, "for-each-ref", "--format=%(refname)", "refs/tags", "refs/heads") == ""
    assert git(bare, "rev-parse", f"refs/novare/keep/{newest}") == newest


def test_fetch_uses_the_configured_branch_without_running_hooks(remote):
    root, save, settings, queue = remote
    first = save()
    git(root, "branch", "stable", first)
    settings = replace(settings, branch="stable")
    put(root, **{WIKI_TASKS: "- debug: {msg: ready}"})
    second = save(first)
    with queue.service():
        check_merges(settings, queue)
        assert queue.planned_commit() == first
        bare = settings.data / "repo.git"
        hooks = bare / "hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "reference-transaction"
        hook.write_text("#!/bin/sh\ntouch hook-ran\nexit 1\n")
        hook.chmod(0o700)
        git(root, "update-ref", "refs/heads/stable", second)
        assert check_merges(settings, queue)
    assert queue.planned_commit() == second
    assert not (bare / "hook-ran").exists()


def test_skips_intermediate_commits_and_does_nothing_while_running(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: second}"})
        second = save(first)
        put(root, **{WIKI_TASKS: "- debug: {msg: third}"})
        third = save(second)
        assert check_merges(settings, queue)
        assert queue.get_merge(second) is None
        assert not check_merges(settings, queue)
        assert queue.start_next().commit == third
        fourth = save(third)
        assert not check_merges(settings, queue)
    assert queue.get_merge(fourth) is None


@pytest.mark.parametrize("unreadable", [False, True])
def test_bad_tip_is_reported_once_until_the_branch_moves(remote, monkeypatch, unreadable):
    root, save, settings, queue = remote
    first = save()
    read = merges.read_commit
    attempted = []

    def snapshot(root, revision, **kwargs):
        attempted.append(revision)
        return read(root, revision, **kwargs)

    monkeypatch.setattr(merges, "read_commit", snapshot)
    with queue.service():
        check_merges(settings, queue)
        broken = root / "playbooks/wiki.yml"
        playbook = broken.read_text()
        broken.unlink()
        if unreadable:
            broken.symlink_to("../README.md")
        else:
            broken.write_text("[]")
        bad = save(first)
        assert not check_merges(settings, queue)
        assert not check_merges(settings, queue)
        assert queue.planned_commit() == first
        assert queue.problem().commit == bad
        assert "playbooks/wiki.yml" in queue.problem().text
        assert attempted.count(bad) == 1
        git(root, "update-ref", "HEAD", first)
        assert not check_merges(settings, queue)
        git(root, "update-ref", "HEAD", bad)
        assert not check_merges(settings, queue)
        assert attempted.count(bad) == 2
        broken.unlink()
        broken.write_text(playbook)
        fixed = save(bad)
        assert check_merges(settings, queue)
    assert queue.planned_commit() == fixed
    assert queue.problem() is None


def test_each_host_uses_its_own_deployed_commit_and_notes_use_last_plan(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: new}", "ansible.cfg": "[defaults]"})
        second = save(first)
        check_merges(settings, queue)
        wiki = queue.start_next()
        assert wiki.hosts == (WIKI, WIKI2)
        queue.finish(wiki.id, 0)
        put(root, **{DNS_VARS: "dns_value: a"})
        third = save(second)
        check_merges(settings, queue)
        queue.skip(runs(queue)[0].id)
        # Keep a deployed commit older than the last plan for DNS.
        put(root, **{WIKI_TASKS: "- debug: {msg: newer}", DNS_VARS: "dns_value: b", "extra.txt": "example"})
        fourth = save(third)
        make_plan = merges.make_plan
        bases = []

        def plan(before, after, changes):
            bases.append(changes)
            return make_plan(before, after, changes)

        monkeypatch.setattr(merges, "make_plan", plan)
        check_merges(settings, queue)
    assert len(bases) == 2
    assert {(run.hosts, run.base) for run in runs(queue)} == {((DNS,), second), ((WIKI, WIKI2), third)}
    assert [note.path for note in queue.get_merge(fourth).notes] == ["extra.txt"]
    assert [note.path for note in queue.get_merge(second).notes] == ["ansible.cfg"]


def test_new_host_keeps_its_base_through_waiting_and_skipping(remote):
    root, save, settings, queue = remote
    first = save()
    inventory = root / "inventory/hosts.yml"
    with queue.service():
        check_merges(settings, queue)
        put(
            root,
            **{
                "inventory/hosts.yml": inventory.read_text().replace(
                    f"{WIKI2}: ", f"{WIKI2}: , wiki-03.example.com: "
                ),
                POLICY: "novare_policy: ask",
            },
        )
        second = save(first)
        check_merges(settings, queue)
        (original,) = runs(queue)
        assert (original.hosts, original.base) == (("wiki-03.example.com",), first)
        put(root, **{"README.md": "An unrelated change"})
        third = save(second)
        check_merges(settings, queue)
        assert runs(queue) == [original]
        queue.skip(original.id)
        put(root, **{"inventory/host_vars/wiki-03.example.com.yml": "wiki_value: new"})
        save(third)
        check_merges(settings, queue)
    (new,) = runs(queue)
    assert (new.hosts, new.base) == (original.hosts, first)


def test_keeps_an_approval_until_its_hosts_policy_changes(remote):
    root, save, settings, queue = remote
    put(root, **{POLICY: "novare_policy: ask"})
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: change}"})
        second = save(first)
        check_merges(settings, queue)
        approved = queue.approve(runs(queue)[0].id, second, "operator")
        put(root, **{DNS_VARS: "dns_value: new"})
        third = save(second)
        check_merges(settings, queue)
        assert queue.get_run(approved.id) == approved
        put(root, **{POLICY: "novare_policy: auto"})
        fourth = save(third)
        check_merges(settings, queue)
    replaced = queue.get_run(approved.id)
    current = next(run for run in runs(queue) if WIKI in run.hosts)
    assert replaced.status == "replaced"
    assert (current.commit, current.policy, current.approved_by) == (fourth, "auto", None)


def test_failed_change_comes_back_and_a_reverted_failure_asks(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: change}", DNS_VARS: "dns_value: new"})
        second = save(first)
        check_merges(settings, queue)
        for _ in range(2):
            queue.finish(queue.start_next().id, 1)
        put(root, **{WIKI_TASKS: "[]", DNS_VARS: "dns_value: fix"})
        third = save(second)
        check_merges(settings, queue)
    wiki = next(run for run in runs(queue) if WIKI in run.hosts)
    dns = next(run for run in runs(queue) if DNS in run.hosts)
    assert (wiki.commit, wiki.base, wiki.status, wiki.reasons) == (third, first, "waiting", (REVERTED,))
    assert wiki.follows is not None
    assert (dns.base, dns.status) == (first, "ready")


def test_serial_propagates_approval_across_bases(remote):
    root, save, settings, queue = remote
    inventory = root / "inventory/hosts.yml"
    put(root, **{"inventory/hosts.yml": inventory.read_text().replace(f"{DNS}: ", f"{DNS}: , {DNS2}: ")})
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS2_VARS: "novare_policy: ask\ndns_value: new"})
        second = save(first)
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "dns_value: new"})
        save(second)
        check_merges(settings, queue)
    assert {(run.hosts, run.base) for run in runs(queue)} == {((DNS,), second), ((DNS2,), first)}
    assert all(run.status == "waiting" and SERIAL in run.reasons for run in runs(queue))


def test_rewritten_history_asks_and_old_commits_stay_reachable(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: change}", DNS_VARS: "dns_value: change"})
        second = save(first)
        check_merges(settings, queue)
        queue.skip(runs(queue)[0].id)
        queue.finish(queue.start_next().id, 0)
        put(root, **{WIKI_TASKS: "- debug: {msg: rewrite}", DNS_VARS: "dns_value: rewrite"})
        newest = save()
        check_merges(settings, queue)
        assert {run.commit for run in runs(queue)} == {newest}
        assert {run.base for run in runs(queue)} == {first, second}
        assert all(run.status == "waiting" and REWRITTEN in run.reasons for run in runs(queue))
        approved = queue.approve(runs(queue)[0].id, newest, "operator")
        put(root, **{"README.md": "An unrelated change"})
        save(newest)
        check_merges(settings, queue)
        assert queue.get_run(approved.id) == approved
        assert len(runs(queue)) == 2
    bare = settings.data / "repo.git"
    git(bare, "reflog", "expire", "--expire=now", "--all")
    git(bare, "prune", "--expire=now")
    for commit in (first, second, newest):
        assert git(bare, "rev-parse", f"refs/novare/keep/{commit}") == commit


@pytest.mark.parametrize("setting", ["true", "invalid"])
def test_critical_setting_is_metadata_and_uses_inventory_precedence(remote, setting):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(
            root,
            **{
                POLICY: f"novare_policy: auto\nnovare_critical: {setting}",
                DNS_VARS: "novare_critical: false",
            },
        )
        second = save(first)
        check_merges(settings, queue)
        assert not runs(queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: wiki}", DNS_VARS: "novare_critical: false\ndns_value: new"})
        save(second)
        check_merges(settings, queue)
    assert {run.hosts: run.critical_hosts for run in runs(queue)} == {
        (WIKI, WIKI2): (WIKI, WIKI2),
        (DNS,): (),
    }


@pytest.mark.parametrize(("text", "critical"), [("$ANSIBLE_VAULT;1.1;AES256\n6162", ()), ("[", (DNS,))])
def test_a_broken_variables_file_makes_a_host_critical_but_an_encrypted_one_does_not(remote, text, critical):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: text})
        save(first)
        check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.hosts, run.critical_hosts) == ((DNS,), critical)


def test_fetch_timeout_hides_password_and_leaves_queue_unchanged(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: new}"})
        second = save(first)
        check_merges(settings, queue)
        before = queue.history(), queue.deployed_commits(), queue.problem()
        real_git = merges._run_git

        def timeout(root, *args, **kwargs):
            if args[0] == "fetch":
                raise TimeoutExpired(args, 30)
            return real_git(root, *args, **kwargs)

        monkeypatch.setattr(merges, "_run_git", timeout)
        address = "https://git:fake-password@example.com/source"
        with pytest.raises(MergeError, match="took too long") as error:
            check_merges(replace(settings, repo=address), queue)
    assert "fake-password" not in str(error.value)
    assert (queue.history(), queue.deployed_commits(), queue.problem()) == before
    assert queue.planned_commit() == second


def test_cancelled_run_for_a_removed_host_cannot_start(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: changed}"})
        second = save(first)
        check_merges(settings, queue)
        (original,) = runs(queue)
        inventory = root / "inventory/hosts.yml"
        put(root, **{"inventory/hosts.yml": inventory.read_text().replace(f"{WIKI}: , ", "")})
        save(second)
        check_merges(settings, queue)
        assert queue.get_run(original.id).status == "replaced"
        assert queue.start_next().hosts == (WIKI2,)


def test_planning_error_leaves_queue_unchanged(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "dns_value: change"})
        second = save(first)
        check_merges(settings, queue)
        before = queue.history(), queue.deployed_commits(), queue.problem()
        put(root, **{WIKI_TASKS: "- debug: {msg: change}"})
        save(second)

        def fail(*args):
            raise CannotRead("roles/wiki", "can't be read")

        monkeypatch.setattr(merges, "make_plan", fail)
        with pytest.raises(CannotRead):
            check_merges(settings, queue)
    assert (queue.history(), queue.deployed_commits(), queue.problem()) == before
    assert queue.planned_commit() == second


def test_a_skipped_change_waits_for_a_merge_that_reaches_its_host(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "setting: skipped"})
        second = save(first)
        check_merges(settings, queue)
        [run] = runs(queue)
        queue.skip(run.id)

        put(root, **{WIKI_TASKS: "- debug: {msg: unrelated}"})
        third = save(second)
        check_merges(settings, queue)
        [run] = runs(queue)
        assert (set(run.hosts), run.policy) == ({WIKI, WIKI2}, "auto")
        assert queue.deployed_commits()[DNS] == first

        put(root, **{DNS_VARS: "setting: newer"})
        fourth = save(third)
        check_merges(settings, queue)
        [run] = [run for run in runs(queue) if DNS in run.hosts]
        assert (run.policy, run.base, run.status) == ("ask", first, "waiting")
        assert SKIPPED in run.reasons
        queue.skip(run.id)

        (root / DNS_VARS).unlink()
        save(fourth)
        check_merges(settings, queue)
        assert DNS not in {host for run in runs(queue) for host in run.hosts}
        assert queue.deployed_commits()[DNS] == queue.planned_commit()


def test_a_failed_host_that_was_removed_does_not_stop_other_merges(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "setting: changed"})
        second = save(first)
        check_merges(settings, queue)
        failed = queue.start_next()
        queue.finish(failed.id, 1)
        hosts = root / "inventory/hosts.yml"
        hosts.write_text(hosts.read_text().replace("dns-01", "dns-09"))
        (root / DNS_VARS).unlink()
        put(root, **{WIKI_TASKS: "- debug: {msg: changed}"})
        third = save(second)
        assert check_merges(settings, queue)
        assert queue.planned_commit() == third
        assert failed.id in [run.id for run in runs(queue)]
        assert WIKI in {host for run in runs(queue) for host in run.hosts}


@pytest.mark.parametrize("action", ["skip", "approve", "retry"])
def test_operator_change_during_planning_rejects_the_stale_merge(remote, monkeypatch, action):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: second"})
        if action == "approve":
            put(root, **{DNS_VARS: "value: second\nnovare_policy: ask"})
        second = save(first)
        check_merges(settings, queue)
        [old] = runs(queue)
        if action == "retry":
            queue.finish(queue.start_next().id, 1)
        put(root, **{DNS_VARS: "value: third"})
        third = save(second)
        operator = Queue(queue.path)
        make_plan = merges.make_plan
        after_action = None

        def plan(*args):
            nonlocal after_action
            if after_action is None:
                if action == "approve":
                    operator.approve(old.id, second, "operator")
                else:
                    getattr(operator, action)(old.id)
                after_action = operator.planning_state(), operator.history()
            return make_plan(*args)

        with monkeypatch.context() as patch:
            patch.setattr(merges, "make_plan", plan)
            assert not check_merges(settings, queue)
        assert after_action == (queue.planning_state(), queue.history())
        assert queue.get_merge(third) is None
        assert check_merges(settings, queue)
        [new] = runs(queue)
        assert new.commit == third
        if action == "skip":
            assert new.status == "waiting"
            assert SKIPPED in new.reasons


@pytest.mark.parametrize(
    ("removed", "repair"), [("host", "failed"), ("playbook", "ready"), ("host", "waiting")]
)
def test_missing_playbook_blocks_failed_hosts_until_restored(remote, removed, repair):
    root, save, settings, queue = remote
    inventory = root / "inventory/hosts.yml"
    book = root / "playbooks/dns.yml"
    before_inventory, before_book = inventory.read_text(), book.read_text()
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: second"})
        tip = save(first)
        check_merges(settings, queue)
        failed = queue.finish(queue.start_next().id, 1)
        if repair != "failed":
            policy = "ask" if repair == "waiting" else "auto"
            put(root, **{DNS_VARS: f"value: repair\nnovare_policy: {policy}"})
            tip = save(tip)
            check_merges(settings, queue)
        [held] = runs(queue)
        assert held.status == repair

        if removed == "host":
            inventory.write_text(before_inventory.replace(DNS, DNS2))
        else:
            book.unlink()
        put(root, **{WIKI_TASKS: "- debug: {msg: unrelated}"})
        missing = save(tip)
        assert check_merges(settings, queue)
        blocker = next(item for item in queue.open_runs() if DNS in item.run.hosts)
        assert blocker.run.id == held.id
        assert blocker.blocking_reason is not None
        assert "has no playbook" in blocker.blocking_reason
        if repair == "failed":
            with pytest.raises(QueueError, match="has no playbook"):
                queue.retry(failed.id)
        if repair == "waiting":
            queue.approve(held.id, held.commit, "operator")
        while run := queue.start_next():
            assert DNS not in run.hosts
            queue.finish(run.id, 0)
        assert queue.deployed_commits()[DNS] == first

        if repair == "waiting":
            assert queue.skip(held.id).status == "skipped"
            assert not runs(queue)
        else:
            inventory.write_text(before_inventory)
            book.write_text(before_book)
            restored = save(missing)
            assert check_merges(settings, queue)
            assert queue.planned_commit() == restored
            [ready] = runs(queue)
            if ready.status == "failed":
                ready = queue.retry(ready.id)
            assert queue.start_next().id == ready.id
            assert ready.hosts == (DNS,)


@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_removing_a_critical_failed_host_still_stops_every_run(remote, removed):
    root, save, settings, queue = remote
    put(root, **{DNS_VARS: "value: first\nnovare_critical: true"})
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: second\nnovare_critical: true"})
        second = save(first)
        check_merges(settings, queue)
        failed = queue.finish(queue.start_next().id, 1)
        assert failed.critical

        if removed == "host":
            inventory = root / "inventory/hosts.yml"
            inventory.write_text(inventory.read_text().replace(DNS, DNS2))
        else:
            (root / "playbooks/dns.yml").unlink()
        put(root, **{WIKI_TASKS: "- debug: {msg: unrelated}"})
        save(second)
        assert check_merges(settings, queue)
        assert queue.get_run(failed.id).critical
        assert queue.start_next() is None
        queue.skip(failed.id)
        assert queue.start_next() is not None


def test_new_merge_cannot_deploy_a_shared_path_with_an_open_failure(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{"roles/base/tasks/main.yml": "- debug: {msg: shared}"})
        second = save(first)
        check_merges(settings, queue)
        failed = queue.finish(queue.start_next().id, 1)
        assert failed.hosts == (DNS,)
        put(root, **{f"inventory/host_vars/{WIKI}.yml": "value: later"})
        third = save(second)
        check_merges(settings, queue)
        wiki = next(item for item in queue.open_runs() if item.run.hosts == (WIKI,))
        assert wiki.run.commit == third
        assert wiki.run.merge_id != failed.merge_id
        assert wiki.blocking_reason == f"Run #{failed.id} has an open failure."
        assert queue.start_next() is None
        queue.skip(failed.id)
        assert queue.start_next() is not None


def test_partial_revert_of_a_failure_asks_alongside_other_changes(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: second"})
        second = save(first)
        check_merges(settings, queue)
        failed = queue.finish(queue.start_next().id, 1)
        assert failed.hosts == (DNS,)

        (root / DNS_VARS).unlink()
        put(root, **{"roles/base/tasks/main.yml": "- debug: {msg: third}"})
        third = save(second)
        assert check_merges(settings, queue)
        repair = next(run for run in runs(queue) if DNS in run.hosts)
        assert (repair.commit, repair.status, repair.follows) == (third, "waiting", failed.id)
        assert REVERTED in repair.reasons
        assert queue.start_next() is None
        queue.approve(repair.id, third, "operator")
        queue.finish(queue.start_next().id, 0)
        assert queue.start_next().hosts == (WIKI, WIKI2)


def test_kept_approval_gets_the_latest_critical_hosts(remote):
    root, save, settings, queue = remote
    put(root, **{f"inventory/host_vars/{WIKI}.yml": "novare_policy: ask"})
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: change}"})
        second = save(first)
        check_merges(settings, queue)
        waiting = next(run for run in runs(queue) if WIKI in run.hosts)
        approved = queue.approve(waiting.id, second, "operator")

        put(root, **{f"inventory/host_vars/{WIKI}.yml": "novare_policy: ask\nnovare_critical: true"})
        third = save(second)
        assert check_merges(settings, queue)
        assert queue.planned_commit() == third
        assert queue.get_run(approved.id) == replace(approved, critical_hosts=(WIKI,))


def test_rewrite_of_unplanned_tip_stays_pending_until_the_plan_is_saved(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        broken = root / "playbooks/dns.yml"
        playbook = broken.read_text()
        broken.write_text("[]")
        bad = save(first)
        assert not check_merges(settings, queue)
        assert queue.problem().commit == bad

        broken.write_text(playbook)
        put(root, **{WIKI_TASKS: "- debug: {msg: rewritten}"})
        rewritten = save(first)
        plan = merges.make_plan

        def interrupted(*args):
            Queue(queue.path).set_paused(True)
            return plan(*args)

        with monkeypatch.context() as patch:
            patch.setattr(merges, "make_plan", interrupted)
            assert not check_merges(settings, queue)
        assert queue.problem().commit == bad
        assert check_merges(settings, queue)
        [run] = runs(queue)
        assert (run.commit, run.status) == (rewritten, "waiting")
        assert REWRITTEN in run.reasons
        queue.approve(run.id, run.commit, "operator")

        put(root, **{DNS_VARS: "value: unrelated"})
        save(rewritten)
        assert check_merges(settings, queue)
        assert queue.get_run(run.id).approved_by == "operator"
        other = next(run for run in runs(queue) if DNS in run.hosts)
        assert other.status == "ready"


def test_snapshot_io_failure_leaves_queue_unchanged_and_retries_tip(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()

    def run_git(root, *args, **kwargs):
        if args[0] == "ls-tree":
            if failure == "timeout":
                raise TimeoutExpired(args, 30)
            if failure == "git":
                return CompletedProcess(args, 128, b"", b"can't read tree")
        if args[0] == "cat-file" and failure == "blob":
            blob = kwargs["stdin"].splitlines()[0]
            return CompletedProcess(args, 0, blob + b" missing\n", b"")
        return real_git(root, *args, **kwargs)

    def open_file(path, mode="r", *args, **kwargs):
        if path.is_relative_to(settings.data) and (
            (failure == "write" and mode == "xb")
            or (failure == "playbook" and mode == "rb" and path.name == "wiki.yml")
            or (failure == "inventory" and mode == "rb" and path.name == "hosts.yml")
        ):
            raise OSError("The disk couldn't read or write the file.")
        return real_open(path, mode, *args, **kwargs)

    def stat(path, *args, **kwargs):
        if failure == "stat" and path.is_relative_to(settings.data) and path.parent.name == "playbooks":
            raise OSError("The disk couldn't read the file metadata.")
        return real_stat(path, *args, **kwargs)

    real_git, real_open, real_stat = commits._run_git, Path.open, Path.stat
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: new}"})
        second = save(first)
        before = queue.planning_state(), queue.history()
        for failure in ("timeout", "git", "blob", "write", "playbook", "inventory", "stat"):
            with monkeypatch.context() as patch:
                patch.setattr(commits, "_run_git", run_git)
                patch.setattr(Path, "open", open_file)
                patch.setattr(Path, "stat", stat)
                error = GitReadError if failure in ("timeout", "git", "blob") else OSError
                with pytest.raises(error):
                    check_merges(settings, queue)
            assert (queue.planning_state(), queue.history()) == before
            assert queue.get_merge(second) is None
        assert check_merges(settings, queue)
        assert runs(queue)[0].commit == second


def test_skipped_change_asks_when_an_identical_host_returns(remote):
    root, save, settings, queue = remote
    inventory = root / "inventory/hosts.yml"
    present = inventory.read_text()
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: skipped"})
        second = save(first)
        check_merges(settings, queue)
        [run] = runs(queue)
        queue.skip(run.id)

        inventory.write_text(present.replace(DNS, DNS2))
        absent = save(second)
        assert check_merges(settings, queue)
        while replacement := queue.start_next():
            assert DNS not in replacement.hosts
            queue.finish(replacement.id, 0)

        inventory.write_text(present)
        newest = save(absent)
        assert check_merges(settings, queue)
        [run] = runs(queue)
        assert (run.hosts, run.commit, run.status) == ((DNS,), newest, "waiting")
        assert SKIPPED in run.reasons


def test_empty_clone_does_not_use_an_outer_bare_repo(remote):
    root, save, settings, queue = remote
    save()
    outer = root / ".git" / "outer.git"
    git(root, "init", "--bare", str(outer))
    (outer / "repo.git").mkdir()
    settings = replace(settings, data=outer)
    with queue.service(), pytest.raises(MergeError, match="Can't open Novare's Git repo"):
        check_merges(settings, queue)
    assert git(outer, "for-each-ref") == ""
    assert queue.planned_commit() is None


def test_new_queue_plans_while_paused_and_stays_enabled_after_reopening(remote):
    root, save, settings, _ = remote
    queue = Queue(settings.data / "fresh.db")
    first = save()
    with queue.service():
        assert Queue(queue.path).paused()
        assert check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: changed}"})
        newest = save(first)
        assert check_merges(settings, queue)
        assert queue.planned_commit() == newest
        assert queue.start_next() is None
        Queue(queue.path).set_paused(False)
        assert not Queue(queue.path).paused()
        assert queue.start_next().commit == newest


def test_seeded_merges_and_operator_actions(history):
    root, save = history
    git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    data = root / ".git" / "novare"
    data.mkdir()
    settings, queue = Settings(str(root), data), Queue(data / "queue.db")
    queue.set_paused(False)
    put(
        root,
        **{
            "playbooks/wiki.yml": "- {hosts: wiki, roles: [base]}",
            "playbooks/dns.yml": "- {hosts: dns, roles: [base]}",
            "roles/base/tasks/main.yml": "[]",
            POLICY: "novare_policy: auto",
        },
    )
    present = {WIKI, DNS}
    values = {WIKI: 0, DNS: 0}
    versions = {}

    def merge(parent):
        put(
            root,
            **{
                "inventory/hosts.yml": dumps(
                    {
                        group: {"hosts": {host: None} if host in present else {}}
                        for group, host in (("wiki", WIKI), ("dns", DNS))
                    }
                ),
                f"inventory/host_vars/{WIKI}.yml": f"value: {values[WIKI]}\nnovare_policy: ask",
                DNS_VARS: f"value: {values[DNS]}",
            },
        )
        commit = save(parent)
        versions[commit] = {host: values[host] if host in present else None for host in values}
        assert check_merges(settings, queue), queue.problem()
        return commit

    permissions, succeeded, action_taken = set(), set(), set()
    deployed = {}

    def check_state():
        nonlocal deployed
        opened = [host for run in runs(queue) for host in run.hosts]
        assert len(opened) == len(set(opened))
        next_deployed = queue.deployed_commits()
        assert deployed.keys() <= next_deployed.keys()
        for host, before in deployed.items():
            after = next_deployed[host]
            if before != after and (host, after) not in succeeded:
                assert versions[after][host] in (None, versions[before][host])
        assert all(next_deployed[host] == commit for host, commit in succeeded)
        deployed = next_deployed
        succeeded.clear()

    def start(exit_code):
        if (run := queue.start_next()) is None:
            return False
        for host in run.hosts:
            assert host in present
            if run.policy == "ask" or run.reasons:
                assert (host, run.commit) in permissions
            if exit_code == 0:
                succeeded.add((host, run.commit))
        queue.finish(run.id, exit_code)
        return True

    def handle(run, action):
        if action == "approve":
            queue.approve(run.id, run.commit, "operator")
        elif action == "retry":
            queue.retry(run.id)
        else:
            queue.skip(run.id)
            return
        permissions.update((host, run.commit) for host in run.hosts)

    rng = Random(98426)
    with queue.service():
        tip = merge(None)
        check_state()
        for _ in range(34):
            opened = runs(queue)
            options = ["merge", "merge", "remove", "start", "start"]
            changed = sorted(host for host in present if values[host])
            if changed:
                options.append("revert")
            if opened:
                options.append("skip")
            if any(run.status == "waiting" for run in opened):
                options.extend(("approve", "approve"))
            if any(run.status == "failed" and set(run.hosts) <= present for run in opened):
                options.extend(("retry", "retry"))
            action = rng.choice(options)
            if action in ("merge", "revert", "remove"):
                if action == "remove" or not present:
                    present.symmetric_difference_update({rng.choice((WIKI, DNS))})
                elif action == "revert":
                    values[rng.choice(changed)] = 0
                else:
                    values[rng.choice(tuple(sorted(present)))] += 1
                tip = merge(tip)
            elif action == "start":
                code = rng.choice((0, 1))
                if start(code):
                    action_taken.add("failure" if code else "success")
            else:
                choices = [
                    run
                    for run in opened
                    if action == "skip"
                    or (action == "approve" and run.status == "waiting")
                    or (action == "retry" and run.status == "failed" and set(run.hosts) <= present)
                ]
                handle(rng.choice(choices), action)
            action_taken.add(action)
            check_state()

        assert {"merge", "revert", "remove", "failure", "success", "skip", "approve", "retry"} <= action_taken

        while opened := runs(queue):
            for run in opened:
                if not set(run.hosts) <= present:
                    handle(run, "skip")
                elif run.status == "waiting":
                    handle(run, "approve")
                elif run.status == "failed":
                    handle(run, "retry")
                check_state()
            while start(0):
                check_state()
            assert len(runs(queue)) < len(opened)

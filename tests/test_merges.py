from dataclasses import replace
from itertools import count
from shlex import split
from subprocess import TimeoutExpired

import pytest
from conftest import git

from novare import merges
from novare.merges import REVERTED, REWRITTEN, SERIAL, SKIPPED, MergeError, check_merges
from novare.queue import Queue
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
    return root, save, Settings(str(root), data), Queue(data / "queue.db", clock=count(100).__next__)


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
        marker = root / "novare.yml"
        marker.unlink()
        if unreadable:
            marker.symlink_to("README.md")
        bad = save(first)
        assert not check_merges(settings, queue)
        assert not check_merges(settings, queue)
        assert queue.planned_commit() == first
        assert queue.problem().commit == bad
        assert "novare.yml" in queue.problem().text
        assert attempted.count(bad) == 1
        git(root, "update-ref", "HEAD", first)
        assert not check_merges(settings, queue)
        git(root, "update-ref", "HEAD", bad)
        assert not check_merges(settings, queue)
        assert attempted.count(bad) == 2
        if unreadable:
            marker.unlink()
        put(root, **{"novare.yml": "layout: 1"})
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

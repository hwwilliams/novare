import subprocess
import tempfile
from dataclasses import replace
from itertools import count
from json import dumps
from pathlib import Path
from random import Random
from shlex import split

import pytest
from conftest import git

from novare import NovareError, merges
from novare.merges import REVERTED, REWRITTEN, SERIAL, SKIPPED, UNKNOWN_END, check_merges
from novare.queue import LEFT, Queue
from novare.repo import CannotRead
from novare.settings import Settings

WIKI, WIKI2, DNS, DNS2 = (
    "wiki-01.example.com",
    "wiki-02.example.com",
    "dns-01.example.com",
    "dns-02.example.com",
)
WIKI_TASKS = "roles/wiki/tasks/main.yml"
WIKI_VARS = f"inventory/host_vars/{WIKI}.yml"
WIKI2_VARS = f"inventory/host_vars/{WIKI2}.yml"
SERIAL_WIKI = "- {hosts: wiki, serial: 1, roles: [wiki]}"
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
    return [item.run for item in queue.snapshot().opened]


def remove_dns(root, what):
    """Take the DNS host out of the inventory, or delete its playbook."""
    if what == "host":
        inventory = root / "inventory/hosts.yml"
        inventory.write_text(inventory.read_text().replace(DNS, DNS2))
    else:
        (root / "playbooks/dns.yml").unlink()


def test_first_start_fetches_one_branch_and_adopts_its_newest_tip(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    git(root, "branch", "stable", first)
    git(root, "tag", "example", first)
    put(root, **{WIKI_TASKS: "- debug: {msg: ready}"})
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

    with queue.service(), monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", run)
        assert check_merges(settings, queue)
        assert not check_merges(settings, queue)
    assert queue.snapshot().planned == newest
    assert queue.snapshot().deployed == dict.fromkeys((WIKI, WIKI2, DNS), newest)
    assert queue.history() == ()
    assert git(bare, "rev-parse", "--is-bare-repository") == "true"
    assert git(bare, "for-each-ref", "--format=%(refname)", "refs/tags", "refs/heads") == ""


def test_fetch_uses_the_configured_branch_without_running_hooks(remote):
    root, save, settings, queue = remote
    first = save()
    git(root, "branch", "stable", first)
    settings = replace(settings, branch="stable")
    put(root, **{WIKI_TASKS: "- debug: {msg: ready}"})
    second = save(first)
    with queue.service():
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


def test_skips_intermediate_commits(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: second}"})
        second = save(first)
        put(root, **{WIKI_TASKS: "- debug: {msg: third}"})
        third = save(second)
        assert check_merges(settings, queue)
        assert queue.snapshot().planned == third
        assert [run.commit for run in queue.history()] == [third]
        assert not check_merges(settings, queue)
        assert queue.start_next().commit == third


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
        broken.write_text(playbook)
        fixed = save(bad)
        assert check_merges(settings, queue)
    assert queue.snapshot().planned == fixed
    assert queue.snapshot().problem is None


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
        save(third)
        make_plan = merges.make_plan
        bases = []

        def plan(before, after, changes):
            bases.append(changes)
            return make_plan(before, after, changes)

        monkeypatch.setattr(merges, "make_plan", plan)
        check_merges(settings, queue)
    assert len(bases) == 2
    assert {(run.hosts, run.base) for run in runs(queue)} == {((DNS,), second), ((WIKI, WIKI2), third)}
    latest = queue.merge_notes(runs(queue)[0].merge_id)
    assert [note.path for note in latest] == ["extra.txt"]
    assert [note.path for note in queue.merge_notes(wiki.merge_id)] == ["ansible.cfg"]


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
        approved = queue.approve(runs(queue)[0].id, "operator")
        put(root, **{DNS_VARS: "dns_value: new"})
        third = save(second)
        check_merges(settings, queue)
        assert queue.find_run(approved.id) == approved
        put(root, **{POLICY: "novare_policy: auto"})
        fourth = save(third)
        check_merges(settings, queue)
    replaced = queue.find_run(approved.id)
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
        approved = queue.approve(runs(queue)[0].id, "operator")
        put(root, **{DNS_VARS: "dns_value: new"})
        save(second)
        check_merges(settings, queue)
    # The run that asks for itself keeps its reasons, and with them its approval.
    assert queue.find_run(approved.id) == approved
    other = next(run for run in runs(queue) if run.hosts == (DNS,))
    assert (other.base, other.status, other.reasons) == (second, "waiting", (SERIAL,))


def test_an_unrelated_merge_keeps_the_repeat_of_an_interrupted_serial_run(remote):
    root, save, settings, queue = remote
    put(root, **{"playbooks/wiki.yml": SERIAL_WIKI})
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_VARS: "novare_policy: ask\nvalue: second"})
        second = save(first)
        check_merges(settings, queue)
        put(root, **{WIKI2_VARS: "value: second"})
        third = save(second)
        check_merges(settings, queue)
        [run] = [run for run in runs(queue) if run.hosts == (WIKI2,)]
        assert run.reasons == (SERIAL,)
        queue.approve(run.id, "me")
        queue.start_next()
        queue.recover()
        [repeat] = [run for run in runs(queue) if run.hosts == (WIKI2,)]
        put(root, **{"README.md": "An unrelated change"})
        save(third)
        check_merges(settings, queue)
    assert queue.find_run(repeat.id) == repeat
    assert repeat.status == "ready"


def test_an_unrelated_merge_keeps_an_approved_run_that_holds_a_removed_host(remote):
    root, save, settings, queue = remote
    first = save()
    inventory = root / "inventory/hosts.yml"
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: change}"})
        second = save(first)
        check_merges(settings, queue)
        queue.start_next()
        queue.recover()
        put(root, **{"inventory/hosts.yml": inventory.read_text().replace(f"{WIKI}: , ", "")})
        third = save(second)
        check_merges(settings, queue)
        [run] = runs(queue)
        assert (run.hosts, run.status, run.reasons) == ((WIKI, WIKI2), "waiting", (LEFT,))
        queue.approve(run.id, "me")
        put(root, **{"README.md": "An unrelated change"})
        save(third)
        check_merges(settings, queue)
    assert queue.find_run(run.id).status == "ready"


def test_serial_starts_and_stops_applying_to_a_queued_run(remote):
    root, save, settings, queue = remote
    put(root, **{"playbooks/wiki.yml": SERIAL_WIKI})
    tip = save()

    def merge(**files):
        nonlocal tip
        put(root, **files)
        tip = save(tip)
        check_merges(settings, queue)
        [run] = [run for run in runs(queue) if run.hosts == (WIKI2,)]
        return run.status, run.reasons

    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_VARS: "value: second"})
        tip = save(tip)
        check_merges(settings, queue)
        assert merge(**{WIKI2_VARS: "value: third"}) == ("ready", ())
        assert merge(**{WIKI_VARS: "novare_policy: ask\nvalue: fourth"}) == ("waiting", (SERIAL,))
        assert merge(**{WIKI_VARS: "value: auto again"}) == ("ready", ())


def test_rewritten_history_asks(remote):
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
        approved = queue.approve(runs(queue)[0].id, "operator")
        put(root, **{"README.md": "An unrelated change"})
        save(newest)
        check_merges(settings, queue)
        assert queue.find_run(approved.id) == approved
        assert len(runs(queue)) == 2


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
        assert queue.find_run(original.id).status == "replaced"
        assert queue.start_next().hosts == (WIKI2,)


def test_planning_error_leaves_queue_unchanged(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "dns_value: change"})
        second = save(first)
        check_merges(settings, queue)
        before = queue.history(), queue.snapshot().deployed, queue.snapshot().problem
        put(root, **{WIKI_TASKS: "- debug: {msg: change}"})
        save(second)

        def fail(*args):
            raise CannotRead("roles/wiki", "can't be read")

        monkeypatch.setattr(merges, "make_plan", fail)
        with pytest.raises(CannotRead):
            check_merges(settings, queue)
    assert (queue.history(), queue.snapshot().deployed, queue.snapshot().problem) == before
    assert queue.snapshot().planned == second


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
        assert queue.snapshot().deployed[DNS] == first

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
        assert queue.snapshot().deployed[DNS] == queue.snapshot().planned


@pytest.mark.parametrize("then", ["restore", "unrelated merge", "revert"])
def test_a_skipped_change_is_remembered_while_no_playbook_reaches_its_host(remote, then):
    root, save, settings, queue = remote
    book = root / "playbooks/dns.yml"
    present = book.read_text()
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "setting: skipped"})
        tip = save(first)
        check_merges(settings, queue)
        [run] = runs(queue)
        queue.skip(run.id)

        remove_dns(root, "playbook")
        tip = save(tip)
        check_merges(settings, queue)
        if then == "unrelated merge":
            put(root, **{WIKI_TASKS: "- debug: {msg: unrelated}"})
            tip = save(tip)
            check_merges(settings, queue)
        elif then == "revert":
            (root / DNS_VARS).unlink()
            tip = save(tip)
            check_merges(settings, queue)
        book.write_text(present)
        save(tip)
        check_merges(settings, queue)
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
def test_a_skipped_change_is_remembered_when_its_playbook_is_removed_again(remote, first_came, reverted):
    root, save, settings, queue = remote
    book = root / "playbooks/dns.yml"
    present = book.read_text()
    tip = first = save()

    def merge():
        nonlocal tip
        tip = save(tip)
        check_merges(settings, queue)

    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "setting: skipped"})
        merge()
        [run] = runs(queue)
        queue.skip(run.id)
        if first_came == "a restore":
            remove_dns(root, "playbook")
            merge()
            book.write_text(present)
            merge()
        else:
            put(root, **{DNS_VARS: "setting: newer"})
            merge()

    queue = Queue(queue.path)  # Novare restarts
    with queue.service():
        remove_dns(root, "playbook")
        merge()
        [held] = runs(queue)
        assert held.status == "waiting"
        assert {SKIPPED, LEFT} <= set(held.reasons)
        if reverted:
            (root / DNS_VARS).unlink()
            merge()
        book.write_text(present)
        merge()
    if reverted:
        assert not runs(queue)
        assert queue.snapshot().deployed[DNS] == tip
    else:
        [run] = runs(queue)
        assert (run.hosts, run.base, run.status) == ((DNS,), first, "waiting")
        assert SKIPPED in run.reasons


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
        assert queue.snapshot().planned == third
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
                    operator.approve(old.id, "operator")
                else:
                    getattr(operator, action)(old.id)
                after_action = operator.snapshot(), operator.history()
            return make_plan(*args)

        with monkeypatch.context() as patch:
            patch.setattr(merges, "make_plan", plan)
            assert check_merges(settings, queue)  # Check again
        assert after_action == (queue.snapshot(), queue.history())
        assert check_merges(settings, queue)
        [new] = runs(queue)
        assert new.commit == third
        if action == "skip":
            assert new.status == "waiting"
            assert SKIPPED in new.reasons


@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_a_failed_host_that_left_the_repo_still_holds_and_can_be_retried(remote, removed):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{"roles/base/tasks/main.yml": "- debug: {msg: shared}"})
        second = save(first)
        check_merges(settings, queue)
        failed = queue.finish(queue.start_next().id, 1)
        assert failed.hosts == (DNS,)

        remove_dns(root, removed)
        put(root, **{f"inventory/host_vars/{WIKI}.yml": "value: later"})
        save(second)
        check_merges(settings, queue)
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
def test_an_interrupted_run_on_a_host_that_left_asks(remote, removed):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: second"})
        second = save(first)
        check_merges(settings, queue)
        queue.start_next()
        remove_dns(root, removed)
        third = save(second)
        queue.recover()  # Novare was stopped during the run, and the host left before it started again
        check_merges(settings, queue)
        [run] = [run for run in runs(queue) if DNS in run.hosts]
        assert (run.commit, run.status, run.reasons) == (second, "waiting", (LEFT,))
        while other := queue.start_next():
            assert DNS not in other.hosts
            queue.finish(other.id, 0)

        queue.approve(run.id, "me")
        put(root, **{WIKI_TASKS: "- debug: {msg: unrelated}"})
        fourth = save(third)
        check_merges(settings, queue)
        assert queue.find_run(run.id).status == "ready"
        assert queue.start_next().id == run.id

        # A retry after the host left is the user's own request, so it doesn't ask
        queue.finish(run.id, 1)
        retried = queue.retry(run.id)
        put(root, **{WIKI_TASKS: "- debug: {msg: another}"})
        save(fourth)
        check_merges(settings, queue)
        assert queue.find_run(retried.id).status == "ready"


@pytest.mark.parametrize("rewritten", [False, True])
@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_a_queued_fix_for_a_removed_host_asks_again(remote, removed, rewritten):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{"roles/base/tasks/main.yml": "- debug: {msg: shared}"})
        second = save(first)
        check_merges(settings, queue)
        queue.finish(queue.start_next().id, 1)
        put(root, **{DNS_VARS: "value: fix"})
        third = save(second)
        check_merges(settings, queue)
        fix = next(run for run in runs(queue) if run.commit == third and DNS in run.hosts)
        assert fix.status == "ready"

        remove_dns(root, removed)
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


@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_a_failed_host_that_comes_back_gets_a_new_run(remote, removed):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: second"})
        second = save(first)
        check_merges(settings, queue)
        failed = queue.finish(queue.start_next().id, 1)

        present = {path: (root / path).read_text() for path in ("inventory/hosts.yml", "playbooks/dns.yml")}
        remove_dns(root, removed)
        third = save(second)
        check_merges(settings, queue)
        put(root, **present)
        newest = save(third)
        check_merges(settings, queue)
    new = next(run for run in runs(queue) if DNS in run.hosts)
    assert queue.find_run(failed.id).status == "replaced"
    assert (new.commit, new.follows, new.status) == (newest, failed.id, "ready")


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

        remove_dns(root, removed)
        put(root, **{WIKI_TASKS: "- debug: {msg: unrelated}"})
        save(second)
        assert check_merges(settings, queue)
        assert queue.find_run(failed.id).critical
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
        wiki = next(item for item in queue.snapshot().opened if item.run.hosts == (WIKI,))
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
        queue.approve(repair.id, "operator")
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
        approved = queue.approve(waiting.id, "operator")

        put(root, **{f"inventory/host_vars/{WIKI}.yml": "novare_policy: ask\nnovare_critical: true"})
        third = save(second)
        assert check_merges(settings, queue)
        assert queue.snapshot().planned == third
        assert queue.find_run(approved.id) == replace(approved, critical_hosts=(WIKI,))


@pytest.mark.parametrize("back", [False, True])
def test_dropping_a_commit_that_was_never_planned_does_not_ask(remote, back):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        broken = root / "playbooks/dns.yml"
        playbook = broken.read_text()
        broken.write_text("[]")
        save(first)
        assert not check_merges(settings, queue)  # Broken, so it's never planned
        if back:
            git(root, "update-ref", "HEAD", first)
            assert not check_merges(settings, queue)
        broken.write_text(playbook)
        put(root, **{DNS_VARS: "value: new"})
        save(first)
        assert check_merges(settings, queue)
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("ready", ())


@pytest.mark.parametrize("rewrite", ["amend", "drop", "another branch"])
def test_a_rewrite_of_a_planned_commit_asks(remote, rewrite):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: planned"})
        planned = save(first)
        check_merges(settings, queue)
        queue.finish(queue.start_next().id, 0)
        put(root, **{DNS_VARS: "value: rewritten"})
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


def test_a_rewrite_is_still_found_after_a_failed_save(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: planned"})
        save(first)
        check_merges(settings, queue)
        queue.finish(queue.start_next().id, 0)
        broken = root / "playbooks/dns.yml"
        playbook = broken.read_text()
        broken.write_text("[]")
        bad = save(first)
        assert not check_merges(settings, queue)
        broken.write_text(playbook)
        put(root, **{DNS_VARS: "value: rewritten"})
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


def test_snapshot_io_failure_leaves_queue_unchanged_and_retries_tip(remote, monkeypatch):
    root, save, settings, queue = remote
    first = save()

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

    real_run, real_open = subprocess.run, Path.open
    opened = set()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: new}"})
        second = save(first)
        before = queue.snapshot(), queue.history()
        for failure in ("timeout", "git", "blob", "write", "playbook", "inventory", "reopen"):
            with monkeypatch.context() as patch:
                patch.setattr(tempfile, "tempdir", str(settings.data))  # So the files to fail are under it
                patch.setattr(subprocess, "run", run)
                patch.setattr(Path, "open", open_file)
                error = NovareError if failure in ("timeout", "git", "blob") else OSError
                with pytest.raises(error):
                    check_merges(settings, queue)
            assert (queue.snapshot(), queue.history()) == before
        assert check_merges(settings, queue)
        assert runs(queue)[0].commit == second


def test_merges_ask_while_it_is_unknown_how_a_run_ended(remote):
    root, save, settings, queue = remote
    first = save()
    with queue.service():
        check_merges(settings, queue)
        put(root, **{DNS_VARS: "value: second"})
        parent = save(first)
        check_merges(settings, queue)
        queue.start_next()
        queue.recover()  # As when its result couldn't be saved
        [repeat] = runs(queue)
        assert (repeat.commit, repeat.status) == (parent, "ready")
        put(root, **{WIKI_TASKS: "- debug: {msg: first}"})
        parent = save(parent)
        check_merges(settings, queue)
        assert repeat in runs(queue)  # This merge left its host alone

        for value in ("older", "older still"):
            put(root, **{DNS_VARS: f"value: {value}"})
            parent = save(parent)
            check_merges(settings, queue)
            [run] = [run for run in runs(queue) if DNS in run.hosts]
            assert (run.commit, run.status, run.reasons) == (parent, "waiting", (UNKNOWN_END,))
            queue.approve(run.id, "me")  # It covers this merge, not the next one

        put(root, **{WIKI_TASKS: "- debug: {msg: unrelated}"})
        save(parent)
        check_merges(settings, queue)
        assert queue.find_run(run.id).status == "ready"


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


def test_fetches_after_the_folder_it_started_in_is_deleted(remote, tmp_path, monkeypatch):
    _, save, settings, queue = remote
    save()
    gone = tmp_path / "gone"
    gone.mkdir()
    with queue.service():
        check_merges(settings, queue)
        monkeypatch.chdir(gone)
        gone.rmdir()
        assert not check_merges(settings, queue)


def test_finishes_a_clone_that_was_cut_short_without_using_an_outer_repo(remote):
    root, save, settings, queue = remote
    tip = save()
    outer = root / ".git" / "outer.git"
    git(root, "init", "--bare", str(outer))
    (outer / "repo.git").mkdir()
    (outer / "repo.git" / "HEAD").write_text("ref: refs/heads/main\n")
    with queue.service():
        assert check_merges(replace(settings, data=outer), queue)
    assert queue.snapshot().planned == tip
    assert git(outer, "for-each-ref") == ""


def test_new_queue_plans_while_paused_and_stays_enabled_after_reopening(remote):
    root, save, settings, _ = remote
    queue = Queue(settings.data / "fresh.db")
    first = save()
    with queue.service():
        assert Queue(queue.path).snapshot().paused
        assert check_merges(settings, queue)
        put(root, **{WIKI_TASKS: "- debug: {msg: changed}"})
        newest = save(first)
        assert check_merges(settings, queue)
        assert queue.snapshot().planned == newest
        assert queue.start_next() is None
        Queue(queue.path).set_paused(False)
        assert not Queue(queue.path).snapshot().paused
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
        assert check_merges(settings, queue), queue.snapshot().problem
        return commit

    permissions, succeeded, action_taken = set(), set(), set()
    deployed = {}

    def check_state():
        nonlocal deployed
        opened = [host for run in runs(queue) for host in run.hosts]
        assert len(opened) == len(set(opened))
        next_deployed = queue.snapshot().deployed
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
            if run.policy == "ask" or run.reasons or host not in present:
                assert (host, run.commit) in permissions
            if exit_code == 0:
                succeeded.add((host, run.commit))
        queue.finish(run.id, exit_code)
        return True

    def handle(run, action):
        if action == "approve":
            queue.approve(run.id, "operator")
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
                    moved = rng.choice((WIKI, DNS))
                    present.symmetric_difference_update({moved})
                    if moved not in present:  # What was allowed before it left no longer counts
                        permissions.difference_update([each for each in permissions if each[0] == moved])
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

import subprocess
import tempfile
from dataclasses import replace
from itertools import count
from pathlib import Path
from shlex import split

import pytest
from conftest import FILES, git, put

from novare import NovareError, merges
from novare.merges import REVERTED, REWRITTEN, SERIAL, SKIPPED, UNKNOWN_END, check_merges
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
ODD_FILE = "roles/wiki/files/caf\udce9.txt"  # Its name isn't UTF-8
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
NO_WIKI2 = {HOSTS: FILES[HOSTS].replace(f", {WIKI2}: ", "")}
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


def skip_a_failed_change(queue, merge):
    """Returns the commit from before the change."""
    first = merge({})
    merge({DNS_VARS: "value: second"})
    queue.skip(queue.finish(queue.start_next().id, 1).id)
    return first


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
            assert env["LC_ALL"] == "C"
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


def test_without_serial_one_hosts_approval_does_not_make_the_other_ask(queue, merge):
    merge({})
    merge({WIKI_VARS: "novare_policy: ask\nvalue: second", WIKI2_VARS: "value: second"})
    assert {run.hosts: run.status for run in runs(queue)} == {(WIKI,): "waiting", (WIKI2,): "ready"}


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


@pytest.mark.parametrize(
    "files",
    [
        pytest.param({"README.md": "An unrelated change"}, id="unrelated"),
        pytest.param({HOSTS: FILES[HOSTS].replace(f"{WIKI}: , ", "")}, id="the other host leaves"),
        pytest.param({WIKI_VARS: "value: second"}, id="the other host stops asking"),
    ],
)
@pytest.mark.parametrize("shared", [False, True])
def test_a_failed_serial_run_stays_failed_until_a_merge_reaches_its_host(queue, merge, shared, files):
    if shared:  # One run holds both hosts
        merge({WIKI_BOOK: SERIAL_WIKI, WIKI_VARS: "novare_policy: ask"})
        merge({WIKI_TASKS: "- debug: {msg: change}"})
    else:
        first = hold_for_serial(queue, merge)
        queue.approve(first.id, "me")
        queue.finish(queue.start_next().id, 0)
    [run] = runs(queue)
    queue.approve(run.id, "me")
    failed = queue.finish(queue.start_next().id, 1)

    merge(files)
    [run] = [run for run in runs(queue) if WIKI2 in run.hosts]
    # The run gets a new number when the other host leaves it.
    assert (run.commit, run.status, run.failure) == (failed.commit, "failed", failed.failure)


def test_a_failed_serial_run_gives_way_to_a_plan_with_a_new_reason(queue, merge):
    first = hold_for_serial(queue, merge)
    queue.approve(first.id, "me")
    queue.finish(queue.start_next().id, 0)
    queue.approve(runs(queue)[0].id, "me")
    failed = queue.finish(queue.start_next().id, 1)

    merge({WIKI2_VARS: "value: second\nnovare_policy: ask"})  # A policy alone reaches no host
    [run] = runs(queue)
    assert (run.follows, run.status) == (failed.id, "waiting")


def test_a_failed_run_that_did_not_ask_for_serial_follows_its_hosts_policy(queue, merge):
    merge({DNS_VARS: "novare_policy: ask"})
    merge({DNS_VARS: "novare_policy: ask\nvalue: second"})
    queue.approve(runs(queue)[0].id, "me")
    failed = queue.finish(queue.start_next().id, 1)

    merge({DNS_VARS: "novare_policy: auto\nvalue: second"})
    [run] = runs(queue)
    assert (run.follows, run.status, run.reasons) == (failed.id, "ready", ())


@pytest.mark.parametrize("other", ["done", "skipped"])
def test_a_host_waiting_for_serial_still_waits_after_leaving_the_inventory(queue, merge, other):
    first = hold_for_serial(queue, merge)
    if other == "done":
        queue.approve(first.id, "me")
        queue.finish(queue.start_next().id, 0)
    else:
        queue.skip(first.id)

    merge(NO_WIKI2)
    merge({"README.md": "An unrelated change"})
    assert not runs(queue)
    merge({HOSTS: FILES[HOSTS]})
    [run] = [run for run in runs(queue) if WIKI2 in run.hosts]
    assert (run.status, run.reasons) == ("waiting", (SERIAL,))


def test_a_returning_serial_host_gives_its_reason_once(queue, merge):
    merge({WIKI_BOOK: SERIAL_WIKI, WIKI_VARS: "novare_policy: ask"})
    merge({WIKI_TASKS: "- debug: {msg: change}"})
    merge(NO_WIKI2)
    merge({HOSTS: FILES[HOSTS], WIKI_TASKS: "- debug: {msg: again}"})
    [run] = runs(queue)
    assert (run.hosts, run.reasons.count(SERIAL)) == ((WIKI, WIKI2), 1)


def test_an_approved_serial_run_leaves_no_reason_behind_when_its_host_leaves(queue, merge):
    first = hold_for_serial(queue, merge)
    queue.skip(first.id)
    queue.approve(runs(queue)[0].id, "me")
    merge(NO_WIKI2)
    merge({HOSTS: FILES[HOSTS]})
    [run] = [run for run in runs(queue) if WIKI2 in run.hosts]
    assert (run.status, run.reasons) == ("ready", ())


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


@pytest.mark.parametrize(
    ("text", "critical"), [("$ANSIBLE_VAULT;1.1;AES256\n6162", ()), ("[", (DNS,)), ("- a_list", (DNS,))]
)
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


NO_ACCESS = b"fatal: Could not read from remote repository.\n\nPlease make sure you have access.\n"


def fail_fetch(monkeypatch, output):
    real_run = subprocess.run

    def run(command, **options):
        if "fetch" in command:
            return subprocess.CompletedProcess(command, 128, b"", output)
        return real_run(command, **options)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize(
    ("output", "reason"),
    [
        (
            b"Warning: Identity file /srv/key not accessible.\r\n"
            b"git@example.com: Permission denied (publickey).\r\n" + NO_ACCESS,
            "Warning: Identity file /srv/key not accessible.\n"
            "git@example.com: Permission denied (publickey).",
        ),
        (
            b"@@@@@@@@\r\n@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\r\n@@@@@@@@\r\n"
            b"Host key verification failed.\r\n" + NO_ACCESS,
            "@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\nHost key verification failed.",
        ),
        (
            b"remote: \nremote: No such project.\nremote: \nremote: =====\n\n" + NO_ACCESS,
            "remote: No such project.",
        ),
        (
            b"fatal: could not read Password for 'https://fake-token@example.com': No prompts\n",
            "fatal: could not read Password for 'https://example.com': No prompts",
        ),
        (
            b"fatal: unable to access 'https://git:fake-pa/ss@word@example.com/a.git/': URL rejected\n",
            "fatal: unable to access 'https://example.com/a.git/': URL rejected",
        ),
        (
            b"fatal: unable to access 'https://example.com/a.git?token=fake-token/': Could not connect\n",
            "fatal: unable to access 'https://example.com/a.git': Could not connect",
        ),
        (
            b"git:fake-pa/ss@example.com: Permission denied (publickey).\r\n" + NO_ACCESS,
            "example.com: Permission denied (publickey).",
        ),
        (
            b"fatal: Failed to connect to example.com port 443 after 21 ms: Could not connect\n",
            "fatal: Failed to connect to example.com port 443: Could not connect",
        ),
        # Not an address, so it stays whole
        (b"error: '/srv/a:b@caf\xe9' is not there\n", r"error: '/srv/a:b@caf\xe9' is not there"),
        (b"", "Git stopped with code 128."),
    ],
)
def test_a_failed_fetch_says_why_without_a_login(settings, queue, merge, monkeypatch, output, reason):
    merge({})
    fail_fetch(monkeypatch, output)
    with pytest.raises(NovareError) as error:
        check_merges(settings, queue)
    assert str(error.value) == f"Can't fetch the branch. {reason}"


@pytest.mark.parametrize(
    ("address", "shown"),
    [
        ("https://git:fake pa/ss@example.com/a.git", "<repo>"),
        ("https://example.com/a.git?token=fake@token", "<repo>"),
        ("/srv/my repos/ansible", "/srv/my repos/ansible"),  # A path holds no secret
    ],
)
def test_a_failed_fetch_leaves_out_an_address_no_pattern_can_clean(
    settings, queue, merge, monkeypatch, address, shown
):
    merge({})
    fail_fetch(monkeypatch, f"fatal: unable to access '{address}/'\n".encode())
    with pytest.raises(NovareError) as error:
        check_merges(replace(settings, repo=address), queue)
    assert str(error.value) == f"Can't fetch the branch. fatal: unable to access '{shown}/'"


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
    merge({WIKI_VERSION: "wiki_version: 2.0.0", "inventory/group_vars/wiki/novare.yml": "novare_policy: ask"})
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
    added = {
        HOSTS: FILES[HOSTS].replace(f"{WIKI2}: ", f"{WIKI2}: , {WIKI3}: "),
        f"inventory/host_vars/{WIKI3}.yml": "novare_policy: ask",
    }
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


@pytest.mark.parametrize("approved", [False, True])
def test_a_rewrite_still_asks_after_its_host_left_the_inventory(repo, settings, queue, merge, approved):
    root, save = repo
    first = merge({})
    merge({DNS_VARS: "value: planned"})
    put(root, {DNS_VARS: "value: rewritten"})
    save(first)
    assert check_merges(settings, queue)
    if approved:  # The approval was for that run alone
        [run] = [run for run in runs(queue) if DNS in run.hosts]
        queue.approve(run.id, "me")

    merge(NO_DNS)
    merge({HOSTS: FILES[HOSTS]})
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert (run.status, run.approved_by) == ("waiting", None)
    assert REWRITTEN in run.reasons


def test_a_change_the_branch_dropped_leaves_no_reason_behind(repo, settings, queue, merge):
    root, save = repo
    first = merge({})
    merge({DNS_VARS: "value: planned"})
    put(root, {DNS_VARS: "value: rewritten"})
    save(first)
    assert check_merges(settings, queue)

    git(root, "update-ref", "HEAD", first)  # Back to what's deployed
    assert check_merges(settings, queue)
    merge({DNS_VARS: "value: later"})
    [run] = runs(queue)
    assert (run.status, run.reasons) == ("ready", ())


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


@pytest.mark.parametrize(
    "shared",
    [{"roles/base/tasks/main.yml": "- debug: {msg: shared}"}, {"roles/base/files/caf\udce9.txt": "shared"}],
    ids=["tasks", "name that isn't UTF-8"],
)
def test_new_merge_cannot_deploy_a_shared_path_with_an_open_failure(queue, merge, shared):
    merge({})
    merge(shared)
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


def test_a_failed_change_to_a_file_whose_name_isnt_utf8_keeps_the_queue_readable(queue, merge):
    first = merge({})
    merge({ODD_FILE: "one"})
    failed = queue.finish(queue.start_next().id, 1)
    assert queue.snapshot().failed_paths == {host: {ODD_FILE} for host in (WIKI, WIKI2)}
    queue.retry(failed.id)
    queue.finish(queue.start_next().id, 1)

    # The name still matches Git's, so changing the file again isn't taken for a revert.
    merge({ODD_FILE: "two"})
    [fix] = runs(queue)
    assert (fix.status, fix.reasons) == ("ready", ())
    merge({ODD_FILE: None})
    reverts = runs(queue)
    assert [(run.base, run.status, run.reasons) for run in reverts] == [(first, "waiting", (REVERTED,))] * 2
    assert queue.find_run(fix.id).status == "replaced"
    for run in reverts:
        queue.skip(run.id)
    assert queue.snapshot().skipped.keys() == {WIKI, WIKI2}


@pytest.mark.parametrize("between", [None, {WIKI_TASKS: "- debug: {msg: unrelated}"}])
def test_a_revert_asks_after_its_failed_run_was_skipped(queue, merge, between):
    first = skip_a_failed_change(queue, merge)
    if between:
        merge(between)

    newest = merge({DNS_VARS: None})
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert (run.hosts, run.commit, run.base, run.status) == ((DNS,), newest, first, "waiting")
    assert REVERTED in run.reasons


@pytest.mark.parametrize("removed", ["host", "playbook"])
def test_a_revert_after_a_skip_still_asks_once_its_host_comes_back(queue, merge, removed):
    first = skip_a_failed_change(queue, merge)

    merge({**LEFT_REPO[removed], DNS_VARS: None})
    merge({path: FILES[path] for path in (HOSTS, DNS_BOOK)})
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert (run.base, run.status) == (first, "waiting")
    assert REVERTED in run.reasons


def test_a_skipped_revert_stays_skipped_until_a_merge_reaches_its_host(queue, merge):
    first = skip_a_failed_change(queue, merge)
    merge({DNS_VARS: None})
    queue.skip(next(run for run in runs(queue) if DNS in run.hosts).id)

    merge({WIKI_TASKS: "- debug: {msg: unrelated}"})
    assert DNS not in {host for run in runs(queue) for host in run.hosts}
    assert queue.snapshot().deployed[DNS] == first

    merge({DNS_VARS: "value: third"})
    [run] = [run for run in runs(queue) if DNS in run.hosts]
    assert (run.status, run.reasons) == ("waiting", (SKIPPED,))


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

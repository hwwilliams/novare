import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from novare.check import check
from novare.repo import Repo


def play(**keys):
    return json.dumps([{"name": "Wiki", "hosts": "wiki", **keys}])


def test_a_repo_that_follows_the_layout(write_repo):
    assert check(Repo(write_repo())) == []


def test_the_example_follows_the_layout():
    assert check(Repo(Path(__file__).parents[1] / "example")) == []


@pytest.mark.parametrize(
    ("changes", "where", "what"),
    [
        ({"playbooks/extra.YML": "[]"}, "playbooks/extra.YML", "would miss"),
        ({"playbooks/extra.json": "[]"}, "playbooks/extra.json", "would miss"),
        ({"playbooks/.extra.yml": "[]"}, "playbooks/.extra.yml", "start with a dot"),
        ({"playbooks/.later/new.yml": "[]"}, "playbooks/.later", "would miss"),
        ({"playbooks/extra": "[]"}, "playbooks/extra", "would miss"),
        ({"inventory/web.yml": "web: {host: {web-01.example.com: }}"}, "inventory/", "leaves out: Skipping"),
        ({"inventory/web.yml": "wiki: {hosts: {wiki: }}"}, "playbooks/wiki.yml", "also a host"),
        ({"requirements.yml": "example.docker"}, "requirements.yml", "a list of roles"),
        ({"requirements.yml": "[example.docker, example.docker, firewall]"}, "requirements.yml", "twice"),
        ({"inventory/hosts.yml": None, "inventory/group_vars/wiki/vault.yml": None}, "inventory/", "has no"),
        ({"inventory/hosts.yml": None}, "inventory/", "has no inventory file"),
        ({"inventory/hosts.yml": "a: [b"}, "inventory/hosts.yml", "can't be read"),
        ({"inventory/web.yml": "$HOME: {hosts: {web-01.example.com: }}"}, "inventory/", "variable"),
        ({"playbooks/wiki.yml": None, "playbooks/dns.yml": None}, "playbooks/", "no playbooks"),
        ({"playbooks/later/new.yml": "[]"}, "playbooks/later", "would miss"),
        ({"playbooks/site.yml": "- import_playbook: dns.yml"}, "playbooks/site.yml", "imports another"),
        ({"requirements.yml": "roles: [{version: 1}]"}, "requirements.yml", "can't be read"),
        # Ansible's parser raises a TypeError for the first of these, and its own error for the second
        ({"requirements.yml": "roles: [{src: 5}]"}, "requirements.yml", "can't be read"),
        ({"requirements.yml": "['a,b,c,d']"}, "requirements.yml", "can't be read"),
        ({"inventory/web.yml": 'dns: {hosts: {"all ": }}'}, "inventory/", "The host name 'all ' has a space"),
        ({"requirements.yml": "- src: !vault abc"}, "requirements.yml", "an encrypted value"),
        ({"requirements.yml": "- name: !vault abc"}, "requirements.yml", "an encrypted value"),
        ({"requirements.yml": "- role: !vault abc"}, "requirements.yml", "an encrypted value"),
        ({"requirements.yml": "!vault abc"}, "requirements.yml", "an encrypted value"),
        ({"requirements.yml": "roles: !vault abc"}, "requirements.yml", "an encrypted value"),
        ({"requirements.yml": "collections: !vault abc"}, "requirements.yml", "an encrypted value"),
    ],
)
def test_one_problem_in_a_file(write_repo, changes, where, what):
    [problem] = check(Repo(write_repo(changes)))
    assert problem.where == where
    assert what in problem.what


@pytest.mark.parametrize(
    ("content", "what"),
    [
        ("a: [b", "can't be read"),
        ("hosts: wiki", "isn't a list of plays"),
        ("[]", "has no plays"),
        (play(pre_tasks=[{"include_role": "name='base"}]), "task in `pre_tasks`"),
        (
            play(pre_tasks=[{"include_role": {"name": "base", "apply": {"vars": {}}}}]),
            "in `pre_tasks` settings",
        ),
        (
            play(pre_tasks=[{"block": [{"import_role": {"name": "base"}}], "environment": {"A": "1"}}]),
            "in `pre_tasks` settings",
        ),
        (
            play(pre_tasks=[{"block": [{"import_role": {"name": "base"}, "vars": {"a": 1}}]}]),
            "in `pre_tasks` settings",
        ),
        (play(roles=["../../gone.old"]), "the role `../../gone.old`"),
        (play(roles="base"), "`roles` isn't a list"),
        (play(pre_tasks=["base"]), "`pre_tasks` isn't a list"),
        (play(hosts=None), "has no `hosts`"),
        (play(hosts="wiki-01.example.com"), "isn't a group"),
        (play(hosts=["wiki", "!gone"]), "targets `!gone`"),
        (play(hosts=[["wiki"]]), "`hosts` isn't"),
        ("- {hosts: wiki, roles: [{role: !vault abc}]}", "an encrypted value"),
        ("- {hosts: wiki, 1: 2}", "isn't a list of plays"),
        ("- {hosts: wiki, pre_tasks: [{block: [{1: 2}]}]}", "in `pre_tasks` with a key that isn't text"),
        (
            "- {hosts: wiki, pre_tasks: [{block: [{import_role: {name: base}, 1: 2}]}]}",
            "in `pre_tasks` with a key that isn't text",
        ),
        (
            "- {hosts: wiki, post_tasks: [{block: [], always: [{on: 2}]}]}",
            "in `post_tasks` with a key that isn't text",
        ),
        (play(environment={"A": "1"}), "settings in `environment`"),
        (play(roles=[{"tags": "app"}]), "a role without a name"),
        (play(roles=[{"role": ["base"]}]), "a role without a name"),
        (play(pre_tasks=[{"include_role": {"name": 5}}]), "task in `pre_tasks`"),
        (
            play(pre_tasks=[{"block": [{"import_role": {"name": "base"}}, {"debug": {}}]}]),
            "task in `pre_tasks`",
        ),
        (play(hosts="{{ target }}"), "once it runs"),
        (play(tasks=[{"debug": {}}]), "its own `tasks`"),
        (play(vars={"a": 1}), "settings in `vars`"),
        (play(pre_tasks=[{"debug": {}}]), "task in `pre_tasks`"),
        (
            play(post_tasks=[{"import_role": {"name": "base"}, "vars": {"a": 1}}]),
            "a role in `post_tasks` settings",
        ),
        (play(post_tasks=[{"import_role": {"name": "gone"}}]), "the role `gone`"),
        (play(roles=[{"role": "wiki", "wiki_port": 1}]), "`wiki_port`"),
        (play(roles=[{"role": "wiki", "vars": {}}]), "`vars`"),
        (play(roles=["gone"]), "the role `gone`"),
    ],
)
def test_one_problem_in_a_playbook(write_repo, content, what):
    [problem] = check(Repo(write_repo({"playbooks/wiki.yml": content})))
    assert problem.where == "playbooks/wiki.yml"
    assert what in problem.what


def test_a_task_that_names_its_role_in_one_line(write_repo):
    task = {"include_role": "name=base"}
    assert check(Repo(write_repo({"playbooks/wiki.yml": play(pre_tasks=[task])}))) == []


@pytest.mark.parametrize("roles", [["example.tools.wiki"], []])
def test_a_broken_requirements_file_is_reported_when_no_play_needs_it(write_repo, roles):
    changes = {
        "requirements.yml": "roles: 5",
        "playbooks/wiki.yml": play(roles=roles),
        "playbooks/dns.yml": None,
    }
    [problem] = check(Repo(write_repo(changes)))
    assert (problem.where, problem.what) == (
        "requirements.yml",
        "requirements.yml doesn't hold a list of roles.",
    )


def test_an_encrypted_value_that_novare_doesnt_read_is_accepted(write_repo):
    # A planned commit may hold one, and refusing it now would stop every plan that reads that commit
    requirements = "[{name: example.docker, version: !vault abc}, {name: firewall}]"
    assert check(Repo(write_repo({"requirements.yml": requirements}))) == []


def test_hosts_in_two_playbooks(write_repo):
    repo = Repo(write_repo({"playbooks/agent.yml": "- {hosts: docker_hosts, roles: [base]}"}))
    assert [(problem.where, problem.what) for problem in check(repo)] == [
        ("playbooks/agent.yml", "It shares wiki-01.example.com, wiki-02.example.com with playbooks/wiki.yml.")
    ]


def test_an_inventory_script_is_never_run(write_repo, tmp_path):
    root = write_repo({"inventory/run.sh": f"#!/bin/sh\ntouch {tmp_path}/ran\necho '{{}}'"})
    (root / "inventory/run.sh").chmod(0o755)
    assert [problem.where for problem in check(Repo(root))] == ["inventory/"]
    assert not (tmp_path / "ran").exists()


def test_a_folder_that_cannot_be_read_is_not_passed_over(write_repo):
    root = write_repo()
    locked = root / "inventory/group_vars/locked"
    locked.mkdir(parents=True)
    locked.chmod(0)
    try:
        with pytest.raises(PermissionError):
            check(Repo(root))
    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize(
    ("link", "target", "what"),
    [
        ("inventory/loop", "..", "a link to a folder"),
        ("inventory/other.yml", "../../other.yml", "outside the repo"),
        ("inventory/gone.yml", "gone", "isn't a file"),
        # A file that check never opens, but Ansible may
        ("inventory/group_vars/nobody.yml", "../../../other.yml", "outside the repo"),
        ("playbooks/other.yml", "../../other.yml", "outside the repo"),
    ],
)
def test_a_link_out_of_the_repo(write_repo, tmp_path, link, target, what):
    root = tmp_path / "repo"
    write_repo()
    root.mkdir()
    for name in ("requirements.yml", "inventory", "playbooks", "roles"):
        (tmp_path / name).rename(root / name)
    (tmp_path / "other.yml").write_text("[]")
    (root / link).symlink_to(target)
    [problem] = check(Repo(root))
    assert problem.where == link
    assert what in problem.what


@pytest.mark.parametrize(
    "path",
    [
        "inventory/$NOVARE_EXAMPLE.yml",
        "inventory/group_vars/wiki/$NOVARE_EXAMPLE.yml",
        "inventory/host_vars/$NOVARE_EXAMPLE/main.yml",
    ],
)
@pytest.mark.parametrize("value", ["hosts", "gone"])
def test_a_file_named_like_a_set_variable_is_refused(write_repo, monkeypatch, path, value):
    # Ansible would look for another name: one that's there, or one that isn't
    monkeypatch.setenv("NOVARE_EXAMPLE", value)
    [problem] = check(Repo(write_repo({path: "novare_policy: ask"})))
    assert "$NOVARE_EXAMPLE" in problem.where
    assert problem.what == f"{problem.where} has a name that holds an environment variable."


@pytest.mark.parametrize("kind", ["host", "group"])
@pytest.mark.parametrize("name", [".", "..", "web/01", "web\x0001", "web\xa001"])
def test_a_name_novare_cant_use_is_refused(write_repo, kind, name):
    inventory = {"wiki": {"hosts": {name: None}}} if kind == "host" else {name: {}}
    [problem] = check(Repo(write_repo({"inventory/web.yml": json.dumps(inventory)})))
    assert problem.where == "inventory/"
    assert problem.what.startswith(f"The {kind} name {name!r} ")


@pytest.mark.parametrize("kind", ["host", "group"])
@pytest.mark.parametrize(("name", "read"), [("80", "80"), ("on", "True"), ("null", "None"), ("1.5", "1.5")])
def test_a_setting_whose_name_isnt_text_is_refused(write_repo, kind, name, read):
    setting = f"{{{name}: x, kept: y}}"
    group = f"{{hosts: {{web: {setting}}}}}" if kind == "host" else f"{{vars: {setting}}}"
    [problem] = check(Repo(write_repo({"inventory/web.yml": f"web_servers: {group}"})))
    assert problem.where == "inventory/"
    owner = "web" if kind == "host" else "web_servers"
    assert (
        problem.what == f"The {kind} {owner!r} has a setting whose name YAML reads as `{read}`, not as text."
    )
    assert problem.fix == "Rename the setting, or remove it."


def test_a_number_may_name_something_inside_a_setting(write_repo):
    inventory = "wiki: {vars: {ports: {80: http}}}"
    assert check(Repo(write_repo({"inventory/web.yml": inventory}))) == []


@pytest.mark.parametrize("name", ["!app", "&app", "!", "&"])
def test_a_host_name_that_ansible_reads_as_a_pattern_is_refused(write_repo, name):
    inventory = json.dumps({"wiki": {"hosts": {name: None}}})
    [problem] = check(Repo(write_repo({"inventory/web.yml": inventory})))
    assert problem.where == "inventory/"
    assert problem.what.startswith(f"The host name {name!r} starts with `!` or `&`")


def test_a_host_may_keep_a_name_that_only_looks_like_a_pattern(write_repo):
    names = ["~web.*", "@x", "web*", "web?", "a:b", "a,b", "#c", "-x", "a b", "web1:&db", "a!b"]
    # A group's name never limits a run, so it may start with either.
    inventory = json.dumps({"wiki": {"hosts": dict.fromkeys(names)}, "!spare": {}, "&spare": {}})
    assert check(Repo(write_repo({"inventory/web.yml": inventory}))) == []


@pytest.mark.parametrize("name", ["dns\n01", "dns-01\xa0"])
def test_a_targeted_hosts_unprintable_name_is_one_problem(write_repo, name):
    inventory = json.dumps({"dns": {"hosts": {name: None}}})
    [problem] = check(Repo(write_repo({"inventory/web.yml": inventory})))
    assert "can't be printed" in problem.what


@pytest.mark.parametrize("name", [".", "..", "../../playbooks/wiki"])
def test_a_host_name_never_finds_files_outside_its_own(write_repo, name):
    repo = Repo(write_repo({"inventory/host_vars/wiki-01.example.com.yml": "a: 1"}))
    assert repo.variable_files("host_vars", name) == []


def test_plugins_in_the_users_home_are_left_out(write_repo, tmp_path):
    planted = f"open({str(tmp_path / 'ran')!r}, 'w')"
    root = write_repo({f".ansible/plugins/{kind}/yaml.py": planted for kind in ("vars", "inventory")})
    done = run_check(root, env={**os.environ, "HOME": str(tmp_path)})
    assert (done.returncode, done.stderr) == (0, "")
    assert not (tmp_path / "ran").exists()


def run_check(root, **options):
    # Ansible reads its settings once per process, so this needs one of its own
    command = [sys.executable, "-c", "from novare.cli import main; raise SystemExit(main(['check']))"]
    return subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=60, **options)


def test_the_repos_ansible_settings_are_left_out(write_repo, tmp_path):
    planted = f"open({str(tmp_path / 'ran')!r}, 'w')"
    settings = "[defaults]\ninventory_plugins = plugins\nforks = many\nlog_path = log"
    root = write_repo({"ansible.cfg": settings, "plugins/yaml.py": planted})
    done = run_check(root)
    assert (done.returncode, done.stderr) == (0, "")
    assert not (tmp_path / "ran").exists()
    assert not (root / "log").exists()


@pytest.mark.parametrize(
    ("files", "where"),
    [
        ({"playbooks/caf\udce9/new.yml": "[]"}, "playbooks/caf\\udce9"),
        (
            {
                "inventory/db.yml": "db: {hosts: {db-01.example.com: }}",
                "playbooks/caf\udce9.yml": "- {hosts: db, roles: [app]}",
            },
            "playbooks/caf\\udce9.yml",
        ),
        ({"inventory/caf\udce9.yml": "a: [b"}, "inventory/caf\\udce9.yml"),
    ],
)
def test_a_problem_with_a_name_that_isnt_utf8_is_saved(history, commit, queue, run_step, files, where):
    root, _ = history
    first = commit()
    run_step()
    second = commit(files, first)
    busy, trouble = run_step()
    assert not busy
    assert f"\n{where}\n" in trouble
    assert (queue.snapshot().problem.commit, queue.snapshot().planned) == (second, first)
    assert not queue.history()

    # Taking the file out again is enough to carry on
    for path in files:
        (root / path).unlink()
    third = commit(parent=second)
    run_step()
    assert (queue.snapshot().problem, queue.snapshot().planned) == (None, third)


def test_a_readable_file_with_a_name_that_isnt_utf8_stays_deployable(history, commit, queue, run_step):
    root, _ = history
    name = "inventory/caf\udce9.yml"
    first = commit({name: "db: {hosts: {db-01.example.com: }}"})
    run_step()
    assert queue.snapshot().planned == first
    (root / name).unlink()
    # Planning the next commit reads the deployed one, so reading a commit must not refuse the name
    second = commit(parent=first)
    run_step()
    assert (queue.snapshot().problem, queue.snapshot().planned) == (None, second)

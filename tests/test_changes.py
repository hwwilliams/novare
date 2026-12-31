from textwrap import dedent

import pytest
from conftest import put

from novare.changes import Changes, PlaybookChange, find_changes, find_expressions, read_expressions
from novare.repo import Repo

WEB = "web-01.example.com"
PEER = "web-02.example.com"
WORKER = "worker-01.example.com"
IDLE = "idle-01.example.com"
BOOK = "playbooks/web.yml"
OTHER = "playbooks/worker.yml"
TASKS = "roles/web/tasks/main.yml"
SOURCE = "inventory/hosts.yml"
GROUP = "inventory/group_vars/web.yml"
HOST = f"inventory/host_vars/{WEB}/main.yml"
VAULT = "$ANSIBLE_VAULT;1.1;AES256\n"
INVENTORY = f"web: {{hosts: {{{WEB}: , {PEER}: }}}}\nworker: {{hosts: {{{WORKER}: }}}}"
FILES = {
    SOURCE: INVENTORY,
    BOOK: "- {hosts: web, roles: [web]}",
    OTHER: "- {hosts: worker, roles: [worker]}",
    TASKS: '- debug: {msg: "{{ web_port }}"}',
    "roles/worker/tasks/main.yml": "[]",
    "requirements.yml": "roles: [{name: example.external, version: '1'}]",
}


@pytest.fixture
def plan(tmp_path):
    def run(changes, baseline=None):
        old = {**FILES, **(baseline or {})}
        for folder, files in (("before", old), ("after", {**old, **changes})):
            put(
                tmp_path / folder, {p: v if v is None else dedent(v).strip() + "\n" for p, v in files.items()}
            )
        return find_changes(Repo(tmp_path / "before"), Repo(tmp_path / "after"), changes)

    return run


def test_playbook_and_role_changes_have_all_the_books_hosts(plan):
    changed = {BOOK: "- {hosts: web, roles: [web], serial: 1}", TASKS: "[]"}
    assert plan(changed) == Changes(
        (PlaybookChange(BOOK, frozenset({WEB, PEER}), frozenset(changed), frozenset()),), ()
    )


@pytest.mark.parametrize(
    ("file", "text"),
    [
        ("meta/main.yml", "dependencies: [{role: helper}]"),
        ("tasks/alternate.yml", "- block: [{ansible.builtin.include_role: {name: helper}}]"),
        ("handlers/main.yml", "- block: []\n  rescue: [{ansible.legacy.import_role: 'name=helper'}]"),
        ("tasks/main.yml", "- action: include_role name=helper"),
        ("tasks/main.yml", "- action: include_role role=helper"),
        ("tasks/main.yml", "- action: {module: include_role, name: helper}"),
        ("tasks/main.yml", "- local_action: import_role name=helper"),
        ("tasks/main.yml", "- action: |\n    include_role\n    name=helper"),
        ("tasks/main.yml", "- action: {module: include_role name=helper}"),
        ("tasks/main.yml", "- local_action: {module: import_role name=helper}"),
        ("tasks/main.yml", "- action: {module: include_role}\n  args: {name: helper}"),
        ("tasks/main.yml", "- include_role:\n  args: {name: helper}"),
    ],
)
def test_role_dependencies_follow_static_roles_and_cycles(plan, file, text):
    path = "roles/leaf/tasks/main.yml"
    result = plan(
        {path: "[]"},
        {
            f"roles/web/{file}": text,
            "roles/helper/tasks/main.yml": "- import_role: {name: leaf}",
            "roles/leaf/meta/main.yml": "dependencies: [web]",
        },
    )
    assert result == Changes(
        (PlaybookChange(BOOK, frozenset({WEB, PEER}), frozenset({path}), frozenset()),), ()
    )


@pytest.mark.parametrize("where", [BOOK, TASKS])
def test_data_that_looks_like_an_include_brings_in_no_role(plan, where):
    data = "set_fact: {saved: {include_role: {name: helper}}}"
    text = f"- {{hosts: web, tasks: [{{{data}}}]}}" if where == BOOK else f"- {data}"
    path = "roles/helper/tasks/main.yml"
    assert plan({path: "[]"}, {where: text}).playbooks == ()


@pytest.mark.parametrize(
    ("where", "text"),
    [
        (BOOK, '- {hosts: web, roles: ["{{ chosen_role }}"]}'),
        (TASKS, '- include_role: {name: "{{ chosen_role }}"}'),
    ],
)
def test_templated_role_name_is_unsure(plan, where, text):
    path = "roles/helper/tasks/main.yml"
    [run] = plan({path: "[]"}, {where: text}).playbooks
    assert run.playbook == BOOK
    assert run.hosts == {WEB, PEER}
    assert run.reasons == {"A role name can't be followed."}


@pytest.mark.parametrize(
    "task",
    [
        "- action: include_role role=web\n  args: {name: helper}",
        "- action: {module: include_role, role: web, args: {name: helper}}",
        "- action: {module: include_role name=web, name: helper}",
        "- action: {module: include_role role=web}\n  args: {name: helper}",
        "- action: {module: include_role, role: web}\n  args: {name: helper}",
        "- include_role: {role: web}\n  args: {name: helper}",
    ],
)
def test_a_role_with_two_different_names_is_unsure(plan, task):
    [run] = plan({"roles/helper/tasks/main.yml": "[]"}, {TASKS: task}).playbooks
    assert run.reasons == {"A role name can't be followed."}


def test_known_files_that_never_deploy(plan):
    paths = {
        "operations/update.yml",
        "docs/design.md",
        ".github/workflows/ci.yml",
        "README.md",
        "LICENSE",
        ".gitignore",
        "roles/web/README",
        "roles/web/guide.md",
        "roles/web/LICENSE",
        "roles/web/molecule/default/converge.yml",
        "roles/web/tests/test.yml",
    }
    assert plan(dict.fromkeys(paths, "changed")) == Changes((), ())


@pytest.mark.parametrize(
    "path", [GROUP, "inventory/group_vars/web/main.yml", "inventory/group_vars/all/ports.yml"]
)
def test_group_vars_reach_roles_by_name(plan, path):
    [run] = plan({path: "web_port: 81"}).playbooks
    assert (run.playbook, run.hosts, run.paths, run.reasons) == (BOOK, {WEB, PEER}, {path}, set())


def test_inventory_and_role_defaults_can_chain_on_one_host(plan):
    [run] = plan(
        {GROUP: "source_port: 81"},
        {
            GROUP: "source_port: 80",
            HOST: 'third_port: "{{ second_port }}"\nsecond_port: "{{ source_port }}"',
            "roles/web/defaults/main.yml": 'web_port: "{{ fourth_port }}"\nfourth_port: "{{ third_port }}"',
        },
    ).playbooks
    assert (run.playbook, run.hosts, run.reasons) == (BOOK, {WEB}, set())


def test_a_group_value_that_a_host_overrides_is_not_followed(plan):
    [run] = plan(
        {"inventory/group_vars/all.yml": "shared_port: 81"},
        {
            "inventory/group_vars/all.yml": "shared_port: 80",
            GROUP: 'web_port: "{{ shared_port }}"',
            HOST: "web_port: 8080",
        },
    ).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {PEER})


def test_a_variables_folder_named_like_a_file_belongs_to_its_group(plan):
    path = f"{GROUP}/main.yml"
    [run] = plan({path: "web_port: 81"}, {path: "web_port: 80"}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})


@pytest.mark.parametrize(
    ("kept", "folder", "hosts"),
    [
        (GROUP, "inventory/group_vars/web/main.yml", {WEB, PEER}),
        (f"inventory/host_vars/{WEB}.yml", HOST, {WEB}),
    ],
)
@pytest.mark.parametrize("added", [True, False])
@pytest.mark.parametrize("text", ["ansible_user: deploy", "novare_policy: ask"])
def test_a_folder_that_hides_or_shows_a_variables_file_is_unsure(plan, kept, folder, hosts, added, text):
    baseline = {kept: text} if added else {kept: text, folder: "unused: 1"}
    [run] = plan({folder: "unused: 1" if added else None}, baseline).playbooks
    reason = (
        f"Ansible now skips {kept}, which is still there."
        if added
        else f"Ansible now reads {kept}, which it skipped before."
    )
    assert (run.playbook, run.hosts, run.paths) == (BOOK, hosts, {folder})
    assert run.reasons == {reason}


def test_a_hidden_variables_file_keeps_the_other_reasons(plan):
    folder = "inventory/group_vars/web/main.yml"
    [run] = plan({folder: "ansible_user: example"}, {GROUP: "web_port: 80"}).playbooks
    assert run.reasons == {
        f"Ansible now skips {GROUP}, which is still there.",
        "An Ansible setting changed.",
    }


def test_a_variables_file_for_a_group_without_hosts_is_reported(plan):
    path = "inventory/group_vars/nobody.yml"
    result = plan({path: "a: 1 # Changed"}, {path: "a: 1"})
    assert not result.playbooks
    assert [item.reason for item in result.untied] == ["The group nobody has no hosts."]


def test_a_group_setting_does_not_report_hosts_without_a_playbook(plan):
    source = f"{INVENTORY}\nidle: {{hosts: {{{IDLE}: }}}}"
    path = "inventory/group_vars/all.yml"
    result = plan({path: "web_port: 81"}, {path: "web_port: 80", SOURCE: source})
    assert {run.playbook for run in result.playbooks} == {BOOK}
    assert not result.untied


@pytest.mark.parametrize("task", ["- debug: var=web_port", "- debug: {var: web_port}"])
def test_printing_a_setting_is_no_reason_to_run(plan, task):
    result = plan({GROUP: "web_port: 81"}, {TASKS: task})
    assert not result.playbooks
    assert [item.path for item in result.untied] == [GROUP]


@pytest.mark.parametrize(
    ("where", "text"),
    [
        (TASKS, "- {debug: {msg: hello}, when: \"'{{ greeting }}' == 'Hello'\"}"),
        ("roles/web/templates/index.j2", "{% if lookup('pipe', 'echo {{ greeting }}') %}{% endif %}"),
    ],
)
def test_a_template_inside_quotes_uses_its_variables(plan, where, text):
    [run] = plan({GROUP: "greeting: Hello"}, {where: text}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})


def test_role_templates_use_inventory_variables(plan):
    [run] = plan({GROUP: "greeting: Hello"}, {"roles/web/templates/index.j2": "{{ greeting }}"}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})


def test_an_installed_role_might_use_a_variable_that_local_roles_do_not(plan):
    result = plan({GROUP: "external_port: 81"}, {BOOK: "- {hosts: web, roles: [web, example.external]}"})
    [run] = result.playbooks
    assert (run.playbook, run.hosts, run.reasons) == (
        BOOK,
        {WEB, PEER},
        {"An installed role might use external_port."},
    )
    assert result.untied == ()


def test_an_installed_role_might_use_what_another_playbook_reads(plan):
    result = plan(
        {"inventory/group_vars/all.yml": "web_port: 81"},
        {OTHER: "- {hosts: worker, roles: [example.external]}"},
    )
    assert [(run.playbook, run.reasons) for run in result.playbooks] == [
        (BOOK, set()),
        (OTHER, {"An installed role might use web_port."}),
    ]


def test_an_encrypted_role_name_is_never_decrypted(plan):
    [run] = plan({TASKS: "- include_role: {name: !vault abc}"}).playbooks
    assert run.reasons == {"A role can't be read."}


def test_a_change_in_which_group_wins(plan):
    other = f"zzz: {{hosts: {{{WEB}: }}}}"
    nested = f"zzz: {{hosts: {{{WEB}: }}, children: {{web: }}}}"
    [run] = plan({SOURCE: f"{INVENTORY}\n{nested}"}, {SOURCE: f"{INVENTORY}\n{other}"}).playbooks
    assert WEB in run.hosts


def test_a_new_order_that_changes_which_value_wins_is_a_change(plan):
    first = f"first: {{hosts: {{{WEB}: {{web_port: 80}}}}}}"
    second = f"second: {{hosts: {{{WEB}: {{web_port: 81}}}}}}"
    changed = {SOURCE: f"{INVENTORY}\n{second}\n{first}"}
    [run] = plan(changed, {SOURCE: f"{INVENTORY}\n{first}\n{second}"}).playbooks
    assert run.hosts == {WEB}


def test_a_template_marked_unsafe_is_a_change(plan):
    [run] = plan({GROUP: 'web_port: !unsafe "{{ a }}"'}, {GROUP: 'web_port: "{{ a }}"'}).playbooks
    assert run.hosts == {WEB, PEER}


@pytest.mark.parametrize(
    ("changes", "baseline"),
    [
        (
            {SOURCE: INVENTORY.replace(f"{PEER}: ", f"{PEER}: , web-03.example.com: ")},
            {GROUP: "ansible_host: 192.0.2.1"},
        ),
        ({GROUP: "port: 81\nansible_port: '{{ port }}'"}, {GROUP: "port: 80\nansible_port: '{{ port }}'"}),
    ],
)
def test_changes_that_can_alter_the_connection_are_unsure(plan, changes, baseline):
    [run] = plan(changes, baseline).playbooks
    assert run.reasons == {"An Ansible setting changed."}


def test_a_task_file_can_have_any_name(plan):
    baseline = {
        TASKS: "- import_tasks: more.tasks",
        "roles/web/tasks/more.tasks": "- include_role: {name: helper}",
        "roles/helper/tasks/main.yml": "[]",
    }
    [run] = plan({"roles/helper/tasks/main.yml": "- debug:"}, baseline).playbooks
    assert run.playbook == BOOK


def test_a_condition_that_ends_a_loop_reads_variables(plan):
    task = "- {debug: , loop: [1], loop_control: {break_when: [item == extra]}}"
    [run] = plan({GROUP: "extra: 1"}, {TASKS: task}).playbooks
    assert run.hosts == {WEB, PEER}


def test_an_unused_value_is_reported_even_when_another_value_reaches_a_host(plan):
    result = plan({GROUP: "web_port: 81\nunused_value: true"})
    [run] = result.playbooks
    [untied] = result.untied
    assert run.paths == {GROUP}
    assert untied.path == GROUP
    assert "unused_value" in untied.reason


@pytest.mark.parametrize(
    ("where", "expression"),
    [
        (TASKS, "lookup('vars', key)"),
        (TASKS, "vars[key]"),
        (TASKS, "vars.unknown_name"),
        (TASKS, "query('varnames', key)"),
        (BOOK, "q('vars', key)"),
        (BOOK, "\"'{{ vars[key] }}' == '81'\""),
    ],
)
def test_names_built_at_run_time_make_variable_changes_unsure(plan, where, expression):
    task = '- debug: {msg: "{{ ' + expression + ' }}"}'
    if where == BOOK:
        task = "- hosts: web\n  roles: [web]\n  when: " + expression
    [run] = plan({GROUP: "unknown_name: 81"}, {where: task}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})
    assert "built at run time" in next(iter(run.reasons))


@pytest.mark.parametrize("path", [HOST, f"inventory/host_vars/{WEB}.yml"])
def test_host_vars_reach_just_that_host(plan, path):
    [run] = plan({path: "an_unused_host_setting: 81"}).playbooks
    assert (run.playbook, run.hosts, run.reasons) == (BOOK, {WEB}, set())


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (GROUP, "novare_policy: ask", "novare_policy: auto"),
        (HOST, "novare_allow: {}", "novare_allow: {all: [major version]}"),
        (GROUP, "web_port: {a: 1, b: 2}", "web_port: {b: 2, a: 1} # Changed"),
        (SOURCE, INVENTORY, "# changed\n" + "\n".join(reversed(INVENTORY.splitlines()))),
        (SOURCE, INVENTORY, INVENTORY.replace(f"{WEB}: ", f"{WEB}: {{novare_policy: auto}}")),
    ],
)
def test_policy_and_inventory_formatting_changes_do_not_deploy(plan, path, old, new):
    assert plan({path: new}, {path: old}) == Changes((), ())


@pytest.mark.parametrize(("path", "hosts"), [(GROUP, {WEB, PEER}), (HOST, {WEB})])
def test_ansible_settings_are_unsure_for_every_host_in_scope(plan, path, hosts):
    [run] = plan({path: "ansible_user: example"}).playbooks
    assert run.hosts == hosts
    assert run.reasons == {"An Ansible setting changed."}


@pytest.mark.parametrize(("path", "hosts", "unsure"), [(GROUP, {WEB, PEER}, True), (HOST, {WEB}, False)])
def test_whole_vault_file_is_counted_without_reading_its_variables(plan, path, hosts, unsure):
    [run] = plan({path: VAULT + "62"}, {path: VAULT + "61"}).playbooks
    assert (run.playbook, run.hosts, bool(run.reasons)) == (BOOK, hosts, unsure)


@pytest.mark.parametrize("changed", [False, True])
def test_inline_vault_values_are_compared_as_ciphertext(plan, changed):
    old = "web_port: !vault |\n  " + VAULT.replace("\n", "\n  ") + "61"
    new = old.replace("61", "62") if changed else old + "\n# Changed"
    result = plan({GROUP: new}, {GROUP: old})
    assert bool(result.playbooks) is changed
    assert not result.untied


def test_inventory_source_membership_additions_and_removals(plan):
    new = f"web: {{hosts: {{{PEER}: , new-01.example.com: }}}}\nworker: {{hosts: {{{WORKER}: , {WEB}: }}}}"
    result = plan({SOURCE: new})
    assert {run.playbook: run.hosts for run in result.playbooks} == {
        BOOK: {"new-01.example.com"},
        OTHER: {WEB},
    }
    assert result.untied == ()


def test_inventory_source_settings_can_apply_to_hosts_from_another_source(plan):
    source = "inventory/extra.yml"
    [run] = plan({source: "web: {vars: {ansible_user: example}}"}).playbooks
    assert (run.playbook, run.hosts, run.paths) == (BOOK, {WEB, PEER}, {source})
    assert run.reasons == {"An Ansible setting changed."}


def test_each_inventory_source_keeps_its_own_causes(plan):
    extra, other = "inventory/extra.yml", "inventory/worker.yml"
    result = plan({extra: "web: {vars: {setting: 1}}", other: "worker: {vars: {setting: 2}}"})
    assert {run.playbook: run.paths for run in result.playbooks} == {BOOK: {extra}, OTHER: {other}}


def test_removing_the_last_inventory_source_reports_every_host(plan):
    result = plan({SOURCE: None})
    assert not result.playbooks
    assert {item.reason for item in result.untied} == {
        f"{host} left the inventory." for host in (WEB, PEER, WORKER)
    }


def test_removed_hosts_and_hosts_without_a_playbook_are_reported(plan):
    new = f"web: {{hosts: {{{PEER}: }}}}\nworker: {{hosts: {{{WORKER}: }}}}\nidle: {{hosts: {{{IDLE}: }}}}"
    result = plan({SOURCE: new})
    assert not result.playbooks
    assert {entry.reason for entry in result.untied} == {
        f"{WEB} left the inventory.",
        f"{IDLE} has no playbook.",
    }


@pytest.mark.parametrize(
    ("expression", "path"),
    [("hostvars[inventory_hostname].setting", HOST), ("groups['web']", SOURCE), ("groups | to_json", SOURCE)],
)
def test_other_host_reads_are_unsure(plan, expression, path):
    text = INVENTORY.replace(f"{WEB}: ", f"{WEB}: {{setting: 1}}") if path == SOURCE else "setting: 1"
    result = plan({path: text}, {"roles/worker/tasks/main.yml": '- debug: {msg: "{{ ' + expression + ' }}"}'})
    run = next(r for r in result.playbooks if r.playbook == OTHER)
    assert (run.hosts, run.paths) == ({WORKER}, {path})
    assert "another host" in next(iter(run.reasons))


@pytest.mark.parametrize(
    "new",
    [
        "roles: [{name: example.external, version: '2'}]",
        "roles: [{name: example.external, src: 'https://git.example.com/role', version: '1'}]",
        None,
    ],
)
def test_requirements_role_source_and_version_reach_users(plan, new):
    [run] = plan({"requirements.yml": new}, {BOOK: "- {hosts: web, roles: [example.external]}"}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})
    assert run.reasons == ({"A role name can't be followed."} if new is None else set())


def test_collection_change_is_unsure_for_every_playbook(plan):
    old = "collections: [{name: example.tools, version: '1'}]"
    result = plan({"requirements.yml": old.replace("'1'", "'2'")}, {"requirements.yml": old})
    assert {run.playbook for run in result.playbooks} == {BOOK, OTHER}
    assert all(run.reasons == {"A collection changed."} for run in result.playbooks)


def test_unplaced_paths_are_reported(plan):
    paths = {
        BOOK: None,
        "shared.yml": None,
        "ansible.cfg": "[defaults]",
        "library/custom.py": "",
        "filter_plugins/custom.py": "",
        "module_utils/custom.py": "",
        "collections/example.yml": "",
        "roles/unused/tasks/main.yml": "[]",
        "other.yml": "unknown",
    }
    result = plan(paths, {"shared.yml": "shared: true"})
    assert not result.playbooks
    assert {item.path for item in result.untied} == paths.keys()
    assert any(item.reason == f"{WEB} has no playbook." for item in result.untied)


def test_an_unclosed_quote_with_many_backslashes_is_read_quickly():
    # A backslash that the pattern can read two ways doubles the time for each one, so this would never end.
    assert read_expressions(["'" + "\\" * 10_000 + " port"]) == {"port"}


def test_openers_before_one_closer_are_not_copied_once_each():
    text = "{{ " * 1000 + "port }}"
    assert sum(map(len, find_expressions(text))) < 2 * len(text)


SPECIAL = "inventory/group_vars/special.yml"
ALL = "inventory/group_vars/all.yml"
ASKS = {"An Ansible setting changed."}
JOINED = f"{INVENTORY}\nspecial: {{hosts: {{{WEB}: }}}}"


@pytest.mark.parametrize("joins", [True, False])
@pytest.mark.parametrize(
    "files",
    [
        {SPECIAL: "ansible_port: 2222"},
        {SPECIAL: VAULT + "61"},
        {ALL: "ansible_port: '{{ 2222 if \"special\" in group_names else 22 }}'"},
        {ALL: "ansible_host: \"{{ groups['special'] | default(['a']) | first }}\""},
        {ALL: "ansible_user: '{{ ansible_play_name }}'"},
        {ALL: '''ansible_port: "{{ query('inventory_hostnames', 'special') | length }}"'''},
        {ALL: "ansible_user: '{{ login_user }}'", "roles/web/defaults/main.yml": "login_user: example"},
        {ALL: "ansible_user: '{{ ansible_login }}'", "roles/web/defaults/main.yml": "ansible_login: a"},
        {ALL: "ansible_user: example", "roles/web/vars/main.yml": "ansible_user: other"},
        {ALL: "ansible_user: '{{ external_login }}'", BOOK: "- {hosts: web, roles: [web, example.external]}"},
        # `special` replaces what the encrypted file may set
        {f"{ALL[:-4]}/vault.yml": VAULT + "61", SPECIAL: "ansible_user: example"},
    ],
    ids=[
        "group file",
        "encrypted group file",
        "group_names",
        "groups",
        "play name",
        "inventory lookup",
        "role default",
        "role default named ansible_",
        "role vars",
        "installed role",
        "over an encrypted file",
    ],
)
def test_joining_or_leaving_a_group_can_change_the_connection(plan, files, joins):
    old, new = (INVENTORY, JOINED) if joins else (JOINED, INVENTORY)
    [run] = plan({SOURCE: new}, {**files, SOURCE: old}).playbooks
    assert (run.hosts, run.reasons) == ({WEB}, ASKS)


@pytest.mark.parametrize("joins", [True, False])
@pytest.mark.parametrize(
    "files",
    [
        {ALL: "ansible_user: '{{ login }}'\nlogin: example", SPECIAL: "ansible_user: '{{ login }}'"},
        {f"{ALL[:-4]}/vault.yml": VAULT + "61", SPECIAL: "web_port: 81"},
    ],
    ids=["same value", "beside an encrypted file"],
)
def test_a_move_that_keeps_the_connection_settings_is_sure(plan, files, joins):
    old, new = (INVENTORY, JOINED) if joins else (JOINED, INVENTORY)
    [run] = plan({SOURCE: new}, {**files, SOURCE: old}).playbooks
    assert (run.hosts, run.reasons) == ({WEB}, set())


@pytest.mark.parametrize(("port", "reasons"), [("ansible_port: 2222", ASKS), ("web_port: 81", set())])
def test_a_group_priority_asks_when_it_changes_the_connection(plan, port, reasons):
    extra = "inventory/extra.yml"
    baseline = {
        SOURCE: JOINED,
        SPECIAL: port,
        GROUP: port.replace("2222", "22").replace("81", "80"),
        extra: "special: {vars: {ansible_group_priority: 1}}",
    }
    # `special` sorts before `web`, so it wins only with a higher priority
    [run] = plan({extra: "special: {vars: {ansible_group_priority: 2}}"}, baseline).playbooks
    assert run.reasons == reasons


def test_a_priority_can_let_an_encrypted_file_win(plan):
    extra = "inventory/extra.yml"
    baseline = {
        SOURCE: JOINED,
        SPECIAL: VAULT + "61",
        GROUP: "ansible_port: 22",
        extra: "special: {vars: {ansible_group_priority: 1}}",
    }
    [run] = plan({extra: "special: {vars: {ansible_group_priority: 2}}"}, baseline).playbooks
    assert run.reasons == ASKS


def test_a_play_for_localhost_outlives_its_inventory_entry(plan):
    # Ansible connects to a localhost that isn't listed in its own way
    listed = f"{INVENTORY}\nlocal: {{hosts: {{localhost: }}}}"
    [run] = plan({SOURCE: INVENTORY}, {SOURCE: listed, BOOK: "- {hosts: localhost, roles: [web]}"}).playbooks
    assert (run.hosts, run.reasons) == ({"localhost"}, ASKS)


JUMP = f"{INVENTORY}\njump: {{hosts: {{jump-02.example.com: }}}}"
JUMP_HOST = "inventory/host_vars/jump-02.example.com.yml"
FAR = "A connection setting may read the inventory or another host."


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [(SOURCE, JUMP, JUMP.replace("jump-02", "jump-03")), (JUMP_HOST, "address: a", "address: b")],
    ids=["inventory", "host variables"],
)
@pytest.mark.parametrize(
    "files",
    [
        {GROUP: "ansible_host: \"{{ hostvars[groups['jump'] | first].address }}\""},
        {
            GROUP: "ansible_host: '{{ jump }}'",
            "roles/web/defaults/main.yml": "jump: \"{{ groups['jump'] | first }}\"",
        },
        {"roles/web/defaults/main.yml": "ansible_host: \"{{ groups['jump'] | first }}\""},
        {GROUP: '''ansible_host: "{{ query('inventory_hostnames', 'jump') | first }}"'''},
        {GROUP: "ansible_host: \"{{ lookup('vars', 'jump_' ~ site) }}\""},
    ],
    ids=["groups", "through a role default", "role default", "inventory lookup", "name built at run time"],
)
def test_a_connection_setting_that_reads_another_host_is_unsure(plan, files, path, old, new):
    baseline = {SOURCE: JUMP, **files, path: old}
    [run] = plan({path: new, TASKS: "[]"}, baseline).playbooks
    assert (run.playbook, run.hosts, run.reasons) == (BOOK, {WEB, PEER}, {FAR})
    assert run.paths == {path, TASKS}
    # The other change alone still plans no run for the web hosts
    assert BOOK not in {run.playbook for run in plan({path: new}, baseline).playbooks}


def test_a_run_that_asks_about_its_connection_keeps_each_cause(plan):
    baseline = {SOURCE: JUMP, GROUP: "ansible_host: \"{{ groups['jump'] | first }}\""}
    [run] = plan(
        {SOURCE: JUMP.replace("jump-02", "jump-03"), HOST: "ansible_user: deploy"}, baseline
    ).playbooks
    assert {path for host, path, _ in run.impacts if host == WEB} == {SOURCE, HOST}


def test_a_new_order_of_hosts_can_change_a_connection(plan):
    first, second = "jump-01.example.com: ", "jump-02.example.com: "
    old, new = (f"{INVENTORY}\njump: {{hosts: {{{a}, {b}}}}}" for a, b in ((first, second), (second, first)))
    baseline = {SOURCE: old, GROUP: "ansible_host: \"{{ groups['jump'] | first }}\""}
    [run] = plan({SOURCE: new, TASKS: "[]"}, baseline).playbooks
    assert (run.reasons, run.paths) == ({FAR}, {SOURCE, TASKS})
    assert not plan({SOURCE: new}, baseline).playbooks


def test_a_variable_named_like_a_lookup_is_not_read_by_it(plan):
    baseline = {
        BOOK: "- {hosts: web, roles: [web, example.external]}",
        TASKS: """- debug: {msg: "{{ query('inventory_hostnames', 'web') }}"}""",
    }
    [run] = plan({GROUP: "inventory_hostnames: 1"}, baseline).playbooks
    assert run.reasons == {"An installed role might use inventory_hostnames."}


DEFAULTS = "roles/web/defaults/main.yml"
ROLE_VARS = "roles/web/vars/main.yml"


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (HOST, "jump_address: a", "jump_address: b"),
        (GROUP, "jump_address: a", "jump_address: b"),
        ("inventory/extra.yml", "web: {vars: {jump_address: a}}", "web: {vars: {jump_address: b}}"),
    ],
    ids=["host variables", "group variables", "inventory"],
)
@pytest.mark.parametrize("role_file", [DEFAULTS, ROLE_VARS])
def test_a_role_connection_setting_that_reads_a_changed_variable_is_unsure(plan, role_file, path, old, new):
    baseline = {role_file: "ansible_host: '{{ jump_address }}'", path: old}
    [run] = plan({path: new, TASKS: "[]"}, baseline).playbooks
    assert (run.playbook, run.hosts, run.reasons) == (BOOK, {WEB, PEER}, ASKS)


def test_a_role_connection_setting_plans_no_run_by_itself(plan):
    baseline = {DEFAULTS: "ansible_host: '{{ jump_address }}'", GROUP: "jump_address: a"}
    assert not plan({GROUP: "jump_address: b"}, baseline).playbooks


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("ansible_host: 192.0.2.1", "ansible_host: 192.0.2.2"),
        ("ansible_host: 192.0.2.1", "unused: 1"),
        ("ansible_host: 192.0.2.1", None),
        ("ansible_host: '{{ jump }}'\njump: a", "ansible_host: '{{ jump }}'\njump: b"),
    ],
    ids=["changed", "removed", "file removed", "what it reads"],
)
@pytest.mark.parametrize("role_file", [DEFAULTS, ROLE_VARS])
def test_a_change_to_a_roles_connection_setting_is_unsure(plan, role_file, old, new):
    [run] = plan({role_file: new}, {role_file: old}).playbooks
    assert (run.playbook, run.hosts, run.reasons) == (BOOK, {WEB, PEER}, ASKS)


@pytest.mark.parametrize("path", [HOST, SPECIAL], ids=["host variables", "group of one"])
@pytest.mark.parametrize(
    "files",
    [
        {GROUP: 'ansible_host: "{{ hostvars[inventory_hostname].address }}"'},
        {GROUP: """ansible_host: "{{ hostvars[inventory_hostname]['address'] }}\""""},
        {GROUP: """ansible_host: "{{ lookup('vars', 'address') }}\""""},
        {GROUP: 'ansible_host: "{{ vars.address }}"'},
        {GROUP: "ansible_host: '{{ own.address }}'\nown: '{{ hostvars[inventory_hostname] }}'"},
        {DEFAULTS: 'ansible_host: "{{ hostvars[inventory_hostname].address }}"'},
    ],
    ids=["dotted", "quoted", "vars lookup", "vars", "through a variable", "role default"],
)
def test_a_connection_setting_that_reads_its_own_host_indirectly_is_unsure(plan, files, path):
    baseline = {SOURCE: JOINED, **files, path: "address: a"}
    [run] = plan({path: "address: b", TASKS: "[]"}, baseline).playbooks
    # The other web host already asks, so only the changed host's own reasons count
    assert {reason for host, _, reason in run.impacts if host == WEB and reason} == ASKS


def test_another_host_variable_does_not_ask_about_an_indirect_connection(plan):
    baseline = {GROUP: 'ansible_host: "{{ hostvars[inventory_hostname].address }}"', HOST: "web_port: 80"}
    [run] = plan({HOST: "web_port: 81"}, baseline).playbooks
    assert run.reasons == set()


@pytest.mark.parametrize("joins", [True, False])
def test_a_move_can_change_a_connection_that_a_role_sets(plan, joins):
    baseline = {DEFAULTS: """ansible_port: "{{ 2222 if 'special' in group_names else 22 }}\""""}
    old, new = (INVENTORY, JOINED) if joins else (JOINED, INVENTORY)
    [run] = plan({SOURCE: new}, {**baseline, SOURCE: old}).playbooks
    assert (run.hosts, run.reasons) == ({WEB}, ASKS)


LOGIN = "roles/login/defaults/main.yml"


@pytest.mark.parametrize(
    ("changes", "baseline"),
    [
        ({BOOK: "- {hosts: web, roles: [web, login]}"}, {}),
        ({BOOK: "- {hosts: web, roles: [web]}"}, {BOOK: "- {hosts: web, roles: [web, login]}"}),
        ({"roles/web/meta/main.yml": "dependencies: [login]"}, {}),
        (
            {BOOK: "- {hosts: web, roles: [web]}", LOGIN: None},
            {BOOK: "- {hosts: web, roles: [web, login]}"},
        ),
    ],
    ids=["added", "removed", "brought in by another", "deleted"],
)
def test_a_role_that_comes_or_goes_with_a_connection_setting_is_unsure(plan, changes, baseline):
    [run] = plan(changes, {LOGIN: "ansible_user: deploy", **baseline}).playbooks
    assert (run.playbook, run.hosts, run.reasons) == (BOOK, {WEB, PEER}, ASKS)


@pytest.mark.parametrize(
    "baseline",
    [
        {LOGIN: "web_login: deploy"},
        {
            LOGIN: "ansible_user: deploy",
            BOOK: "- {hosts: web, roles: [web, login]}",
            OTHER: "[{hosts: worker}]",
        },
    ],
    ids=["no connection setting", "the role stays"],
)
def test_a_playbook_change_that_keeps_the_connection_is_sure(plan, baseline):
    [run] = plan({BOOK: "- {hosts: web, roles: [web, login], serial: 1}"}, baseline).playbooks
    assert run.reasons == set()


@pytest.mark.parametrize("joins", [True, False])
def test_a_move_asks_when_an_installed_role_may_define_what_a_role_setting_uses(plan, joins):
    baseline = {
        DEFAULTS: "ansible_user: '{{ external_login }}'",
        BOOK: "- {hosts: web, roles: [web, example.external]}",
    }
    old, new = (INVENTORY, JOINED) if joins else (JOINED, INVENTORY)
    [run] = plan({SOURCE: new}, {**baseline, SOURCE: old}).playbooks
    assert (run.hosts, run.reasons) == ({WEB}, ASKS)


@pytest.mark.parametrize("changed", ["address_a", "address_b"])
def test_each_file_of_a_role_folder_keeps_the_names_it_quotes(plan, changed):
    baseline = {
        "roles/web/vars/os/a.yml": """ansible_host: "{{ vars['address_a'] }}\"""",
        "roles/web/vars/os/b.yml": """ansible_host: "{{ vars['address_b'] }}\"""",
        HOST: f"{changed}: a",
    }
    [run] = plan({HOST: f"{changed}: b"}, baseline).playbooks
    assert run.reasons == ASKS


@pytest.mark.parametrize(
    "lookup", ["hostvars[inventory_hostname][address_key]", "lookup('vars', address_key)"]
)
def test_a_name_that_another_variable_holds_is_followed(plan, lookup):
    baseline = {
        GROUP: f'ansible_host: "{{{{ {lookup} }}}}"\naddress_key: address',
        HOST: "address: a",
    }
    [run] = plan({HOST: "address: b", TASKS: "[]"}, baseline).playbooks
    assert {reason for host, _, reason in run.impacts if host == WEB and reason} == ASKS


@pytest.mark.parametrize("path", [DEFAULTS, HOST])
def test_a_roles_connection_setting_leaves_the_hosts_of_other_plays_alone(plan, path):
    plays = "- {hosts: web, roles: [web]}\n- {hosts: worker, roles: [worker]}"
    baseline = {
        BOOK: plays,
        OTHER: "- {hosts: nobody}",
        DEFAULTS: "ansible_user: '{{ login }}'",
        "roles/worker/tasks/main.yml": '- debug: {msg: "{{ login }}"}',
        "inventory/group_vars/all.yml": "login: a",
    }
    changed = (
        {DEFAULTS: "ansible_user: other"}
        if path == DEFAULTS
        else {f"inventory/host_vars/{WORKER}.yml": "login: b"}
    )
    [run] = plan({**changed, "roles/worker/tasks/main.yml": "- debug:"}, baseline).playbooks
    assert {reason for host, _, reason in run.impacts if host == WORKER and reason} == set()


def test_a_variable_that_only_a_connection_setting_uses_is_reported_as_that(plan):
    result = plan(
        {GROUP: "jump_address: b", TASKS: "[]"},
        {DEFAULTS: "ansible_host: '{{ jump_address }}'", GROUP: "jump_address: a"},
    )
    assert [item.reason for item in result.untied] == [
        "Only a connection setting uses jump_address, so it plans no run by itself."
    ]


def _book(play="", entry=""):
    return f"- {{hosts: web, {play}roles: [{{role: web{entry}}}]}}"


TEMPLATED = "remote_user: '{{ deploy_user }}', "


@pytest.mark.parametrize(
    "book",
    [
        _book("user: '{{ deploy_user }}', "),
        _book("port: '{{ deploy_user }}', "),
        _book("connection: '{{ deploy_user }}', "),
        _book(entry=", remote_user: '{{ deploy_user }}'"),
        _book("remote_user: \"{{ lookup('vars', 'deploy_user') }}\", "),
    ],
    ids=["user", "port", "connection", "role entry", "quoted name"],
)
def test_each_kind_of_play_keyword_can_read_a_changed_variable(plan, book):
    [run] = plan({HOST: "deploy_user: b", TASKS: "[]"}, {BOOK: book, HOST: "deploy_user: a"}).playbooks
    assert run.playbook == BOOK
    assert run.reasons >= ASKS  # A lookup by name has reasons of its own too


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (GROUP, "deploy_user: a", "deploy_user: b"),
        (HOST, "deploy_user: a", "deploy_user: b"),
        ("inventory/extra.yml", "web: {vars: {deploy_user: a}}", "web: {vars: {deploy_user: b}}"),
        (DEFAULTS, "deploy_user: a", "deploy_user: b"),
    ],
    ids=["group variables", "host variables", "inventory", "role default"],
)
def test_a_play_keyword_that_reads_a_changed_variable_is_unsure(plan, path, old, new):
    [run] = plan({path: new, TASKS: "[]"}, {BOOK: _book(TEMPLATED), path: old}).playbooks
    assert (run.playbook, run.reasons) == (BOOK, ASKS)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (_book(), _book("remote_user: root, ")),
        (_book("remote_user: root, "), _book()),
        (_book("remote_user: example, "), _book("remote_user: root, ")),
        (_book(), _book("user: root, ")),
        (_book("port: 22, "), _book("port: 2222, ")),
        (_book(), _book("connection: local, ")),
        (_book(), _book(entry=", remote_user: root")),
        (_book(), "- {hosts: web, pre_tasks: [{import_role: {name: web}, remote_user: root}]}"),
        (_book(), "- {hosts: web, post_tasks: [{port: 2222, block: [{import_role: {name: web}}]}]}"),
        (_book(), f"{_book()}\n- {{hosts: web, remote_user: root}}"),
        (
            "- {hosts: web, roles: [web]}\n- {hosts: web, remote_user: root, roles: [login]}",
            "- {hosts: web, roles: [login]}\n- {hosts: web, remote_user: root, roles: [web]}",
        ),
        (
            "- {hosts: web, pre_tasks: [{block: [{import_role: {name: web}}]},"
            " {remote_user: root, block: [{import_role: {name: login}}]}]}",
            "- {hosts: web, pre_tasks: [{block: [{import_role: {name: login}}]},"
            " {remote_user: root, block: [{import_role: {name: web}}]}]}",
        ),
    ],
    ids=[
        "added",
        "removed",
        "changed",
        "old name",
        "port",
        "connection",
        "role entry",
        "role task",
        "block",
        "another play",
        "roles swap plays",
        "roles swap blocks",
    ],
)
def test_a_playbook_change_to_a_connection_keyword_is_unsure(plan, old, new):
    [run] = plan({BOOK: new}, {BOOK: old, "roles/login/tasks/main.yml": "[]"}).playbooks
    assert (run.hosts, run.reasons) == ({WEB, PEER}, ASKS)


def test_a_dependency_entry_can_set_a_connection_keyword(plan):
    meta = "roles/web/meta/main.yml"
    baseline = {meta: "dependencies: [{role: login}]", "roles/login/tasks/main.yml": "[]"}
    [run] = plan({meta: "dependencies: [{role: login, remote_user: root}]"}, baseline).playbooks
    assert run.reasons == ASKS


def test_a_dependency_entry_keeps_the_keywords_of_its_play(plan):
    meta = "roles/web/meta/main.yml"
    # Another play already uses the port by itself, but not together with `root`
    book = _book("remote_user: root, ") + "\n- {hosts: web, roles: [{role: other, port: 2222}]}"
    baseline = {BOOK: book, meta: "dependencies: [{role: login}]"}
    for role in ("login", "other"):
        baseline[f"roles/{role}/tasks/main.yml"] = "[]"
    [run] = plan({meta: "dependencies: [{role: login, port: 2222}]"}, baseline).playbooks
    assert run.reasons == ASKS


@pytest.mark.parametrize(
    "new",
    [
        _book("remote_user: root, serial: 1, "),
        f"{_book('remote_user: root, ')}\n- {{hosts: web, remote_user: root, roles: [login]}}",
        _book("user: root, "),
    ],
    ids=["other keyword", "another play with the same", "old name"],
)
def test_a_playbook_change_that_keeps_the_connection_keywords_is_sure(plan, new):
    baseline = {BOOK: _book("remote_user: root, "), "roles/login/tasks/main.yml": "[]"}
    [run] = plan({BOOK: new}, baseline).playbooks
    assert run.reasons == set()


def test_a_host_that_had_no_playbook_has_no_connection_keyword_to_change(plan):
    new = INVENTORY.replace(f"{PEER}: ", f"{PEER}: , web-03.example.com: ")
    [run] = plan({SOURCE: new}, {BOOK: _book("remote_user: root, ")}).playbooks
    assert (run.hosts, run.reasons) == ({"web-03.example.com"}, set())


@pytest.mark.parametrize("joins", [True, False])
def test_a_move_can_change_a_connection_that_a_play_keyword_sets(plan, joins):
    keyword = """remote_user: "{{ 'a' if 'special' in group_names else 'b' }}", """
    old, new = (INVENTORY, JOINED) if joins else (JOINED, INVENTORY)
    [run] = plan({SOURCE: new}, {BOOK: _book(keyword), SOURCE: old}).playbooks
    assert (run.hosts, run.reasons) == ({WEB}, ASKS)


@pytest.mark.parametrize("joins", [True, False])
def test_a_move_keeps_a_connection_keyword_that_is_written_out(plan, joins):
    book = "- {hosts: web, remote_user: root, roles: [web, example.external]}"
    old, new = (INVENTORY, JOINED) if joins else (JOINED, INVENTORY)
    baseline = {BOOK: book, SOURCE: old, SPECIAL: "web_port: 81"}
    [run] = plan({SOURCE: new}, baseline).playbooks
    assert run.reasons == set()


def test_a_new_order_of_hosts_can_change_a_connection_keyword(plan):
    first, second = "jump-01.example.com: ", "jump-02.example.com: "
    old, new = (f"{INVENTORY}\njump: {{hosts: {{{a}, {b}}}}}" for a, b in ((first, second), (second, first)))
    keyword = """remote_user: "{{ jump }}", """
    baseline = {SOURCE: old, BOOK: _book(keyword), DEFAULTS: "jump: \"{{ groups['jump'] | first }}\""}
    [run] = plan({SOURCE: new, TASKS: "[]"}, baseline).playbooks
    assert run.reasons == {FAR}
    assert not plan({SOURCE: new}, baseline).playbooks


META = "roles/web/meta/main.yml"
OTHER_META = "roles/other/meta/main.yml"
ROOT_WEB = "- {hosts: web, roles: [{role: web, remote_user: root}, other]}"
ROOT_OTHER = "- {hosts: web, roles: [web, {role: other, remote_user: root}]}"
MORE_ROLES = {f"roles/{role}/tasks/main.yml": "[]" for role in ("login", "other")}


def _tasks_of_web(*tasks):
    return f"- {{hosts: web, pre_tasks: [{', '.join(tasks)}]}}"


def _include(extra="", task=""):
    return _tasks_of_web(f"{{include_role: {{name: web{extra}}}{task}}}")


def _applied_calls(applied):
    call = "{{include_role: {{name: web, tasks_from: {}{}}}}}"
    given = ", apply: {remote_user: root}"
    return _tasks_of_web(*(call.format(each, given if each == applied else "") for each in ("one", "two")))


DEEP = "roles/login/meta/main.yml"
FILLED = "dependencies: [{{role: login, remote_user: '{{{{ login_name }}}}', {}}}]"


def _calls(one, two):
    call = "{{import_role: {{name: web, tasks_from: {}}}, remote_user: {}}}"
    return _tasks_of_web(call.format("one", one), call.format("two", two))


@pytest.mark.parametrize(
    ("changes", "baseline"),
    [
        (
            {META: "dependencies: []", OTHER_META: "dependencies: [login]"},
            {BOOK: ROOT_WEB, META: "dependencies: [login]"},
        ),
        (
            {META: "dependencies: [{role: login, remote_user: root}]"},
            {BOOK: ROOT_OTHER, META: "dependencies: [login]"},
        ),
        (
            {TASKS: "- import_role: {name: login}\n  remote_user: root"},
            {TASKS: "- import_role: {name: login}"},
        ),
        ({BOOK: _include(", apply: {remote_user: root}")}, {BOOK: _include()}),
        ({BOOK: _include(task=", args: {apply: {port: 2222}}")}, {BOOK: _include()}),
        (
            {GROUP: "deploy_user: b"},
            {BOOK: _include(", apply: {remote_user: '{{ deploy_user }}'}"), GROUP: "deploy_user: a"},
        ),
        (
            {META: "dependencies: [{role: login, remote_user: root, user: app}]"},
            {META: "dependencies: [{role: login, remote_user: a, user: app}]"},
        ),
        ({BOOK: _calls("app", "root")}, {BOOK: _calls("root", "app")}),
        (
            {META: FILLED.format("login_name: root")},
            {META: FILLED.format("login_name: a")},
        ),
        (
            {META: FILLED.format("vars: {login_name: root}")},
            {META: FILLED.format("vars: {login_name: a}")},
        ),
        ({BOOK: _applied_calls("two")}, {BOOK: _applied_calls("one")}),
        (
            {META: "dependencies: [{role: login, login_name: root}]"},
            {
                META: "dependencies: [{role: login, login_name: a}]",
                DEEP: "dependencies: [{role: other, remote_user: '{{ login_name }}'}]",
            },
        ),
        (
            {META: "dependencies: [{role: login, vars: {login_name: root}}]"},
            {
                META: "dependencies: [{role: login, vars: {login_name: a}}]",
                DEEP: "dependencies: [{role: other, remote_user: '{{ login_name }}', vars: {unused: 1}}]",
            },
        ),
        (
            {BOOK: "- {hosts: web, roles: [web, {role: other, remote_user: root}]}"},
            {BOOK: "- {hosts: web, roles: [web]}"},
        ),
    ],
    ids=[
        "dependency moves to another parent",
        "dependency takes what another role uses",
        "role task",
        "apply",
        "apply in args",
        "apply reads a variable",
        "beside a role parameter",
        "two calls swap",
        "dependency parameter",
        "dependency vars",
        "two applied calls swap",
        "parameter from higher up",
        "vars at both levels",
        "a new role with its own",
    ],
)
def test_a_role_that_runs_with_other_keywords_is_unsure(plan, changes, baseline):
    [run] = plan(changes, {**MORE_ROLES, **baseline}).playbooks
    assert run.reasons == ASKS


@pytest.mark.parametrize(
    ("changes", "baseline"),
    [
        (
            {META: "dependencies: [{role: login, user: web}]"},
            {META: "dependencies: [{role: login, user: www}]"},
        ),
        ({META: "dependencies: [login]"}, {BOOK: ROOT_WEB}),
        (
            {BOOK: _tasks_of_web("{remote_user: b, block: [{import_role: {name: web}, remote_user: app}]}")},
            {BOOK: _tasks_of_web("{remote_user: a, block: [{import_role: {name: web}, remote_user: app}]}")},
        ),
    ],
    ids=["a parameter named user", "a new dependency keeps them", "a block that every call overrides"],
)
def test_a_role_that_keeps_its_keywords_is_sure(plan, changes, baseline):
    [run] = plan(changes, {**MORE_ROLES, **baseline}).playbooks
    assert run.reasons == set()


def test_an_older_commit_with_a_broken_role_name_can_be_planned(plan):
    [run] = plan({BOOK: _book()}, {BOOK: "- {hosts: web, roles: [{role: [web]}]}"}).playbooks
    assert run.hosts == {WEB, PEER}

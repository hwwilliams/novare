from textwrap import dedent

import pytest
from conftest import put

from novare.changes import (
    Changes,
    PlaybookChange,
    UntiedChange,
    find_changes,
    find_expressions,
    read_expressions,
)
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
    assert plan(changed) == Changes((PlaybookChange(BOOK, frozenset({WEB, PEER}), frozenset(changed)),), ())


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
    assert result == Changes((PlaybookChange(BOOK, frozenset({WEB, PEER}), frozenset({path})),), ())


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
def test_a_templated_role_name_is_reached_by_any_role_change(plan, where, text):
    path = "roles/helper/tasks/main.yml"
    [run] = plan({path: "[]"}, {where: text}).playbooks
    assert run.playbook == BOOK
    assert run.hosts == {WEB, PEER}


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
def test_a_role_with_two_different_names_is_reached_by_any_role_change(plan, task):
    [run] = plan({"roles/helper/tasks/main.yml": "[]"}, {TASKS: task}).playbooks
    assert run.hosts == {WEB, PEER}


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
    assert (run.playbook, run.hosts, run.paths) == (BOOK, {WEB, PEER}, {path})


def test_inventory_and_role_defaults_can_chain_on_one_host(plan):
    [run] = plan(
        {GROUP: "source_port: 81"},
        {
            GROUP: "source_port: 80",
            HOST: 'third_port: "{{ second_port }}"\nsecond_port: "{{ source_port }}"',
            "roles/web/defaults/main.yml": 'web_port: "{{ fourth_port }}"\nfourth_port: "{{ third_port }}"',
        },
    ).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB})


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
def test_a_folder_that_hides_or_shows_a_variables_file_reaches_its_hosts(plan, kept, folder, hosts, added):
    text = "novare_policy: ask"  # Ansible skipping or reading it matters, whatever it holds
    baseline = {kept: text} if added else {kept: text, folder: "unused: 1"}
    [run] = plan({folder: "unused: 1" if added else None}, baseline).playbooks
    assert (run.playbook, run.hosts, run.paths) == (BOOK, hosts, {folder})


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


def test_an_installed_role_is_reached_by_a_variable_that_local_roles_do_not_use(plan):
    result = plan({GROUP: "external_port: 81"}, {BOOK: "- {hosts: web, roles: [web, example.external]}"})
    [run] = result.playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})
    assert result.untied == ()


def test_an_installed_role_is_reached_by_what_another_playbook_reads(plan):
    result = plan(
        {"inventory/group_vars/all.yml": "web_port: 81"},
        {OTHER: "- {hosts: worker, roles: [example.external]}"},
    )
    assert [run.playbook for run in result.playbooks] == [BOOK, OTHER]


@pytest.mark.parametrize(
    "role",
    [
        {TASKS: "- include_role: {name: ./helper}"},
        {"roles/web/tasks/extra.yml": VAULT},
        {"roles/web/meta/main.yml": "dependencies: 5"},
        {"roles/web/meta/main.yml": "dependencies: [5]"},
    ],
    ids=["used by path", "unreadable", "dependencies not a list", "dependency not a name"],
)
@pytest.mark.parametrize(
    "change",
    [{GROUP: "unused_value: 1"}, {"roles/helper/tasks/main.yml": "[]"}],
    ids=["group variable", "role"],
)
def test_a_role_novare_cannot_follow_is_reached_by_any_role_or_group_variable(plan, change, role):
    [run] = plan(change, role).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})


def test_a_one_host_groups_variable_reaches_its_role_that_novare_cannot_follow(plan):
    worker = {"roles/worker/tasks/main.yml": "- include_role: {name: ./helper}"}
    [run] = plan({"inventory/group_vars/worker.yml": "unused_value: 1"}, worker).playbooks
    assert (run.playbook, run.hosts) == (OTHER, {WORKER})


@pytest.mark.parametrize(
    ("default", "change"),
    [
        (f"hostvars['{WORKER}'].port", {f"inventory/host_vars/{WORKER}.yml": "port: 81"}),
        ("lookup('vars', chosen)", {GROUP: "unused_value: 1"}),
    ],
    ids=["another host", "a looked-up name"],
)
def test_what_a_role_default_reads_counts_for_the_task_that_uses_it(plan, default, change):
    result = plan(change, {"roles/web/defaults/main.yml": f'web_port: "{{{{ {default} }}}}"'})
    assert BOOK in [run.playbook for run in result.playbooks]


def test_what_a_role_default_reads_counts_for_nothing_when_no_task_uses_it(plan):
    default = {"roles/web/defaults/main.yml": 'unused_port: "{{ source_port }}"'}
    result = plan({GROUP: "source_port: 81"}, {**default, GROUP: "source_port: 80"})
    assert not result.playbooks


def test_an_inventory_file_in_a_subfolder_is_read_as_inventory(plan):
    path, added = "inventory/more/web.yml", "web-03.example.com"
    text = f"web: {{hosts: {{{added}: {{port: 80}}}}}}"
    [run] = plan({path: text.replace("80", "81")}, {path: text}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {added})


def test_a_file_directly_in_roles_is_only_noted(plan):
    note = UntiedChange("roles/notes.txt", "Novare can't tell what reads this file.")
    assert plan({note.path: "x"}) == Changes((), (note,))


@pytest.mark.parametrize(("text", "books"), [(VAULT, []), ("a: [", [BOOK])])
def test_an_encrypted_role_variables_file_is_not_an_unreadable_role(plan, text, books):
    result = plan({GROUP: "unused_value: 1"}, {"roles/web/vars/main.yml": text})
    assert [run.playbook for run in result.playbooks] == books


def test_an_encrypted_role_name_is_never_decrypted(plan):
    task = "- include_role: {name: !vault abc}"
    [run] = plan({"roles/helper/tasks/main.yml": "[]"}, {TASKS: task}).playbooks
    assert run.hosts == {WEB, PEER}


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
    "baseline",
    [
        {GROUP: "port: 80\nansible_port: '{{ port }}'"},
        {GROUP: "port: 80", HOST: "ansible_port: '{{ hop }}'\nhop: '{{ port }}'"},
    ],
    ids=["beside it", "through another host variable"],
)
def test_a_value_that_an_ansible_setting_uses_reaches_every_host_in_the_group(plan, baseline):
    changed = baseline[GROUP].replace("80", "81")
    result = plan({GROUP: changed}, baseline)
    [run] = result.playbooks
    assert (run.hosts, result.untied) == ({WEB, PEER}, ())


def test_an_ansible_setting_that_is_removed_reaches_every_host_in_the_group(plan):
    [run] = plan({GROUP: "{}"}, {GROUP: "ansible_user: example"}).playbooks
    assert run.hosts == {WEB, PEER}


def test_a_role_novare_cannot_follow_may_read_any_hosts_settings(plan):
    path = f"inventory/host_vars/{WORKER}.yml"
    included = '- include_role: {name: "{{ chosen }}"}'
    result = plan({path: "address: b"}, {path: "address: a", TASKS: included})
    assert {run.playbook: run.hosts for run in result.playbooks} == {BOOK: {WEB, PEER}, OTHER: {WORKER}}


def test_a_group_of_one_host_is_not_another_host_to_itself(plan):
    reads = "- debug: {msg: \"{{ groups['worker'] }}\"}"
    result = plan({"inventory/group_vars/worker.yml": "unused: 1"}, {"roles/worker/tasks/main.yml": reads})
    assert not result.playbooks


@pytest.mark.parametrize(
    "expression",
    [
        "hostvars[inventory_hostname].setting",
        "hostvars[inventory_hostname]['setting']",
        "hostvars[inventory_hostname] | dict2items",
    ],
)
def test_a_group_of_one_host_can_read_its_own_setting_through_hostvars(plan, expression):
    path = "inventory/group_vars/worker.yml"
    task = '- debug: {msg: "{{ ' + expression + ' }}"}'
    result = plan({path: "setting: 1"}, {"roles/worker/tasks/main.yml": task})
    assert result == Changes((PlaybookChange(OTHER, frozenset({WORKER}), frozenset({path})),), ())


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
def test_a_name_built_at_run_time_is_reached_by_any_group_variable(plan, where, expression):
    task = '- debug: {msg: "{{ ' + expression + ' }}"}'
    if where == BOOK:
        task = "- hosts: web\n  roles: [web]\n  when: " + expression
    [run] = plan({GROUP: "unknown_name: 81"}, {where: task}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB, PEER})


@pytest.mark.parametrize("path", [HOST, f"inventory/host_vars/{WEB}.yml"])
def test_host_vars_reach_just_that_host(plan, path):
    [run] = plan({path: "an_unused_host_setting: 81"}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, {WEB})


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (GROUP, "novare_policy: ask", "novare_policy: auto"),
        (HOST, "novare_allow: {}", "novare_allow: {all: [another host]}"),
        (GROUP, "web_port: {a: 1, b: 2}", "web_port: {b: 2, a: 1} # Changed"),
        (SOURCE, INVENTORY, "# changed\n" + "\n".join(reversed(INVENTORY.splitlines()))),
        (SOURCE, INVENTORY, INVENTORY.replace(f"{WEB}: ", f"{WEB}: {{novare_policy: auto}}")),
    ],
)
def test_policy_and_inventory_formatting_changes_do_not_deploy(plan, path, old, new):
    assert plan({path: new}, {path: old}) == Changes((), ())


@pytest.mark.parametrize(("path", "hosts"), [(GROUP, {WEB, PEER}), (HOST, {WEB})])
def test_ansible_settings_reach_every_host_in_scope(plan, path, hosts):
    [run] = plan({path: "ansible_user: example"}).playbooks
    assert run.hosts == hosts


@pytest.mark.parametrize(("path", "hosts"), [(GROUP, {WEB, PEER}), (HOST, {WEB})])
@pytest.mark.parametrize(("old", "new"), [(VAULT + "61", VAULT + "62"), ("a: 1", "a: [")])
def test_a_variables_file_novare_cannot_read_reaches_every_host_it_covers(plan, path, hosts, old, new):
    [run] = plan({path: new}, {path: old}).playbooks
    assert (run.playbook, run.hosts) == (BOOK, hosts)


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
def test_a_role_that_reads_another_host_is_reached(plan, expression, path):
    text = INVENTORY.replace(f"{WEB}: ", f"{WEB}: {{setting: 1}}") if path == SOURCE else "setting: 1"
    result = plan({path: text}, {"roles/worker/tasks/main.yml": '- debug: {msg: "{{ ' + expression + ' }}"}'})
    run = next(r for r in result.playbooks if r.playbook == OTHER)
    assert (run.hosts, run.paths) == ({WORKER}, {path})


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


def test_a_collection_change_reaches_every_playbook(plan):
    old = "collections: [{name: example.tools, version: '1'}]"
    result = plan({"requirements.yml": old.replace("'1'", "'2'")}, {"requirements.yml": old})
    assert {run.playbook for run in result.playbooks} == {BOOK, OTHER}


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


def test_many_escaped_quotes_without_a_closer_are_read_quickly():
    # Each would otherwise start a search to the end of the text for its closer
    assert read_expressions(['\\"' * 100_000 + " port"]) == {"port"}


def test_openers_before_one_closer_are_not_copied_once_each():
    text = "{{ " * 1000 + "port }}"
    assert sum(map(len, find_expressions(text))) < 3 * len(text)


def test_a_value_that_a_roles_ansible_setting_uses_reaches_every_host_in_the_group(plan):
    default = {"roles/web/defaults/main.yml": "ansible_host: '{{ jump_address }}'"}
    result = plan({GROUP: "jump_address: b"}, {**default, GROUP: "jump_address: a"})
    [run] = result.playbooks
    assert (run.hosts, run.paths, result.untied) == ({WEB, PEER}, {GROUP}, ())


@pytest.mark.parametrize(
    "expression",
    ["hostvars[inventory_hostname].address", "hostvars[inventory_hostname]['address']"],
)
def test_a_value_that_an_ansible_setting_reads_through_hostvars_reaches_the_group(plan, expression):
    setting = 'ansible_host: "{{ ' + expression + ' }}"'
    result = plan({GROUP: f"address: b\n{setting}"}, {GROUP: f"address: a\n{setting}"})
    [run] = result.playbooks
    assert (run.hosts, result.untied) == ({WEB, PEER}, ())


REORDERED = INVENTORY.replace(f"{WEB}: , {PEER}: ", f"{PEER}: , {WEB}: ")
NESTED = f"both: {{children: {{web: , worker: }}}}\n{INVENTORY}"


@pytest.mark.parametrize(
    ("old", "new", "expression"),
    [
        (INVENTORY, REORDERED, "groups['web'] | first"),
        (INVENTORY, REORDERED, "groups.web[0]"),
        (INVENTORY, REORDERED, "ansible_play_hosts | first"),
        (INVENTORY, REORDERED, "ansible_play_hosts_all[0]"),
        (INVENTORY, REORDERED, "ansible_play_batch[0]"),
        (NESTED, NESTED.replace("web: , worker: ", "worker: , web: "), "groups['both'] | first"),
    ],
)
def test_a_new_order_of_a_groups_hosts_reaches_a_role_that_reads_groups(plan, old, new, expression):
    task = '- debug: {msg: "{{ ' + expression + ' }}"}'
    result = plan({SOURCE: new}, {SOURCE: old, TASKS: task})
    assert result == Changes((PlaybookChange(BOOK, frozenset({WEB, PEER}), frozenset({SOURCE})),), ())


def test_a_new_order_is_seen_across_inventory_files(plan):
    nest = "inventory/nest.yml"
    old = "both: {children: {web: , worker: }}"
    task = "- debug: {msg: \"{{ groups['both'] | first }}\"}"
    result = plan({nest: "both: {children: {worker: , web: }}"}, {nest: old, TASKS: task})
    assert result == Changes((PlaybookChange(BOOK, frozenset({WEB, PEER}), frozenset({nest})),), ())


def test_a_new_host_is_not_a_new_order_for_another_file(plan):
    extra = "inventory/extra.yml"
    new = INVENTORY.replace(f"{PEER}: ", f"{PEER}: , new-01.example.com: ")
    result = plan({SOURCE: new, extra: "worker: {} # Changed"}, {extra: "worker: {}"})
    assert ([run.paths for run in result.playbooks], result.untied) == ([{SOURCE}], ())


def test_the_plays_name_does_not_read_the_order_of_hosts(plan):
    result = plan({SOURCE: REORDERED}, {TASKS: '- debug: {msg: "{{ ansible_play_name }}"}'})
    assert not result.playbooks


def test_a_new_order_of_a_groups_hosts_is_reported_when_nothing_reads_groups(plan):
    result = plan({SOURCE: REORDERED})
    assert not result.playbooks
    assert [item.path for item in result.untied] == [SOURCE]


@pytest.mark.parametrize(
    ("file", "text"),
    [
        ("templates/a.j2", "{{ {'log': {'max': '10m'}} | combine(extra) }}"),
        ("templates/a.j2", "{{ '}}' ~ extra }}"),
        ("tasks/main.yml", "- {debug: , when: \"'{{ {'a': {'b': 1}} | combine(extra) }}' != ''\"}"),
        ("templates/a.j2", "#jinja2: variable_start_string: '[[', variable_end_string: ']]'\n[[ extra ]]"),
        ("templates/a.j2", "#jinja2: block_start_string: '<%'\n<% if extra %>x<% endif %>"),
        ("templates/a.j2", "#jinja2: variable_end_string: ']]'\n{{ extra ]]"),
        ("templates/a.j2", "#jinja2: block_end_string: '%>'\n{% if extra %>x{% endif %>"),
        ("templates/a.j2", "{{ {'a': {'b': 1}} | combine({'f': '{%'}, extra) }}"),
        ("templates/a.j2", "{% if mark != '%}' and extra %}x{% endif %}"),
        ("templates/a.j2", "{{ {'a': {'b': 1}} | combine(extra) | to_json | replace('{{', '') }}"),
        ("templates/a.j2", "#jinja2: line_statement_prefix: '%%'\n%% for item in extra\n%% endfor"),
        ("tasks/main.yml", "- template: {src: a, dest: b, variable_start_string: '[['}"),
    ],
    ids=[
        "nested mapping",
        "quoted braces",
        "in a condition",
        "own markers",
        "block markers",
        "closing marker",
        "closing block marker",
        "quoted opener",
        "quoted closer",
        "quoted opener after",
        "line prefix",
        "task markers",
    ],
)
def test_a_template_that_hides_a_variable_still_reads_it(plan, file, text):
    result = plan({GROUP: "extra: 1"}, {f"roles/web/{file}": text})
    assert [run.playbook for run in result.playbooks] == [BOOK]


def test_text_around_a_template_is_not_read_as_part_of_it(plan):
    text = "before_port }} {{ a }} after_port"
    result = plan({GROUP: "before_port: 1\nafter_port: 1"}, {"roles/web/templates/a.j2": text})
    assert not result.playbooks

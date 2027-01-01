import pytest
from conftest import put

from novare.changes import find_changes
from novare.plan import make_plan
from novare.repo import Repo

WEB = "web-01.example.com"
PEER = "web-02.example.com"
TASK = "roles/web/tasks/main.yml"
DEFAULTS = "roles/web/defaults/main.yml"
GROUP = "inventory/group_vars/web/main.yml"
HOST = f"inventory/host_vars/{WEB}.yml"
SOURCE = "inventory/hosts.yml"
BOOK = "playbooks/web.yml"
VAULT = "$ANSIBLE_VAULT;1.1;AES256\n6162"
INVENTORY = f"all: {{vars: {{novare_policy: auto}}}}\nweb: {{hosts: {{{WEB}: , {PEER}: }}}}"


@pytest.fixture
def plan(tmp_path):
    def run(changes, baseline=None):
        initial = {
            SOURCE: INVENTORY,
            BOOK: "- {hosts: web, roles: [web]}",
            TASK: "[]",
            **(baseline or {}),
        }
        put(tmp_path / "before", initial)
        put(tmp_path / "after", initial | changes)
        before, after = Repo(tmp_path / "before"), Repo(tmp_path / "after")
        return make_plan(before, after, find_changes(before, after, changes))

    return run


@pytest.mark.parametrize("serial", ["", ", serial: 1"])
def test_a_serial_run_waits_for_every_host_that_asks(plan, serial):
    [first, *rest] = plan(
        {TASK: "- debug: {msg: changed}"},
        {HOST: "novare_policy: ask", BOOK: "- {hosts: web, roles: [web]" + serial + "}"},
    )
    assert first.policy == "ask"
    assert first.hosts == ((WEB, PEER) if serial else (WEB,))
    assert [(run.hosts, run.policy) for run in rest] == ([] if serial else [((PEER,), "auto")])


@pytest.mark.parametrize(
    "role",
    [
        {TASK: "- include_role: {name: ./helper}"},
        {TASK: '- include_role: {name: "{{ chosen }}"}'},
        {"roles/web/tasks/extra.yml": VAULT},
    ],
    ids=["used by path", "templated name", "unreadable"],
)
def test_a_role_novare_cannot_follow_may_delegate_like_any_of_your_roles(plan, role):
    [run] = plan(
        {DEFAULTS: "app_version: '1.1'"},
        {
            DEFAULTS: "app_version: '1.0'",
            "roles/helper/tasks/main.yml": "- block: []\n  delegate_to: other.example.com",
            **role,
        },
    )
    assert run.reasons == ("another host (other.example.com)",)


@pytest.mark.parametrize(
    ("settings", "why"),
    [
        ("novare_policy: ask", "The host's policy is ask."),
        ("novare_policy: ask\nnovare_allow: {all: [another host]}", "The host's policy is ask."),
        ("novare_policy: false", "novare_policy must be auto or ask, in plain text."),
        ("novare_policy: !vault ciphertext", "novare_policy must be auto or ask, in plain text."),
        ('novare_policy: "{{ chosen }}"', "novare_policy must be auto or ask, in plain text."),
        ("novare_policy: [", "can't be read and may set the policy"),
        ("novare_policy: ask\nnovare_policy: auto", "can't be read and may set the policy"),
        ("novare_allow: {all: another host}", "novare_allow only takes"),
        ("novare_allow: {all: [unknown]}", "novare_allow only takes"),
        ("novare_allow: {all: [major version]}", "novare_allow only takes"),
        ("novare_allow: {web: [another host]}", "novare_allow only takes"),
        ("novare_allow: {all: [{unknown: true}]}", "novare_allow only takes"),
        ("novare_allow: {5: [another host]}", "novare_allow only takes"),
        ("novare_allow: {~: [another host]}", "novare_allow only takes"),
        ("novare_allow: [another host]", "novare_allow only takes"),
        (b"# caf\xe9\n", "can't be read and may set the policy"),  # Not UTF-8
    ],
)
def test_bad_or_strict_policy_asks(plan, settings, why):
    [run] = plan({TASK: "- debug: {msg: changed}"}, {GROUP: settings})
    assert run.policy == "ask"
    assert why in " ".join(run.reasons)


def test_missing_policy_asks(plan):
    [run] = plan({TASK: "- debug: {msg: changed}"}, {SOURCE: INVENTORY.splitlines()[1]})
    assert run.reasons == ("The host's policy is ask.",)


@pytest.mark.parametrize(
    ("when", "auto"),
    [
        ({}, False),
        ({"inventory/group_vars/all.yml": "novare_policy: auto"}, True),
        ({"inventory/group_vars/z.yml": "novare_policy: auto"}, True),
        ({GROUP: "novare_policy: auto"}, True),
        ({"inventory/group_vars/z.yml": "novare_policy: auto", HOST: "novare_policy: ask"}, False),
        ({HOST: "novare_policy: auto"}, True),
    ],
)
def test_policy_file_precedence(plan, when, auto):
    inventory = INVENTORY + "\nz: {hosts: {" + WEB + ": }, vars: {novare_policy: ask}}"
    [run, *_] = plan({TASK: "- debug: {msg: changed}"}, {SOURCE: inventory, **when})
    assert WEB in run.hosts
    assert run.policy == ("auto" if auto else "ask")


def test_a_value_written_on_a_host_in_the_inventory_beats_a_group_file(plan):
    inventory = INVENTORY.replace(f"{WEB}: ,", f"{WEB}: {{novare_policy: ask}},")
    [first, _] = plan({TASK: "- debug: {msg: changed}"}, {SOURCE: inventory, GROUP: "novare_policy: auto"})
    assert (first.hosts, first.policy) == ((WEB,), "ask")


def test_an_encrypted_file_does_not_make_a_host_ask(plan):
    [run] = plan(
        {TASK: "- debug: {msg: changed}"},
        {GROUP: "novare_policy: auto", "inventory/group_vars/all/vault.yml": VAULT},
    )
    assert run.policy == "auto"


@pytest.mark.parametrize(
    "path", ["roles/web/tasks/extra.yml", "roles/web/vars/main/extra.yml"], ids=["tasks", "variables"]
)
@pytest.mark.parametrize("text", [VAULT, "["], ids=["encrypted", "broken"])
def test_a_role_file_novare_cannot_read_is_no_reason_to_ask(plan, path, text):
    [run] = plan({path: text})
    assert run.policy == "auto"


@pytest.mark.parametrize(
    "extra",
    ["web: {vars: {ansible_group_priority: 2}}", "parent: {children: {web: }}"],
    ids=["priority", "depth"],
)
def test_groups_sort_by_priority_and_depth(plan, extra):
    [run] = plan(
        {TASK: "- debug: {msg: changed}"},
        {
            SOURCE: f"{INVENTORY}\nz: {{hosts: {{{WEB}: , {PEER}: }}}}",
            "inventory/extra.yml": extra,
            GROUP: "novare_policy: auto",
            "inventory/group_vars/z.yml": "novare_policy: ask",
        },
    )
    assert run.policy == "auto"


@pytest.mark.parametrize(
    ("target", "allow", "ask"),
    [
        (WEB, "", False),
        ("localhost", "", False),
        ("127.0.0.1", "", False),
        (PEER, "", False),
        ("elsewhere.example.com", "", True),
        ("{{ chosen }}", "", True),
        ("elsewhere.example.com", "novare_allow: {all: [another host]}", False),
    ],
)
def test_delegate_targets_in_a_role_dependency(plan, target, allow, ask):
    runs = plan(
        {DEFAULTS: "app_version: '1.1'"},
        {
            DEFAULTS: "app_version: '1.0'",
            GROUP: allow,
            "roles/web/meta/main.yml": "dependencies: [helper]",
            "roles/helper/tasks/main.yml": f"- block: []\n  delegate_to: '{target}'",
        },
    )
    run = next(run for run in runs if WEB in run.hosts)
    assert run.policy == ("ask" if ask else "auto")


def test_delegating_from_a_task_inside_a_block(plan):
    task = "- block:\n    - debug: {msg: hello}\n      delegate_to: elsewhere.example.com"
    [run] = plan({TASK: task})
    assert run.reasons == ("another host (elsewhere.example.com)",)


def test_delegating_to_an_ask_host_from_the_playbook(plan):
    [run] = plan(
        {HOST: "app_version: '1.1'"},
        {
            BOOK: f"- {{hosts: web, roles: [web], delegate_to: {PEER}}}",
            f"inventory/host_vars/{PEER}.yml": "novare_policy: ask",
        },
    )
    assert run.reasons == (f"another host ({PEER})",)


@pytest.mark.parametrize(
    "owner", ["group_vars/web", "group_vars/all", f"host_vars/{WEB}"], ids=["group", "all", "host"]
)
def test_a_variables_file_that_is_now_skipped_may_have_held_the_policy(plan, owner):
    skipped = f"inventory/{owner}.yml"
    [run, *_] = plan({f"inventory/{owner}/main.yml": "unused: 1"}, {skipped: "novare_policy: ask"})
    assert WEB in run.hosts
    assert run.reasons == (f"Ansible now skips {skipped}, which is still there.",)


def test_delegating_to_a_host_whose_variables_file_is_now_skipped(plan):
    target = "db-01.example.com"
    task = f"- debug: {{msg: hello}}\n  delegate_to: {target}"
    [run] = plan(
        {TASK: task.replace("hello", "bye"), "inventory/group_vars/db/main.yml": "unused: 1"},
        {
            TASK: task,
            SOURCE: f"{INVENTORY}\ndb: {{hosts: {{{target}: }}}}",
            "inventory/group_vars/db.yml": "novare_policy: ask",
        },
    )
    assert run.reasons == (f"another host ({target})",)


@pytest.mark.parametrize(
    ("target", "named"),
    [("other.example.com", "other.example.com"), ("!vault ciphertext", "an encrypted name")],
)
def test_a_vaulted_value_does_not_hide_where_a_role_delegates(plan, target, named):
    [run] = plan({TASK: f"- debug: {{msg: !vault ciphertext}}\n- block: []\n  delegate_to: {target}"})
    assert run.reasons == (f"another host ({named})",)


def test_encrypting_the_file_that_made_a_host_ask_still_asks(plan):
    [run] = plan({GROUP: VAULT}, {GROUP: "novare_policy: ask"})
    assert run.reasons == (f"{GROUP} is now encrypted, and the host's policy was ask.",)


def test_an_older_encrypted_file_does_not_hold_back_a_change_to_auto(plan):
    vault = "inventory/group_vars/web/vault.yml"
    [run] = plan(
        {GROUP: "novare_policy: auto", TASK: "- debug:"}, {GROUP: "novare_policy: ask", vault: VAULT}
    )
    assert run.policy == "auto"


def test_a_new_encrypted_file_does_not_make_an_auto_host_ask(plan):
    [run] = plan({"inventory/group_vars/web/vault.yml": VAULT, TASK: "- debug:"})
    assert run.policy == "auto"

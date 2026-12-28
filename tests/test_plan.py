import pytest

from novare.changes import find_changes
from novare.plan import make_plan
from novare.repo import Repo
from novare.versions import VersionStep

WEB = "web-01.example.com"
PEER = "web-02.example.com"
TASK = "roles/web/tasks/main.yml"
COMPOSE = "roles/web/templates/compose.yml.j2"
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
        repos = []
        for folder, files in (("before", initial), ("after", initial | changes)):
            root = tmp_path / folder
            for path, text in files.items():
                if text is not None:
                    file = root / path
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text(text)
            repos.append(Repo(root))
        before, after = repos
        return make_plan(before, after, find_changes(before, after, changes))

    return run


@pytest.mark.parametrize(
    ("old", "new", "reasons"),
    [
        ("example.com/web:1.2", "example.com/web:1.3", ()),
        ("example.com/web:1.2", "example.com/web:2.0", ("major version",)),
        ("example.com/web:0.2", "example.com/web:0.3", ("major version",)),
        ("example.com/web:1.2", "example.com/web:1.1", ("older version",)),
        ("example.com/web:1.2", "registry.example.com/web:1.2", ("another image",)),
        ("example.com/web:1.2", "example.com/web:latest", ("versions can't be compared",)),
        ("example.com/web@sha256:aaa", "example.com/web@sha256:bbb", ("versions can't be compared",)),
        ("example.com/web:1.2@sha256:aaa", "example.com/web:1.2@sha256:bbb", ()),
        ("example.com/web:{{ tag }}", "example.com/web:{{ newer }}", ("versions can't be compared",)),
    ],
)
def test_image_steps(plan, old, new, reasons):
    def image(value):
        return f"- docker_container: {{image: '{value}'}}"

    [run] = plan({TASK: image(new)}, {TASK: image(old)})
    assert run.steps == (VersionStep("web", old, new, reasons),)
    assert run.policy == ("ask" if reasons else "auto")


def test_removed_image_and_database_image_change(plan):
    [run] = plan(
        {COMPOSE: "services: {data: {image: 'postgres:17.0'}}"},
        {COMPOSE: "services: {data: {image: 'postgres:16.1'}, web: {image: 'example.com/web:1.2'}}"},
    )
    assert [(step.name, step.reasons) for step in run.steps] == [
        ("postgres", ("database", "major version")),
        ("web", ("container removed",)),
    ]


def test_compose_template_with_jinja_statements(plan):
    template = "{% if enabled %}\nservices:\n  web:\n    image: example.com/web:1.2\n{% endif %}\n"
    [run] = plan({COMPOSE: template.replace("1.2", "2.0")}, {COMPOSE: template})
    assert run.reasons == ("web: major version",)


def test_moving_an_image_between_role_files(plan):
    compose = "services: {web: {image: 'example.com/web:1.2'}}"
    [run] = plan({COMPOSE: None, "roles/web/files/compose.yaml": compose}, {COMPOSE: compose})
    assert run.policy == "auto"
    assert run.steps == ()


@pytest.mark.parametrize(
    "path", [DEFAULTS, "roles/web/vars/main.yml", GROUP, HOST, SOURCE, "inventory/extra.yml"]
)
def test_database_version_variable_in_each_place(plan, path):
    setting = "app_tag: '16.2'"
    if path == SOURCE:
        setting = INVENTORY.replace("web: {hosts:", "web: {vars: {app_tag: '16.2'}, hosts:")
    if path == "inventory/extra.yml":
        setting = "web: {vars: {app_tag: '16.2'}}"
    [run] = plan(
        {path: setting.replace("16.2", "16.3")},
        {path: setting, COMPOSE: "services: {data: {image: 'postgres:{{ app_tag }}'}}"},
    )
    assert run.steps == (VersionStep("app_tag", "16.2", "16.3", ("database",)),)
    assert run.hosts == ((WEB,) if path == HOST else (WEB, PEER))


def test_database_version_in_an_image_variable(plan):
    [run] = plan(
        {DEFAULTS: "app_version: '16.3'\napp_image: 'postgres:{{ app_version }}'"},
        {
            DEFAULTS: "app_version: '16.2'\napp_image: 'postgres:{{ app_version }}'",
            TASK: "- docker_container: {image: '{{ app_image }}'}",
        },
    )
    assert run.steps == (VersionStep("app_version", "16.2", "16.3", ("database",)),)


def test_role_requirement_version_only_reaches_its_users(plan):
    path = "requirements.yml"
    requirements = "roles: [{name: example.web, version: '1.2'}, {name: example.peer, version: '1.2'}]"
    [run] = plan(
        {path: requirements.replace("1.2", "2.0")},
        {path: requirements, BOOK: "- {hosts: web, roles: [example.web]}"},
    )
    assert run.steps == (VersionStep("example.web", "1.2", "2.0", ("major version",)),)


@pytest.mark.parametrize("serial", ["", ", serial: 1"])
def test_host_versions_only_reach_their_host(plan, serial):
    [first, *rest] = plan(
        {HOST: "app_version: '2.0'", TASK: "- debug: {msg: changed}"},
        {HOST: "app_version: '1.2'", BOOK: "- {hosts: web, roles: [web]" + serial + "}"},
    )
    assert first.policy == "ask"
    assert first.hosts == ((WEB, PEER) if serial else (WEB,))
    assert [(run.hosts, run.policy, run.steps) for run in rest] == ([] if serial else [((PEER,), "auto", ())])


@pytest.mark.parametrize(
    ("settings", "why"),
    [
        ("novare_policy: ask", "The host's policy is ask."),
        ("novare_policy: false", "novare_policy must be auto or ask."),
        ("novare_policy: !vault ciphertext", "novare_policy is encrypted."),
        ('novare_policy: "{{ chosen }}"', "novare_policy is a template."),
        ("novare_policy: [", "can't be read and may set the policy"),
        ("novare_policy: ask\nnovare_policy: auto", "can't be read and may set the policy"),
        ("novare_allow: {all: older version}", "novare_allow must map"),
        ("novare_allow: {all: [unknown]}", "novare_allow must map"),
        ("novare_allow: {all: [{unknown: true}]}", "novare_allow must map"),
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


def test_an_encrypted_file_does_not_make_a_host_ask(plan):
    files = {GROUP: "novare_policy: auto", "inventory/group_vars/all/vault.yml": VAULT}
    [run] = plan({TASK: "- debug: {msg: changed}"}, files)
    assert run.policy == "auto"


@pytest.mark.parametrize("section", ["priority", "depth"])
def test_groups_sort_by_priority_and_depth(plan, section):
    inventory = INVENTORY + f"\nz: {{hosts: {{{WEB}: , {PEER}: }}}}"
    if section == "priority":
        inventory = inventory.replace("web: {hosts:", "web: {vars: {ansible_group_priority: 2}, hosts:")
    else:
        inventory += "\nparent: {children: {web: }}"
    files = {
        SOURCE: inventory,
        GROUP: "novare_policy: auto",
        "inventory/group_vars/z.yml": "novare_policy: ask",
    }
    [run] = plan({TASK: "- debug: {msg: changed}"}, files)
    assert run.policy == "auto"


@pytest.mark.parametrize(
    ("allow", "policy"),
    [
        ("{all: [major version]}", "auto"),
        ("{app_version: [major version]}", "auto"),
        ("{other: [major version]}", "ask"),
        ("{app_version: [major version, unknown]}", "ask"),
    ],
)
def test_allow_only_lifts_known_reasons_for_that_step(plan, allow, policy):
    [run] = plan(
        {DEFAULTS: "app_version: '2.0'"}, {DEFAULTS: "app_version: '1.0'", GROUP: f"novare_allow: {allow}"}
    )
    assert run.policy == policy
    assert run.steps[0].reasons == ("major version",)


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


def test_delegating_to_an_ask_host_from_the_playbook(plan):
    [run] = plan(
        {HOST: "app_version: '1.1'"},
        {
            BOOK: f"- {{hosts: web, roles: [web], delegate_to: {PEER}}}",
            f"inventory/host_vars/{PEER}.yml": "novare_policy: ask",
        },
    )
    assert run.reasons == (f"another host ({PEER})",)


def test_change_analysis_reasons_cannot_be_lifted(plan):
    [run] = plan(
        {GROUP: "ansible_port: 2022\nnovare_allow: {all: [another host, major version]}"},
    )
    assert run.reasons == ("An Ansible setting changed.",)


def test_bad_old_version_file_asks(plan):
    [run] = plan({DEFAULTS: "app_version: '1.1'"}, {DEFAULTS: "["})
    assert run.policy == "ask"
    assert run.reasons == (f"{DEFAULTS} can't be read for version changes.",)

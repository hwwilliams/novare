import pytest
from conftest import put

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
        put(tmp_path / "before", initial)
        put(tmp_path / "after", initial | changes)
        before, after = Repo(tmp_path / "before"), Repo(tmp_path / "after")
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
        ("example.com/web:1.2", "registry.example.com/web:2.0", ("another image", "major version")),
        ("example.com/web:1.2", "example.com/web:latest", ("versions can't be compared",)),
        ("example.com/web@sha256:aaa", "example.com/web@sha256:bbb", ("versions can't be compared",)),
        ("example.com/web:1.2@sha256:aaa", "example.com/web:1.2@sha256:bbb", ()),
        ("example.com/web:{{ tag }}", "example.com/web:{{ newer }}", ("versions can't be compared",)),
        # Docker Compose's default, which has a colon of its own
        ("example.com/web:${TAG:-release}", "example.com/web:${TAG:-next}", ("versions can't be compared",)),
        (
            "example.com/web:${TAG:-${RELEASE:-${FALLBACK}}}",
            "example.com/web:${TAG:-${RELEASE:-${NEXT}}}",
            ("versions can't be compared",),
        ),
        # A new tag says nothing about a digest that's filled in elsewhere
        ("example.com/web:1.2@${DIGEST}", "example.com/web:1.3@${DIGEST}", ("versions can't be compared",)),
    ],
)
def test_image_steps(plan, old, new, reasons):
    def image(value):
        return f"- docker_container: {{image: '{value}'}}"

    [run] = plan({TASK: image(new)}, {TASK: image(old)})
    assert run.steps == (VersionStep("example.com/web", old, new, reasons),)
    assert run.policy == ("ask" if reasons else "auto")


def test_a_role_named_in_plain_data_cannot_hide_an_upgrade(plan):
    task = """
- docker_container: {image: 'example.com/web:{{ web_version }}'}
- set_fact: {saved: {include_role: {name: legacy}}}
"""
    [run] = plan(
        {GROUP: "web_version: '2.0'"},
        {
            GROUP: "web_version: '1.0'",
            TASK: task,
            "roles/legacy/vars/main.yml": "web_version: '1.0'",
            "roles/legacy/tasks/main.yml": "[]",
        },
    )
    assert run.policy == "ask"
    assert run.steps == (VersionStep("web_version", "1.0", "2.0", ("major version",)),)


def test_allowing_another_image_still_asks_for_a_major_update(plan):
    [run] = plan(
        {COMPOSE: "services: {web: {image: 'new/web:2.0'}}"},
        {
            COMPOSE: "services: {web: {image: 'old/web:1.2'}}",
            GROUP: "novare_allow: {old/web: [another image]}",
        },
    )
    assert run.reasons == ("old/web: major version",)


def test_removed_image_and_database_image_change(plan):
    [run] = plan(
        {COMPOSE: "services: {data: {image: 'postgres:17.0'}}"},
        {COMPOSE: "services: {data: {image: 'postgres:16.1'}, web: {image: 'example.com/web:1.2'}}"},
    )
    assert [(step.name, step.reasons) for step in run.steps] == [
        ("example.com/web", ("container removed",)),
        ("postgres", ("database", "major version")),
    ]


def test_compose_template_with_jinja_statements(plan):
    template = "{% if enabled %}\nservices:\n  web:\n    image: example.com/web:1.2\n{% endif %}\n"
    [run] = plan({COMPOSE: template.replace("1.2", "2.0")}, {COMPOSE: template})
    assert run.reasons == ("example.com/web: major version",)


def test_compose_fallback_asks_about_images_it_misses(plan):
    template = (
        "{% if enabled %}\nservices:\n  web:\n    image: example.com/web:1.2\n"
        "  db: {image: 'postgres:16'}\n{% endif %}\n"
    )
    [run] = plan({COMPOSE: template.replace("postgres:16", "postgres:17")}, {COMPOSE: template})
    assert run.reasons == (f"{COMPOSE} can't be read for version changes.",)


@pytest.mark.parametrize(
    "template",
    [
        "x: &web postgres:16\nweb:\n  ports: !reset []\n  image: *web\n",
        "web:\n  ports: !reset []\n  image: >-\n    postgres:16\n",
        "web:\n  ports: !reset []\n  image: # pinned\n    postgres:16\n",
        'web:\n  ports: !reset []\n  image: "postgres:\\\n    16"\n',
        "web:\n  ports: !reset []\n  image:\n    repository: postgres\n    tag: 16\n",
    ],
)
def test_compose_fallback_asks_about_images_written_elsewhere(plan, template):
    [run] = plan({COMPOSE: template.replace("16", "17")}, {COMPOSE: template})
    assert run.reasons == (f"{COMPOSE} can't be read for version changes.",)


@pytest.mark.parametrize(
    "services",
    [
        "services:\n  db:\n    ports: !reset []\n    <<: *db16\n",
        'services: {"db":*db16}\nnetworks: !reset []\n',
        "services: {'db' :*db16}\nnetworks: !reset []\n",
    ],
)
def test_compose_fallback_asks_when_a_yaml_alias_may_pick_the_image(plan, services):
    anchors = "x-16: &db16\n  image: postgres:16\nx-17: &db17\n  image: postgres:17\n"
    template = anchors + services
    [run] = plan({COMPOSE: template.replace("*db16", "*db17")}, {COMPOSE: template})
    assert run.reasons == (f"{COMPOSE} can't be read for version changes.",)


ANCHORS = "x-16: &db16\n  image: postgres:16\nx-17: &db17\n  image: postgres:17\n"
IF_LINES = "{% if true %}\n{% endif %}\n"


@pytest.mark.parametrize(
    "services",
    [
        IF_LINES + "services:\n  db: *db16\n",
        "services:\n  db: *db16\n  web:\n    user: {{ uid }}:{{ gid }}\n",
        IF_LINES + "services:\n  db:\n    <<: *db16\n",
        IF_LINES + 'services: {"db":*db16}\n',
        # Jinja that's part of the alias's name
        "services:\n  db: *db{{ '16' }}\n",
    ],
    ids=["if lines", "expression elsewhere", "merge key", "compact", "filled-in name"],
)
def test_compose_fallback_asks_when_a_yaml_alias_is_switched(plan, services):
    template = ANCHORS + services
    new = ANCHORS + services.replace("*db16", "*db17").replace("'16'", "'17'")
    [run] = plan({COMPOSE: new}, {COMPOSE: template})
    [step] = run.steps
    assert step.old != step.new
    assert step.reasons == ("YAML alias changed",)
    assert run.policy == "ask"


@pytest.mark.parametrize(("old", "new"), [("", "  db: *db16\n"), ("  db: *db16\n", "")])
def test_compose_fallback_asks_when_a_yaml_alias_is_added_or_removed(plan, old, new):
    template = ANCHORS + IF_LINES + "services:\n  web:\n    image: example.com/web:1.2\n"
    [run] = plan({COMPOSE: template + new}, {COMPOSE: template + old})
    assert run.reasons == ("*db16: YAML alias changed",)


def test_novare_allow_cannot_lift_a_switched_yaml_alias(plan):
    template = ANCHORS + IF_LINES + "services:\n  db: *db16\n"
    allow = "novare_allow: {all: [database, major version, another image, versions can't be compared]}"
    [run] = plan({COMPOSE: template.replace("*db16", "*db17")}, {COMPOSE: template, GROUP: allow})
    assert run.reasons == ("*db16: YAML alias changed",)


def test_compose_fallback_asks_when_an_image_becomes_another_alias(plan):
    template = ANCHORS + IF_LINES + "services:\n  db:\n    image: *db16\n"
    [run] = plan({COMPOSE: template.replace("*db16", "*db17")}, {COMPOSE: template})
    assert run.reasons == (f"{COMPOSE} can't be read for version changes.",)


def test_compose_fallback_still_sees_an_anchors_image_change(plan):
    template = ANCHORS + IF_LINES + "services:\n  db: *db16\n"
    [run] = plan({COMPOSE: template.replace("postgres:16", "postgres:18")}, {COMPOSE: template})
    assert run.steps == (
        VersionStep("postgres", "postgres:16", "postgres:18", ("database", "major version")),
    )


LOGGING = "x-logs: &logs\n  driver: none\nx-more-logs: &more-logs\n  driver: local\n"
LOGGED = "services:\n  web:\n    image: example.com/web:1.2\n    logging: *logs\n"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("1.2", "1.3"),  # The alias is unchanged in a template that changes elsewhere
        ("    logging: *logs\n", "    logging: *more-logs\n"),
    ],
)
def test_compose_fallback_stays_automatic_for_an_alias_that_changes_no_image(plan, old, new):
    template = ANCHORS + LOGGING + IF_LINES + LOGGED + "  db: *db16\n"
    [run] = plan({COMPOSE: template.replace(old, new)}, {COMPOSE: template})
    assert run.policy == "auto"


def test_compose_fallback_asks_about_a_service_named_like_a_harmless_key(plan):
    template = ANCHORS + IF_LINES + "services:\n  logging: *db16\n"
    [run] = plan({COMPOSE: template.replace("*db16", "*db17")}, {COMPOSE: template})
    assert run.reasons == ("*db16: YAML alias changed",)


@pytest.mark.parametrize(
    "template",
    [
        "services:\n  web:\n    ports: !reset []\n    image: example.com/web:1.2\n",
        "services:\n  web:\n    image: example.com/web:1.2\n---\nservices: {}\n",
        'services:\n  web:\n    ports: !reset []\n    image: example.com/web:1.2\n    command: "ls a:*b"\n',
    ],
)
def test_compose_files_ansible_cannot_parse_are_compared_line_by_line(plan, template):
    [run] = plan({COMPOSE: template.replace("1.2", "1.3")}, {COMPOSE: template})
    assert run.steps == (VersionStep("example.com/web", "example.com/web:1.2", "example.com/web:1.3", ()),)
    assert run.policy == "auto"


RESET = "    ports: !reset []\n"
CONDITION = "{% if true %}\n    ports: []\n{% endif %}\n"


@pytest.mark.parametrize("unloadable", [RESET, CONDITION])
def test_compose_fallback_sees_services_swap_images(plan, unloadable):
    old = f"services:\n  primary:\n{unloadable}    image: postgres:16\n  standby:\n    image: postgres:17\n"
    new = old.replace("primary", "other").replace("standby", "primary").replace("other", "standby")
    [run] = plan({COMPOSE: new}, {COMPOSE: old})
    assert run.steps == (
        VersionStep("postgres", "postgres:16", "postgres:17", ("database", "major version")),
        VersionStep("postgres", "postgres:17", "postgres:16", ("database", "major version", "older version")),
    )


DB = "  db:\n    image: postgres:{}\n"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (  # A space before the colon
            f"services:\n  primary:\n{RESET}    image: postgres:16\n  standby:\n    image: postgres:17\n",
            f"services:\n  primary :\n{RESET}    image: postgres:17\n  standby :\n    image: postgres:16\n",
        ),
        (  # A service of the same name in another block, which moves below
            f"x-examples:\n{DB.format(17)}services:\n{DB.format(16)}{RESET}",
            f"services:\n{DB.format(17)}{RESET}x-examples:\n{DB.format(16)}",
        ),
    ],
)
def test_compose_fallback_tells_apart_services_with_alike_names(plan, old, new):
    [run] = plan({COMPOSE: new}, {COMPOSE: old})
    assert [(step.old, step.new) for step in run.steps] == [
        ("postgres:16", "postgres:17"),
        ("postgres:17", "postgres:16"),
    ]
    assert run.policy == "ask"


WEB_SERVICE = f"  web:\n{RESET}    image: example.com/web:1.2\n"
WORKER_SERVICE = "  worker:\n    image: example.com/worker:1.2\n"
NEWER_WORKER_IN_IF = "{% if true %}\n" + WORKER_SERVICE.replace("1.2", "1.3") + "{% endif %}\n"


@pytest.mark.parametrize(
    "new",
    [
        "services:\n" + WORKER_SERVICE + WEB_SERVICE,
        "services:\n" + WEB_SERVICE + NEWER_WORKER_IN_IF,
    ],
    ids=["reordered", "wrapped in if with a minor bump"],
)
def test_compose_fallback_stays_automatic_for_harmless_edits(plan, new):
    [run] = plan({COMPOSE: new}, {COMPOSE: "services:\n" + WEB_SERVICE + WORKER_SERVICE})
    assert run.policy == "auto"


@pytest.mark.parametrize("unloadable", [RESET, CONDITION])
def test_compose_fallback_minor_bumps_and_other_role_files_stay_automatic(plan, unloadable):
    template = f"services:\n  web:\n{unloadable}    image: example.com/web:1.2\n"
    [run] = plan({COMPOSE: template.replace("1.2", "1.3")}, {COMPOSE: template})
    assert [(step.new, step.reasons) for step in run.steps] == [("example.com/web:1.3", ())]
    assert run.policy == "auto"
    [run] = plan({TASK: "- debug: {msg: new}"}, {COMPOSE: template})
    assert (run.steps, run.policy) == ((), "auto")


def test_compose_fallback_compares_each_image_under_one_key(plan):
    images = "{% if true %}\nx-images:\n  - image: postgres:16\n  - image: example.com/web:1.2\n{% endif %}\n"
    [run] = plan({COMPOSE: images.replace("16", "17")}, {COMPOSE: images})
    assert run.reasons == ("postgres: database", "postgres: major version")


def test_free_form_docker_container_image(plan):
    task = "- community.docker.docker_container: name=app image=web:"
    [run] = plan({TASK: task + "2"}, {TASK: task + "1"})
    assert run.steps == (VersionStep("web", "web:1", "web:2", ("major version",)),)
    assert run.policy == "ask"


def container(image, more=""):
    return f"- docker_container: {{image: '{image}'}}\n{more}"


LOOP = container("{{ item.image }}", "  loop: '{{ apps }}'")
SET_FACT = "- set_fact: {app_image: 'postgres:16.4'}\n" + container("{{ app_image }}")
TASK_VARS = container("{{ app_image }}", "  vars: {app_image: 'postgres:16.4'}")
SET_WORDS = SET_FACT.replace("{app_image: 'postgres:16.4'}", "app_image=postgres:16.4")
ENV = "roles/web/templates/env.j2"
BLOCK = "services:\n  web:\n    image: {% if true %}\n      postgres:16.4\n      {% endif %}\n"
BETA = INVENTORY + f"\nbeta: {{hosts: {{{PEER}: }}}}"
APPS = "roles/apps/tasks/main.yml"
BASE_DEFAULTS = "roles/base/defaults/main.yml"
FACT = "roles/web/templates/web.fact.j2"
REGISTRY = "services: {web: {image: '${REGISTRY}/web:1.2'}}"
APP_DEFAULT = "app_image: 'postgres:16.4'"
# A whole container as one variable, from a loop and under `args:`
CONTAINERS = "- docker_container: '{{ item }}'\n  loop: '{{ containers }}'"
CONTAINER_ARGS = "- docker_container:\n  args: '{{ item }}'\n  loop: '{{ containers }}'"
CONTAINER_LIST = "containers: [{name: db, image: 'postgres:16.4'}]"
NEWER_LIST = CONTAINER_LIST.replace("16.4", "17.0")
REGISTERED = "- command: cat /etc/tag\n  register: app_image\n" + container("{{ app_image.stdout }}")
# Other ways to set a name over the role's default
ACTION = "- action: set_fact app_image=postgres:16.4\n" + container("{{ app_image }}")
LOCAL_ACTION = "- local_action: {module: set_fact, app_image: 'postgres:16.4'}\n" + container(
    "{{ app_image }}"
)
ACTION_CONTAINER = (
    "- action: community.docker.docker_container\n  args: '{{ item }}'\n  loop: '{{ containers }}'"
)
LOOP_VAR = container("{{ app_image }}", "  loop: ['postgres:16.4']\n  loop_control: {loop_var: app_image}")
FACTS = "- set_fact: '{{ facts }}'\n" + container("{{ app_image }}")
FACT_KEY = "- set_fact: {'{{ app }}_image': 'postgres:16.4'}\n" + container("{{ app_image }}")
ANSIBLE_NAME = "- set_fact: {ansible_app_image: 'postgres:16.4'}\n" + container("{{ ansible_app_image }}")
META = "roles/web/meta/main.yml"
PARAMETER = "dependencies: [{role: base, app_image: 'postgres:16.4'}]"
SHARED = "release: '16.4'\napps: [{image: 'postgres:{{ release }}'}]\nweb: {r: '{{ release }}'}"
SHARED_VERSION = SHARED.replace("web: {r: '{{ release }}'}", "web_version: '{{ release }}'")


@pytest.mark.parametrize(
    ("baseline", "changes"),
    [
        (
            {TASK: LOOP, GROUP: "apps: [{image: 'postgres:16.4'}]"},
            {GROUP: "apps: [{image: 'postgres:17.0'}]"},
        ),
        ({TASK: SET_FACT}, {TASK: SET_FACT.replace("16.4", "17.0")}),
        ({TASK: TASK_VARS}, {TASK: TASK_VARS.replace("16.4", "17.0")}),
        (
            {
                TASK: container("{{ app_image }}"),
                DEFAULTS: "app_image: 'postgres:{{ release }}'",
                "roles/web/tasks/facts.yml": "- set_fact: {release: '16.4'}",
            },
            {"roles/web/tasks/facts.yml": "- set_fact: {release: '17.0'}"},
        ),
        ({COMPOSE: "services: {web: {image: 'postgres:${TAG}'}}", ENV: "TAG=16.4"}, {ENV: "TAG=17.0"}),
        ({COMPOSE: BLOCK}, {COMPOSE: BLOCK.replace("16.4", "17.0")}),
        (
            {
                TASK: container("postgres:{{ item }}"),
                BOOK: "- {hosts: web, pre_tasks: [{include_role: {name: web}, loop: ['16.4']}]}",
            },
            {BOOK: "- {hosts: web, pre_tasks: [{include_role: {name: web}, loop: ['17.0']}]}"},
        ),
        (
            {
                TASK: container("{{ engine_image }}"),
                BOOK: "- {hosts: web, roles: [example.engine, web]}",
                "requirements.yml": "roles: [{name: example.engine, version: 1.0.0}]",
            },
            {"requirements.yml": "roles: [{name: example.engine, version: 1.1.0}]"},
        ),
        (
            {TASK: container('postgres:{{ 17 if "beta" in group_names else 16 }}'), SOURCE: BETA},
            {SOURCE: BETA.replace(f"{{{PEER}: }}", f"{{{WEB}: , {PEER}: }}")},
        ),
        # The repository comes from a variable that changes together with the tag
        (
            {COMPOSE: REGISTRY, ENV: "REGISTRY=example.com"},
            {COMPOSE: REGISTRY.replace("1.2", "1.3"), ENV: "REGISTRY=other.example.com"},
        ),
        # The host gains a role
        ({APPS: LOOP}, {BOOK: "- {hosts: web, roles: [web, apps]}"}),
        # The other role's value wins here, so the change doesn't show in the values
        (
            {
                TASK: LOOP,
                BOOK: "- {hosts: web, roles: [base, web]}",
                BASE_DEFAULTS: "apps: [{image: 'postgres:16.4'}]",
                DEFAULTS: "apps: [{image: 'postgres:17.0'}]",
            },
            {BASE_DEFAULTS: "apps: [{image: 'postgres:15.0'}]"},
        ),
        (
            {TASK: container("example.com/web:{{ ansible_local.web.tag }}"), FACT: "tag=1.0"},
            {FACT: "tag=2.0"},
        ),
        ({TASK: CONTAINERS, GROUP: CONTAINER_LIST}, {GROUP: NEWER_LIST}),
        ({TASK: CONTAINER_ARGS, GROUP: CONTAINER_LIST}, {GROUP: NEWER_LIST}),
        (
            {TASK: "- docker_container: '{{ web }}'", DEFAULTS: "web: {image: 'postgres:16.4'}"},
            {DEFAULTS: "web: {image: 'postgres:17.0'}"},
        ),
        # A name that a task sets hides the value the role's defaults give it
        ({TASK: SET_FACT, DEFAULTS: APP_DEFAULT}, {TASK: SET_FACT.replace("16.4", "17.0")}),
        ({TASK: SET_WORDS, DEFAULTS: APP_DEFAULT}, {TASK: SET_WORDS.replace("16.4", "17.0")}),
        ({TASK: TASK_VARS, DEFAULTS: APP_DEFAULT}, {TASK: TASK_VARS.replace("16.4", "17.0")}),
        (
            {TASK: REGISTERED, DEFAULTS: APP_DEFAULT},
            {TASK: REGISTERED.replace("/etc/tag", "/etc/next-tag")},
        ),
        # The merge takes the override away, so the default applies again
        ({TASK: SET_FACT, DEFAULTS: APP_DEFAULT}, {TASK: container("{{ app_image }}")}),
        ({TASK: ACTION, DEFAULTS: APP_DEFAULT}, {TASK: ACTION.replace("16.4", "17.0")}),
        ({TASK: LOCAL_ACTION, DEFAULTS: APP_DEFAULT}, {TASK: LOCAL_ACTION.replace("16.4", "17.0")}),
        ({TASK: ACTION_CONTAINER, GROUP: CONTAINER_LIST}, {GROUP: NEWER_LIST}),
        ({TASK: LOOP_VAR, DEFAULTS: APP_DEFAULT}, {TASK: LOOP_VAR.replace("16.4", "17.0")}),
        (
            {TASK: FACTS, DEFAULTS: APP_DEFAULT, GROUP: "facts: {app_image: 'postgres:16.4'}"},
            {GROUP: "facts: {app_image: 'postgres:17.0'}"},
        ),
        ({TASK: FACT_KEY, DEFAULTS: APP_DEFAULT}, {TASK: FACT_KEY.replace("16.4", "17.0")}),
        (
            {TASK: ANSIBLE_NAME, DEFAULTS: "ansible_app_image: 'postgres:16.4'"},
            {TASK: ANSIBLE_NAME.replace("16.4", "17.0")},
        ),
        (
            {TASK: container("{{ app_image }}"), DEFAULTS: APP_DEFAULT, META: PARAMETER},
            {META: PARAMETER.replace("16.4", "17.0")},
        ),
        # A whole container shares a variable with an image that's followed less well
        (
            {
                TASK: LOOP + "\n- docker_container: '{{ web }}'",
                GROUP: SHARED,
            },
            {GROUP: SHARED.replace("16.4", "16.5")},
        ),
        # A version variable takes its value from the same variable
        (
            {TASK: LOOP + "\n- debug: {msg: '{{ web_version }}'}", GROUP: SHARED_VERSION},
            {GROUP: SHARED_VERSION.replace("16.4", "16.5")},
        ),
    ],
    ids=[
        "loop",
        "set_fact",
        "task vars",
        "through a default",
        "env",
        "block",
        "playbook",
        "installed",
        "group",
        "registry",
        "new role",
        "role clash",
        "local fact",
        "whole container",
        "container args",
        "known container",
        "set_fact over a default",
        "set_fact words",
        "task vars over a default",
        "register",
        "override removed",
        "action",
        "local_action",
        "action container",
        "loop_var",
        "templated set_fact",
        "templated name",
        "ansible name",
        "dependency parameter",
        "shared with a container",
        "shared with a version",
    ],
)
def test_an_image_it_cannot_follow_asks_when_it_may_have_changed(plan, baseline, changes):
    [run] = plan(changes, baseline)
    assert run.policy == "ask"
    assert any("versions can't be compared" in step.reasons for step in run.steps)


def test_an_unfollowed_image_asks_only_because_it_cannot_be_compared(plan):
    task = container("postgres:{{ item }}", "  loop: ['16.4']\n")
    [run] = plan({TASK: task + "- debug: {msg: new}"}, {TASK: task})
    image = "postgres:{{ item }}"
    assert run.steps == (VersionStep("postgres", image, image, ("database", "versions can't be compared")),)


def test_a_whole_container_puts_none_of_its_values_in_the_plan(plan):
    group = "db_password: one\nweb: {env: {PASSWORD: '{{ db_password }}'}}"
    baseline = {TASK: "- docker_container: '{{ web }}'", GROUP: group}
    [run] = plan({GROUP: group.replace("one", "two")}, baseline)
    assert run.steps == (VersionStep("{{ web }}", "{{ web }}", "{{ web }}", ("versions can't be compared",)),)


PASSWORD_ENV = "env: {PASSWORD: '{{ db_password }}'}"
UNCOMPARED = "versions can't be compared"


@pytest.mark.parametrize(
    ("image", "variables", "password", "reason"),
    [
        ("{{ web.image }}", "web: {image: 'x:1', " + PASSWORD_ENV + "}", "made-up", UNCOMPARED),
        ("{{ apps[0].image }}", "apps: [{image: 'x:1', " + PASSWORD_ENV + "}]", "made-up", UNCOMPARED),
        (
            "{{ app_image }}",
            "app_image: '{{ web.i }}'\nweb: {i: 'x:1', " + PASSWORD_ENV + "}",
            "made-up",
            UNCOMPARED,
        ),
        # One template that builds the whole mapping
        ("{{ web.image }}", "web: \"{{ {'image': 'x:1', 'pw': db_password} }}\"", "made-up", UNCOMPARED),
        # Digits alone can be a password as well as a version. The reason still comes from the value.
        ("{{ web.image }}", "web: {image: 'x:1', " + PASSWORD_ENV + "}", "1234", "major version"),
    ],
)
def test_a_password_beside_an_image_stays_out_of_the_plan(plan, image, variables, password, reason):
    group = f"db_password: '{password}'\n{variables}"
    changed = group.replace(f"'{password}'", f"'{password}5'")
    [run] = plan({GROUP: changed}, {TASK: container(image), GROUP: group})
    assert run.steps == (VersionStep("db_password", "<hidden>", "<hidden>", (reason,)),)


@pytest.mark.parametrize(
    ("image", "variables", "step"),
    [
        # A version reads as one, however Novare reaches it
        (
            "{{ web.image }}",
            "web: {image: 'example.com/web:{{ release }}'}\nrelease: '1.4'",
            VersionStep("release", "1.4", "1.5", ()),
        ),
        # The image is one variable, whose own value names the tag
        (
            "{{ app }}",
            "app: 'example.com/web:{{ release }}'\nrelease: latest",
            VersionStep("release", "latest", "stable", ("versions can't be compared",)),
        ),
        # A name that's only another name for what the image names
        (
            "example.com/web:{{ release }}",
            "release: '{{ channel }}'\nchannel: latest",
            VersionStep("channel", "latest", "stable", ("versions can't be compared",)),
        ),
    ],
)
def test_the_plan_prints_the_values_of_an_image(plan, image, variables, step):
    changed = variables.replace(step.old, step.new)
    [run] = plan({GROUP: changed}, {TASK: container(image), GROUP: variables})
    assert run.steps == (step,)


def test_a_password_that_a_merge_adds_stays_out_of_the_plan(plan):
    task = {TASK: container("{{ web.image }}")}
    [run] = plan(
        {GROUP: "db_password: made-up\nweb: {image: 'x:1', " + PASSWORD_ENV + "}"},
        {**task, GROUP: "web: {image: 'x:1'}"},
    )
    assert VersionStep("db_password", "", "<hidden>", (UNCOMPARED,)) in run.steps


@pytest.mark.parametrize(
    "variables",
    [
        # A password written into the text of a mapping, which the image reads one part of
        "web: \"{{ {'image': 'x:1', 'pw': 'made-up'} }}\"",
        """web: '{"image": "x:1", "pw": "made-up"}'""",
    ],
)
def test_a_password_written_inside_a_value_stays_out_of_the_plan(plan, variables):
    changed = variables.replace("made-up", "made-up-too")
    [run] = plan({GROUP: changed}, {TASK: container("{{ web.image }}"), GROUP: variables})
    assert run.steps == (VersionStep("web", "<hidden>", "<hidden>", (UNCOMPARED,)),)


def test_a_password_that_only_one_side_names_stays_out_of_the_plan(plan):
    group = "db_password: made-up\nweb: {image: 'x:1', " + PASSWORD_ENV + "}"
    named = container("{{ web.image if db_password else web.image }}")
    [run] = plan(
        {TASK: container("{{ web.image }}"), GROUP: group.replace("made-up", "made-up-too")},
        {TASK: named, GROUP: group},
    )
    assert VersionStep("db_password", "<hidden>", "<hidden>", (UNCOMPARED,)) in run.steps


def test_the_plan_prints_a_variable_that_is_named_as_a_version(plan):
    baseline = {TASK: "- debug: {msg: '{{ web_tag }}'}", GROUP: "web_tag: latest"}
    [run] = plan({GROUP: "web_tag: stable"}, baseline)
    assert run.steps == (VersionStep("web_tag", "latest", "stable", (UNCOMPARED,)),)


def test_args_beside_an_image_are_not_a_whole_container(plan):
    task = "- docker_container: {image: 'example.com/web:1.2'}\n  args: '{{ options }}'"
    baseline = {TASK: task, GROUP: "options: {memory: 1g}"}
    [run] = plan({GROUP: "options: {memory: 2g}"}, baseline)
    assert run.policy == "auto"


@pytest.mark.parametrize(
    ("task", "changes"),
    [
        # Everything it uses is known, through one variable and another
        (container("{{ app_image }}"), {TASK: container("{{ app_image }}", "- debug: {msg: new}")}),
        # Only a version that Novare compares changes
        (LOOP + "\n- debug: {msg: '{{ web_version }}'}", {GROUP: "web_version: '1.3'"}),
        # A task sets another name
        (
            container("{{ app_image }}"),
            {TASK: container("{{ app_image }}", "- set_fact: {other: 1}\n- debug: {}\n  register: found\n")},
        ),
        # Names that Ansible and Jinja define
        (
            container("{{ app_image if range(1) else omit }}"),
            {TASK: container("{{ app_image if range(1) else omit }}", "- debug: {msg: new}")},
        ),
    ],
)
def test_images_do_not_ask_when_nothing_could_have_changed_them_unseen(plan, task, changes):
    baseline = {
        TASK: task,
        DEFAULTS: "app_image: 'example.com/web:{{ web_version }}'",
        GROUP: "web_version: '1.2'",
    }
    [run] = plan(changes, baseline)
    assert run.policy == "auto"


@pytest.mark.parametrize(
    ("image", "allowed", "policy"),
    [
        ("example.com/web", "web", "ask"),
        ("example.com/web", "example.com/web", "auto"),
        ("{{ registry }}/web", "{{ registry }}/web", "auto"),
    ],
)
def test_an_image_is_allowed_by_its_full_name(plan, image, allowed, policy):
    compose = f"services: {{web: {{image: '{image}:1'}}}}"
    allow = f'novare_allow: {{"{allowed}": [major version, versions can\'t be compared]}}'
    [run] = plan({COMPOSE: compose.replace(":1", ":2")}, {COMPOSE: compose, GROUP: allow})
    assert run.policy == policy


@pytest.mark.parametrize("new_path", [COMPOSE, "roles/web/files/compose.yml"])
def test_removing_one_of_two_containers_with_the_same_image(plan, new_path):
    [run] = plan(
        {COMPOSE: None, new_path: "services: {web: {image: 'web:1'}}"},
        {COMPOSE: "services: {web: {image: 'web:1'}, peer: {image: 'web:1'}}"},
    )
    assert run.steps == (VersionStep("web", "web:1", "", ("container removed",)),)
    assert run.policy == "ask"


def test_moving_an_image_between_role_files(plan):
    compose = "services: {web: {image: 'example.com/web:1.2'}}"
    [run] = plan({COMPOSE: None, "roles/web/files/compose.yaml": compose}, {COMPOSE: compose})
    assert run.policy == "auto"
    assert run.steps == ()


@pytest.mark.parametrize(
    "path",
    [
        DEFAULTS,
        "roles/web/vars/main.yml",
        GROUP,
        HOST,
        HOST.removesuffix(".yml"),
        SOURCE,
        "inventory/extra.yml",
    ],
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
    assert run.hosts == ((WEB,) if path.startswith("inventory/host_vars/") else (WEB, PEER))


def test_database_version_in_an_image_variable(plan):
    [run] = plan(
        {DEFAULTS: "app_version: '16.3'\napp_image: 'postgres:{{ app_version }}'"},
        {
            DEFAULTS: "app_version: '16.2'\napp_image: 'postgres:{{ app_version }}'",
            TASK: "- docker_container: {image: '{{ app_image }}'}",
        },
    )
    assert run.steps == (VersionStep("app_version", "16.2", "16.3", ("database",)),)


@pytest.mark.parametrize(
    ("variables", "old", "new", "reasons"),
    [
        ("app_version: '{{ release }}'", "1.0", "1.1", ()),
        ("app_version: '{{ release }}'", "1.0", "2.0", ("major version",)),
        ("postgres_version: '{{ release }}'", "16.1", "16.2", ("database",)),
        # Through a name that isn't a version's, so only a version with a dot prints
        ("app_tag: 'v{{ build }}'\nbuild: '{{ release }}'", "1.0", "2.0", ("major version",)),
        ("postgres_tag: '{{ build }}'\nbuild: '{{ release }}-alpine'", "16.1", "16.2", ("database",)),
    ],
)
def test_a_version_taken_from_another_variable_is_compared(plan, variables, old, new, reasons):
    name = variables.split(":")[0]
    group = f"{variables}\nrelease: '{old}'"
    [run] = plan(
        {GROUP: group.replace(old, new)}, {TASK: f"- debug: {{msg: '{{{{ {name} }}}}'}}", GROUP: group}
    )
    assert run.steps == (VersionStep("release", old, new, reasons),)
    assert run.policy == ("ask" if reasons else "auto")


@pytest.mark.parametrize(
    ("name", "expression", "reasons"),
    [
        ("app_version", "vars['release']", ("major version",)),
        ("app_version", "lookup('vars', 'release')", ("major version",)),
        ("app_version", "vars.release", ("major version",)),
        ("postgres_version", "hostvars[inventory_hostname].release", ("database", "major version")),
    ],
)
def test_a_version_looked_up_by_name_is_compared(plan, name, expression, reasons):
    defaults = f"{name}: \"{{{{ {expression} }}}}\"\nrelease: '1.0'"
    [run] = plan(
        {DEFAULTS: defaults.replace("1.0", "2.0")},
        {TASK: f"- debug: {{msg: '{{{{ {name} }}}}'}}", DEFAULTS: defaults},
    )
    assert run.steps == (VersionStep("release", "1.0", "2.0", reasons),)


def test_a_quoted_word_in_a_version_is_not_a_name_it_uses(plan):
    group = "app_version: '{{ release | default(\"edge\") }}'\nrelease: '1.0'\nedge: one"
    [run] = plan(
        {GROUP: group.replace("one", "two")},
        {TASK: "- debug: {msg: '{{ app_version }} {{ edge }}'}", GROUP: group},
    )
    assert run.steps == ()


@pytest.mark.parametrize(
    "version",
    [
        "{{ release }}",
        "{{ lookup('url', 'https://example.com/latest', password=release) }}",
    ],
)
def test_a_password_that_a_version_variable_uses_stays_out_of_the_plan(plan, version):
    group = f'app_version: "{version}"\nrelease: made-up'
    [run] = plan(
        {GROUP: group.replace("made-up", "made-up-too")},
        {TASK: "- debug: {msg: '{{ app_version }}'}", GROUP: group},
    )
    assert run.steps == (VersionStep("release", "<hidden>", "<hidden>", (UNCOMPARED,)),)


@pytest.mark.parametrize(("folder", "kind"), [("defaults", "defaults"), ("vars", "values")])
def test_roles_that_disagree_on_what_a_version_uses_ask(plan, folder, kind):
    path = f"roles/web/{folder}/main.yml"
    [run] = plan(
        {path: "app_version: '{{ release }}'\nrelease: '1.1'"},
        {
            path: "app_version: '{{ release }}'\nrelease: '1.0'",
            BOOK: "- {hosts: web, roles: [web, helper]}",
            f"roles/helper/{folder}/main.yml": "release: '2.0'",
        },
    )
    assert f"release has different {kind} in the playbook's roles." in run.reasons


@pytest.mark.parametrize("group_membership", [False, True])
def test_inventory_override_compares_with_the_previous_default(plan, group_membership):
    files = {DEFAULTS: "app_version: '1.0'"}
    if group_membership:
        files["inventory/group_vars/new.yml"] = "app_version: '2.0'"
        changes = {SOURCE: INVENTORY + f"\nnew: {{hosts: {{{WEB}: }}}}"}
    else:
        changes = {HOST: "app_version: '2.0'"}

    [run] = plan(changes, files)
    assert run.hosts == (WEB,)
    assert run.steps == (VersionStep("app_version", "1.0", "2.0", ("major version",)),)
    assert run.policy == "ask"


@pytest.mark.parametrize(("path", "override"), [(DEFAULTS, HOST), (HOST, "roles/web/vars/main.yml")])
def test_shadowed_version_changes_have_no_step(plan, path, override):
    runs = plan({path: "app_version: '2.0'"}, {path: "app_version: '1.0'", override: "app_version: '1.1'"})
    run = next(run for run in runs if WEB in run.hosts)
    assert run.steps == ()
    assert run.policy == "auto"


@pytest.mark.parametrize(
    ("image_var", "setting", "old", "new", "reasons"),
    [
        ("app_tag", "app_tag: '{{ app_version }}'\napp_version", "16.1", "16.2", ("database",)),
        ("release", "release", "16", "17", ("database", "major version")),
    ],
)
def test_database_image_uses_version_aliases_and_names_without_suffixes(
    plan, image_var, setting, old, new, reasons
):
    [run] = plan(
        {DEFAULTS: f"{setting}: '{new}'"},
        {
            DEFAULTS: f"{setting}: '{old}'",
            COMPOSE: "services: {data: {image: 'postgres:{{ " + image_var + " }}'}}",
        },
    )
    assert run.steps == (VersionStep(setting.splitlines()[-1], old, new, reasons),)
    assert run.policy == "ask"


@pytest.mark.parametrize(
    ("image", "old", "new", "reasons"),
    [
        ("{{ app }}", "app: web:1.2", "app: web:1.3", ()),
        ("{{ app }}", "app: web:1.2", "app: web:2.0", ("major version",)),
        ("{{ app }}", "app: web", "app: other", ("another image", "versions can't be compared")),
        ("{{ app }}", "", "app: web:1.2", ()),
        (
            "{{ registry | default('docker.io') }}/web:1.2",
            "",
            "registry: 192.0.2.5:5000",
            ("versions can't be compared",),
        ),
    ],
)
def test_variable_that_holds_a_whole_image_or_a_registry(plan, image, old, new, reasons):
    [run] = plan({DEFAULTS: new}, {DEFAULTS: old, TASK: f'- docker_container: {{image: "{image}"}}'})
    assert [step.reasons for step in run.steps] == [reasons]


@pytest.mark.parametrize("override", [False, True])
def test_roles_with_conflicting_version_defaults_ask(plan, override):
    [run] = plan(
        {DEFAULTS: "app_version: '1.0.2'"},
        {
            DEFAULTS: "app_version: '1.0.1'",
            BOOK: "- {hosts: web, roles: [web, helper]}",
            "roles/helper/defaults/main.yml": "app_version: '2.0'",
            GROUP: "app_version: '1.1'" if override else "",
        },
    )
    assert run.policy == ("auto" if override else "ask")
    assert run.steps == ()
    assert run.reasons == (
        () if override else ("app_version has different defaults in the playbook's roles.",)
    )


def test_an_alternate_defaults_file_cannot_hide_a_major_change(plan):
    [run] = plan(
        {DEFAULTS: "app_version: '2.0'"},
        {DEFAULTS: "app_version: '1.0'", "roles/web/defaults/other.yml": "app_version: '2.0'"},
    )
    assert run.policy == "ask"


def test_a_role_path_is_unknown(plan):
    [run] = plan(
        {DEFAULTS: "app_version: '1.1'"},
        {
            DEFAULTS: "app_version: '1.0'",
            TASK: "- include_role: {name: ./helper}",
            "roles/helper/tasks/main.yml": "- block: []\n  delegate_to: other.example.com",
        },
    )
    assert run.reasons == ("A role name can't be followed.",)


def test_role_requirement_version_only_reaches_its_users(plan):
    path = "requirements.yml"
    requirements = "roles: [{name: example.web, version: '1.2'}, {name: example.peer, version: '1.2'}]"
    [run] = plan(
        {path: requirements.replace("1.2", "2.0")},
        {path: requirements, BOOK: "- {hosts: web, roles: [example.web]}"},
    )
    assert run.steps == (VersionStep("example.web", "1.2", "2.0", ("major version",)),)


def test_pinning_a_role_with_an_unknown_old_version_asks(plan):
    [run] = plan(
        {"requirements.yml": "roles: [{role: example.web, version: '2.0'}]"},
        {"requirements.yml": "roles: [{role: example.web}]", BOOK: "- {hosts: web, roles: [example.web]}"},
    )
    assert run.policy == "ask"
    assert run.steps[0].reasons == ("versions can't be compared",)


def requirement(entry):
    return {"requirements.yml": f"roles: [{entry}]"}


@pytest.mark.parametrize(
    ("old", "new", "shown"),
    [
        (
            "{name: web, src: 'git+https://git.example.com/web.git', version: '1.2'}",
            "{name: web, src: 'git+https://other.example.com/web.git', version: '1.2'}",
            ("https://git.example.com/web.git", "https://other.example.com/web.git"),
        ),
        # A Galaxy role that becomes a Git address
        (
            "{name: web, version: '1.2'}",
            "{name: web, src: 'git+https://git.example.com/web.git', version: '1.2'}",
            ("web", "https://git.example.com/web.git"),
        ),
        # The plan doesn't repeat a password or a token
        (
            "{name: web, src: 'git+ssh://user:p@ss@git.example.com/web.git', version: '1.2'}",
            "{role: web, src: 'git+HTTPS://token@other.example.com/web.git', version: '1.2'}",
            ("ssh://git.example.com/web.git", "git+HTTPS://other.example.com/web.git"),
        ),
        # An `@` in a query doesn't hide the host
        (
            "{name: web, src: 'https://git.example.com?by=a@example.com', version: '1.2'}",
            "{name: web, src: 'https://other.example.com?by=a@example.com', version: '1.2'}",
            ("https://git.example.com?...", "https://other.example.com?..."),
        ),
        # Sources that aren't text
        (
            "{name: web, src: [web], version: '1.2'}",
            "{name: web, src: [other], version: '1.2'}",
            ("<unreadable>", "<unreadable>"),
        ),
    ],
)
def test_a_role_from_another_source_asks(plan, old, new, shown):
    [run] = plan(requirement(new), {**requirement(old), TASK: None})
    assert run.steps == (VersionStep("web", *shown, ("another source",)),)
    assert run.reasons == ("web: another source",)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("{src: web, version: '1.2'}", "{name: web, version: '1.2'}"),
        ("'web,1.2'", "{name: web, src: '', version: '1.2'}"),
        (
            "{name: web, scm: git, src: 'https://git.example.com/web', version: '1.2'}",
            "{name: web, src: 'git+https://git.example.com/web', version: '1.2'}",
        ),
        # A new token for the same address
        (
            "{name: web, src: 'https://old@git.example.com/web.tar.gz', version: '1.2'}",
            "{name: web, src: 'https://new@git.example.com/web.tar.gz', version: '1.2'}",
        ),
    ],
)
def test_the_same_role_source_written_another_way_stays_automatic(plan, old, new):
    [run] = plan(requirement(new), {**requirement(old), TASK: None})
    assert run.steps == ()
    assert run.policy == "auto"


@pytest.mark.parametrize(
    ("name", "src", "version", "allowed", "reasons"),
    [
        ("web", "new.web", "2.0", "[another source]", ("web: major version",)),
        ("web", "new.web", "2.0", "[another source, major version]", ()),
        ("postgresql", "new.role", "1.2", "[another source]", ("postgresql: database",)),
        ("db", "new.postgresql", "1.2", "[another source]", ("db: database",)),
    ],
)
def test_allowing_another_source_still_asks_for_the_other_reasons(plan, name, src, version, allowed, reasons):
    [run] = plan(
        requirement(f"{{name: {name}, src: {src}, version: '{version}'}}"),
        {
            **requirement(f"{{name: {name}, src: old.role, version: '1.2'}}"),
            TASK: None,
            BOOK: book(name),
            GROUP: f"novare_allow: {{{name}: {allowed}}}",
        },
    )
    assert run.reasons == reasons


def test_adding_an_installed_role_is_not_another_source(plan):
    [run] = plan(
        {**requirement("{name: other, version: '1.2'}"), BOOK: book("web, other")},
        {"requirements.yml": "roles: []"},
    )
    assert run.steps == (VersionStep("other", "", "1.2", ()),)
    assert run.policy == "auto"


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
        ("novare_policy: false", "novare_policy must be auto or ask, in plain text."),
        ("novare_policy: !vault ciphertext", "novare_policy must be auto or ask, in plain text."),
        ('novare_policy: "{{ chosen }}"', "novare_policy must be auto or ask, in plain text."),
        ("novare_policy: [", "can't be read and may set the policy"),
        ("novare_policy: ask\nnovare_policy: auto", "can't be read and may set the policy"),
        ("novare_allow: {all: older version}", "novare_allow must map"),
        ("novare_allow: {all: [unknown]}", "novare_allow must map"),
        ("novare_allow: {all: [{unknown: true}]}", "novare_allow must map"),
        ("novare_allow: {5: [major version]}", "novare_allow must map"),
        ("novare_allow: {~: [major version]}", "novare_allow must map"),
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
    [run] = plan(
        {GROUP: "novare_policy: auto\napp_image: 'web:1.0.2'"},
        {
            GROUP: "novare_policy: auto\napp_image: 'web:1.0.1'",
            "inventory/group_vars/all/vault.yml": VAULT,
            TASK: "- docker_container: {image: '{{ app_image }}'}",
        },
    )
    assert run.policy == "auto"
    assert run.steps == (VersionStep("app_image", "web:1.0.1", "web:1.0.2", ()),)


@pytest.mark.parametrize(("text", "policy"), [(VAULT, "auto"), ("[", "ask")])
def test_role_variables_ask_when_broken_but_not_when_encrypted(plan, text, policy):
    [run] = plan({TASK: "- debug: {msg: changed}"}, {"roles/web/vars/main/extra.yml": text})
    assert run.policy == policy


@pytest.mark.parametrize("old", ["app_tag: !vault abc", VAULT])
def test_changed_encrypted_version_asks(plan, old):
    [run] = plan(
        {HOST: "app_tag: '2.0'"},
        {HOST: old, COMPOSE: "services: {web: {image: 'web:{{ app_tag }}'}}"},
    )
    assert run.policy == "ask"
    assert any("can't be read" in reason or "can't be compared" in reason for reason in run.reasons)


def test_the_plan_says_which_version_it_cannot_read(plan):
    compose = "services: {web: {image: 'web:{{ app_tag }}'}}"
    [run] = plan({HOST: "app_tag: '2.0'"}, {HOST: "app_tag: !vault abc", COMPOSE: compose})
    assert [(step.old, step.new) for step in run.steps] == [("<unreadable>", "2.0")]


def test_a_boolean_rewritten_as_text_still_asks(plan):
    compose = "services: {web: {image: 'postgres:{{ 16 if flag is true else 17 }}'}}"
    [run] = plan({HOST: "flag: 'True'"}, {HOST: "flag: true", COMPOSE: compose})
    assert run.policy == "ask"


@pytest.mark.parametrize(
    ("path", "old", "changes"),
    [
        # It changed
        (HOST, VAULT, {HOST: VAULT + "33"}),
        # Only the new commit uses it for this host
        ("roles/helper/vars/main.yml", None, {BOOK: "- {hosts: web, roles: [web, helper]}"}),
    ],
    ids=["changed", "new to the host"],
)
def test_an_encrypted_file_asks_when_it_may_hold_a_new_version(plan, path, old, changes):
    [run] = plan(changes, {path: old or VAULT})
    assert f"{path} can't be read for version changes." in run.reasons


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


def test_change_analysis_reasons_cannot_be_lifted(plan):
    [run] = plan({GROUP: "ansible_port: 2022\nnovare_allow: {all: [another host, major version]}"})
    assert run.reasons == ("An Ansible setting changed.",)


def test_bad_old_version_file_asks(plan):
    [run] = plan({DEFAULTS: "app_version: '1.1'"}, {DEFAULTS: "["})
    assert run.policy == "ask"
    assert run.reasons == (f"{DEFAULTS} can't be read for version changes.",)


ROLES = {
    TASK: container("example.com/web:1.2"),
    "roles/db/tasks/main.yml": container("postgres:17.0"),
    "roles/extra/tasks/main.yml": container("example.com/extra:1.0"),
    APPS: container("{{ apps_image }}"),
    "roles/pinned/tasks/main.yml": container("example.com/pinned:1.0@${DIGEST}"),
}
GAINS_DB = VersionStep("postgres", "", "postgres:17.0", ("database",))
LOSES_DB = VersionStep("postgres", "postgres:17.0", "", ("database", "container removed"))


def book(roles):
    return f"- {{hosts: web, roles: [{roles}]}}"


@pytest.mark.parametrize(
    ("old", "changes", "step"),
    [
        ("web", {BOOK: book("web, db")}, GAINS_DB),
        ("", {BOOK: book("db")}, GAINS_DB),
        ("web, db", {BOOK: book("web")}, LOSES_DB),
        ("web, db", {BOOK: book("web"), "roles/db/tasks/main.yml": None}, LOSES_DB),
        (
            "web",
            {BOOK: book("web, extra")},
            VersionStep("example.com/extra", "", "example.com/extra:1.0", ()),
        ),
        # Its text is a variable, as when the container is added to a role the host has
        (
            "web",
            {BOOK: book("web, apps")},
            VersionStep("{{ apps_image }}", "", "{{ apps_image }}", ("versions can't be compared",)),
        ),
        (
            "web",
            {BOOK: book("web, pinned")},
            VersionStep(
                "example.com/pinned",
                "",
                "example.com/pinned:1.0@${DIGEST}",
                ("versions can't be compared",),
            ),
        ),
    ],
    ids=[
        "gains",
        "gains its first",
        "loses",
        "deleted",
        "gains a container",
        "gains a variable",
        "gains a digest",
    ],
)
def test_the_images_of_a_role_the_host_gains_or_loses_are_compared(plan, old, changes, step):
    [run] = plan(changes, {**ROLES, BOOK: book(old)})
    assert run.steps == (step,)
    assert run.policy == ("ask" if step.reasons else "auto")


def test_a_host_that_is_new_to_the_playbook_has_no_images_to_compare(plan):
    new = INVENTORY.replace(f"{PEER}: ", f"{PEER}: , web-03.example.com: ")
    baseline = {**ROLES, TASK: container("{{ web_image }}"), DEFAULTS: "web_image: 'example.com/web:1.2'"}
    [run] = plan({SOURCE: new}, {**baseline, BOOK: book("web, db")})
    # Only the variable is listed, as before, and no image
    assert run.hosts == ("web-03.example.com",)
    assert run.steps == (VersionStep("web_image", "", "example.com/web:1.2", ()),)
    assert run.policy == "auto"

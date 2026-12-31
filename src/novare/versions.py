"""Finds version changes without filling in templates."""

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path

from ansible.errors import AnsibleError
from ansible.parsing.splitter import parse_kv
from jinja2 import Environment, TemplateSyntaxError, nodes

from novare.changes import (
    TEMPLATE,
    calls,
    changed_keys,
    comparable_variables,
    find_expressions,
    follow_aliases,
    inventory_variables,
    read_aliases,
    read_expressions,
    word_aliases,
)
from novare.repo import CannotRead, Repo, mappings

MAJOR = "major version"
OLDER = "older version"
IMAGE = "another image"
SOURCE = "another source"
DATABASE = "database"
REMOVED = "container removed"
UNKNOWN = "versions can't be compared"
VERSION_REASONS = {MAJOR, OLDER, IMAGE, SOURCE, DATABASE, REMOVED, UNKNOWN}
ALIAS = "YAML alias changed"  # Not one of those, so novare_allow can't lift it

YAML = {"", ".yml", ".yaml", ".json"}
DATABASES = re.compile(r"postgres|pgvector|timescale|mariadb|mysql|mssql|mongo|redis|valkey", re.I)
VERSION = re.compile(r"v?(\d{1,18}(?:\.\d{1,18})*)(-[a-z][a-z0-9-]*)?")
# A version, a tag or all or part of an image's name, where each Jinja template is one name alone
IMAGE_TEXT = re.compile(r"(?:[\w./:@+-]|{{\s*[\w.]+\s*}})*")
# Only a value that starts like an image or a template. Others can go on after this line.
IMAGE_LINE = re.compile(r"""^\s*(?:-\s*)?image\s*:[ \t]*(['"]?)((?:[\w$]|{[{%]).*?)\1\s*(?:\s+#.*)?$""", re.M)
IMAGE_KEY = re.compile(r"""(?<![\w-])(?:image|'image'|"image")\s*:""")
# A mapping key that starts its line, after its indentation and any list dashes. A Jinja statement isn't one.
KEY_LINE = re.compile(r"^([ \t]*(?:-[ \t]+)*)(?!{[%#])([^\s#].*?):(?=\s|$)", re.M)
# Also {"a":*b}, where an alias follows the ':' of a quoted key with no space. Jinja can be part of a name.
YAML_ALIAS = re.compile(r"""(?:(?<![^\s\[{,])|(?<=[\s"']:))\*(?:{{.*?}}|[^\s,\[\]{}])+""")
# An alias that's the value of one of these keys, directly in a service, can't pick the service's image
NO_IMAGE_KEYS = {"deploy", "environment", "healthcheck", "labels", "logging", "networks", "ports", "volumes"}
IMAGE_ALIAS = re.compile(r"{{\s*([^\W\d]\w*)\s*}}")
# The user part of a URL, which can be a password or a token. A path, query or fragment ends the host.
ADDRESS_USER = re.compile(r"^([a-z][a-z0-9+.-]*://)[^/?#]*@", re.I)
# What Docker Compose fills in, such as ${TAG:-release}. It can hold another one, so this finds the innermost.
FILLED_IN = re.compile(r"\$\{[^{}]*\}")
UNREADABLE = "<unreadable>"
HIDDEN = "<hidden>"
WHOLE = "<whole>"  # Ends the place of a container that's one variable, whose image isn't written there
SUFFIXES = ("_version", "_tag", "_image")
# Files that only set variables, so a change to one shows in the values themselves
VALUE_FILES = re.compile(r"inventory/(?:group|host)_vars/|roles/[^/]+/(?:defaults|vars)/")
JINJA = Environment()
BUILT_IN = {"omit", *JINJA.globals}  # Names a template can use that no merge gives a value


@dataclass(frozen=True, order=True)
class VersionStep:
    name: str
    old: str
    new: str
    reasons: tuple[str, ...]

    def __str__(self) -> str:
        why = f" ({', '.join(self.reasons)})" if self.reasons else ""
        return f"{self.name}: {self.old or '(none)'} -> {self.new or '(none)'}{why}"


def _blank(found: re.Match) -> str:
    return "x" * len(found[0])


def _image(value: str) -> tuple[str, str]:
    # Colons and slashes in Jinja and Compose expressions do not split an image name.
    plain = TEMPLATE.sub(_blank, value)  # Jinja first, since its braces can sit inside Compose's
    found = True
    while found:
        plain, found = FILLED_IN.subn(_blank, plain)
    plain = plain.split("@")[0]
    colon = plain.rfind(":", plain.rfind("/") + 1)
    name, tag = value[: len(plain)], ""
    if colon >= 0:
        name, tag = value[:colon], value[colon + 1 : len(plain)]
    return name.removeprefix("docker.io/").removeprefix("library/"), tag


def _literal(value) -> str:
    return str(value) if isinstance(value, (str, int, float)) else UNREADABLE


def _step(name: str, old: str, new: str, *, image=False, database=False, removed=False) -> VersionStep:
    reasons = []
    old_name, old_tag = _image(old) if image else (name, old)
    new_name, new_tag = _image(new) if image else (name, new)
    if database or any(DATABASES.search(value) for value in (name, old_name, new_name)):
        reasons.append(DATABASE)
    if removed:
        reasons.append(REMOVED)
    if old and new and old_name != new_name:
        reasons.append(IMAGE)
    if not removed:
        first, last = VERSION.fullmatch(old_tag), VERSION.fullmatch(new_tag)
        if (
            not last
            or (old and not first)
            or (first and first[2] != last[2])
            or TEMPLATE.search(old_name + new_name)
            or (image and "$" in old_name + new_name)  # A variable Docker Compose fills in
        ):
            reasons.append(UNKNOWN)
        elif first:
            before, after = (tuple(map(int, match[1].split("."))) for match in (first, last))
            major = 2 if before[0] == after[0] == 0 else 1
            if before[:major] != after[:major]:
                reasons.append(MAJOR)
            if after < before:
                reasons.append(OLDER)
    return VersionStep(name, old, new, tuple(reasons))


def _by_service(content: str, found: list[tuple[int, str]]) -> dict[tuple, str]:
    """Each value, placed by the chain of less-indented keys above its position, such as its service."""
    keys = list(KEY_LINE.finditer(content))
    values, seen = {}, Counter()
    for at, value in found:
        column = at - content.rfind("\n", 0, at) - 1
        above = []
        for key in reversed(keys):
            if key.start() < at and len(key[1]) < column:
                above.append(key[2].strip(" '\""))
                column = len(key[1])
        place = tuple(above)
        values[place, seen[place]] = value
        seen[place] += 1
    return values


def _images(repo: Repo, path: str) -> dict[tuple, str]:
    if not (repo.root / path).is_file():
        return {}
    section = path.split("/")[2] if path.startswith("roles/") else "tasks"
    task = section in ("tasks", "handlers")
    if not task and (section not in ("files", "templates") or Path(path).suffix not in {*YAML, ".j2"}):
        return {}
    try:
        value = repo.load(path)
    except CannotRead:
        # A compose template can contain Jinja statements between YAML lines.
        content = re.sub(r"(?m)^[ \t]*#.*$", "", repo.text(path))
        found = list(IMAGE_LINE.finditer(content))
        # Without Jinja, switching to another YAML alias changes an image and no image line.
        alias = found and YAML_ALIAS.search(content) and not TEMPLATE.search(content)
        if task or alias or len(IMAGE_KEY.findall(content)) != len(found):
            raise
        images = _by_service(content, [(content.index("image", m.start()), m[2].strip()) for m in found])
        if found:  # Switching a YAML alias changes an image and no image line
            aliases = _by_service(content, [(m.start(), m[0]) for m in YAML_ALIAS.finditer(content)])
            for (place, number), alias in aliases.items():
                if not (len(place) == 3 and place[0] in NO_IMAGE_KEYS and place[2] == "services"):
                    images[place, number, ALIAS] = alias
        return images
    images = {}
    for place, item in mappings(value):
        if "image" in item:
            images[place] = _literal(item["image"])
        for module, settings in calls(item):
            if module not in ("docker_container", "community.docker.docker_container"):
                continue
            written = False
            for number, given in enumerate(settings):
                options = parse_kv(given) if isinstance(given, str) else given
                if isinstance(options, dict) and "image" in options:
                    written = True
                    if isinstance(given, str):  # The walk over every mapping finds the others
                        images[(*place, module, number)] = _literal(options["image"])
            # A whole container given as one variable holds an image that isn't written here.
            # Beside one that is, the variable can't replace it.
            for number, given in enumerate(settings):
                if not written and isinstance(given, str) and given.lstrip().startswith("{{"):
                    images[(*place, module, number, WHOLE)] = given
    return images


def _role_variables(roles, section):
    values, conflicts = {}, set()
    for role in roles:
        for settings in role.variables[section].values():
            conflicts.update(changed_keys(values, settings) & values.keys() & settings.keys())
            values.update(settings)
    return values, conflicts


def _shown(value: str, named: bool) -> str:
    """A value as the plan prints it, or <hidden> when it can hold a password. A variable that Novare only
    reaches through another one can sit beside an image, so only a version of it prints."""
    if value in ("", UNREADABLE):  # Neither one is from the repo
        return value
    reads_right = IMAGE_TEXT.fullmatch(value) if named else "." in value and VERSION.fullmatch(value)
    return value if reads_right else HIDDEN


def _image_variables(values, images):
    """The names that are versions, the others that a `_version` or `_tag` variable takes its value from, the
    database ones, the ones that hold a whole image, and the ones whose values a plan can print. One that's
    only reached through another variable can be a password that sits beside an image."""
    aliases = list(read_aliases(values))
    names = {name for name in values if name.endswith(SUFFIXES)}
    databases, whole_images = set(), {name for name in names if name.endswith("_image")}
    printable = set(names)
    for value in [*images.values(), *(_literal(values[name]) for name in whole_images)]:
        read = read_expressions(find_expressions(value))
        printable.update(read)
        refs = follow_aliases(read, aliases)
        names.update(refs)
        repository = _image(value)[0]
        repo_refs = follow_aliases(read_expressions(find_expressions(repository)), aliases)
        if DATABASES.search(repository) or any(
            DATABASES.search(_image(_literal(values.get(name)))[0]) for name in repo_refs
        ):
            databases.update(refs)
        while (alias := IMAGE_ALIAS.fullmatch(value)) and alias[1] not in whole_images:
            whole_images.add(alias[1])
            value = _literal(values.get(alias[1]))
            printable.update(read_expressions(find_expressions(value)))
    # `{{ other }}` alone is the same value under another name
    same = [
        (name, {alias[1]})
        for name, value in values.items()
        if (alias := IMAGE_ALIAS.fullmatch(_literal(value)))
    ]
    versions = {name for name in values if name.endswith(("_version", "_tag"))}
    # A lookup through `vars` or `hostvars` has the name in quotes or after a dot
    words = dict(word_aliases(values))
    by_name = [(name, words[name] if reads & {"vars", "hostvars"} else reads) for name, reads in aliases]
    # Kept apart from `names`, so a host with an image Novare can't follow still asks when these change
    behind = follow_aliases(versions, by_name) - names
    databases.update(follow_aliases({name for name in versions if DATABASES.search(name)}, by_name))
    return names, behind, databases, whole_images, follow_aliases(printable, same)


def _unfollowed(image: str, values: dict, overridden: set) -> bool:
    """Whether an image uses something Novare has no value for, so a change to it might not show."""
    todo, seen = [image], set()
    while todo:
        value = todo.pop()
        if isinstance(value, dict):
            todo += value.values()
        elif isinstance(value, list):
            todo += value
        elif isinstance(value, str):
            if "$" in value:  # Docker Compose or a shell fills it in
                return True
            try:
                used = {node.name for node in JINJA.parse(value).find_all(nodes.Name)}
            except TemplateSyntaxError:  # Such as a block that goes on below an `image:` line
                return True
            used = {
                name
                for name in used - seen - BUILT_IN
                # A merge can't change a fact, except the ones the repo writes to ansible_local or sets
                if name == "ansible_local" or name in overridden or not name.startswith("ansible_")
            }
            if used - values.keys():
                return True
            seen |= used
            todo += (values[name] for name in used)
    return False


def _image_steps(paths, old, new, unfollowed) -> Iterator[VersionStep]:
    changed = {
        (old[key], new[key])
        for key in old.keys() & new.keys()
        if key[0] in paths and (old[key] != new[key] or old[key] == UNREADABLE)
    }
    # An image that only moved within its role is no change, and neither is an empty one.
    gone, added = (
        Counter((key[0].split("/")[1], one[key]) for key in one.keys() - other.keys() if key[0] in paths)
        for one, other in ((old, new), (new, old))
    )
    changed.update((image, "") for _, image in gone - added)
    changed.update(("", image) for _, image in added - gone)
    for first, last in changed - {("", "")}:
        if (first or last).startswith("*"):  # A YAML alias, which no image's name can start with
            yield VersionStep(first or last, first, last, (ALIAS,))
            continue
        step = _step(_image(first or last)[0], first, last, image=True, removed=not last)
        # A tag says nothing about the rest of an image that Novare can't follow, such as its digest
        if last in unfollowed and UNKNOWN not in step.reasons:
            step = replace(step, reasons=(*step.reasons, UNKNOWN))
        yield step
    # Novare can't tell what these are now, though their text is the same
    for image in unfollowed - {last for _, last in changed}:
        name = _image(image)[0]
        reasons = (DATABASE, UNKNOWN) if DATABASES.search(name) else (UNKNOWN,)
        yield VersionStep(name, image, image, reasons)


def _address(requirement: dict, role: str) -> str:
    """Where a role is installed from, without a user name, password or token before the host."""
    return ADDRESS_USER.sub(r"\1", _literal(requirement.get("src") or role))


def _requirement_steps(old, new, roles) -> Iterator[VersionStep]:
    for role in roles & changed_keys(old, new):
        first, last = (
            (_literal(side[role].get("version")) or UNREADABLE) if role in side else "" for side in (old, new)
        )
        if first != last:
            yield _step(role, first, last)
        sources = [_address(side[role], role) for side in (old, new) if role in side]
        # Novare can't tell whether two unreadable ones are the same
        if len(sources) == 2 and (sources[0] != sources[1] or UNREADABLE in sources):
            database = DATABASES.search(" ".join((role, *sources)))
            reasons = (DATABASE, SOURCE) if database else (SOURCE,)
            shown = (re.sub(r"\?.*", "?...", source) for source in sources)  # A query can hold a token
            yield VersionStep(role, *shown, reasons)


class Versions:
    def __init__(self, before: Repo, after: Repo, old_roles: dict, new_roles: dict):
        self.repos = (before, after)
        self.roles = (old_roles, new_roles)
        self.images = cache(_images)

    def _read_images(self, repo, book, roles, errors):
        images = {}
        for path in [book, *(file for role in roles for file in role.files)]:
            try:
                images.update({(path, *place): value for place, value in self.images(repo, path).items()})
            except (AnsibleError, CannotRead):
                errors.add(f"{path} can't be read for version changes.")
        return images

    def steps(self, paths, host, book, used, errors, *, had_play) -> set[VersionStep]:
        values, images, unreadable = [], [], []
        default_conflicts, role_conflicts = set(), set()
        names, behind, databases, whole_images = set(), set(), set(), set()
        indirect = set()  # On either side, a version that's only reached through another variable
        overridden = set()  # What either side sets as it runs, so the values here may not be the real ones
        for repo, roles, role_names in zip(self.repos, self.roles, used, strict=True):
            own = [roles[name] for name in sorted(role_names & repo.own_roles)]
            defaults, ambiguous_defaults = _role_variables(own, "defaults")
            overrides, ambiguous_overrides = _role_variables(own, "vars")
            inventory, bad = inventory_variables(repo, repo.inventory.hosts.get(host))
            effective = defaults | inventory | overrides
            overridden.update(*(role.sets for role in own))
            image_values = self._read_images(repo, book, own, errors)
            # A whole container's variables aren't versions, and can hold passwords
            written = {key: value for key, value in image_values.items() if key[-1] != WHOLE}
            tracked, sources, database, whole, shown = _image_variables(effective, written)
            names.update(tracked)
            behind.update(sources)
            databases.update(database)
            whole_images.update(whole)
            indirect.update(tracked - shown | sources)
            values.append(effective)
            images.append(image_values)
            default_conflicts.update(ambiguous_defaults - inventory.keys() - overrides.keys())
            role_conflicts.update(ambiguous_overrides)
            unreadable.append(set(bad).union(*(role.unreadable_variables for role in own)))

        old_bad, new_bad = unreadable
        # An unreadable variables file counts if it changed, or if only one commit uses it for this host.
        for path in (old_bad ^ new_bad) | (paths & old_bad):
            errors.add(f"{path} can't be read for version changes.")
        compared = names | behind
        for name in compared & default_conflicts:
            errors.add(f"{name} has different defaults in the playbook's roles.")
        for name in compared & role_conflicts:
            errors.add(f"{name} has different values in the playbook's roles.")

        unfollowed = set()
        changed = changed_keys(*map(comparable_variables, values))
        # A name two roles disagree on can change in one of them and keep its value here
        hidden = (changed | default_conflicts | role_conflicts) - names
        # A change to anything else can't reach an image without showing in its text or in a version
        if hidden or not all(map(VALUE_FILES.match, paths)):
            # A name that's filled in as the task runs can hide any value
            hides_any = any(name == "_raw_params" or TEMPLATE.search(str(name)) for name in overridden)
            current = {
                name: value for name, value in values[1].items() if not (hides_any or name in overridden)
            }
            known = {name: value for name, value in current.items() if name in values[0]}
            old_images = set(images[0].values())
            unfollowed = {
                image
                for key, image in images[1].items()
                # An image that's new to the host had no earlier value to lose
                if key[-1] == WHOLE
                or _unfollowed(image, known if image in old_images else current, overridden)
            }

        # A role the host gains or loses brings or takes its images, though its own files didn't change.
        # A host that's new to the playbook had nothing here to lose.
        if had_play:
            paths = paths | {path for path, *_ in images[0].keys() ^ images[1].keys()}
        steps = set(_image_steps(paths, *images, unfollowed))
        for name in (compared & changed_keys(*values)) - default_conflicts - role_conflicts:
            first, last = (_literal(side[name]) if name in side else "" for side in values)
            # A boolean rewritten as text reads the same here, but a template can tell them apart.
            if first != last or first in (UNREADABLE, "True", "False"):
                step = _step(name, first, last, image=name in whole_images, database=name in databases)
                # Its reasons still come from the real values
                named = name not in indirect
                steps.add(replace(step, old=_shown(first, named), new=_shown(last, named)))
        if "requirements.yml" in paths:
            before, after = self.repos
            steps.update(_requirement_steps(before.requirements[0], after.requirements[0], used[0] | used[1]))
        return steps

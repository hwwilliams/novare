"""Finds version changes without filling in templates."""

import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from stat import S_ISREG

from ansible.errors import AnsibleError
from ansible.parsing.splitter import parse_kv

from novare.changes import (
    TEMPLATE,
    _aliases,
    _changed_keys,
    _expressions,
    _inventory_variables,
    _read_expressions,
    _through,
)
from novare.repo import CannotRead, Repo, _mode, mappings

MAJOR = "major version"
OLDER = "older version"
IMAGE = "another image"
DATABASE = "database"
REMOVED = "container removed"
UNKNOWN = "versions can't be compared"
VERSION_REASONS = {MAJOR, OLDER, IMAGE, DATABASE, REMOVED, UNKNOWN}

YAML = {"", ".yml", ".yaml", ".json"}
DATABASES = re.compile(r"postgres|pgvector|timescale|mariadb|mysql|mssql|mongo|redis|valkey", re.I)
VERSION = re.compile(r"v?(\d{1,18}(?:\.\d{1,18})*)(-[a-z][a-z0-9-]*)?")
IMAGE_LINE = re.compile(r"""^\s*(?:-\s*)?image\s*:\s*(['"]?)(.+?)\1\s*(?:\s+#.*)?$""", re.M)
IMAGE_KEY = re.compile(r"""(?<![\w-])(?:image|'image'|"image")\s*:""")
IMAGE_ALIAS = re.compile(r"{{\s*([^\W\d]\w*)\s*}}")
UNREADABLE = "<unreadable>"
SUFFIXES = ("_version", "_tag", "_image")


@dataclass(frozen=True, order=True)
class VersionStep:
    name: str
    old: str
    new: str
    reasons: tuple[str, ...]

    def __str__(self) -> str:
        why = f" ({', '.join(self.reasons)})" if self.reasons else ""
        return f"{self.name}: {self.old or '(none)'} -> {self.new or '(none)'}{why}"


def _image(value: str) -> tuple[str, str]:
    # Colons and slashes in Jinja expressions do not split an image name.
    plain = TEMPLATE.sub(lambda m: "x" * len(m[0]), value)
    end = plain.find("@")
    end = len(plain) if end < 0 else end
    colon = plain.rfind(":", plain.rfind("/", 0, end) + 1, end)
    name = value[: end if colon < 0 else colon]
    name = re.sub(r"^(?:(?:index\.)?docker\.io/)?(?:library/)?", "", name)
    return name, value[colon + 1 : end] if colon >= 0 else ""


def _literal(value) -> str:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value)
    return UNREADABLE


def _step(name: str, old: str, new: str, *, image=False, database=False, removed=False) -> VersionStep:
    reasons = []
    old_name, old_tag = _image(old) if image else (name, old)
    new_name, new_tag = _image(new) if image else (name, new)
    if database or any(DATABASES.search(value) for value in (name, old_name, new_name)):
        reasons.append(DATABASE)
    if removed:
        reasons.append(REMOVED)
    if (
        image
        and old
        and new
        and old_name != new_name
        and not any(TEMPLATE.search(value) or value == UNREADABLE for value in (old_name, new_name))
    ):
        reasons.append(IMAGE)
    if not removed:
        first, last = VERSION.fullmatch(old_tag), VERSION.fullmatch(new_tag)
        if (
            not last
            or (old and not first)
            or (first and first[2] != last[2])
            or (image and any(TEMPLATE.search(value) for value in (old_name, new_name)))
        ):
            reasons.append(UNKNOWN)
        elif first:
            before, after = (tuple(map(int, match[1].split("."))) for match in (first, last))
            size = max(2, len(before), len(after))
            before, after = (value + (0,) * (size - len(value)) for value in (before, after))
            major = 2 if before[0] == after[0] == 0 else 1
            if before[:major] != after[:major]:
                reasons.append(MAJOR)
            if after < before:
                reasons.append(OLDER)
    return VersionStep(name, old, new, tuple(reasons))


def _images(repo: Repo, path: str) -> dict[tuple, str]:
    if not S_ISREG(_mode(repo.root / path)):
        return {}
    section = path.split("/")[2] if path.startswith("roles/") else ""
    task = section in ("tasks", "handlers") or path.startswith("playbooks/")
    suffix = Path(path.removesuffix(".j2")).suffix
    if not task and (
        section not in ("files", "templates") or (suffix not in YAML and not path.endswith(".j2"))
    ):
        return {}
    try:
        value = repo.load(path)
    except CannotRead:
        if task:
            raise
        # A compose template can contain Jinja statements between YAML lines.
        content = re.sub(r"(?m)^[ \t]*#.*$", "", repo.text(path))
        found = list(IMAGE_LINE.finditer(content))
        if len(IMAGE_KEY.findall(content)) != len(found) or (found and not TEMPLATE.search(content)):
            raise
        return {(index,): match[2].strip() for index, match in enumerate(found)}
    images = {place: _literal(item["image"]) for place, item in mappings(value) if "image" in item}
    if task:
        try:
            for place, item in mappings(value):
                for key in ("docker_container", "community.docker.docker_container"):
                    args = item.get(key)
                    if isinstance(args, str) and "image" in (options := parse_kv(args)):
                        images[(*place, key)] = _literal(options["image"])
        except AnsibleError as err:
            raise CannotRead(path, "has unreadable container arguments") from err
    return images


def _role_variables(roles, section):
    values, conflicts = {}, set()
    for role in roles:
        for settings in role.variables[section].values():
            conflicts.update(_changed_keys(values, settings) & values.keys() & settings.keys())
            values.update(settings)
    return values, conflicts


def _image_variables(values, images):
    aliases = list(_aliases(values))
    names = {name for name in values if name.endswith(SUFFIXES)}
    databases, whole_images = set(), set()
    for value in [*images.values(), *(_literal(values[name]) for name in names if name.endswith("_image"))]:
        refs = _through(_read_expressions(_expressions(value)), aliases).names
        names.update(refs)
        repository = _image(value)[0]
        repo_refs = _through(_read_expressions(_expressions(repository)), aliases).names
        if DATABASES.search(repository) or any(
            DATABASES.search(_image(_literal(values.get(name)))[0]) for name in repo_refs
        ):
            databases.update(refs)
        while (alias := IMAGE_ALIAS.fullmatch(value)) and alias[1] not in whole_images:
            whole_images.add(alias[1])
            value = _literal(values.get(alias[1]))
    return names, databases, whole_images


def _image_steps(paths, old, new) -> Iterator[VersionStep]:
    collisions = set()
    for side in (old, new):
        repositories = {_image(value)[0] for value in side.values()}
        collisions.update(
            name for name, count in Counter(r.rsplit("/", 1)[-1] for r in repositories).items() if count > 1
        )

    def moved_key(key, value):
        return tuple(key[0].split("/")[:2]), value

    moves = Counter(moved_key(key, old[key]) for key in old.keys() - new.keys()) & Counter(
        moved_key(key, new[key]) for key in new.keys() - old.keys()
    )
    removed, added = moves.copy(), moves.copy()
    for key in old.keys() | new.keys():
        path = key[0]
        if path not in paths:
            continue
        first, last = old.get(key, ""), new.get(key, "")
        if first == last and first != UNREADABLE:
            continue
        counts = removed if not last else added
        move = moved_key(key, first or last)
        if (not first or not last) and counts[move]:
            counts[move] -= 1
            continue
        repository = _image(first or last)[0]
        name = repository.rsplit("/", 1)[-1]
        refs = _read_expressions(_expressions(repository)).names
        if len(refs) == 1:
            name = next(iter(refs))
        elif name in collisions:
            name = repository
        yield _step(name, first, last, image=True, removed=not last and path.startswith("roles/"))


def _requirement_steps(old, new, roles) -> Iterator[VersionStep]:
    for role in roles & _changed_keys(old, new):
        first, last = (
            (_literal(side[role].get("version")) or UNREADABLE) if role in side else "" for side in (old, new)
        )
        if first != last:
            yield _step(role, first, last)


class Versions:
    def __init__(self, before: Repo, after: Repo, old_roles: dict, new_roles: dict):
        self.repos = (before, after)
        self.roles = (old_roles, new_roles)
        self.images = cache(_images)
        self.inventory = cache(lambda repo: repo.read_inventory(allow_empty=True))
        self.inventory_variables = cache(
            lambda repo, host: _inventory_variables(repo, self.inventory(repo).hosts.get(host))
        )

    def _read_images(self, repo, book, roles, errors):
        images = {}
        for path in [book, *(file for role in roles for file in role.files)]:
            try:
                images.update({(path, *place): value for place, value in self.images(repo, path).items()})
            except CannotRead as err:
                errors.add(f"{err.path} can't be read for version changes.")
        return images

    def steps(self, paths, host, book, used, errors) -> set[VersionStep]:
        values, images, unreadable = [], [], []
        default_conflicts, role_conflicts = set(), set()
        names, databases, whole_images = set(), set(), set()
        for repo, roles, role_names in zip(self.repos, self.roles, used, strict=True):
            own = [roles[name] for name in sorted(role_names & repo.own_roles)]
            defaults, ambiguous_defaults = _role_variables(own, "defaults")
            overrides, ambiguous_overrides = _role_variables(own, "vars")
            inventory, bad = self.inventory_variables(repo, host)
            effective = defaults | inventory | overrides
            image_values = self._read_images(repo, book, own, errors)
            tracked, database, whole = _image_variables(effective, image_values)
            names.update(tracked)
            databases.update(database)
            whole_images.update(whole)
            values.append(effective)
            images.append(image_values)
            default_conflicts.update(ambiguous_defaults - inventory.keys() - overrides.keys())
            role_conflicts.update(ambiguous_overrides)
            unreadable.append(set(bad).union(*(role.unreadable_variables for role in own)))

        old_bad, new_bad = unreadable
        for path in (old_bad ^ new_bad) | (paths & (old_bad | new_bad)):
            errors.add(f"{path} can't be read for version changes.")
        for name in names & default_conflicts:
            errors.add(f"{name} has different defaults in the playbook's roles.")
        for name in names & role_conflicts:
            errors.add(f"{name} has different values in the playbook's roles.")

        steps = set(_image_steps(paths, *images))
        for name in (names & _changed_keys(*values)) - default_conflicts - role_conflicts:
            first, last = (_literal(side[name]) if name in side else "" for side in values)
            if first != last or first == UNREADABLE:
                steps.add(
                    _step(
                        name,
                        first,
                        last,
                        image=name.endswith("_image") or name in whole_images,
                        database=name in databases,
                    )
                )
        if "requirements.yml" in paths:
            before, after = self.repos
            steps.update(_requirement_steps(before.requirements[0], after.requirements[0], used[0] | used[1]))
        return steps

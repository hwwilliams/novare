"""Finds version changes without filling in templates."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from novare.changes import TEMPLATE, YAML, _changed_keys, _read_expressions, _role_extra, _source, _vars
from novare.repo import CannotRead, Repo, mappings

MAJOR = "major version"
OLDER = "older version"
IMAGE = "another image"
DATABASE = "database"
REMOVED = "container removed"
UNKNOWN = "versions can't be compared"
VERSION_REASONS = {MAJOR, OLDER, IMAGE, DATABASE, REMOVED, UNKNOWN}

DATABASES = re.compile(r"postgres|pgvector|timescale|mariadb|mysql|mssql|mongo|redis|valkey", re.I)
VERSION = re.compile(r"v?(\d{1,18}(?:\.\d{1,18})*)(-[a-z][a-z0-9-]*)?")
IMAGE_LINE = re.compile(r"""^\s*(?:-\s*)?image\s*:\s*(['"]?)(.+?)\1\s*(?:\s+#.*)?$""", re.M)
SUFFIXES = ("_version", "_tag", "_image")


@dataclass(frozen=True, order=True)
class VersionStep:
    name: str
    old: str
    new: str
    reasons: tuple[str, ...]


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
    return "<unreadable>"


def _step(name: str, old: str, new: str, *, image=False, database=False, removed=False) -> VersionStep:
    reasons = []
    old_name, old_tag = _image(old) if image else (name, old)
    new_name, new_tag = _image(new) if image else (name, new)
    if database or any(DATABASES.search(value) for value in (name, old_name, new_name)):
        reasons.append(DATABASE)
    if removed:
        reasons.append(REMOVED)
    elif (
        image
        and old
        and new
        and old_name != new_name
        and not any(TEMPLATE.search(value) or value == "<unreadable>" for value in (old_name, new_name))
    ):
        reasons.append(IMAGE)
    else:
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


def _variables(old: dict, new: dict, databases: set[str]) -> Iterator[VersionStep]:
    for name in _changed_keys(old, new):
        if not name.endswith(SUFFIXES):
            continue
        first, last = (_literal(side[name]) if name in side else "" for side in (old, new))
        yield _step(name, first, last, image=name.endswith("_image"), database=name in databases)


def _images(repo: Repo, path: str) -> dict[tuple, str]:
    if not (repo.root / path).is_file():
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
        content = repo.text(path)
        found = list(IMAGE_LINE.finditer(content))
        if re.search(r"\bimage\s*:", content) and (not found or not TEMPLATE.search(content)):
            raise
        return {(index,): match[2].strip() for index, match in enumerate(found)}
    return {place: _literal(item["image"]) for place, item in mappings(value) if "image" in item}


class Versions:
    def __init__(self, before: Repo, after: Repo):
        self.before, self.after = before, after
        self.images = cache(_images)
        self.sources = cache(_source)
        self.inventory = cache(lambda repo: repo.read_inventory(allow_empty=True))
        self.variables = cache(_vars)
        self.role_files = cache(self._role_files)
        self.role_images = cache(self._role_images)

    def _role_files(self, repo: Repo, role: str) -> list[str]:
        folder = repo.root / "roles" / role
        return [
            file.relative_to(repo.root).as_posix()
            for file in sorted(folder.rglob("*"))
            if file.is_file() and not _role_extra(list(file.relative_to(folder).parts))
        ]

    def _role_images(self, repo: Repo, role: str) -> dict[tuple, str]:
        return {
            (path, *place): image
            for path in self.role_files(repo, role)
            for place, image in self.images(repo, path).items()
        }

    def steps(self, paths: set[str], host: str, roles: set[str], errors: set[str]) -> set[VersionStep]:
        steps, databases = set(), set()
        try:
            steps, databases = self.image_steps(paths, roles)
        except CannotRead as err:
            errors.add(f"{err.path} can't be read for version changes.")
        for path in sorted(paths):
            try:
                self.file_steps(path, host, roles, databases, steps)
            except CannotRead as err:
                errors.add(f"{err.path} can't be read for version changes.")
        return steps

    def image_steps(self, paths: set[str], roles: set[str]) -> tuple[set[VersionStep], set[str]]:
        before, after = self.before, self.after
        old_images, new_images = (
            {key: image for role in roles for key, image in self.role_images(repo, role).items()}
            for repo in (before, after)
        )
        for path in paths:
            if path.startswith("playbooks/"):
                old_images.update({(path, *key): value for key, value in self.images(before, path).items()})
                new_images.update({(path, *key): value for key, value in self.images(after, path).items()})
        image_vars = [
            value
            for repo in (before, after)
            for role in sorted(roles)
            for path in self.role_files(repo, role)
            if path.split("/")[2] in ("defaults", "vars")
            for key, value in self.variables(repo, path).items()
            if key.endswith("_image") and isinstance(value, str)
        ]
        databases = {
            name
            for image in (*old_images.values(), *new_images.values(), *image_vars)
            if DATABASES.search(_image(image)[0])
            for name in _read_expressions(match[0] for match in TEMPLATE.finditer(image)).names
        }
        steps = set()
        for key in old_images.keys() | new_images.keys():
            path, *_ = key
            if path not in paths:
                continue
            first, last = old_images.get(key, ""), new_images.get(key, "")
            if first == last and first != "<unreadable>":
                continue
            role = path.split("/")[:2]
            if (not last and _elsewhere(first, role, new_images)) or (
                not first and _elsewhere(last, role, old_images)
            ):
                continue
            name = _image(first or last)[0].rsplit("/", 1)[-1]
            names = _read_expressions(match[0] for match in TEMPLATE.finditer(name)).names
            if len(names) == 1:
                name = next(iter(names))
            steps.add(_step(name, first, last, image=True, removed=not last and path.startswith("roles/")))
        return steps, databases

    def file_steps(
        self, path: str, host: str, roles: set[str], databases: set[str], steps: set[VersionStep]
    ) -> None:
        before, after = self.before, self.after
        if path == "requirements.yml":
            old, new = before.requirements[0], after.requirements[0]
            for role in roles & (old.keys() | new.keys()):
                first, last = (_literal(side[role]["version"]) if role in side else "" for side in (old, new))
                if first != last:
                    steps.add(_step(role, first, last))
        elif path.startswith("inventory/") and Path(path).suffix in YAML:
            if path.startswith(("inventory/group_vars/", "inventory/host_vars/")):
                steps.update(_variables(self.variables(before, path), self.variables(after, path), databases))
            else:
                (old, groups), (new, new_groups) = (self.sources(repo, path) for repo in (before, after))
                steps.update(_variables(old.get(host, ({},))[0], new.get(host, ({},))[0], databases))
                memberships = {
                    group.name
                    for repo in (before, after)
                    if (member := self.inventory(repo).hosts.get(host))
                    for group in member.get_groups()
                }
                for group in memberships & (groups.keys() | new_groups.keys()):
                    steps.update(
                        _variables(groups.get(group, ({},))[0], new_groups.get(group, ({},))[0], databases)
                    )
        elif (
            path.startswith("roles/")
            and path.split("/")[1] in roles
            and path.split("/")[2] in ("defaults", "vars")
        ):
            steps.update(_variables(self.variables(before, path), self.variables(after, path), databases))


def _elsewhere(image: str, role: list[str], images: dict) -> bool:
    return any(value == image and key[0].split("/")[:2] == role for key, value in images.items())

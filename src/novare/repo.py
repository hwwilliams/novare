"""Reads an Ansible repo that follows docs/layout.md. It only reads files, and never connects to a host."""

import os
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Any

from ansible.errors import AnsibleError
from ansible.inventory.manager import IGNORED, InventoryManager, split_host_pattern
from ansible.parsing.dataloader import DataLoader
from ansible.parsing.vault import EncryptedString, is_encrypted
from ansible.playbook.role.requirement import RoleRequirement
from ansible.utils.display import Display

PLAY_LISTS = {"roles": (str, dict), "pre_tasks": (dict,), "post_tasks": (dict,)}


class CannotRead(Exception):
    """A file or folder that's missing or that Ansible can't read."""

    def __init__(self, path: str | Path, reason: str, encrypted: bool = False):
        super().__init__(f"{path} {reason}")
        self.path, self.encrypted = str(path), encrypted


@dataclass(frozen=True)
class Playbook:
    path: str  # from the top of the repo, such as playbooks/dns.yml
    plays: list[dict[str, Any]]


class _Loader(DataLoader):
    def __init__(self, root: Path):
        super().__init__()
        self.root = root
        self.io_error: OSError | None = None

    def path_dwim(self, given: str) -> str:
        # DataLoader normally expands environment variables in file names.
        path = (self.root / given).resolve()
        if not path.is_relative_to(self.root):
            raise CannotRead(given, "points outside the repo")
        return str(path)

    def get_text_file_contents(self, file_name: str, encoding: str | None = None) -> str:
        try:
            data = Path(self.path_dwim(file_name)).read_bytes()
            if is_encrypted(data):
                raise CannotRead(file_name, "is encrypted", encrypted=True)
            return data.decode(encoding or "utf-8")
        except OSError as err:
            # Ansible's inventory parser can turn this into a warning.
            self.io_error = err
            raise
        except UnicodeError as err:
            raise CannotRead(file_name, f"can't be read ({_reason(err)})") from err


class Repo:
    def __init__(self, root: Path):
        if not S_ISDIR(_mode(root)):
            raise CannotRead(root, "isn't a folder")
        self.root = root.resolve()
        self._loader = _Loader(self.root)

    def load(self, path: str) -> Any:
        """A YAML file's content. Encrypted values stay encrypted."""
        if not S_ISREG(_mode(self.root / path)):
            raise CannotRead(path, "doesn't exist")
        try:
            # Trusting it only marks which values are templates, and nothing here fills one in
            return self._loader.load_from_file(str(self.root / path), trusted_as_template=True)
        except AnsibleError as err:
            raise CannotRead(path, f"can't be read: {_reason(err)}") from err
        except CannotRead as err:
            raise CannotRead(path, str(err).removeprefix(f"{err.path} "), err.encrypted) from err

    def text(self, path: str) -> str:
        return self._loader.get_text_file_contents(path)

    def variable_files(self, kind: str, name: str) -> list[str]:
        folder = self.root / "inventory" / kind
        # Only literal file names beneath the variables folder can name an owner.
        if name in (".", "..") or "/" in name or "\0" in name:
            return []
        files = self._loader.find_vars_files(str(folder), name)
        return [Path(path).relative_to(self.root).as_posix() for path in files]

    def playbook_paths(self) -> list[str]:
        return [f"playbooks/{p.name}" for p in self._entries("playbooks") if _is_yaml(p)]

    def playbook(self, path: str) -> Playbook:
        plays = self.load(path)
        if _has_encrypted(plays):
            raise CannotRead(path, "holds an encrypted value, which belongs in the inventory")
        if not _is_list_of(dict, plays):
            raise CannotRead(path, "isn't a list of plays")
        if not plays:
            raise CannotRead(path, "has no plays")
        for play in plays:
            for key, kinds in PLAY_LISTS.items():
                if not _is_list_of(kinds, play.get(key) or []):
                    raise CannotRead(path, f"has a play whose `{key}` isn't a list Ansible can use")
            hosts = play.get("hosts") or []
            if not _is_list_of(str, hosts if isinstance(hosts, list) else [hosts]):
                raise CannotRead(path, "has a play whose `hosts` isn't a name or a list of names")
        return Playbook(path, plays)

    def ignored_in_playbooks(self) -> list[str]:
        """What looks like a playbook in playbooks/, but isn't a file with a name Novare reads."""
        read = self.playbook_paths()
        return [
            f"playbooks/{p.name}"
            for p in self._entries("playbooks", hidden=True)
            if not S_ISDIR(_mode(p)) and f"playbooks/{p.name}" not in read and _looks_like_playbook(p)
        ]

    def folders_in_playbooks(self) -> list[str]:
        return [f"playbooks/{p.name}" for p in self._entries("playbooks", hidden=True) if S_ISDIR(_mode(p))]

    def hosts(self, pattern: str | list[str]) -> set[str]:
        """The hosts a play targets, worked out by Ansible itself."""
        return {host.name for host in self.inventory.get_hosts(pattern)}

    def unknown_groups(self, pattern: str | list[str]) -> list[str]:
        """The parts of a play's `hosts` that aren't the name of a group."""
        return [
            part for part in split_host_pattern(pattern) if part.lstrip("!&") not in self.inventory.groups
        ]

    def hosts_named_like_groups(self, pattern: str | list[str]) -> list[str]:
        """The parts of a play's `hosts` that name a host as well as a group. Ansible picks the host."""
        return [part for part in split_host_pattern(pattern) if part in self.inventory.hosts]

    @cached_property
    def inventory(self) -> InventoryManager:
        if not self._entries("inventory"):
            raise CannotRead("inventory/", "doesn't exist or is empty")
        return self.read_inventory()

    @cached_property
    def inventory_sources(self) -> list[str]:
        folder = Path(self._loader.path_dwim("inventory"))
        files = sorted(file.relative_to(folder).parts for file in _paths(folder) if S_ISREG(_mode(file)))
        return [
            Path("inventory", *parts).as_posix()
            for parts in files
            if not any(IGNORED.search(os.fsencode(part)) for part in parts)
        ]

    def read_inventory(self, path: str | None = None, *, allow_empty: bool = False) -> InventoryManager:
        """Read YAML sources without looking up files based on host or group names."""
        self._check_inventory_links()
        inventory = InventoryManager(self._loader, parse=False)
        sources = [path] if path else self.inventory_sources
        where = path or "inventory/"
        try:
            with _kept_warnings() as warnings:
                parsed = [inventory.parse_source(self._loader.path_dwim(source)) for source in sources]
                inventory.reconcile_inventory()
        except AnsibleError as err:
            raise CannotRead(where, f"can't be read: {_reason(err)}") from err
        finally:
            if self._loader.io_error is not None:
                error, self._loader.io_error = self._loader.io_error, None
                raise error from None
        if not any(parsed) and (sources or not allow_empty):
            raise CannotRead(where, "has no readable inventory source")
        # Ansible only warns about a part it leaves out, such as a misspelled `hosts`
        skipped = [warning for warning in warnings if warning.startswith("Skipping")]
        if skipped:
            raise CannotRead(where, f"has a part that Ansible leaves out: {skipped[0]}")
        return inventory

    @cached_property
    def roles(self) -> set[str]:
        """The repo's own roles, and the ones requirements.yml installs."""
        return self.own_roles | self.requirements[0].keys()

    @cached_property
    def own_roles(self) -> set[str]:
        return {p.name for p in self._entries("roles") if S_ISDIR(_mode(p))}

    @cached_property
    def requirements(self) -> tuple[dict[str, dict], list]:
        """The roles in requirements.yml by name, and its collections."""
        if not S_ISREG(_mode(self.root / "requirements.yml")):
            return {}, []
        content = self.load("requirements.yml") or {}
        # An older form of the file is a plain list of roles
        listed = content.get("roles") or [] if isinstance(content, dict) else content
        if not _is_list_of((str, dict), listed):
            raise CannotRead("requirements.yml", "doesn't hold a list of roles")
        try:
            roles = [RoleRequirement.role_yaml_parse(e.copy() if isinstance(e, dict) else e) for e in listed]
            names = [role["name"] for role in roles]
            if len(set(names)) < len(names):
                raise CannotRead("requirements.yml", "lists the same role twice")
            collections = content.get("collections") or [] if isinstance(content, dict) else []
            return {role["name"]: role for role in roles}, collections
        except (AnsibleError, KeyError, TypeError, AttributeError) as err:
            raise CannotRead("requirements.yml", f"has a role that can't be read: {_reason(err)}") from err

    def _check_inventory_links(self) -> None:
        """Ansible reads everything in here, so a link could take it out of the repo or round in circles."""
        folder = self.root / "inventory"
        if not _mode(folder):
            return
        for path in [folder, *_paths(folder)]:
            name = str(path.relative_to(self.root))
            mode = _mode(path)
            if path.is_symlink() and S_ISDIR(mode):
                raise CannotRead(name, "is a link to a folder, which Novare doesn't follow")
            if not (S_ISDIR(mode) or S_ISREG(mode)):
                raise CannotRead(name, "isn't a file or a folder")
            self._loader.path_dwim(name)

    def _entries(self, folder: str, hidden: bool = False) -> list[Path]:
        path = self.root / folder
        try:
            found = sorted(path.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            found = []
        return [p for p in found if hidden or not p.name.startswith(".")]


@contextmanager
def _kept_warnings() -> Iterator[list[str]]:
    """Collects Ansible's warnings instead of printing them."""
    display, kept = Display(), []
    display.warning = lambda msg, *args, **kwargs: kept.append(msg)
    try:
        yield kept
    finally:
        del display.warning  # the class's own method is back


def mappings(value: Any, path: tuple = ()) -> Iterator[tuple[tuple, dict]]:
    """Mappings with their place in the file, using a list item's name when available."""
    if isinstance(value, dict):
        yield path, value
        for key, item in value.items():
            yield from mappings(item, (*path, key))
    elif isinstance(value, list):
        counts = Counter()
        for index, item in enumerate(value):
            name = item.get("name") if isinstance(item, dict) else None
            if isinstance(name, str):
                yield from mappings(item, (*path, (name, counts[name])))
                counts[name] += 1
            else:
                yield from mappings(item, (*path, index))


def _is_list_of(kind: type | tuple[type, ...], value: Any) -> bool:
    """Whether it's a list of these. A mapping in it has to have text for its keys, as Ansible's own do."""
    return isinstance(value, list) and all(
        isinstance(item, kind) and (not isinstance(item, dict) or all(isinstance(key, str) for key in item))
        for item in value
    )


def _has_encrypted(value: Any) -> bool:
    if isinstance(value, dict):
        value = list(value.values())
    return any(map(_has_encrypted, value)) if isinstance(value, list) else isinstance(value, EncryptedString)


def _mode(path: Path) -> int:
    try:
        return path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return 0


def _paths(folder: Path) -> Iterator[Path]:
    def unreadable(error: OSError) -> None:
        raise error

    if S_ISDIR(_mode(folder)):
        for at, dirs, files in folder.walk(on_error=unreadable):
            yield from (at / name for name in dirs + files)


def _is_yaml(path: Path) -> bool:
    return path.suffix in (".yml", ".yaml") and S_ISREG(_mode(path))


def _looks_like_playbook(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix in (".yml", ".yaml", ".json") or (not suffix and not path.name.startswith("."))


def _reason(err: Exception) -> str:
    """The first line of an error, because Ansible adds the lines around the mistake."""
    return (str(err).strip() or type(err).__name__).splitlines()[0]

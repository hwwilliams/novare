"""Reads an Ansible repo that follows docs/layout.md. It only reads files, and never connects to a host."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from ansible.errors import AnsibleError
from ansible.inventory.manager import InventoryManager, split_host_pattern
from ansible.parsing.dataloader import DataLoader
from ansible.parsing.vault import EncryptedString
from ansible.playbook.role.requirement import RoleRequirement
from ansible.utils.display import Display

PLAY_LISTS = {"roles": (str, dict), "pre_tasks": (dict,), "post_tasks": (dict,)}


class CannotRead(Exception):
    """A file or folder that's missing or that Ansible can't read."""

    def __init__(self, path: str | Path, reason: str):
        super().__init__(f"{path} {reason}")
        self.path = str(path)


@dataclass(frozen=True)
class Playbook:
    path: str  # from the top of the repo, such as playbooks/dns.yml
    plays: list[dict[str, Any]]


class Repo:
    def __init__(self, root: Path):
        if not root.is_dir():
            raise CannotRead(root, "isn't a folder")
        self.root = root.resolve()
        self._loader = DataLoader()

    def load(self, path: str) -> Any:
        """A YAML file's content. Encrypted values stay encrypted."""
        if not (self.root / path).is_file():
            raise CannotRead(path, "doesn't exist")
        self._stay_inside(self.root / path)
        try:
            return self._loader.load_from_file(str(self.root / path))
        except AnsibleError as err:
            raise CannotRead(path, f"can't be read: {_reason(err)}") from err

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
            if not p.is_dir() and f"playbooks/{p.name}" not in read and _looks_like_playbook(p)
        ]

    def folders_in_playbooks(self) -> list[str]:
        return [f"playbooks/{p.name}" for p in self._entries("playbooks", hidden=True) if p.is_dir()]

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
        self._check_inventory_links()
        try:
            with _kept_warnings() as warnings:
                inventory = InventoryManager(self._loader, sources=[str(self.root / "inventory")])
        except AnsibleError as err:
            raise CannotRead("inventory/", f"can't be read: {_reason(err)}") from err
        # Ansible only warns about a part it leaves out, such as a misspelled `hosts`
        skipped = [warning for warning in warnings if warning.startswith("Skipping")]
        if skipped:
            raise CannotRead("inventory/", f"has a part that Ansible leaves out: {skipped[0]}")
        return inventory

    @cached_property
    def roles(self) -> set[str]:
        """The repo's own roles, and the ones requirements.yml installs."""
        own = {p.name for p in self._entries("roles") if p.is_dir()}
        if not (self.root / "requirements.yml").is_file():
            return own
        content = self.load("requirements.yml") or {}
        # An older form of the file is a plain list of roles
        listed = content.get("roles") or [] if isinstance(content, dict) else content
        if not _is_list_of((str, dict), listed):
            raise CannotRead("requirements.yml", "doesn't hold a list of roles")
        try:
            return own | {RoleRequirement.role_yaml_parse(entry)["name"] for entry in listed}
        except (AnsibleError, KeyError, TypeError, AttributeError) as err:
            raise CannotRead("requirements.yml", f"has a role that can't be read: {_reason(err)}") from err

    def _check_inventory_links(self) -> None:
        """Ansible reads everything in here, so a link could take it out of the repo or round in circles."""
        folder = self.root / "inventory"
        for path in [folder, *(at / name for at, dirs, files in folder.walk() for name in dirs + files)]:
            name = str(path.relative_to(self.root))
            if path.is_symlink() and path.is_dir():
                raise CannotRead(name, "is a link to a folder, which Novare doesn't follow")
            if not path.is_dir() and not path.is_file():
                raise CannotRead(name, "isn't a file or a folder")
            self._stay_inside(path)

    def _stay_inside(self, path: Path) -> None:
        if not path.resolve().is_relative_to(self.root):
            raise CannotRead(path.relative_to(self.root), "is a link to something outside the repo")

    def _entries(self, folder: str, hidden: bool = False) -> list[Path]:
        path = self.root / folder
        try:
            found = sorted(path.iterdir()) if path.is_dir() else []
        except OSError as err:
            raise CannotRead(f"{folder}/", f"can't be read: {err.strerror}") from err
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


def _is_yaml(path: Path) -> bool:
    return path.is_file() and path.suffix in (".yml", ".yaml")


def _looks_like_playbook(path: Path) -> bool:
    suffix = path.suffix.lower()
    return suffix in (".yml", ".yaml", ".json") or (not suffix and not path.name.startswith("."))


def _reason(err: Exception) -> str:
    """The first line of an error, because Ansible adds the lines around the mistake."""
    return (str(err).strip() or type(err).__name__).splitlines()[0]

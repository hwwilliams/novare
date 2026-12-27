"""Reads an Ansible repo that follows docs/layout.md. It only reads files, and never connects to a host."""

from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from ansible import constants
from ansible.errors import AnsibleError
from ansible.inventory.manager import InventoryManager, split_host_pattern
from ansible.parsing.dataloader import DataLoader
from ansible.playbook.role.requirement import RoleRequirement

# An inventory in another format can be a script, which Ansible would run in order to read it
constants.INVENTORY_ENABLED = ["yaml"]
constants.INVENTORY_ANY_UNPARSED_IS_FAILED = True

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
        try:
            return self._loader.load_from_file(str(self.root / path))
        except AnsibleError as err:
            raise CannotRead(path, f"can't be read: {_reason(err)}") from err

    def playbook_paths(self) -> list[str]:
        return [f"playbooks/{p.name}" for p in self._entries("playbooks") if _is_yaml(p)]

    def playbook(self, path: str) -> Playbook:
        plays = self.load(path)
        if not isinstance(plays, list) or not all(isinstance(play, dict) for play in plays):
            raise CannotRead(path, "isn't a list of plays")
        for play in plays:
            for key, kinds in PLAY_LISTS.items():
                entries = play.get(key) or []
                if not isinstance(entries, list) or not all(isinstance(entry, kinds) for entry in entries):
                    raise CannotRead(path, f"has a play whose `{key}` isn't a list Ansible can use")
        return Playbook(path, plays)

    def folders_in_playbooks(self) -> list[str]:
        return [f"playbooks/{p.name}" for p in self._entries("playbooks") if p.is_dir()]

    def hosts(self, pattern: str | list[str]) -> set[str]:
        """The hosts a play targets, worked out by Ansible itself."""
        return {host.name for host in self.inventory.get_hosts(pattern)}

    def unknown_groups(self, pattern: str | list[str]) -> list[str]:
        """The parts of a play's `hosts` that aren't the name of a group."""
        # Ansible splits a text at commas when it has any, and otherwise at colons
        parts = [part for item in split_host_pattern(pattern) for part in split_host_pattern(item)]
        return [part for part in parts if part.lstrip("!&") not in self.inventory.groups]

    @cached_property
    def inventory(self) -> InventoryManager:
        if not self._entries("inventory"):
            raise CannotRead("inventory/", "doesn't exist or is empty")
        try:
            return InventoryManager(self._loader, sources=[str(self.root / "inventory")])
        except AnsibleError as err:
            raise CannotRead("inventory/", f"can't be read: {_reason(err)}") from err

    @cached_property
    def roles(self) -> set[str]:
        """The repo's own roles, and the ones requirements.yml installs."""
        own = {p.name for p in self._entries("roles") if p.is_dir()}
        if not (self.root / "requirements.yml").is_file():
            return own
        content = self.load("requirements.yml") or {}
        # An older form of the file is a plain list of roles
        listed = content if isinstance(content, list) else content.get("roles") or []
        try:
            return own | {RoleRequirement.role_yaml_parse(entry)["name"] for entry in listed}
        except (AnsibleError, KeyError, TypeError, AttributeError) as err:
            raise CannotRead("requirements.yml", f"has a role that can't be read: {_reason(err)}") from err

    def _entries(self, folder: str) -> list[Path]:
        path = self.root / folder
        return sorted(p for p in path.iterdir() if not p.name.startswith(".")) if path.is_dir() else []


def _is_yaml(path: Path) -> bool:
    return path.is_file() and path.suffix in (".yml", ".yaml")


def _reason(err: Exception) -> str:
    """The first line of an error, because Ansible adds the lines around the mistake."""
    return (str(err).strip() or type(err).__name__).splitlines()[0]

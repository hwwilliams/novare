"""Reads an Ansible repo that follows docs/layout.md. It only reads files, and never connects to a host."""

import os
from collections import Counter
from collections.abc import Iterator
from functools import cached_property
from pathlib import Path
from typing import Any

from ansible.errors import AnsibleError
from ansible.inventory.manager import IGNORED, InventoryManager
from ansible.parsing.dataloader import DataLoader
from ansible.parsing.vault import EncryptedString, is_encrypted
from ansible.playbook.role.requirement import RoleRequirement
from ansible.template import trust_as_template
from ansible.utils.display import Display

from novare import NovareError

PLAY_LISTS = {"roles": (str, dict), "pre_tasks": (dict,), "post_tasks": (dict,)}


class CannotRead(NovareError):
    """A file or folder that's missing or that Ansible can't read."""

    def __init__(self, path: str | Path, reason: str, encrypted: bool = False):
        super().__init__(f"{path} {reason}")
        self.path, self.encrypted = str(path), encrypted


class _Loader(DataLoader):
    """Keeps an error from the disk, which Ansible's inventory parser would report as its own."""

    disk_error: OSError | None = None

    def get_text_file_contents(self, file_name: str, encoding: str | None = None) -> str:
        try:
            return super().get_text_file_contents(file_name, encoding)
        except AnsibleError as err:
            if isinstance(err.__cause__, OSError):
                self.disk_error = err.__cause__
            raise


class Repo:
    def __init__(self, root: Path):
        if not root.is_dir():
            raise CannotRead(root, "isn't a folder")
        self.root = root.resolve()
        self._loader = _Loader()
        self._loaded: dict[str, Any] = {}
        # Inventory settings whose names aren't text: kind, owner and name
        self.unnamed: dict[tuple[str, str, Any], None] = {}

    def load(self, path: str) -> Any:
        """A YAML file's content, which callers share and must not change. Encrypted values stay encrypted."""
        if path not in self._loaded:
            # Trusting it only marks which values are templates, and nothing here fills one in
            text = trust_as_template(self.text(path))
            try:
                self._loaded[path] = self._loader.load(text, str(self.root / path))
            except AnsibleError as err:
                raise CannotRead(path, f"can't be read: {_reason(err)}") from err
        return self._loaded[path]

    def text(self, path: str) -> str:
        file = self.root / path
        if not file.is_file():
            raise CannotRead(path, "doesn't exist")
        self._stay_inside(path)
        data = file.read_bytes()
        if is_encrypted(data):
            raise CannotRead(path, "is encrypted", encrypted=True)
        try:
            return data.decode()
        except UnicodeError as err:
            raise CannotRead(path, f"can't be read ({_reason(err)})") from err

    def variable_files(self, kind: str, name: str) -> list[str]:
        folder = self.root / "inventory" / kind
        # Only literal file names beneath the variables folder can name an owner. `check` refuses the
        # rest, but a plan also reads the older commit, which it doesn't check.
        if name in (".", "..") or "/" in name or "\0" in name:
            return []
        files = self._loader.find_vars_files(str(folder), name)
        return [Path(path).relative_to(self.root).as_posix() for path in files]

    def playbook_paths(self) -> list[str]:
        found = self._entries("playbooks")
        return [f"playbooks/{p.name}" for p in found if p.suffix in (".yml", ".yaml") and p.is_file()]

    def plays(self, path: str) -> list[dict[str, Any]]:
        plays = self.load(path)
        if has_encrypted(plays):
            raise CannotRead(path, "holds an encrypted value, which belongs in the inventory")
        if not is_list_of(dict, plays):
            raise CannotRead(path, "isn't a list of plays")
        if not plays:
            raise CannotRead(path, "has no plays")
        for play in plays:
            for key, kinds in PLAY_LISTS.items():
                if not is_list_of(kinds, play.get(key) or []):
                    raise CannotRead(path, f"has a play whose `{key}` isn't a list Ansible can use")
            hosts = play.get("hosts") or []
            if not is_list_of(str, hosts if isinstance(hosts, list) else [hosts]):
                raise CannotRead(path, "has a play whose `hosts` isn't a name or a list of names")
        return plays

    def missed_in_playbooks(self) -> list[str]:
        """What's in playbooks/ that could hold a playbook, but that Novare doesn't read."""
        read = self.playbook_paths()
        return [
            path
            for p in self._entries("playbooks", hidden=True)
            if (path := f"playbooks/{p.name}") not in read
            and (p.is_dir() or "." not in p.name or p.suffix.lower() in (".yml", ".yaml", ".json"))
        ]

    @cached_property
    def inventory(self) -> InventoryManager:
        return self.read_inventory()

    @cached_property
    def inventory_sources(self) -> list[str]:
        files = sorted(p.relative_to(self.root) for p in paths_below(self.root / "inventory") if p.is_file())
        return [str(f) for f in files if not any(IGNORED.search(os.fsencode(part)) for part in f.parts)]

    def read_inventory(self, path: str | None = None) -> InventoryManager:
        """Read YAML sources without looking up files based on host or group names."""
        self._check_inventory_files()
        inventory = InventoryManager(self._loader, parse=False)
        where = path or "inventory/"
        sources = [path] if path else self.inventory_sources
        display, warnings = Display(), []
        display.warning = lambda msg, *args, **kwargs: warnings.append(msg)  # Instead of printing them
        try:
            for source in sources:
                self.load(source)  # Names the file that's wrong, before Ansible blames the folder
                inventory.parse_source(str(self.root / source))
            inventory.reconcile_inventory()
        except AnsibleError as err:
            raise CannotRead(where, f"can't be read: {_reason(err)}") from err
        finally:
            del display.warning  # The class's own method is back
            if error := self._loader.disk_error:  # Not the file's fault, so it isn't a layout problem
                self._loader.disk_error = None
                raise error
        # Ansible only warns about a part it leaves out, such as a misspelled `hosts`
        skipped = [warning for warning in warnings if warning.startswith("Skipping")]
        if skipped:
            raise CannotRead(where, f"has a part that Ansible leaves out: {skipped[0]}")
        self._set_unnamed_aside(inventory)
        # Ansible fills a set variable in when it looks for a name's variables
        for name in [*inventory.groups, *inventory.hosts]:
            if os.path.expandvars(name) != name:
                raise CannotRead(where, f"has the name `{name}`, which holds an environment variable")
        return inventory

    def _set_unnamed_aside(self, inventory: InventoryManager) -> None:
        """Ansible lets YAML read a setting's name as a number, true, false or null, which nothing after this
        can use. It moves to a name in text rather than being refused, so that a plan can still start from an
        older commit that has one, and still sees it go. `check` refuses it."""
        for kind, owners in (("host", inventory.hosts), ("group", inventory.groups)):
            for owner, entry in owners.items():
                for name in [name for name in entry.vars if not isinstance(name, str)]:
                    entry.vars[f"{name!r} (not text)"] = entry.vars.pop(name)
                    self.unnamed[kind, owner, name] = None

    @cached_property
    def roles(self) -> set[str]:
        """The repo's own roles, and the ones requirements.yml installs."""
        return self.own_roles | self.requirements[0].keys()

    @cached_property
    def own_roles(self) -> set[str]:
        return {p.name for p in self._entries("roles") if p.is_dir()}

    @cached_property
    def requirements(self) -> tuple[dict[str, dict], list]:
        """The roles in requirements.yml by name, and its collections."""
        if not (self.root / "requirements.yml").is_file():
            return {}, []
        try:
            content = self.load("requirements.yml") or {}
            if not isinstance(content, dict):
                content = {"roles": content}  # An older form of the file is a list of roles
            listed = content.get("roles") or []
            if not is_list_of((str, dict), listed):
                raise CannotRead("requirements.yml", "doesn't hold a list of roles")
            roles = [RoleRequirement.role_yaml_parse(e.copy() if isinstance(e, dict) else e) for e in listed]
            names = [role["name"] for role in roles]
            if len(set(names)) < len(names):
                raise CannotRead("requirements.yml", "lists the same role twice")
            return {role["name"]: role for role in roles}, content.get("collections") or []
        except ReferenceError as err:  # What looking at an encrypted value raises, as it tries to decrypt it
            raise CannotRead("requirements.yml", "has an encrypted value that Novare has to read") from err
        except (AnsibleError, KeyError, TypeError, AttributeError) as err:
            raise CannotRead("requirements.yml", f"has a role that can't be read: {_reason(err)}") from err

    def _check_inventory_files(self) -> None:
        """Ansible reads everything in here, so a link could take it out of the repo or round in circles."""
        folder = self.root / "inventory"
        if not folder.exists():
            return
        for path in [folder, *paths_below(folder)]:
            name = str(path.relative_to(self.root))
            if os.path.expandvars(name) != name:  # Ansible would fill it in and look for another name
                raise CannotRead(name, "has a name that holds an environment variable")
            if path.is_symlink() and path.is_dir():
                raise CannotRead(name, "is a link to a folder, which Novare doesn't follow")
            if not (path.is_dir() or path.is_file()):
                raise CannotRead(name, "isn't a file or a folder")
            self._stay_inside(name)

    def _stay_inside(self, path: str) -> None:
        if not (self.root / path).resolve().is_relative_to(self.root):
            raise CannotRead(path, "points outside the repo")

    def _entries(self, folder: str, hidden: bool = False) -> list[Path]:
        path = self.root / folder
        try:
            found = sorted(path.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            found = []
        return [p for p in found if hidden or not p.name.startswith(".")]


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


def is_list_of(kind: type | tuple[type, ...], value: Any) -> bool:
    """Whether it's a list of these. A mapping in it has to have text for its keys, as Ansible's own do."""
    return isinstance(value, list) and all(
        isinstance(item, kind) and (not isinstance(item, dict) or all(isinstance(key, str) for key in item))
        for item in value
    )


def has_encrypted(value: Any) -> bool:
    if isinstance(value, dict):
        value = list(value.values())
    return any(map(has_encrypted, value)) if isinstance(value, list) else isinstance(value, EncryptedString)


def paths_below(folder: Path) -> Iterator[Path]:
    def unreadable(error: OSError) -> None:
        raise error

    if folder.is_dir():
        for at, dirs, files in folder.walk(on_error=unreadable):
            yield from (at / name for name in dirs + files)


def _reason(err: Exception) -> str:
    """The first line of an error, because Ansible adds the lines around the mistake."""
    return (str(err).strip() or type(err).__name__).splitlines()[0]

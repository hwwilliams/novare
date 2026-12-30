"""Reads the settings for the deploy service."""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


class SettingsError(Exception):
    """The settings can't be read or used."""


@dataclass(frozen=True)
class Settings:
    repo: str = field(repr=False)
    data: Path
    branch: str = "main"
    ssh_key: Path | None = None
    check_every: int = 60
    vault_password_file: Path | None = None
    time_limit_minutes: int = 60
    keep_logs_days: int = 30
    telegram_token_file: Path | None = None
    telegram_chat_id: str | None = None

    @property
    def queue_file(self) -> Path:
        return self.data / "queue.db"

    @property
    def logs(self) -> Path:
        return self.data / "logs"


def load_settings(path: Path) -> Settings:
    try:
        with path.open("rb") as file:
            values = tomllib.load(file)
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise SettingsError("Can't read the settings as TOML.") from None

    defaults = {
        "branch": "main",
        "ssh_key": None,
        "check_every": 60,
        "vault_password_file": None,
        "time_limit_minutes": 60,
        "keep_logs_days": 30,
        "telegram_token_file": None,
        "telegram_chat_id": None,
    }
    for key in values.keys() - {"repo", "data", *defaults}:
        raise SettingsError(f"Unknown setting {key!r}.")
    for key in ("repo", "data"):
        if key not in values:
            raise SettingsError(f"The {key} setting is required.")
    for key in ("repo", "data", "branch", "ssh_key", "vault_password_file", "telegram_token_file"):
        if key in values and (
            not isinstance(values[key], str) or not values[key].strip() or "\0" in values[key]
        ):
            raise SettingsError(f"The {key} setting must be nonempty text.")
    defaults.update(values)
    chat = defaults["telegram_chat_id"]
    if type(chat) is int:
        chat = str(chat)
    if chat is not None and (not isinstance(chat, str) or not re.fullmatch(r"-?[0-9]+|@\w+", chat)):
        raise SettingsError("The telegram_chat_id setting must be a chat's number or @name.")
    if (chat is None) != (defaults["telegram_token_file"] is None):
        raise SettingsError("Set both telegram_token_file and telegram_chat_id, or neither.")
    if type(defaults["check_every"]) is not int or defaults["check_every"] < 10:
        raise SettingsError("The check_every setting must be a whole number of at least 10 seconds.")
    for key, unit in (("time_limit_minutes", "minute"), ("keep_logs_days", "day")):
        if type(defaults[key]) is not int or defaults[key] < 1:
            raise SettingsError(f"The {key} setting must be a whole number of at least 1 {unit}.")

    anchor = path.absolute().parent
    repo = values["repo"]
    if "://" in repo:
        try:
            address = urlsplit(repo)
            if address.scheme not in ("https", "ssh") or not address.hostname:
                raise ValueError
        except ValueError:
            raise SettingsError("The repo setting must be an HTTPS or SSH address or a local path.") from None
    elif not re.match(r"^(?:[^/@:]+@)?(?:\[[^\]]+\]|[^/:]+):[^:].*", repo):
        repo = str(anchor / Path(repo).expanduser())

    def local(key: str) -> Path | None:
        return anchor / Path(defaults[key]).expanduser() if defaults[key] is not None else None

    data = anchor / Path(values["data"]).expanduser()
    if ":" in str(data):  # Ansible reads it as the end of one folder in a list
        raise SettingsError("The data setting can't point to a folder with a colon in its path.")

    return Settings(
        repo,
        data,
        defaults["branch"],
        local("ssh_key"),
        defaults["check_every"],
        local("vault_password_file"),
        defaults["time_limit_minutes"],
        defaults["keep_logs_days"],
        local("telegram_token_file"),
        chat,
    )

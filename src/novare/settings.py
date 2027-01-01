"""Reads the settings for the deploy service."""

import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from novare import NovareError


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
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as err:
        why = getattr(err, "strerror", None) or err  # `strerror` leaves out the path, already named
        raise NovareError(f"Can't read the settings file {path.absolute()}: {why}") from None
    try:
        return _check_settings(values, path.absolute().parent)
    except NovareError as err:  # The user may not have named the file
        raise NovareError(f"{path.absolute()}: {err}") from None


def _check_settings(values: dict, anchor: Path) -> Settings:
    """Relative paths start from `anchor`, the settings file's folder."""
    for key in values.keys() - {each.name for each in fields(Settings)}:
        raise NovareError(f"Unknown setting {key!r}.")
    for key in ("repo", "data"):
        if key not in values:
            raise NovareError(f"The {key} setting is required.")
    paths = ("data", "ssh_key", "vault_password_file", "telegram_token_file")
    for key in ("repo", "branch", *paths):
        if key in values and (not isinstance(values[key], str) or not values[key].strip()):
            raise NovareError(f"The {key} setting must be nonempty text.")
    if "telegram_chat_id" in values:
        chat = values["telegram_chat_id"] = str(values["telegram_chat_id"])
        if not re.fullmatch(r"-?[0-9]+|@\w+", chat):
            raise NovareError("The telegram_chat_id setting must be a chat's number or @name.")
    if ("telegram_chat_id" in values) != ("telegram_token_file" in values):
        raise NovareError("Set both telegram_token_file and telegram_chat_id, or neither.")
    for key, least, unit in (
        ("check_every", 10, "seconds"),
        ("time_limit_minutes", 1, "minute"),
        ("keep_logs_days", 1, "day"),
    ):
        if key in values and (type(values[key]) is not int or values[key] < least):
            raise NovareError(f"The {key} setting must be a whole number of at least {least} {unit}.")

    repo = values["repo"]
    if "://" in repo:
        if not repo.startswith(("https://", "ssh://")):
            raise NovareError("The repo setting must be an HTTPS or SSH address or a local path.")
    elif ":" not in repo.partition("/")[0]:  # Git reads anything else as host:path
        values["repo"] = str(anchor / Path(repo).expanduser())

    for key in paths:
        if key in values:
            values[key] = anchor / Path(values[key]).expanduser()
    if ":" in str(values["data"]):  # Ansible reads it as the end of one folder in a list
        raise NovareError("The data setting can't point to a folder with a colon in its path.")

    return Settings(**values)

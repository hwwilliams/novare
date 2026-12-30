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
    }
    for key in values.keys() - {"repo", "data", *defaults}:
        raise SettingsError(f"Unknown setting {key!r}.")
    for key in ("repo", "data"):
        if key not in values:
            raise SettingsError(f"The {key} setting is required.")
    for key in ("repo", "data", "branch", "ssh_key", "vault_password_file"):
        if key in values and (
            not isinstance(values[key], str) or not values[key].strip() or "\0" in values[key]
        ):
            raise SettingsError(f"The {key} setting must be nonempty text.")
    defaults.update(values)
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
    ssh_key, vault = (
        anchor / Path(defaults[key]).expanduser() if defaults[key] is not None else None
        for key in ("ssh_key", "vault_password_file")
    )
    return Settings(
        repo,
        anchor / Path(values["data"]).expanduser(),
        defaults["branch"],
        ssh_key,
        defaults["check_every"],
        vault,
        defaults["time_limit_minutes"],
        defaults["keep_logs_days"],
    )

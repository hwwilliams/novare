"""What the Compose example relies on. tests/compose.sh runs it with Docker."""

import tomllib
from pathlib import Path

from novare.settings import load_settings

ROOT = Path(__file__).parent.parent


def test_the_demo_settings_load():
    assert load_settings(ROOT / "compose/config/novare.toml").data == Path("/var/lib/novare/data")


def test_compose_runs_the_version_of_this_source():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    images = [
        line.split()[1]
        for line in (ROOT / "compose/compose.yaml").read_text().splitlines()
        if line.strip().startswith("image:")
    ]
    assert images == [f"ghcr.io/hwwilliams/novare:{version}"] * 2

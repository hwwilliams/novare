"""What the Compose example relies on. tests/compose.sh runs it with Docker."""

import tomllib
from pathlib import Path

from novare.settings import load_settings

ROOT = Path(__file__).parent.parent
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def test_the_demo_settings_load():
    assert load_settings(ROOT / "compose/config/novare.toml").data == Path("/var/lib/novare/data")


def test_compose_runs_the_version_of_this_source():
    compose = (ROOT / "compose/compose.yaml").read_text()
    assert f"image: ${{NOVARE_IMAGE:-ghcr.io/hwwilliams/novare:{VERSION}}}\n" in compose


def test_the_install_steps_download_the_version_of_this_source():
    steps = (ROOT / "docs/systemd.md").read_text()
    assert f"git checkout v{VERSION}\n" in steps
    assert f"git checkout v{VERSION}\n" in (ROOT / "docs/docker-compose.md").read_text()
    assert f"/download/v{VERSION}/novare-{VERSION}-py3-none-any.whl\n" in steps
    assert f"/download/v{VERSION}/requirements.txt\n" in steps

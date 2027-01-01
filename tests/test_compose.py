"""What the Compose example relies on. tests/compose.sh runs it with Docker."""

import tomllib
from pathlib import Path

from novare.settings import load_settings

ROOT = Path(__file__).parent.parent


def test_the_demo_settings_load():
    assert load_settings(ROOT / "compose/config/novare.toml").data == Path("/var/lib/novare/data")


def test_compose_runs_the_version_of_this_source():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    compose = (ROOT / "compose/compose.yaml").read_text()
    assert f"image: ${{NOVARE_IMAGE:-ghcr.io/hwwilliams/novare:{version}}}\n" in compose


def test_the_install_steps_download_the_version_of_this_source():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    steps = (ROOT / "docs/systemd.md").read_text()
    assert f"git checkout v{version}\n" in steps
    assert f"/download/v{version}/novare-{version}-py3-none-any.whl\n" in steps
    assert f"/download/v{version}/requirements.txt\n" in steps

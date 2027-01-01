#!/bin/sh
# Builds what a release publishes into dist/, and checks that both the wheel and the image start and say
# they are the version in pyproject.toml. It needs uv and Docker.
set -eu
cd "$(dirname "$0")/.."
version=$(uv version --short)
# A name of its own, so running this never replaces an image you use
image=novare:release

uv build --wheel --clear --out-dir dist
uv export --frozen --no-dev --no-emit-project --output-file dist/requirements.txt >/dev/null

# Installed as docs/systemd.md installs it
venv=$(mktemp -d)
trap 'rm -rf "$venv"; docker image rm "$image" >/dev/null 2>&1 || true' EXIT
uv venv --quiet --python 3.13 "$venv"
uv pip install --quiet --python "$venv" --require-hashes -r dist/requirements.txt
uv pip install --quiet --python "$venv" --no-deps dist/novare-*.whl
test "$("$venv/bin/novare" --version)" = "novare $version"

docker build --tag "$image" .
test "$(docker run --rm "$image" --version)" = "novare $version"
docker save --output dist/image.tar "$image"

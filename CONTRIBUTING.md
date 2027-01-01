# Work on Novare

You need [uv](https://docs.astral.sh/uv/). These are the checks that run on every pull request:

```sh
uv run ruff check
uv run ruff format --check
uv run pytest
```

## Try it from a merge to a deploy

One of those tests tries the whole tool on your computer, on three made-up hosts that use `ansible_connection: local`. It makes a temporary repo, starts `novare serve` and resumes the queue. Then it commits a change, approves the run that waits and retries the one that fails. It takes about half a minute and then deletes what it made. To run it alone:

```sh
uv run pytest tests/test_end_to_end.py
```

To look around in the repo, the queue and the output afterward, name a folder that doesn't exist yet. The test builds everything there and leaves it, and `serve.log` in it holds what the service printed.

```sh
uv run pytest tests/test_end_to_end.py --keep ../novare-try
```

## Release a version

A release is a [GitHub release](https://github.com/hwwilliams/novare/releases) with a wheel, and a container image on GitHub's registry. Set the version in `pyproject.toml` and everywhere the docs and `compose/compose.yaml` name it, run `uv lock`, and merge that. Then tag the merge and push the tag:

```sh
git tag v0.1.0
git push origin v0.1.0
```

The `Release` workflow checks that both start and report that version, then publishes them. It refuses a tag that already has a release.

If publishing fails, such as when GitHub's registry is unavailable, re-run the failed job, which publishes the same build. The build is kept for seven days.

After the first release from a new repo, such as a fork, check that `docker pull` works after `docker logout ghcr.io`. If it's refused, change the image package's visibility to public in its settings.

# Novare

Novare deploys your Ansible playbooks after you merge a change. It works out which playbooks and hosts the merge affects, runs the ones you allow, and asks first for the rest.

The main commands:

- `novare check` checks whether your repo follows the required layout.
- `novare plan BEFORE [AFTER]` shows what changed between two Git revisions and which runs need approval. `AFTER` defaults to `HEAD`.
- `novare serve` watches a branch and runs its playbooks, one at a time.
- `novare web` [shows the queue, the history and the output of runs](#see-it-on-a-web-page) on a web page, with buttons to control the queue.

The first time `novare serve` can fetch the branch and its layout passes, it counts the newest commit as already deployed. The queue starts paused, so nothing deploys until you run `novare resume`. See [Control the queue](#control-the-queue).

To try Novare on your own hosts, follow the [quick start](docs/quick-start.md). It runs Novare from a copy of its source and deploys one change after you approve it.

To keep it running on a Linux machine, [install it as a systemd service](docs/systemd.md) or [run it with Docker Compose](compose/README.md).

## Run the service

Write a settings file in TOML. Only `repo` and `data` are required. Relative paths start from the file's folder. `novare serve` and the commands that control the queue read `novare.toml` in the current folder, or the file that `--settings` or the `NOVARE_SETTINGS` environment variable names. The commands Novare prints and sends leave `--settings` out, so set `NOVARE_SETTINGS` when your file is elsewhere.

```toml
repo = "git@example.com:you/ansible.git"
data = "data"
```

| Setting | Default | What it does |
|---|---|---|
| `repo` | | The address of your Ansible repo: HTTPS, SSH or a local path |
| `data` | | The folder for Novare's copy of the repo, its queue and the output of runs. Its path can't hold a colon |
| `branch` | `main` | The branch to deploy |
| `ssh_key` | | The key that fetches the repo. Your SSH settings don't apply when it's set |
| `check_every` | `60` | Seconds between checks for a new merge |
| `vault_password_file` | | The password file for your Ansible Vault values |
| `time_limit_minutes` | `60` | Novare stops a run that takes longer, and marks it failed |
| `keep_logs_days` | `30` | How long the output of a run is kept |
| `telegram_token_file` | | A file that holds your Telegram bot's token. Set it together with the next one |
| `telegram_chat_id` | | The number or `@name` of the chat that gets messages |

Novare doesn't use Git's credential helpers, so use an SSH address or a local path for a private repo.

Novare finds a new merge by fetching the branch every `check_every` seconds while it has nothing to run. It has no webhook support, so your Git server never needs to reach Novare's machine. It doesn't check while a playbook runs, so it sees a merge made during a run after that run ends.

Each run uses a fresh checkout of the merged commit, with your repo's `ansible.cfg`. It runs with Novare's own copy of `ansible-core` 2.22, so the Ansible you have installed isn't used. Anything a playbook writes into the repo is gone after the run. Ansible connects to your hosts as it would from a shell of the user that runs Novare. The roles and collections in `requirements.yml` are installed the first time a run needs that version of the file.

Novare starts nothing while it can't fetch the branch, or while the newest commit breaks the layout.

Ctrl+C, SIGTERM and closing its terminal stop `novare serve`. A run in progress is stopped too and marked failed. Novare doesn't run that playbook again by itself, so `retry` or `skip` the run.

Novare can't record how a run ended after a crash or a power cut, or when it can't write to its queue. It then marks the run failed and runs that playbook once more without asking, even if the run had succeeded, or had failed on a critical host.

While the failure from a stop or an unrecorded end is open, a run from a later merge that changes something on one of its hosts waits for your approval. If a merge leaves a host with any open failure without a playbook, a run already queued for it waits for your approval too. A failed run on such a host still starts when you `retry` it.

A merge can also leave a host without a playbook before it got a queued change. Novare then drops the queued run, but it doesn't count the change as deployed. When a playbook covers the host again, Novare compares from the older commit, and it asks again if the change still needs approval. A run that includes a skipped change stays queued instead and waits for your approval. So does a run that asks because the branch history was rewritten or because of `serial`, if its host is still in the inventory. If the host left the inventory, Novare drops that run too. A later run with its change then asks again because of the rewritten history, or because of `serial` if you hadn't approved the dropped run.

## Messages

With the two Telegram settings, Novare sends a message when a run waits for your approval or fails. It also sends one at the first check after it has been stuck for five minutes, such as when it can't fetch the branch or write to its queue. Make a bot with Telegram's [BotFather](https://core.telegram.org/bots/features#botfather), send it a first message, and put its token in a file only Novare's user can read. The messages name your hosts and playbooks. When a fetch fails, the message and the service's output also give Git's reason, which can include your repo's address and file paths on Novare's machine. Novare takes a login or a query out of that address, but a `/`, `?` or `#` in the login of an `https` address has to be written as `%2F`, `%3F` or `%23`, or Git can read part of it as the server's address and show it.

A message that can't be sent is tried again at later checks. If a message goes out but Novare can't record that, it repeats about once a minute until the queue can be written again. Novare doesn't send for a failure that is more than a day old.

## Control the queue

Run these as the same user as `novare serve`, with the same [settings file](#run-the-service). They work while the service is running, and each run has a number.

| Command | What it does |
|---|---|
| `novare status` | Lists the runs that haven't finished, and why any of them waits |
| `novare show RUN` | Shows one run's hosts, commit, reasons and changed files, and what else its merge changed that no run covers |
| `novare log RUN` | Prints the output of a run |
| `novare history` | Lists the last 20 runs, or as many as `--limit` says |
| `novare approve RUN` | Lets a waiting run start. The approval covers that run's commit |
| `novare retry RUN` | Runs a failed run again, at the same commit and without asking for approval |
| `novare skip RUN` | Drops a run. A later merge that changes the same hosts includes its change, and asks first |
| `novare pause` | Starts no more runs. A run in progress finishes |
| `novare resume` | Lets runs start again |

A failed run holds back only the runs that depend on it, except on a critical host, where it holds back every other run. Otherwise, a host you've repaired takes new changes again while another host of the same run is still broken. A change to it still waits if it touches a file that the failed run changed, or one that an unfinished fix for the broken host changes. To roll back a deploy, merge a Git revert. It goes through the same queue and approval rules. A revert of a failed run waits for your approval, even if you skipped that run.

## See it on a web page

`novare web` serves a page at `http://127.0.0.1:8731/` with what's queued and why it waits, the last 20 finished runs, each run's details and output, and [each host's last deploy](#each-hosts-last-deploy). Run it as the same user as `novare serve`, with the same [settings file](#run-the-service). `--port` picks another port.

Its buttons approve, retry and skip runs, and pause and resume the queue, under the same rules as [the commands](#control-the-queue). The page asks you to confirm a skip. An approval covers the run and commit that the page showed, so if a newer merge replaced that run, nothing is approved. A run you approve here records "the web page" as who approved it.

The page has no sign-in, so it listens only on the computer that runs Novare, and no setting changes that. To see it from another computer, forward the port over SSH, then open the same address there:

```sh
ssh -L 8731:127.0.0.1:8731 you@novare.example.com
```

Every user of the computer that runs Novare can open the page and press its buttons, which can start a deploy. They can also read the output of runs, which can hold secrets that a playbook printed. While the port is forwarded, every user of the computer you forwarded it to can do the same. A button works only from the page itself, so another website can't press it through your browser.

### Each host's last deploy

The page's "Hosts" link lists each host with the commit of its last successful Novare deploy, when that run finished and a link to it. Hosts with a run that waits for your approval or failed come first. A failed, skipped or replaced run leaves the last success as it was, and a host without one says so. A deploy you run yourself doesn't count. The list has every host Novare has seen, so one you removed from your inventory stays on it.

## Planned

- **One installation guide** for systemd and Docker Compose, with upgrades and recovery. See the [plan for the guide](https://github.com/hwwilliams/novare/issues/16).
- **The web page over the network:** a trusted reverse proxy will sign in one operator group, with Authentik as the first documented example. See the [plan for the page](https://github.com/hwwilliams/novare/issues/13).
- **Waiting while a host is busy:** a check you write as a playbook will hold a run until the host is ready, such as when nobody is using its app. See the [plan for the check](https://github.com/hwwilliams/novare/issues/108). A later step would [close an app to new users while it deploys](https://github.com/hwwilliams/novare/issues/110).
- **The containers actually running** on a host, next to what Git declares. See the [plan for this view](https://github.com/hwwilliams/novare/issues/17).

## Your repo

Novare expects your Ansible repo to follow one layout, close to Ansible's own sample. [How to lay out your Ansible repo](docs/layout.md) describes it and shows how to check yours, and [example](example) is a small repo that follows it.

## Work on Novare

You need [uv](https://docs.astral.sh/uv/). These are the checks that run on every pull request:

```sh
uv run ruff check
uv run ruff format --check
uv run pytest
```

### Try it from a merge to a deploy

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

GitHub makes a new image private. After the first release, open the `novare` package's settings, change its visibility to public, and check that `docker pull` works after `docker logout ghcr.io`.

## License

Novare is free software under the GNU General Public License, version 3 or any later version. The full text is in [LICENSE](LICENSE).

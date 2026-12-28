# Novare

Novare deploys your Ansible playbooks after you merge a change. It works out which playbooks and hosts the merge affects, runs the ones you allow, and asks first for the rest.

Two commands work today:

- `novare check` checks whether your repo follows the required layout.
- `novare plan BEFORE [AFTER]` shows what changed between two Git revisions and which runs need approval. `AFTER` defaults to `HEAD`.

Deploying is planned.

## Planned

- **Deploys after a merge.** Each installation watches one Ansible repo. Each host is set to deploy by itself or to wait for your approval.
- **One queue.** Runs go one at a time, and a failure holds back only the runs that depend on it. Novare stops a run and marks it failed if it exceeds the time limit. The limit defaults to 60 minutes and can be changed.
- **Interrupted deploys.** If Novare restarts during a run, it retries that run once. If the retry fails or is interrupted, Novare waits for an operator to decide what to do.
- **Rollbacks.** Merge a Git revert to roll back a deployment through the usual queue and approval rules.
- **Manual pause and resume.** In the first release, operators decide when to pause or resume deployments. Pausing lets the active run finish and holds later runs until an operator resumes the queue.
- **History and logs.** Novare keeps the record of every run and keeps saved playbook output for 30 days by default. Operators can change how long output is kept.
- **Messages.** Telegram will notify you when a run fails or needs approval. Novare shows problems fetching or planning merges in the dashboard and sends one Telegram alert if the problem lasts five minutes.
- **Installation.** Run Novare as a systemd service or with Docker Compose. Releases will include a Python wheel and a matching container image. A fresh install uses the current branch tip as its starting point and plans new merges from there. The queue starts paused until you enable deploys. The [installation and operations guide](https://github.com/hwwilliams/novare/issues/16) will cover both methods.
- **A web page.** See the queue, saved run output and each host's last successful Novare deploy. A trusted reverse proxy signs in one operator group. Members can view runs and logs and can approve, retry or skip a run. Authentik will be the first documented example. Track the [web queue and history](https://github.com/hwwilliams/novare/issues/13).

The first dashboard shows each host's deploy history from Novare's own runs. It shows the commit and time of the last successful run, or says when the host has yet to complete one. Use this view to see what Novare deployed.

A follow-up will explore how to [show observed container state](https://github.com/hwwilliams/novare/issues/17) alongside deploy history. It will compare the containers actually running on a host with what Git declares, including differences caused by changes outside Novare. Operators can review those differences and decide what to do.

## Your repo

Novare expects your Ansible repo to follow one layout, close to Ansible's own sample. [How to lay out your Ansible repo](docs/layout.md) describes it and shows how to check yours, and [example](example) is a small repo that follows it.

## Work on Novare

You need [uv](https://docs.astral.sh/uv/). These are the checks that run on every pull request:

```sh
uv run ruff check
uv run ruff format --check
uv run pytest
```

## License

Novare is free software under the GNU General Public License, version 3 or any later version. The full text is in [LICENSE](LICENSE).

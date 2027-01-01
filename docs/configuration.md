# Configure Novare

Novare reads its settings from a TOML file. This page covers that file, Telegram messages, and how Novare finds a merge and runs a playbook.

## The settings file

Only `repo` and `data` are required:

```toml
repo = "git@example.com:you/ansible.git"
data = "data"
```

`novare serve` and the commands that control the queue read `novare.toml` in the current folder. To use another file, name it with `--settings` or the `NOVARE_SETTINGS` environment variable. The commands Novare prints and sends leave `--settings` out, so set `NOVARE_SETTINGS` when your file is elsewhere.

The [Docker Compose](docker-compose.md#use-your-own-repo) and [systemd](systemd.md#4-write-the-settings) guides say where the file goes in each.

## Settings

Relative paths start from the settings file's folder.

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

### What a failed fetch shows

When a fetch fails, the service's output and the Telegram message give Git's reason. That can include your repo's address and file paths on Novare's machine.

Novare takes a login or a query out of that address. Write a `/`, `?` or `#` in the login of an `https` address as `%2F`, `%3F` or `%23`. Otherwise, Git can read part of the login as the server's address and show it.

## Telegram messages

With the two Telegram settings, Novare sends a message in these cases:

- A run waits for your approval.
- A run fails.
- Novare has been stuck for five minutes, such as when it can't fetch the branch or write to its queue. The message goes out at the first check after that.

The messages name your hosts and playbooks. A message about a failed fetch also [gives Git's reason](#what-a-failed-fetch-shows).

To set it up, make a bot with Telegram's [BotFather](https://core.telegram.org/bots/features#botfather) and send the bot a first message. Then put its token in a file that only Novare's user can read.

A message that can't be sent is tried again at later checks. If a message goes out but Novare can't record that, it repeats about once a minute until the queue can be written again. Novare doesn't send for a failure that is more than a day old.

## How Novare finds a merge

Novare finds a new merge by fetching the branch every `check_every` seconds while it has nothing to run. It has no webhook support, so your Git server never needs to reach Novare's machine. It doesn't check while a playbook runs, so it sees a merge made during a run after that run ends.

## How a playbook runs

- Each run uses a fresh checkout of the merged commit, with your repo's `ansible.cfg`. Anything a playbook writes into the repo is gone after the run.
- Novare runs the playbook with its own copy of `ansible-core` 2.22, so the Ansible you have installed isn't used.
- Ansible connects to your hosts as it would from a shell of the user that runs Novare.
- The roles and collections in `requirements.yml` are installed the first time a run needs that version of the file.

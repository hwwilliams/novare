# Novare

Novare deploys your Ansible playbooks after you merge a change. It works out which playbooks and hosts the merge affects, runs the ones you allow, and asks first for the rest.

<img src="docs/images/web.png" width="640" alt="Novare's web page. Two runs wait for approval, above three that are done.">

## How it works

1. You merge a change to your Ansible repo.
2. Novare works out which playbooks and hosts the change reaches, and queues the runs.
3. A run for hosts [set to `auto`](docs/deploys.md#which-hosts-deploy-by-themselves) normally starts by itself. A run for any other host waits until you approve it, so waiting is the default.
4. Novare runs the playbooks one at a time and keeps their output.

Novare [fetches the branch to find new merges](docs/configuration.md#how-novare-finds-a-merge). It needs no webhook, so your Git server never has to reach Novare's machine.

Nothing deploys when you first start Novare. It counts the newest commit as already deployed, and its queue starts paused until you run `novare resume`.

## Features

- **Plans from the merge.** A change to a role, a variable, the inventory or `requirements.yml` runs the playbooks it reaches.
- **A queue you control.** You can approve, retry, skip and pause, and a failed run holds back the runs that depend on it.
- **A web page** with the queue, the history and the output of runs.
- **Telegram messages** when a run waits for you or fails.
- **Checks before you merge.** `novare plan` shows what a change would deploy, and `novare check` finds where your repo breaks the layout.

## Get started

Novare runs on a Linux machine that can reach your hosts over SSH. Your Ansible repo has to follow [one layout](docs/layout.md), close to Ansible's own sample, and [example](example) is a small repo that follows it.

1. **Try it** on one of your hosts with the [quick start](docs/quick-start.md). It runs Novare from a copy of its source and deploys one change after you approve it.
2. **Keep it running** [with Docker Compose](docs/docker-compose.md) or [as a systemd service](docs/systemd.md). The Compose guide starts with a demo that deploys only to its own container.

## Documentation

| Page | What it covers |
|---|---|
| [Quick start](docs/quick-start.md) | Try Novare on your own hosts |
| [Docker Compose](docs/docker-compose.md) | Run it in a container, and upgrade it |
| [systemd](docs/systemd.md) | Install it as a service, and upgrade it |
| [Repo layout](docs/layout.md) | How to lay out your Ansible repo |
| [What a merge deploys](docs/deploys.md) | Which playbooks run, and which ask first |
| [Configuration](docs/configuration.md) | Settings, Telegram messages and how a playbook is run |
| [The queue](docs/queue.md) | Commands, failures, stops and rollback |
| [The web page](docs/web.md) | What it shows, and who can use it |

## Roadmap

- [One installation guide](https://github.com/hwwilliams/novare/issues/16) for systemd and Docker Compose, with upgrades and recovery.
- [The web page over the network](https://github.com/hwwilliams/novare/issues/12), where a trusted reverse proxy signs in one operator group. Authentik will be the first documented example.
- [Waiting while a host is busy](https://github.com/hwwilliams/novare/issues/108): a check you write as a playbook will hold a run until the host is ready, such as when nobody is using its app. A later step would [close an app to new users while it deploys](https://github.com/hwwilliams/novare/issues/110).
- [A view of the containers actually running](https://github.com/hwwilliams/novare/issues/17) on a host, next to what Git declares.

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) says how to run the checks and make a release. To report a security problem privately, see [SECURITY.md](SECURITY.md).

## License

Novare is free software under the GNU General Public License, version 3 or any later version. The full text is in [LICENSE](LICENSE).

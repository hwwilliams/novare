# Run Novare with Docker Compose

This runs Novare in a container. First try it with a demo repo whose one host is the container itself, so nothing connects to another machine. Then point it at [your own repo](#use-your-own-repo). To run Novare without containers, [install it as a systemd service](systemd.md).

You need a Linux machine with Git and [Docker Compose](https://docs.docker.com/compose/). Each [release](https://github.com/hwwilliams/novare/releases) publishes an image for x86-64 machines. To run a release, such as 0.1.0, switch to its tag and pull its image:

```sh
git clone https://github.com/hwwilliams/novare.git
cd novare
git checkout v0.1.0
cd compose
docker compose pull novare
```

If there's no release yet, you want what's newer than the last one, or your machine has another processor, such as Arm, build the image from the source instead:

```sh
git clone https://github.com/hwwilliams/novare.git
cd novare/compose
docker compose build
```

Run the commands below from the `compose` folder.

## Try the demo

Make the demo repo, then start Novare:

```sh
docker compose run --rm --entrypoint sh novare /usr/local/share/novare/demo.sh create
docker compose up -d
docker compose logs novare
```

Wait until the log says that the newest commit counts as already deployed. The queue starts paused, so nothing deploys until you resume it:

```sh
docker compose exec novare novare resume
docker compose exec novare sh /usr/local/share/novare/demo.sh change
```

Novare finds the commit within about 10 seconds. The demo's host asks first, so look at the run and approve it:

```sh
docker compose exec novare novare status
docker compose exec novare novare show 1
docker compose exec -e LOGNAME="$USER" novare novare approve 1
docker compose logs novare
```

`-e LOGNAME="$USER"` records your user name as who approved the run. Wait until the log says `Run #1 done.` Then `novare log 1` prints Ansible's output, and the playbook has written the release it deployed:

```sh
docker compose exec novare cat /var/lib/novare/deployed
```

Every other [command that controls the queue](queue.md#commands) runs the same way, after `docker compose exec novare`.

## What goes where

| In the container | What it holds | Where it comes from |
|---|---|---|
| `/etc/novare` | `novare.toml` and secrets such as a Vault password | The `compose/config` folder, read-only |
| `/var/lib/novare/.ssh` | SSH keys, `known_hosts` and SSH settings | The `compose/ssh` folder, read-only |
| `/var/lib/novare` | The queue, the output of runs and Novare's copy of your repo, all in `data/`, and the demo repo | The `data` volume |

Replacing the container keeps all three. `docker compose --profile web down` does too, but adding `--volumes` deletes the queue and the saved output.

The image holds no keys or settings. Novare runs in it as user and group 1000, with its own `ansible-core`, Git and OpenSSH. If a playbook needs a Python library or a program that isn't there, build your own image on top of this one.

## Use your own repo

Your repo has to follow [the layout Novare requires](layout.md). While you try Novare, keep [every host on `ask`](quick-start.md#2-make-your-hosts-wait-for-you), and don't let another `novare serve` deploy the same repo.

If you tried the demo, delete its queue first with `docker compose --profile web down --volumes`.

Make folders for your settings and keys outside the clone, and name them in a file called `.env` in the `compose` folder:

```sh
mkdir -p ~/novare-config ~/novare-ssh
printf 'NOVARE_CONFIG=%s\nNOVARE_SSH=%s\n' ~/novare-config ~/novare-ssh > .env
```

Copy the example settings, and put your repo's address in them. The [settings table](configuration.md#settings) lists every setting.

```sh
cp ../systemd/novare.toml ~/novare-config/
```

For Ansible Vault values or Telegram messages, put the password or token file in `~/novare-config` too. The example's commented lines name them by their paths in the container, such as `/etc/novare/vault-pass`.

The container can't answer a question, so its keys have no passphrase. Make one key for your hosts and one that only reads your repo:

```sh
ssh-keygen -t ed25519 -N '' -f ~/novare-ssh/id_ed25519
ssh-keygen -t ed25519 -N '' -f ~/novare-ssh/repo_key
```

- Add `id_ed25519.pub` to `~/.ssh/authorized_keys` of the user that Ansible logs in to on each host.
- Add `repo_key.pub` to your Git server as a key that can only read the repo.
- If your repo doesn't set `ansible_user`, set that user in `~/novare-ssh/config`, as `User deploy` under `Host *`.
- Put the host keys of your hosts and your Git server in `~/novare-ssh/known_hosts`. Check each fingerprint against the server's own before you trust it. The container only connects to a server whose key is there.

The container reads these folders as user 1000. Keep other users of the machine out of your keys and secrets, and note that whoever is user 1000 there can read them:

```sh
chmod -R go-rwx ~/novare-config ~/novare-ssh
sudo chown -R 1000:1000 ~/novare-config ~/novare-ssh
```

If your own user isn't 1000, change these files with `sudo` from then on.

Then run `docker compose up -d`, and read `docker compose logs novare` until the newest commit counts as already deployed. After that, merge, check the plan with `status` and `show`, and resume the queue.

A play that uses `connection: local` or `delegate_to: localhost` works inside the container, not on the machine that runs it.

Set `TZ` in `.env`, such as `TZ=Europe/London`, to see times in your time zone instead of UTC.

Every clone on one computer uses the same containers and volume. For a second installation, set `COMPOSE_PROJECT_NAME` in its `.env`.

## The web page

The [web page](web.md) is a second container, which you can leave off:

```sh
docker compose --profile web up -d
```

It listens at `http://127.0.0.1:8731/` on the machine that runs Docker. It uses the host's network to do that. **It has no sign-in, so every user of that machine can read the output of runs there, and its buttons can start a deploy.**

## Stop and upgrade

Pause first, and wait until `status` no longer lists a run as `running`. **A stop during a run can leave a host half deployed.** After a crash or a power cut, Novare [queues the interrupted playbook to run once more without asking](queue.md#when-novare-stops-during-a-run). A paused queue only holds that run until you resume, so `skip` it first if you don't want it.

```sh
docker compose exec novare novare pause
docker compose exec novare novare status
docker compose --profile web down
```

To upgrade, first note the commit that `git rev-parse --short HEAD` prints. For a release, run these, with the new version's number:

```sh
git fetch --tags
git checkout v0.1.0
docker compose pull novare
```

To build from the source instead, run these:

```sh
git switch main
git pull
docker compose build
```

Then run `docker compose up -d`, and add `--profile web` if you use the page. Then resume the queue.

A newer Novare can't convert an older queue yet. Then it says the queue is damaged, and Docker keeps restarting it. The file is left as it was, so go back with `git checkout` and the commit you noted, and pull or build its image again. `docker compose logs novare` says why a container keeps restarting, such as a mistake in the settings.

After a change to the settings, pause, wait until no run is `running`, then restart with `docker compose --profile web restart` and resume.

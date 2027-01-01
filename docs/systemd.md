# Install Novare as a systemd service

These steps run Novare on a Linux machine from the time it starts. It runs under an account of its own, and its queue starts paused, so nothing deploys until you allow it. The [quick start](quick-start.md) is the shorter way to try Novare first.

In the steps below, `web-01.example.com` stands for one of your hosts and `git@example.com:you/ansible.git` for your Ansible repo. `deploy` stands for the user that Ansible logs in to your hosts as.

## What you need

- A Linux machine with systemd, `sudo`, Git, OpenSSH and [uv](https://docs.astral.sh/uv/).
- Your Ansible repo in [the layout Novare requires](layout.md), pushed to the branch you deploy.
- Every host on `ask` for now, as in [step 2 of the quick start](quick-start.md#2-make-your-hosts-wait-for-you). A host on `auto` deploys as soon as you merge a change that reaches it.
- No other `novare serve` for the same repo, such as one from the quick start, or both would deploy your merges. [Stop it](quick-start.md#stop-novare), and run `uv tool uninstall novare` if you installed it there.

## What goes where

| Path | What it holds | Who can change it |
|---|---|---|
| `/opt/novare` | Novare, its packages and its Python | root |
| `/etc/novare` | Settings, environment variables and secrets | root |
| `/var/lib/novare` | The account's home, with its SSH keys, and Novare's data folder | the `novare` account |

## 1. Get Novare

You need the source for the unit files, and a wheel of Novare. If `~/novare` exists already, such as from the quick start, check it for work of yours and delete it first. Then run these as yourself:

```sh
git clone https://github.com/hwwilliams/novare.git ~/novare
cd ~/novare
```

Each [release](https://github.com/hwwilliams/novare/releases) has the wheel, and `requirements.txt`, which pins the version of every package that Novare needs. To install a release, such as 0.1.0, switch to its tag and download both into `dist/`:

```sh
git checkout v0.1.0
mkdir -p dist
cd dist
curl -fLO https://github.com/hwwilliams/novare/releases/download/v0.1.0/novare-0.1.0-py3-none-any.whl
curl -fLO https://github.com/hwwilliams/novare/releases/download/v0.1.0/requirements.txt
cd ..
```

If there's no release yet, or you want what's newer than the last one, build both from the source instead:

```sh
uv build --wheel --clear
uv export --frozen --no-dev --no-emit-project --output-file dist/requirements.txt
```

Run the commands in the next steps from `~/novare` too.

## 2. Create the account

```sh
sudo useradd --system --user-group --no-create-home --home-dir /var/lib/novare --shell /usr/sbin/nologin novare
sudo install -d -o novare -g novare -m 0700 /var/lib/novare /var/lib/novare/.ssh
```

Nobody can log in as `novare`, and only it and root can read its home.

## 3. Install Novare

Copy uv and what you built to `/opt/novare`:

```sh
sudo rm -rf /opt/novare/dist
sudo install -d -m 0755 /opt/novare /opt/novare/bin /opt/novare/dist
sudo install -m 0755 "$(command -v uv)" /opt/novare/bin/uv
sudo install -m 0644 dist/requirements.txt dist/novare-*.whl /opt/novare/dist/
```

Open a shell as root:

```sh
sudo -H sh
```

In that shell, install Novare with Python 3.13, and then leave the shell:

```sh
cd /opt/novare
umask 022
export UV_PYTHON_INSTALL_DIR=/opt/novare/python
bin/uv venv --clear --managed-python --python 3.13 venv
bin/uv pip install --python venv --require-hashes -r dist/requirements.txt
bin/uv pip install --python venv --no-deps dist/novare-*.whl
exit
```

uv downloads that Python into `/opt/novare/python`, where the `novare` account can read it. Without `UV_PYTHON_INSTALL_DIR`, uv would put it in root's home.

```sh
/opt/novare/venv/bin/novare --version
```

This prints `novare 0.1.0`. Novare runs your playbooks with its own `ansible-core`, [as the quick start says](quick-start.md#1-get-novare). If a module or filter needs a Python library on this machine, such as `netaddr`, add it to `/opt/novare/venv`:

```sh
sudo -H sh -c 'umask 022; /opt/novare/bin/uv pip install --python /opt/novare/venv netaddr'
```

Now install the two units and the command `novarectl`:

```sh
sudo install -m 0644 systemd/novare.service systemd/novare-web.service /etc/systemd/system/
sudo install -m 0755 systemd/novarectl /usr/local/bin/novarectl
```

## 4. Write the settings

Copy the example settings, put your repo's address in them, and change what else you need:

```sh
sudo install -d -o root -g novare -m 0750 /etc/novare
sudo install -o root -g novare -m 0640 systemd/novare.toml systemd/environment /etc/novare/
sudoedit /etc/novare/novare.toml
```

The [settings table](../README.md#run-the-service) lists every setting. If you set `data` to another folder, such as `/srv/novare`, make it for the account first, outside `/home`:

```sh
sudo install -d -o novare -g novare -m 0700 /srv/novare
```

The web page then [needs that folder too](#what-the-units-restrict).

If your repo has Ansible Vault values, give the account its own copy of the password file. Then set `vault_password_file` in the settings.

```sh
sudo install -o root -g novare -m 0440 ~/.vault-pass /etc/novare/vault-pass
```

For [Telegram messages](../README.md#messages), make the token's file, paste the token into it, and set both Telegram settings:

```sh
sudo install -o root -g novare -m 0440 /dev/null /etc/novare/telegram-token
sudoedit /etc/novare/telegram-token
```

Put any environment variable that Ansible needs in `/etc/novare/environment`. An upgrade doesn't change that file or your settings.

## 5. Set up SSH for the account

The service can't answer a question, so its keys have no passphrase. Make one key for your hosts and one that only reads your repo:

```sh
sudo -u novare -H ssh-keygen -t ed25519 -N '' -f /var/lib/novare/.ssh/id_ed25519
sudo -u novare -H ssh-keygen -t ed25519 -N '' -f /var/lib/novare/.ssh/repo_key
sudo cat /var/lib/novare/.ssh/id_ed25519.pub /var/lib/novare/.ssh/repo_key.pub
```

- Add the first public key to `~/.ssh/authorized_keys` of the `deploy` user on each host.
- Add the second one to your Git server as a key that can only read the repo. On GitHub, this is a deploy key.

Ansible logs in as `novare` unless you say otherwise. If your repo doesn't set `ansible_user`, set the user in the account's SSH settings:

```sh
printf 'Host *\n  User deploy\n' | sudo -u novare tee /var/lib/novare/.ssh/config
```

SSH has to know each host's key before the service connects. Log in once to every host as the user Ansible uses, and check the fingerprint before you accept it. Use the address Ansible connects to, and add `-p` with the port if your inventory sets `ansible_port`.

```sh
sudo -u novare -H env SHELL=/bin/sh ssh deploy@web-01.example.com true
```

If you reach a host through a jump host, set that up in the account's SSH settings, `/var/lib/novare/.ssh/config`. `SHELL=/bin/sh` lets SSH start the jump, which the account's own shell can't.

### `become`

The service can't type a password for `become`. On each host, either let `deploy` use `sudo` without a password, or set `ansible_become_password` in an Ansible Vault file.

A play can also use `become` on the machine that runs Novare, through `connection: local` or `delegate_to: localhost`. That needs a `sudo` rule for the `novare` account without a password. **Such a rule lets anyone who can merge to your branch run any command as root on this machine,** so add it only if your playbooks need it. To add it, run `sudo visudo -f /etc/sudoers.d/novare` and write this line:

```text
novare ALL=(root) NOPASSWD: ALL
```

### Test one host

Before the first deploy, get a copy of your repo as the account, with the SSH options Novare uses. Put your branch after `--branch` if it isn't `main`. Don't skip this step: it also saves your Git server's key, and Novare only connects to a server whose key it already has. SSH shows that key's fingerprint first, so check it against the one your Git server publishes.

```sh
sudo -u novare -H git -C /var/lib/novare clone --branch main -c core.sshCommand='ssh -F /dev/null -o IdentitiesOnly=yes -i /var/lib/novare/.ssh/repo_key' git@example.com:you/ansible.git check
```

Then run one command on one host, as the service would run it. It uses the service's account and environment file, and it can't ask you anything.

```sh
sudo systemd-run --pipe --wait --collect --uid=novare --gid=novare --working-directory=/var/lib/novare/check --property=EnvironmentFile=/etc/novare/environment --setenv=LANG=C.UTF-8 --setenv=SHELL=/bin/sh /opt/novare/venv/bin/ansible web-01.example.com --inventory inventory --become --module-name command --args 'id -u' </dev/null
```

```text
web-01.example.com | CHANGED | rc=0 >>
0
```

The `0` shows that SSH and `become` both work. Add `--vault-password-file /etc/novare/vault-pass` before `--inventory` if your repo has Vault values. Ansible may print a `CryptographyDeprecationWarning` first, which you can ignore. Delete the copy when you're done:

```sh
sudo -u novare rm -rf /var/lib/novare/check
```

## 6. Start Novare

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now novare
sudo journalctl -u novare -n 20
```

The log shows these lines:

```text
Watching the main branch.
The queue is paused, so nothing will deploy until you run `novare resume`.
Commit 1f0c9a2d7b34 counts as already deployed, so only later merges deploy.
```

Wait for the last line before you merge, and read the log again if it isn't there yet. If Novare can't fetch the branch, or the branch breaks the layout, the log says why.

Then merge a small change, such as the one in [step 5 of the quick start](quick-start.md#5-plan-a-change). Within about a minute, the log shows `Planned` and the commit. If it shows neither that nor an error, check that the push reached your branch. Look at what's queued before you let anything run:

```sh
novarectl status
novarectl show 1
```

Use the numbers that `status` lists. When the plan is what you expect, resume the queue, and approve a run that waits for you:

```sh
novarectl resume
novarectl approve 1
```

`resume` also lets every run start that doesn't need approval. `approve` records your own user name.

## Control it

`novarectl` runs a Novare command as the `novare` account, with its settings. Use it for every [command that controls the queue](../README.md#control-the-queue). Where Novare prints or sends a command such as `novare approve 3`, type `novarectl approve 3`.

To plan or check a change in your own clone, run Novare as yourself, as in `/opt/novare/venv/bin/novare plan main`.

## The web page

The [web page](../README.md#see-it-on-a-web-page) is a second unit, which you can leave off. Start it after `novare`:

```sh
sudo systemctl enable --now novare-web
```

It listens at `http://127.0.0.1:8731/`. **It has no sign-in, so anyone with an account on this machine can read the output of runs there, and its buttons can start a deploy.**

## Stop and restart

Pause before you stop, and wait until `novarectl status` no longer lists a run as `running`:

```sh
novarectl pause
novarectl status
```

Then stop the service:

```sh
sudo systemctl stop novare
```

**A stop during a run can leave a host half deployed.** A reboot stops the service too. Novare asks Ansible to stop, kills it after 10 seconds if it hasn't, marks the run failed and exits. The log says:

```text
Run #1 failed. Novare was stopped during this run.
Stopped.
```

Novare doesn't run that playbook again by itself. `novarectl retry 1` queues it again, and `novarectl skip 1` drops it. While the failure is open, a later merge that changes something on one of its hosts waits for your approval.

A crash, a power cut or a forced kill leaves no time to record the stop. At the next start, Novare then marks the run failed and **runs the playbook once more without asking**, unless the queue is paused. After a crash, that start comes 30 seconds later, so run `novarectl pause` first to hold the run. Do the same before you start Novare again if the log says `Can't record the stop`. A held run waits under a new number, and you can `skip` it.

If Novare can't use its settings or its queue, it stays stopped. `systemctl status novare` then shows `failed`, and `sudo journalctl -u novare -n 20` says why. Fix the problem and run `sudo systemctl restart novare`. Restart it after a change to the settings or the environment file too, and pause first so the restart doesn't stop a run.

The service starts without waiting for the network, because Novare tries a failed fetch again.

## Upgrade

An upgrade keeps your settings, environment file, SSH keys, queue and saved output. Pause first, and wait for a running run to finish:

```sh
novarectl pause
novarectl status
```

When no run is `running`, note the commit that `git rev-parse` prints, which is the one you run now:

```sh
cd ~/novare
git rev-parse --short HEAD
```

Then get the new version. For a release, run `git fetch --tags` and `rm -rf dist`, and follow [step 1](#1-get-novare) from `git checkout`, with the new version's number. To build from the source instead, run these:

```sh
git switch main
git pull
uv build --wheel --clear
uv export --frozen --no-dev --no-emit-project --output-file dist/requirements.txt
```

Then stop Novare:

```sh
sudo systemctl stop novare-web novare
```

Then repeat [step 3](#3-install-novare), and add any extra Python library again. Then start Novare:

```sh
sudo systemctl daemon-reload
sudo systemctl start novare
novarectl status
```

Then resume the queue:

```sh
novarectl resume
```

If you use the web page, run `sudo systemctl start novare-web` too.

A newer Novare can change the format of its queue, and it can't convert an older queue yet. Then the service stays stopped, and `novarectl status` says the queue is damaged. The file is left as it was. To go back, run `git checkout` with the commit you noted, and then build and install again.

## What the units restrict

The `novare` unit has no sandbox options. A playbook can work on the machine that runs Novare, with `become` too, and options such as `NoNewPrivileges` or `ProtectSystem` would break it. Its protection is the separate account, and the fact that the account can't change the program, the unit or the settings. With the `sudo` rule above, the account can change all of them.

The web page runs no playbooks, so its unit is restricted. It can write only under `/var/lib/novare`, can't read the SSH keys, sees no home folder and can't gain privileges. If you put the data folder somewhere else, add it to the unit with `sudo systemctl edit novare-web`:

```ini
[Service]
ReadWritePaths=/srv/novare
```

To change either unit, use `sudo systemctl edit`, because an upgrade replaces the unit files.

## Remove it

Pause first, and wait until no run is `running`, as in [Stop and restart](#stop-and-restart). Then remove the program and any `sudo` rule:

```sh
sudo systemctl disable --now novare-web novare
sudo rm -rf /etc/systemd/system/novare.service /etc/systemd/system/novare-web.service /etc/systemd/system/novare.service.d /etc/systemd/system/novare-web.service.d
sudo systemctl daemon-reload
sudo rm -rf /opt/novare /usr/local/bin/novarectl /etc/sudoers.d/novare
rm -rf ~/novare
```

Your settings and secrets stay in `/etc/novare`. The queue, the saved output and the SSH keys stay in `/var/lib/novare`. To delete those and the account too:

```sh
sudo userdel novare
sudo rm -rf /etc/novare /var/lib/novare
```

Then remove the two public keys from your hosts and your Git server. Your hosts stay as the runs left them.

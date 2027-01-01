# Try Novare on your own hosts

This runs Novare from a copy of its source and deploys one change to one host, after you approve it. Installing it as a service is [planned](https://github.com/hwwilliams/novare/issues/16).

In the steps below, `web-01.example.com` stands for the host you try first and `~/ansible` for your clone of your Ansible repo.

## What you need

- A Linux machine with [uv](https://docs.astral.sh/uv/) and Git.
- SSH access from that machine to your hosts and your Git server, without any question. Try `ssh web-01.example.com` in the terminal that will run `novare serve`. Accept each server's key once, and load a key that has a passphrase into `ssh-agent`.
- No password to type for `become`. Use `sudo` that asks for none, or set `ansible_become_password` in an Ansible Vault file.
- Your Ansible repo in [the layout Novare requires](layout.md), pushed to its `main` branch.

## 1. Get Novare

The steps make two folders, `~/novare` and `~/novare-try`, and you delete both at the end. If either exists already, use another name for it.

```sh
git clone https://github.com/hwwilliams/novare.git ~/novare
uv tool install ~/novare
novare --version
```

The last command prints `novare 0.1.0`. If your shell can't find `novare`, run `uv tool update-shell` and open a new terminal.

Novare runs your playbooks with its own copy of `ansible-core` 2.22, so the Ansible you have installed isn't used. List every collection your playbooks use in `requirements.yml`. If a module or filter needs a Python library on this machine, such as `netaddr`, install it along with Novare: `uv tool install --with netaddr ~/novare`.

## 2. Make your hosts wait for you

> **A host with `novare_policy: auto` deploys by itself.** Novare runs its whole playbook as soon as you merge a change that reaches it. While you try Novare, keep every host on `ask`.

A host with no `novare_policy` asks. Start on an up-to-date `main`, and find the places where your repo sets one:

```sh
cd ~/ansible
git switch main
git pull
git status
git grep -n novare_policy
```

`git status` has to show nothing to commit, so commit or move other work first. The search prints nothing when your repo never sets a policy. Change each `auto` it finds to `ask`.

For your first try, pick a host whose files in `inventory/host_vars/` aren't encrypted as a whole, because Novare can't read a setting in such a file. That host also needs this line:

```yaml
novare_policy: ask
```

Skip this if one of its files already has it. Otherwise, add the line to the host's file, such as `inventory/host_vars/web-01.example.com.yml`. If the host has no file there, create `inventory/host_vars/web-01.example.com/novare.yml`. Don't create that folder next to an existing file, because Ansible would stop reading the file.

Commit what you changed and push it:

```sh
git add inventory
git commit -m "Make my hosts wait for approval"
git push
```

## 3. Write the settings file

```sh
mkdir ~/novare-try
cd ~/novare-try
```

Save this there as `novare.toml`, with your repo's address:

```toml
repo = "git@example.com:you/ansible.git"
data = "data"
check_every = 10
```

- Use an SSH address or a local path for a private repo, because Novare doesn't use Git's credential helpers. With a local path such as `~/ansible`, a commit on `main` counts as a merge without a push.
- `check_every = 10` looks for a new merge every 10 seconds instead of every 60.
- If your repo has Ansible Vault values, add `vault_password_file` with the path to the password file, such as `"~/.vault-pass"`.

The [settings table](../README.md#run-the-service) lists the other settings.

Run `novare serve` and every command that controls it from `~/novare-try`, because they read the `novare.toml` in the current folder. In the wrong folder, they can use a settings file you didn't mean. A `NOVARE_SETTINGS` variable in your shell wins over the folder's file, so unset it first.

## 4. Check your repo

```sh
cd ~/ansible
novare check
```

```text
The repo follows the layout.
```

Otherwise, it lists each problem and how to fix it. Fix them, commit and push until it passes.

## 5. Plan a change

Make a small change on a branch, so that nothing can deploy it yet:

```sh
git switch -c try-novare
```

Add this line to the host's file in `inventory/host_vars/`:

```yaml
try_novare: 1
```

Commit it, and ask Novare what merging it would do:

```sh
git add inventory
git commit -m "Try Novare"
novare plan main
```

```text
ask playbooks/web.yml on web-01.example.com
  The host's policy is ask.
```

Your playbook's name takes the place of `web.yml`. Read every line of the plan. A role that reads other hosts' settings can bring more hosts into it, in the same run or in another one. If any run says `auto`, set its hosts to `ask` before you go on. Run `novare plan` like this before any later merge too, because a change to a role or a group's settings can reach [many more hosts](layout.md#what-a-merge-deploys) than you expect.

Nothing reads `try_novare`, but the run still applies the whole playbook to the host. It changes whatever on the host already differs from your repo. To see most of those changes first, run the playbook the way you usually do, with `--limit web-01.example.com --check --diff`.

## 6. Start Novare

In a second terminal:

```sh
cd ~/novare-try
novare serve
```

```text
Watching the main branch.
The queue is paused, so nothing will deploy until you run `novare resume`.
Commit 1f0c9a2d7b34 counts as already deployed, so only later merges deploy.
```

At this first start, Novare counts the newest commit on `main` as already deployed. This is why you need a new change to see a run. Wait for the last line before you merge. If Novare can't fetch the branch, or the branch breaks the layout, it prints why and tries again.

## 7. Resume the queue

Back in the first terminal:

```sh
cd ~/novare-try
novare resume
```

```text
Not paused: `novare serve` starts what's ready.
Nothing is queued.
```

## 8. Merge and approve

Merge your change and push it:

```sh
cd ~/ansible
git switch main
git merge try-novare
git push
```

Within about 10 seconds, `novare serve` prints what it planned and which run waits for you:

```text
Planned 4bae83470a81.
Run #1 needs your approval: playbooks/web.yml on web-01.example.com (4bae83470a81). See it with `novare show 1`, and approve it with `novare approve 1`.
```

Look at the queue before you approve anything:

```sh
cd ~/novare-try
novare status
```

```text
Not paused: `novare serve` starts what's ready.

#1 needs your approval: playbooks/web.yml on web-01.example.com (4bae83470a81)
  The host's policy is ask.
```

If no `Planned` line appears, look for an error in the `novare serve` terminal and fix that first. With no error, check that the push reached `main`. If you merged before step 6 printed its last line, change the line to `try_novare: 2`, then commit and push.

Approving a run starts every host in it, and run #1 may belong to another host. Find the run that names `web-01.example.com` and check its hosts with `novare show`:

```sh
novare show 1
```

If it lists only hosts you want to deploy now, approve it:

```sh
novare approve 1
```

`novare serve` starts it within about 10 seconds:

```text
Run #1 started: playbooks/web.yml on web-01.example.com (4bae83470a81)
Run #1 done.
```

`novare log 1` prints Ansible's output, which ends with its usual recap.

### If the run fails

Read why with `novare log 1`. After you repair the host or your SSH setup, `novare retry 1` queues it again at the same commit, without asking. Restart `novare serve` first if you changed `ssh-agent` or an environment variable. A fix in your repo is a new merge instead. When that merge changes something the host uses, a new run takes the failed one's place and waits for you. Some changes reach no host, such as one to `ansible.cfg`, and the failed run then stays. In that case, also change `try_novare` and merge that.

## Stop Novare

**Stopping during a run can leave the host half deployed.** Pause first:

```sh
cd ~/novare-try
novare pause
```

```text
Paused. Nothing new starts until you run `novare resume`.
```

If it also says that a run is still running, wait until `novare status` no longer lists it as `running`. Then press Ctrl+C in the terminal that runs `novare serve`, which prints `Stopped.` Closing that terminal stops it too.

The queue stays paused until you run `novare resume`. Without the pause, the next start runs whatever is ready, including `auto` runs for merges made while Novare was stopped.

If you did stop during a run, Novare stops the playbook and marks the run failed:

```text
Run #1 failed. Novare was stopped during this run.
Stopped.
```

It doesn't run the playbook again by itself. `novare retry 1` queues it again, and `novare skip 1` drops it. A queued run starts once `novare serve` is running and the queue isn't paused.

If it prints `Can't record the stop` instead, run `novare pause` before you start `novare serve` again. It then marks the run failed and queues it under a new number. Find that number with `novare status`, and drop the run with `novare skip`.

## Remove it

Stop Novare first. The data folder holds a copy of your repo, the queue, the output of recent runs, and the roles and collections that Novare installed. A run's output can hold anything your playbooks print. Without the folder, a new start counts the newest commit as deployed again, so Novare forgets changes it never deployed.

To delete the command, the copy of the source and the folder with your settings and data:

```sh
uv tool uninstall novare
rm -rf ~/novare ~/novare-try
```

Your hosts stay as the runs left them. `try_novare` and `novare_policy` stay in your repo until you remove them. The `try-novare` branch is already merged, so `git branch -d try-novare` in `~/ansible` deletes it.

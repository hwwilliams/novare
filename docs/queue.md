# Control the queue

Each merge that needs a deploy adds runs to Novare's queue, and each run has a number. This page covers the commands, and what happens when a run fails or Novare stops.

The first time `novare serve` can fetch the branch and its layout passes, it counts the newest commit as already deployed. The queue starts paused, so nothing deploys until you run `novare resume`. Novare also starts nothing while it can't fetch the branch, or while the newest commit breaks the layout.

## Commands

Run these as the same user as `novare serve`, with the same [settings file](configuration.md#the-settings-file). They work while the service is running. With [systemd](systemd.md#control-it), type `novarectl` in place of `novare`. With Docker Compose, put `docker compose exec novare` in front.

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

The [web page](web.md) has buttons for approving, retrying, skipping, pausing and resuming. [What a merge deploys](deploys.md) says which runs ask for your approval.

## When a run fails

A failed run holds back only the runs that depend on it. The exception is a failure on a [critical host](deploys.md#critical-hosts), which holds back every other run.

Unless the failed run included a critical host, a host you've repaired takes new changes again while another host of that run is still broken. A change to it still waits if it touches a file that the failed run changed. It also waits if it touches a file that an unfinished fix for the broken host changes.

## Roll back a deploy

Merge a Git revert. It goes through the same queue and approval rules. A revert of a failed run waits for your approval, even if you skipped that run.

## When Novare stops during a run

Ctrl+C, SIGTERM and closing its terminal stop `novare serve`. A run in progress is stopped too and marked failed. Novare doesn't run that playbook again by itself, so `retry` or `skip` the run.

Novare can't record how a run ended after a crash or a power cut, or when it can't write to its queue. It then marks the run failed and **runs that playbook once more without asking**. That happens even if the run had succeeded, or had failed on a critical host.

While the failure from a stop or an unrecorded end is open, a run from a later merge waits for your approval if it changes something on one of the failed run's hosts.

## When a host loses its playbook

A merge can leave a host without a playbook. If that host has any open failure, a run already queued for it waits for your approval. A failed run on the host still starts when you `retry` it.

The merge can also come before the host got a queued change. Novare then drops the queued run, but it doesn't count the change as deployed. When a playbook covers the host again, Novare compares from the older commit, and it asks again if the change still needs approval.

Two kinds of queued run stay queued instead, and wait for your approval:

- A run that includes a skipped change.
- A run that asks because the branch history was rewritten or because of `serial`, while its host is still in the inventory.

If the host leaves the inventory, Novare drops that second kind of run too. A later run with its change then asks again. The reason is the rewritten history, or `serial` if you hadn't approved the dropped run.

# The web page

`novare web` serves a page at `http://127.0.0.1:8731/` that shows the queue and controls it. Run it as the same user as `novare serve`, with the same [settings file](configuration.md#the-settings-file). `--port` picks another port. The [Docker Compose](docker-compose.md#the-web-page) and [systemd](systemd.md#the-web-page) guides say how to start it in each.

## What it shows

- What's queued and why it waits.
- The last 20 finished runs.
- Each run's details and output.
- Each host's last deploy.

### Each host's last deploy

The page's "Hosts" link lists each host with the commit of its last successful Novare deploy, when that run finished and a link to it. Hosts with a run that waits for your approval or failed come first.

A failed, skipped or replaced run leaves the last success as it was, and a host without one says so. A deploy you run yourself doesn't count. The list has every host Novare has seen, so one you removed from your inventory stays on it.

## What you can do there

The buttons approve, retry and skip runs, and pause and resume the queue, under the same rules as [the commands](queue.md#commands). The page asks you to confirm a skip.

An approval covers the run and commit that the page showed, so if a newer merge replaced that run, nothing is approved. A run you approve here records "the web page" as who approved it.

## Who can use it

The page has no sign-in, so it listens only on the computer that runs Novare, and no setting changes that.

**Every user of that computer can open the page and press its buttons, which can start a deploy.** They can also read the output of runs, which can hold secrets that a playbook printed. A button works only from the page itself, so another website can't press it through your browser.

## See it from another computer

Forward the port over SSH, then open the same address there:

```sh
ssh -L 8731:127.0.0.1:8731 you@novare.example.com
```

While the port is forwarded, every user of the computer you forwarded it to can also open the page, press its buttons and read the output.

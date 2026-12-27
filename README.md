# Novare

Novare deploys your Ansible playbooks after you merge a change. It works out which playbooks and hosts the merge affects, runs the ones you allow, and asks first for the rest.

Novare is at the planning stage: there is no code or release yet.

## Planned

- **Deploys after a merge.** Each host is set to deploy by itself or to wait for your approval.
- **One queue.** Runs go one at a time, and a failure holds back only the runs that depend on it.
- **History and logs.** Every run is kept, with its output and what changed.
- **A web page.** See the queue, and approve, retry or skip a run.
- **Messages.** Hear about a run that failed or needs your approval.

## Your repo

Novare expects your Ansible repo to follow one layout, close to Ansible's own sample. [How to lay out your Ansible repo](docs/layout.md) describes it, and [example](example) is a small repo that follows it.

## Licence

Novare is free software under the GNU General Public License, version 3 or any later version. The full text is in [LICENSE](LICENSE).

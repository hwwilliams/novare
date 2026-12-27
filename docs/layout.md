# How to lay out your Ansible repo

Novare reads your Ansible repo to work out what a merge should deploy. It can only do that reliably when the repo has one clear shape, so it asks for the layout on this page.

Most of it is [Ansible's own sample layout](https://docs.ansible.com/ansible/latest/tips_tricks/sample_setup.html). A repo that follows this page still works with plain `ansible-playbook`, with or without Novare. The [example](../example) folder is a small repo laid out this way.

Novare is at the planning stage. This page describes what it will expect.

## The folders

```text
novare.yml              marks the repo as one Novare can deploy
ansible.cfg
requirements.yml        roles and collections from other people, with exact versions
inventory/
  hosts.yml             every host, and the groups it's in
  group_vars/<group>/   settings shared by a group
  host_vars/<host>/     settings for one host
playbooks/              what each host should be
operations/             jobs you start on purpose
roles/                  your own roles
```

## The four rules

Novare won't deploy from a repo that breaks one of these. `novare check` will list each problem and how to fix it.

### 1. Each host belongs to exactly one playbook

To see what a machine should be, you open one file. It also means a deploy is always one playbook run on some of its hosts, so two deploys never disagree about the same machine.

- A playbook targets a group, not a host's name. A second host then needs a line in the inventory and no new playbook.
- A host with two jobs has one playbook that lists both roles.
- A playbook can hold several plays, as long as no other playbook targets the same hosts.
- A host in the inventory without a playbook is fine. Novare leaves it alone.

### 2. Playbooks only list roles

The work goes in roles, and settings go in the inventory or in a role's defaults. A play can still say how to run, for example with `serial` or `max_fail_percentage`. Where something has to happen before or after the roles, `pre_tasks` and `post_tasks` can bring in a role.

A role keeps its own templates and files. A file shared from outside the role hides what the role depends on.

### 3. Everything in `playbooks/` can be deployed

Unfinished work stays on a branch until it's ready. There's no folder or group for "not yet", so a merge always means the change is ready to go out.

### 4. Deploying and one-off jobs are kept apart

`playbooks/` says what a host should be, and running one again changes nothing unless something is different. `operations/` holds jobs such as updating packages or restoring a backup. A merge never starts one of those.

## Recommended, not required

- **Name an app's role, group and playbook the same,** such as `whoami`. In Ansible, group names can't contain a hyphen, so use an underscore in all three.
- **Give hosts names that differ from their groups,** such as `whoami-01.example.com`. Ansible warns when a host and a group share a name.
- **Put shared setup in a few roles,** such as `base` for every host and `docker_host` for hosts that run containers, rather than repeating the same long list in each playbook.
- **Start each role's variables with the role's name,** as in `whoami_port`. A change to that variable then clearly belongs to that role.
- **Install other people's roles from `requirements.yml`,** each with an exact version, and leave them out of the repo. An update is then a one-line change.
- **Keep secrets in files encrypted with Ansible Vault,** next to the settings they belong with, such as `host_vars/<host>/vault.yml`.

## What a merge deploys

| You change | Novare deploys |
| --- | --- |
| A role | Every playbook that uses it, on all its hosts |
| A playbook | That playbook, on all its hosts |
| A file in `host_vars/<host>/` | That host |
| A file in `group_vars/<group>/` | The group's hosts whose roles use the changed setting |
| `hosts.yml` | The hosts whose groups or settings changed |
| A role's version in `requirements.yml` | Every playbook that uses that role |
| `operations/`, documentation | Nothing |

When Novare can't tell what a change affects, it asks you instead of guessing. That includes `ansible.cfg`, a collection's version, and an encrypted file that several hosts use.

## Which hosts deploy by themselves

Set `novare_policy` in the inventory, for a group or for one host:

- `auto`: deploy after the merge.
- `ask`: wait for your approval. A host with no policy does this.

```yaml
# inventory/group_vars/docker_hosts/novare.yml
novare_policy: auto
```

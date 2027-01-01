# How to lay out your Ansible repo

Novare reads your Ansible repo to work out what a merge should deploy. It can only do that reliably when the repo has one clear shape, so it asks for the layout on this page.

Most of it is [Ansible's own sample layout](https://docs.ansible.com/ansible/latest/tips_tricks/sample_setup.html). A repo that follows this page still works with plain `ansible-playbook`, with or without Novare. The [example](../example) folder is a small repo laid out this way.

## Check your repo

Run this in your Ansible repo. It needs [uv](https://docs.astral.sh/uv/), and it only reads files.

```sh
uvx --from git+https://github.com/hwwilliams/novare novare check
```

It lists the places where the repo breaks a rule, and how to fix them. The check doesn't read your `ansible.cfg`, so a `roles_path` or `inventory` set there doesn't change the result.

## The folders

```text
ansible.cfg
requirements.yml        roles and collections from other people, with exact versions
inventory/
  hosts.yml             every host, and the groups it's in, as YAML
  group_vars/<group>/   settings shared by a group
  host_vars/<host>/     settings for one host
playbooks/              what each host should be
operations/             jobs you start on purpose
roles/                  your own roles
```

`novare check` refuses these host and group names:

- `.` and `..`
- a name with a slash
- a name with a character that can't be printed, such as a non-breaking space
- a name with an environment variable that's set, such as `$HOME`
- a host name that starts with `!` or `&`, because a run for that host could reach other hosts
- a name that starts or ends with a space, for a host that a playbook targets

It also refuses a setting in an inventory file when YAML reads its name as a number, true, false or null, such as `80` or `on`.

## The four rules

Novare won't deploy from a repo that breaks one of these. `novare check` can find most problems. It can't see these:

- unfinished work in `playbooks/`
- a one-off job written as a playbook in `playbooks/`
- a role that uses a file from outside its own folder

### 1. Each host belongs to exactly one playbook

To see what a machine should be, you open one file. It also means a deploy is always one playbook run on some of its hosts, so two deploys never disagree about the same machine.

- A playbook targets a group, not a host's name. A second host then needs a line in the inventory and no new playbook. Leaving a group out, as in `docker_hosts:!wiki`, is fine.
- A host with two jobs has one playbook that lists both roles.
- A playbook can hold several plays, as long as no other playbook targets the same hosts.
- A host in the inventory without a playbook is fine. Novare leaves it alone.

### 2. Playbooks only list roles

The work goes in roles, and settings go in the inventory or in a role's defaults. A play can still say how to run, for example with `serial` or `max_fail_percentage`. It can't hold `vars`, `environment` or `module_defaults`, because those are settings. Where something has to happen before or after the roles, `pre_tasks` and `post_tasks` can bring in a role.

Novare runs each playbook by itself, so a playbook that only imports others, such as `site.yml`, stays outside `playbooks/`.

A role keeps its own templates and files. A file shared from outside the role hides what the role depends on.

### 3. Everything in `playbooks/` can be deployed

Unfinished work stays on a branch until it's ready. There's no folder or group for "not yet", so a merge always means the change is ready to go out. Playbooks sit directly in `playbooks/`, because Novare doesn't look in folders below it. A playbook's file name has to be UTF-8.

### 4. Deploying and one-off jobs are kept apart

`playbooks/` says what a host should be, and running one again changes nothing unless something is different. `operations/` holds jobs such as updating packages or restoring a backup. A merge never starts one of those.

## Recommended, not required

- **Name an app's role, group and playbook the same,** such as `whoami`. In Ansible, group names can't contain a hyphen, so use an underscore in all three.
- **Give hosts names that differ from their groups,** such as `whoami-01.example.com`. When a playbook targets a name that a host and a group share, Ansible picks the host, so `novare check` reports it.
- **Put shared setup in a few roles,** such as `base` for every host and `docker_host` for hosts that run containers, rather than repeating the same long list in each playbook.
- **Start each role's variables with the role's name,** as in `whoami_port`. A change to that variable then clearly belongs to that role.
- **Install other people's roles from `requirements.yml`,** each with an exact version, and leave them out of the repo. An update is then a one-line change.
- **Keep secrets in files encrypted with Ansible Vault,** next to the settings they belong with, such as `host_vars/<host>/vault.yml`.

## What a merge deploys

Use `novare plan BEFORE [AFTER]` with the Git revisions on either side of a merge. Novare checks the layout at `AFTER` first. Run it from your repo or pass `--repo PATH`.

| You change | Novare plans a run for |
| --- | --- |
| A role | Every playbook that uses it, on all its hosts. This includes roles brought in by other roles. |
| A playbook | That playbook, on all its hosts |
| A host variables file | That host, if it has a playbook |
| A group variables file | The group's hosts whose roles or plays use the changed setting |
| `hosts.yml` or another inventory source | Hosts that are new or whose groups or settings changed, if they have a playbook |
| A role's version or source in `requirements.yml` | Every playbook that uses that role |
| A collection in `requirements.yml` | Every playbook |
| `operations/`, documentation, and a role's tests | Nothing |

You can put variables in one file, such as `group_vars/web.yml`, or in a folder, such as `group_vars/web/`. The `all` group covers every host. Changes to comments, spacing, key order, or Novare inventory settings alone call for no run. The order of a group's hosts is the exception, because `groups['web'] | first` depends on it. A new order runs the hosts whose play or role reads `hostvars`, `groups` or the list of the play's hosts, or whose roles Novare can't follow. The order of `all` doesn't count, because it only follows how the groups are written.

Keep only one of the two for each name, because Ansible reads just one. A `group_vars/web/` folder makes it skip `group_vars/web.yml`. When a merge makes Ansible skip a variables file that's still there, or read one it skipped before, Novare asks for approval for every host the file covers, and for a run that delegates to one of them. It asks even if the file only holds Novare settings, because one of them could be `novare_policy`.

When Novare can't tell which hosts a change reaches, it runs every host the change might reach, and each one's policy decides whether it asks. A change to a group variable runs the hosts whose playbook uses an installed role, reads `hostvars`, or looks up a variable by a name built at run time. So does a change to a group variable for a role with a template that sets its own Jinja markers, such as `variable_start_string`, because Novare can't tell what it reads. A playbook runs after a change to any role or group variable when Novare can't follow one of its roles. That happens when it uses a role by path or by a name built at run time, or when Novare can't read the role. A change to a variables file that's encrypted whole, or that Novare can't read, counts for every host the file covers. A host also runs after a change to another host's settings when its play or role reads `hostvars`, `groups` or the list of the play's hosts, or when Novare can't follow one of its roles. Novare doesn't look inside installed roles for this.

A change to an `ansible_*` setting in a variables file reaches every host the file covers. So does a change to a variable that one of those settings uses, whether the setting is in the inventory or in a role's defaults or variables.

Novare reports changes it can't tie to a run, such as changes to `ansible.cfg` or settings for a host that left the inventory. When `novare serve` plans a merge, it prints one line for each of these changes, even when the merge calls for no run. These reports don't make any run ask for approval. A run already queued for a host with an open failure does wait for your approval once a merge leaves that host without a playbook.

## Which hosts deploy by themselves

`novare plan` marks runs as `auto` or `ask`. Set `novare_policy` in the inventory, for a group or for one host:

- `auto`: deploy after the merge.
- `ask`: wait for your approval. A host with no policy does this.

```yaml
# inventory/group_vars/docker_hosts/novare.yml
novare_policy: auto
```

Novare follows Ansible's order when a host has more than one value. A host's own value wins over any group's. Between groups, a value in `group_vars/` wins over one written in an inventory file, even when the file in `group_vars/` is for `all`.

This is Ansible's default order, and Novare always uses it. If your `ansible.cfg` sets `precedence` or `hash_behaviour`, Novare can miss that a merge needs a run or your approval.

Keep `novare_policy` and `novare_allow` in a plain file. Novare can't read a file that's encrypted whole, so it doesn't see a setting there. When a merge turns a host from `ask` to `auto` and also encrypts one of its variables files, Novare still asks, because that file may hold the policy.

Novare doesn't judge what a change does to your software. On an `auto` host, these deploy as soon as you merge them: a major update, a database upgrade, a role or image from a new address, a change to how Ansible connects, and a change inside a wholly encrypted variables file. Read a change before you merge it, or set the host to `ask`.

Delegation can also require approval. A `delegate_to` target is exempt if it is a literal name in the inventory with an `auto` policy, `localhost`, `127.0.0.1`, or the host itself. When Novare can't follow a play's roles, it checks the delegation in all of your own roles. It can't see a `delegate_to` in a task file that's encrypted whole, or in a role outside `roles/`. To lift the reason for delegation, set `novare_allow: {all: [another host]}`.

An `ask` policy or an invalid setting always needs approval. Novare also asks if it can't read the policy. With `serial`, one host that needs approval makes the whole run ask. A host that waits for this reason keeps waiting until you approve or skip its run, even after the other host has deployed or no longer needs approval. If that run fails after you approve it, it stays failed until you `retry` or `skip` it. A later merge replaces it only if it changes something for that host, gives a new reason to ask, or rewrites the branch history.

Set `novare_critical: true` in the inventory for a host whose failure should stop the queue. It follows the same order as `novare_policy`. An invalid value counts as critical.

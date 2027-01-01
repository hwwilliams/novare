# What a merge deploys

Novare compares the repo before and after a merge, and plans runs for what changed. This page says which playbooks a change runs, and which runs ask for your approval.

To see the plan for a change, run `novare plan BEFORE [AFTER]` with the Git revisions on either side of it. `AFTER` defaults to `HEAD`. Novare checks [the layout](layout.md) at `AFTER` first. Run the command from your repo or pass `--repo PATH`.

## What each change runs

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

### Inventory and variables files

You can put variables in one file, such as `group_vars/web.yml`, or in a folder, such as `group_vars/web/`. The `all` group covers every host.

Keep only one of the two for each name, because Ansible reads just one. A `group_vars/web/` folder makes it skip `group_vars/web.yml`. When a merge makes Ansible skip a variables file that's still there, or read one it skipped before, Novare asks for approval for every host the file covers. It also asks for a run that delegates to one of them. It asks even if the file only holds Novare settings, because one of them could be `novare_policy`.

Changes to comments, spacing, key order, or Novare inventory settings alone call for no run. The order of a group's hosts is the exception, because `groups['web'] | first` depends on it. A new order runs the hosts whose play or role reads `hostvars`, `groups` or the list of the play's hosts. It also runs the hosts whose roles Novare can't follow. The order of `all` doesn't count, because it only follows how the groups are written.

A change to an `ansible_*` setting in a variables file reaches every host the file covers. So does a change to a variable that one of those settings uses, whether the setting is in the inventory or in a role's defaults or variables.

### When Novare can't tell which hosts a change reaches

It then runs every host the change might reach, and each one's policy decides whether it asks. Novare can't follow a role that's used by path or by a name built at run time, or that it can't read.

- A change to a group variable runs the hosts whose playbook uses an installed role, reads `hostvars`, or looks up a variable by a name built at run time. The same goes for a role with a template that sets its own Jinja markers, such as `variable_start_string`, because Novare can't tell what it reads.
- A playbook runs after a change to any role or group variable when Novare can't follow one of its roles.
- A change to a variables file that's encrypted whole, or that Novare can't read, counts for every host the file covers.
- A host also runs after a change to another host's settings when its play or role reads `hostvars`, `groups` or the list of the play's hosts, or when Novare can't follow one of its roles. Novare doesn't look inside installed roles for this.

### Changes that no run covers

Novare reports changes it can't tie to a run, such as changes to `ansible.cfg` or settings for a host that left the inventory. When `novare serve` plans a merge, it prints one line for each of these changes, even when the merge calls for no run. These reports don't make any run ask for approval. A merge that leaves a host [without a playbook](queue.md#when-a-host-loses-its-playbook) can still hold a run that's already queued.

## Which hosts deploy by themselves

`novare plan` marks runs as `auto` or `ask`. Set `novare_policy` in the inventory, for a group or for one host:

- `auto`: deploy after the merge.
- `ask`: wait for your approval. A host with no policy does this.

```yaml
# inventory/group_vars/docker_hosts/novare.yml
novare_policy: auto
```

**Novare doesn't judge what a change does to your software.** On an `auto` host, these deploy as soon as you merge them:

- a major update
- a database upgrade
- a role or image from a new address
- a change to how Ansible connects
- a change inside a wholly encrypted variables file

Read a change before you merge it, or set the host to `ask`.

### When a host has more than one value

Novare follows Ansible's order. A host's own value wins over any group's. Between groups, a value in `group_vars/` wins over one written in an inventory file, even when the file in `group_vars/` is for `all`.

This is Ansible's default order, and Novare always uses it. If your `ansible.cfg` sets `precedence` or `hash_behaviour`, Novare can miss that a merge needs a run or your approval.

### Keep the setting where Novare can read it

Keep `novare_policy` and `novare_allow` in a plain file. Novare can't read a file that's encrypted whole, so it doesn't see a setting there. When a merge turns a host from `ask` to `auto` and also encrypts one of its variables files, Novare still asks, because that file may hold the policy.

## What else makes a run ask

A run always asks when a host's policy is `ask`, a setting is invalid or Novare can't read the policy. What happened earlier in the queue can make a run ask too, such as a [skipped run](queue.md#commands), a [revert of a failed run](queue.md#roll-back-a-deploy) or an [open failure](queue.md#when-novare-stops-during-a-run).

### Delegation

A `delegate_to` target can make a run require approval. The target is exempt if it is `localhost`, `127.0.0.1`, the host itself, or a literal name in the inventory with an `auto` policy. To lift this reason, set `novare_allow: {all: [another host]}`.

When Novare can't follow a play's roles, it checks the delegation in all of your own roles. It can't see a `delegate_to` in a task file that's encrypted whole, or in a role outside `roles/`.

### `serial`

With `serial`, one host that needs approval makes the whole run ask. A host that waits for this reason keeps waiting until you approve or skip its run, even after the other host has deployed or no longer needs approval. If that run fails after you approve it, it stays failed until you `retry` or `skip` it. A later merge replaces it only if it changes something for that host, gives a new reason to ask, or rewrites the branch history.

## Critical hosts

Set `novare_critical: true` in the inventory for a host whose failure should stop the queue. It follows the same order as `novare_policy`. An invalid value counts as critical.

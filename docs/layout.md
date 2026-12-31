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
| A collection in `requirements.yml` | Every playbook, after approval |
| `operations/`, documentation, and a role's tests | Nothing |

You can put variables in one file, such as `group_vars/web.yml`, or in a folder, such as `group_vars/web/`. The `all` group covers every host. Changes to comments, spacing, key order, or Novare inventory settings alone call for no run.

Keep only one of the two for each name, because Ansible reads just one. A `group_vars/web/` folder makes it skip `group_vars/web.yml`. When a merge makes Ansible skip a variables file that's still there, or read one it skipped before, Novare asks for approval for every host the file covers, and for a run that delegates to one of them. It asks even if the file only holds Novare settings, because one of them could be `novare_policy`.

When Novare can't tell which hosts a change reaches, it asks you. For example, it asks before running playbooks that might use a setting through an installed role or a variable name built at run time. A playbook also needs approval if it uses a role by path. A change to an `ansible_*` setting in a variables file, or to a wholly encrypted group variables file, needs approval for the hosts it covers. A role that reads another host's settings can also need approval after an inventory change. So can a run for a host whose `ansible_*` settings read them, although such a setting alone plans no run.

An inventory change needs approval when it changes the `ansible_*` settings a host really gets, or a variable they use. Novare takes `hosts.yml` and the variables files together, so a move between groups that keeps those settings doesn't need it. It can't read a wholly encrypted group variables file, so it asks when a change alters which other settings take that file's place, or when a host that moves gains or loses such a file. It also asks when a host moves and one of its `ansible_*` settings uses something the move can change: `group_names`, `groups`, `hostvars`, an `ansible_play_*` variable, a variable looked up by name, the `inventory_hostnames` lookup or a variable that one of your roles defines. Where the playbook uses an installed role, that includes any variable the inventory doesn't set.

The `ansible_*` settings in your own roles' defaults and vars count too. A planned run needs approval when a merge changes one of them, or a variable that one of the host's `ansible_*` settings uses. It also needs approval when the host gains or loses a role that has such a setting or variable. A setting that reads `hostvars` or `vars` also uses the names it has in quotes or after a dot. For example, `lookup('vars', 'address')` uses `address`. Novare can't follow a name that's only put together while Ansible runs, such as `'address_' ~ site`. None of this adds a run.

The `remote_user`, `port` and `connection` keywords count too: on a play (also as `user`), on a role entry or a meta dependency, and on a task that brings in a role, including its `apply`. A role that another one brings in runs with that one's keywords. A planned run needs approval when a merge changes what a host or one of its roles runs with, or a variable these keywords use. The inventory may override a keyword, and Novare asks all the same. None of this adds a run either. Novare doesn't follow `become` settings written as keywords, or keywords on a role's other tasks.

Novare reports changes it can't tie to a run, such as changes to `ansible.cfg` or settings for a host that left the inventory. These reports don't make any run ask for approval. A run already queued for a host with an open failure does wait for your approval once a merge leaves that host without a playbook.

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

Keep `novare_policy` and `novare_allow` in a plain file. Novare can't read a file that's encrypted whole, so it doesn't see a setting there.

An `auto` host still asks for a major update, including a change to the second number in a version starting with zero. It also asks when a version goes backwards, an image changes repositories, a database version or image changes, a role or playbook loses an image, or the versions can't be compared. A host also asks when `requirements.yml` points an installed role at another address, even if the version stays the same.

Novare compares the values each host would use before and after the merge. Inventory settings override role defaults, and role vars take precedence over both. Novare checks variables whose names end in `_version`, `_tag` or `_image`. It also checks variables that an image, or a `_version` or `_tag` variable, refers to, even through other variables. It can't follow a name that's only put together while Ansible runs, such as `vars['release_' ~ site]`. The plan prints a variable's value when its name ends in `_version`, `_tag` or `_image`, or an image names it. Such a value still shows as `<hidden>` if it's more than a version or part of an image, such as a list of settings written as text. For a variable that Novare reaches only through another one, the plan prints only a version with a dot, such as `1.4`. This keeps a password that sits beside an image out of the plan.

Novare can't follow every image. Examples are a loop's `item`, a whole container passed as one variable, a variable that `set_fact`, `register` or a task's `vars` sets, `${TAG}` in a compose file, and a Jinja block that goes on below its `image:` line. A host with such an image asks when a merge changes a variable that Novare doesn't compare as a version, or one it compares only because a `_version` or `_tag` variable uses it. It also asks when a merge changes a file that does more than set variables, such as a task or a template, or when two of its roles disagree on a variable. Novare can't tell which database such an image holds, though. So a minor database update through a variable such as `pg_version` runs without approval when the image that uses it sits in a list or a container kept in a variable.

A compose template with Jinja often isn't valid YAML until Ansible fills it in, so Novare reads its `image:` lines one by one. Switching a YAML alias such as `*pg16` to `*pg17` then changes the image that runs without changing any of those lines. So Novare asks when a merge changes, adds or removes an alias in such a template. It leaves out an alias under a service's `deploy`, `environment`, `healthcheck`, `labels`, `logging`, `networks`, `ports` or `volumes`, which can't pick the image. `novare_allow` can't lift this reason.

Use `novare_allow` to lift one of those reasons. Name the image, version variable or role as shown by the plan. The plan names an image without its tag, such as `example.com/web`. Put quotes around a name that holds `{{ }}`. Use `all` to lift a reason for every step on that host.

```yaml
novare_allow: {all: [major version], app_version: [database]}
```

Delegation can also require approval. A `delegate_to` target is exempt if it is a literal name in the inventory with an `auto` policy, `localhost`, `127.0.0.1`, or the host itself. To lift the reason for delegation, set `novare_allow: {all: [another host]}`.

An `ask` policy, an invalid setting or uncertainty about which runs the change affects always needs approval. Novare also asks if it can't read the policy or if a version may have changed in a file it can't read. With `serial`, one host that needs approval makes the whole run ask. A host that waits for this reason keeps waiting until you approve or skip its run, even after the other host has deployed or no longer needs approval.

Set `novare_critical: true` in the inventory for a host whose failure should stop the queue. It follows the same order as `novare_policy`. An invalid value counts as critical.

# Example repo

A small Ansible repo in [the layout Novare expects](../docs/layout.md). The hosts and addresses are made up.

- `whoami-01` runs one container and deploys by itself after a merge.
- `dns-01` and `dns-02` answer DNS. They wait for approval and are deployed one at a time, so one keeps answering if the other fails.

To check it without connecting to anything:

```sh
ansible-galaxy install -r requirements.yml
ansible-playbook --syntax-check playbooks/*.yml operations/*.yml
```

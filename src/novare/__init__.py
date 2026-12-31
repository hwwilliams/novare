"""Deploys your Ansible playbooks after a merge."""

import os
from pathlib import Path

# Ansible reads its settings once, when it's first imported. By default they come from the current folder's
# ansible.cfg, which can name plugins that Ansible then runs. Novare reads repos with settings of its own, so
# that looking at a repo never runs anything from it. Starting ansible-playbook needs the user's settings, so
# it must not inherit these.
USER_ENVIRONMENT = dict(os.environ)
for _name in [name for name in os.environ if name.startswith("ANSIBLE_")]:
    del os.environ[_name]
os.environ["ANSIBLE_CONFIG"] = str(Path(__file__).with_name("ansible.cfg"))


class NovareError(Exception):
    """An error whose text is all the user needs to see."""

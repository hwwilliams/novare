import subprocess
import textwrap

import pytest

FILES = {
    "novare.yml": "layout: 1",
    "requirements.yml": """
        roles:
          - {name: example.docker, version: 1.0.0}
          - src: https://git.example.com/firewall.git
        """,
    "inventory/hosts.yml": """
        docker_hosts: {children: {wiki: }}
        wiki: {hosts: {wiki-01.example.com: , wiki-02.example.com: }}
        dns: {hosts: {dns-01.example.com: }}
        """,
    "inventory/group_vars/wiki/vault.yml": "$ANSIBLE_VAULT;1.1;AES256\n6162",
    "roles/base/tasks/main.yml": "[]",
    "roles/wiki/tasks/main.yml": "[]",
    "playbooks/wiki.yml": """
        - name: Wiki
          hosts: wiki
          become: true
          pre_tasks:
            - ansible.builtin.import_role: {name: base, tasks_from: before}
          roles: [example.docker, firewall, {role: wiki, tags: app}]
        """,
    "playbooks/dns.yml": """
        - {name: DNS, hosts: "dns:!wiki", serial: 1, roles: [base]}
        """,
}


@pytest.fixture
def write_repo(tmp_path):
    """Writes a repo that follows the layout, with some files changed. A file that's None is left out."""

    def write(changes=None):
        for name, content in {**FILES, **(changes or {})}.items():
            if content is not None:
                path = tmp_path / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(textwrap.dedent(content))
        return tmp_path

    return write


def git(root, *args):
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def history(tmp_path):
    git(tmp_path, "init")
    git(tmp_path, "config", "user.name", "Example")
    git(tmp_path, "config", "user.email", "dev@example.com")
    git(tmp_path, "config", "commit.gpgsign", "false")

    def save(parent=None):
        git(tmp_path, "add", "--all")
        tree = git(tmp_path, "write-tree")
        commit = git(
            tmp_path, "commit-tree", tree, "-m", "Save files", *([] if parent is None else ["-p", parent])
        )
        git(tmp_path, "update-ref", "HEAD", commit)
        return commit

    return tmp_path, save

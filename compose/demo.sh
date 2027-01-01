#!/bin/sh
# Makes a small Ansible repo whose one host is the container itself, and commits changes to it.
# `demo.sh create` makes it. `demo.sh change` commits a change that Novare deploys.
set -eu
repo="$HOME/demo"

commit() {
    git -C "$repo" add --all
    git -C "$repo" -c user.name=Demo -c user.email=demo@example.com commit --quiet --message "$1"
}

case "${1:-}" in
create)
    if [ -e "$repo" ]; then
        echo "$repo already exists."
        exit 0
    fi
    # Built beside it and moved into place, so an interrupted `create` can be run again
    final=$repo
    repo=$final.new
    rm -rf "$repo"
    mkdir -p "$repo/inventory/group_vars" "$repo/playbooks" "$repo/roles/demo/tasks"
    git -C "$repo" init --quiet --initial-branch main
    printf '[defaults]\n' > "$repo/ansible.cfg"
    cat > "$repo/inventory/hosts.yml" <<'YAML'
demo:
  hosts:
    demo.example.com:
      ansible_connection: local
      ansible_python_interpreter: "{{ ansible_playbook_python }}"
YAML
    printf 'demo_release: 1\n' > "$repo/inventory/group_vars/demo.yml"
    printf -- '- {hosts: demo, gather_facts: false, roles: [demo]}\n' > "$repo/playbooks/demo.yml"
    cat > "$repo/roles/demo/tasks/main.yml" <<'YAML'
- name: Record the release in the container
  ansible.builtin.copy:
    content: "release {{ demo_release }}\n"
    dest: "{{ lookup('ansible.builtin.env', 'HOME') }}/deployed"
    mode: "0644"
YAML
    commit "Start the demo"
    mv "$repo" "$final"
    echo "Made $final."
    ;;
change)
    file="$repo/inventory/group_vars/demo.yml"
    release=$(($(sed -n 's/^demo_release: //p' "$file") + 1))
    printf 'demo_release: %s\n' "$release" > "$file"
    commit "Release $release"
    echo "Committed release $release."
    ;;
*)
    echo "usage: demo.sh create|change" >&2
    exit 2
    ;;
esac

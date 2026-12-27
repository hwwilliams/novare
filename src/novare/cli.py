"""The `novare` command."""

import argparse
from importlib.metadata import version


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="novare", description="Deploys your Ansible playbooks after a merge."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('novare')}")
    parser.parse_args(args)
    parser.print_help()
    return 0

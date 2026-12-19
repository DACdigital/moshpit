import sys


def main() -> None:
    from moshpit import startup

    startup.scrub_forge_env()  # first: nothing else may start with a forge token in the process environment
    from moshpit.cli import main as cli_main

    sys.exit(cli_main())

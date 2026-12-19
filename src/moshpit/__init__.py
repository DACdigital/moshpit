import sys


def main() -> None:
    from moshpit import startup

    try:
        startup.refuse_forge_env()  # first: nothing else may run with a forge token in the process environment
    except startup.StartupRefused as e:
        print(f"moshpit: {e}", file=sys.stderr)
        sys.exit(2)
    from moshpit.cli import main as cli_main

    sys.exit(cli_main())

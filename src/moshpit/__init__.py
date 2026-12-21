import sys
from importlib.metadata import PackageNotFoundError, version as _installed_version

try:
    __version__ = _installed_version("moshpit")  # the one place the version is read: git tags, through the build
except PackageNotFoundError:
    __version__ = "0.0.0"


def main() -> None:
    from moshpit import startup

    try:
        startup.refuse_forge_env()  # first: nothing else may run with a forge token in the process environment
    except startup.StartupRefused as e:
        print(f"moshpit: {e}", file=sys.stderr)
        sys.exit(2)
    from moshpit.cli import main as cli_main

    sys.exit(cli_main())

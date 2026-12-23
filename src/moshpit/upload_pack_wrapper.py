"""The upload command of the mirror import (`gitsafe.fetch_import`): git on the host starts this file instead of
`git-upload-pack`, and it starts the sandbox that runs upload-pack on the agent repo, on git's own stdin and stdout.

It decides nothing. The whole command (the sandbox, its mounts, the upload-pack call) was built by moshpit and written
to a file in a private dir that no agent can write; `argv[1]` names that file. The repo git appends as `argv[2]` is not
read. The sandbox's bind fds are inherited through git. It imports nothing from moshpit, so it runs with `python -I`.
"""

import json
import subprocess
import sys


def main(plan: str) -> int:
    with open(plan, encoding="utf-8") as f:  # moshpit's own file, written for this one call
        command = json.load(f)
    return subprocess.run(command, close_fds=False, check=False).returncode  # the caller's limits bound the group


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))

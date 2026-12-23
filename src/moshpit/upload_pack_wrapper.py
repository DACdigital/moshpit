"""The upload command of the mirror import (`gitsafe.fetch_import`): git on the host starts this file instead of
`git-upload-pack`, and it starts the sandbox that runs upload-pack on the agent repo, on git's own stdin and stdout.

It decides nothing but one limit: it passes upload-pack's output on and stops the upload when that is over the plan's
`max_bytes`, leaving the file `over` for the caller. git has no such limit for a fetch. The whole command (the sandbox, its mounts, the upload-pack call) was built by moshpit and written
to a file in a private dir that no agent can write; `argv[1]` names that file. The repo git appends as `argv[2]` is not
read. The sandbox's bind fds are inherited through git. It imports nothing from moshpit, so it runs with `python -I`.
"""

import json
import os
import subprocess
import sys
from typing import IO, cast


def main(plan: str) -> int:
    with open(plan, encoding="utf-8") as f:  # moshpit's own file, written for this one call
        spec = json.load(f)
    sent = 0
    # git's stdin goes straight to upload-pack; the caller's limits bound the group
    with subprocess.Popen(spec["command"], stdout=subprocess.PIPE, close_fds=False) as upload:
        output = cast(IO[bytes], upload.stdout).fileno()  # a pipe: asked for just above
        while chunk := os.read(output, 65536):
            sent += len(chunk)
            if sent > spec["max_bytes"]:
                os.close(os.open(spec["over"], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                upload.kill()
                return 1
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
    return upload.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))

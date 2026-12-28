"""Where moshpit's own pictures of a task are kept (flow/pictures.py takes them): `pictures/<project>/<task>/` in its
data folder, which no run and no project command can read or write. The record beside them is written by this module
only, and it is what says that a picture is moshpit's: never a file or folder name. A task keeps its latest result."""

import json
import logging
from pathlib import Path

from moshpit.flow.pictures import Taken
from moshpit.safe_read import ReadError, make_dirs_under, read_bytes_under, rmtree_under, write_bytes_under

log = logging.getLogger(__name__)
RECORD = "record.json"


def save(data_dir: Path | str, pid: str, tid: str, taken: Taken, at: str, inputs: dict | None = None) -> None:
    """Replace what is kept for the task. `inputs`: what the pictures were made from besides the commit. The record is
    written last: without it there is no result. OSError or
    ReadError when it cannot be written."""
    Path(data_dir).mkdir(parents=True, exist_ok=True)  # the operator's folder, the root of the write
    make_dirs_under(data_dir, ("pictures", pid))
    rmtree_under(data_dir, ("pictures", pid), tid)
    shots = []
    for n, shot in enumerate(taken.shots, 1):
        name = f"{taken.commit[:12]}-{n}.png"  # an old address never gives a newer commit's picture
        write_bytes_under(data_dir, ("pictures", pid, tid), name, shot.png)
        shots.append({"file": name, "page": shot.page, "reached": shot.reached, "size": shot.size})
    record = {"kind": "moshpit", "commit": taken.commit, "at": at, "reason": taken.reason,
              "old_packages": taken.old_packages, "inputs": inputs, "shots": shots}
    write_bytes_under(data_dir, ("pictures", pid, tid), RECORD, json.dumps(record).encode())


def record(data_dir: Path | str, pid: str, tid: str) -> dict | None:
    """The task's latest result. None when there is none, or when it cannot be read."""
    try:
        got = json.loads(read_bytes_under(data_dir, ("pictures", pid, tid), RECORD))
    except (ReadError, OSError, ValueError) as e:
        log.debug("no picture record for task %s: %s", tid, type(e).__name__)
        return None
    return got if isinstance(got, dict) and isinstance(got.get("shots"), list) else None


def picture(data_dir: Path | str, pid: str, tid: str, name: str) -> bytes | None:
    """One picture that the record names, None for every other name."""
    kept = record(data_dir, pid, tid)
    if kept is None or name not in [s.get("file") for s in kept["shots"] if isinstance(s, dict)]:
        return None
    try:
        return read_bytes_under(data_dir, ("pictures", pid, tid), name)
    except (ReadError, OSError):
        return None

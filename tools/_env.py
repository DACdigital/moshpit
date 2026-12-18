"""Seat environment handling shared by the tools/ scripts, so a session never inherits an outer login."""

import os
from pathlib import Path


def wipe_env() -> None:
    """Drop ANTHROPIC_/CLAUDE_/CLAUDECODE vars and point CLAUDE_CONFIG_DIR at the seat login in ~/.claude."""
    for k in list(os.environ):
        if k.startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE")):
            del os.environ[k]
    os.environ["CLAUDE_CONFIG_DIR"] = str(Path.home() / ".claude")
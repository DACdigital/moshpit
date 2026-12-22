"""Read-only access to Claude Code session files: `locate` (which sessions belong to a repo) and `reader`
(streaming reads of one session file). Nothing here writes and nothing calls it yet."""

SESSION_MAX_BYTES = 64 * 1024 * 1024  # the size cap of one session file: above it a file is skipped or refused
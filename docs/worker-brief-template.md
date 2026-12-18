# Worker brief rules

Leads paste these rules into every worker brief. Keep them as they are.

## 1. Edits and shell commands

- Use the Edit tool for file changes.
- Do not use Python heredocs, `sed -i`, or `echo` with redirects to change files.
- Allowed shell commands:
  - `git status`, `git diff`, `git add`, `git commit`, `git log`
  - `uv run pytest` with a path or `-k`
  - `ruff`
  - `mypy`
  - the repo check scripts
  - `gh pr create --draft`
  - `gh pr view`
- For anything else: report it to the lead. Do not work around it.

## 2. Done reports

- A done report must include test output: the command, and the pass and fail counts.
- The lead rejects a done report without test output.
- If a command was denied, say so.
- Never report done without running the tests.

## 3. No tracker IDs in code

- Do not put tracker IDs in code, tests, comments or config.
- A tracker ID is the project key (MOSH or MOCK), a dash, and a number. Also `L-` and a number.
- Tracker IDs go only in commit messages, branch names and PR titles.
- CI and pre-commit check `src/` and `tests/`. They fail on a tracker ID.

## 4. Commits and PR bodies

- Commit messages are one line. No body.
- No `Co-Authored-By` lines.
- No Claude or Anthropic attribution.
- No session links.
- The same rules apply to PR bodies.

## 5. Review reports

- The lead saves each review report to a file when it arrives. The file is for the PR.
- Review reports must not contain client data.
- Review reports must not contain AI attribution.

## 6. Local Qwen workers

- Run only the tests for your task. Do not run the full suite. CI or the lead runs it.
- Read files in ranges. Do not read whole large files.
- There is one local slot, with a 192k context.
- Run one Qwen worker at a time.

## 7. Finish

1. Commit.
2. Push.
3. Open a draft PR.
4. Send a short `[done]` message to the lead. Include the PR link and the test output.

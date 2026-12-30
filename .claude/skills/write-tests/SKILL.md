---
name: write-tests
description: Use when you write or change tests in this repo, or review them. It lists the rules that keep tests stable and meaningful: behaviour not internals, no dependence on time, one test entry point, failing test first.
---

# Write tests

## Run tests
- Only with `scripts/test.sh [pytest args]`: it sets the memory cap and a per-test timeout and
  makes and deletes the temp folder. Never `pytest` directly, never `--basetemp`.
- Never read from a device or pipe (`/dev/zero`) without a byte limit and a timeout.

## Behaviour, not internals
- Test what a caller gets: outputs, files, exit codes, the text a user sees, the audit row.
- Go through the public entry point (hook, route, adapter). Do not patch module attributes or
  call names with a leading underscore: such a test can pass on wrong behaviour.
- Flow tests use a real temporary repository, not a mocked git or file system. A fake belongs
  only at a real boundary (network, clock, external service): `tests/fakes.py`.
- Assert the exact reason or class of a refusal, not only "refused".
- Parametrize with fixed ids. A test name never depends on the machine, the time or a random
  value, because the suite runs in parts on different machines.

## No wall clock
- No `time.sleep`, `time.perf_counter`, `time.monotonic` or `time.time` (ruff `TID251`).
- Browser tests: no `wait_for_timeout(`. Wait for the condition: `expect(locator)...`, or
  `until` and `hold_open` from `tests/waiting.py`, or an `Event`.
- A wait limit is only a safety net. It is many times longer than the thing takes, and never
  the same time after which the thing happens by itself: a 30 s limit against a 30 s child
  proves nothing. Name both numbers in the test.
- "X happens after T" or "X never happens": pass a fake clock value, or count work.
- Cost and scaling: count work. Read a step counter (like `WORK` in the read-only guard) at n
  and at 2n.
- Ports come from the fixture or from port 0, never a fixed number.
- A helper you import must exist on main: `git grep -n "def <helper>" origin/main -- tests/`.

Check before you push: `grep -nE "wait_for_timeout\(|sleep\(" <your test files>` prints nothing.

## Failing test first
Write the test, see it fail for the right reason, commit it, then write the fix.
`scripts/fail-to-pass.sh --base origin/main --pr-body-file <body file>` shows that new tests
fail on the base. A test of behaviour main already has needs an exemption line with a true
reason in the PR body.

## Every guard has a test
How to fill the "red" column of the guard table in [finish-task](../finish-task/SKILL.md):

1. Copy the worktree to a scratch folder outside the repo and run `uv sync` in the copy.
2. `python -c "import moshpit; print(moshpit.__file__)"` must point into the copy. A copied
   `.venv` imports the original source, and then every removal looks like it survived.
3. Remove the line, or replace one operand with `True` (in an `and`) or `False` (in an `or`),
   with an editor tool, not `sed -i`. Run the test, see red, restore. One copy serves all rows.
4. Delete the copy.

A guard is a class of inputs: cover it with one table or property test, and add each bypass
found later as a row. Hypothesis runs with `derandomize=True` in pull requests. Add a control:
the refused input is really harmful, and normal inputs still pass.

## No hiding a flake
No retry, rerun, `skip` or `xfail` to get green, and no longer sleep or larger timeout as the
fix. A flaky test is a bug in the test or the code: find the cause, or report it.

## Safe data
- FAKE secrets only. Build values that look like keys from parts: one pushed full-looking key
  turns the secret audit red on every PR, also after the file is fixed.
- Tests never touch the real git config, `HOME`, `~/.ssh` or the network. Use a temporary
  `HOME` and repository (`tests/git_isolation.py`); `scripts/check-git-config.sh` stays green.
- Do not make a file unreadable with `chmod`: some CI jobs run as root, which reads it anyway.
  Make the call fail in the code (monkeypatch it with `PermissionError`).

## Migrations
Assert the effect (the column exists, old rows are converted, data is kept), never the schema
number.

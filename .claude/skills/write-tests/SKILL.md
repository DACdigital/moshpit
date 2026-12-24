---
name: write-tests
description: Use when you write or change tests in this repo, or review them. It lists the rules that keep tests stable and meaningful: behaviour not internals, no wall clock, one test entry point, failing test first.
---

# Write tests

Short rules. They exist because of real flakes, weak tests and one out-of-memory crash.

Builders and fixers: read this first. Answer the checklist questions for your tags before
ready ([rule](../../../docs/worker-brief-template.md)).

## Run tests

- Run only the tests for the code you changed. The full suite runs in CI and is the final gate.
- Run tests only with `scripts/test.sh [pytest args]`. It sets a memory cap and a
  per-test timeout. Do not call `pytest` directly.
- Do not pass `--basetemp`: `scripts/test.sh` makes the temp folder (in memory when there is
  room) and deletes it.
- Never read from a device or a pipe (for example `/dev/zero`) in a test without a byte
  limit and a timeout.

## Assert behaviour, not internals

- Test what the code does for a caller: inputs, outputs, files, exit codes.
- Do not patch module attributes. Do not call private names (a leading underscore).
  A test that does this breaks on a harmless refactor and can pass on wrong behaviour.
- Do not mock git or the file system in flow tests. Use a real temporary repository.
- Use a fake only at a real boundary (network, the clock, an external service). See
  `tests/fakes.py`.

## No wall clock

- No `time.sleep`, `time.perf_counter`, `time.monotonic` or `time.time` in tests. Ruff rule
  TID251 enforces it.
- To check cost or "does not scale badly": **count work**. Use a step counter that the test
  can read (like the `WORK` counter in the read-only guard) and compare the count at n and at 2n.
- To wait for something: use `tests/waiting.py` (`until`, `hold_open`) or an `Event`.
  It waits for the condition with a bounded time, not for a fixed time.
- A pass at a fixed timestamp: pass a fake clock value, do not read the real one.

## Failing test first

- Write the test, see it fail for the right reason, then write the fix.
- Commit the test before the fix.
- `scripts/fail-to-pass.sh --base origin/main` proves the new tests fail on the base and
  pass on your head. Run it before you push.

## Every guard line has a test

- For each line of a guard (a check that refuses, limits or sanitises input), there must
  be a test that **fails when that line is removed**.
- Check it: copy the worktree to a scratch folder outside the repo, run `uv sync` inside the
  copy, and confirm `python -c "import moshpit; print(moshpit.__file__)"` points into the copy
  (a copied `.venv` imports the original source, so every removal looks like it survived).
  Remove the line with an editor tool, not `sed -i`, run the test, see red. Delete the copy
  when done.
- A test that still passes with the line removed does not test the line.

## Table and property tests for guards

- A guard is a class of inputs, not one input. Cover it with one table test or one
  property test, not with a growing list of single cases.
- For property tests (Hypothesis) use `derandomize=True` in pull request runs, so a run
  cannot fail by chance. Random seeds belong in scheduled runs.
- Good property: "a command the guard accepts, run in a throwaway sandbox, leaves the
  folder unchanged".
- When a bypass is found, add its input as a row and fix the class.

## No hiding a flake

- No retries, reruns, `skip` or `xfail` to get green. They hide real races.
- A flaky test is a bug in the test or in the code. Find the cause. Fix it or report it.
- Do not add a longer sleep or a larger timeout as the fix.

## Safe data

- FAKE secrets only: obvious fake tokens and keys. Never a real credential.
- Tests never touch the real git config, `HOME`, `~/.ssh` or the network.
  Use a temporary `HOME` and a temporary repository; see `tests/git_isolation.py`.
- Git config is changed only inside a temporary repository.
- `scripts/check-git-config.sh` must stay green.

## Migrations

- Assert the **effect** of a migration (the new column exists, old rows are converted,
  data is kept).
- Do not assert the schema number. A new migration must not break unrelated tests.

## Checklist before you push

- [ ] Touched tests run through `scripts/test.sh`, green.
- [ ] New tests fail on the base (`scripts/fail-to-pass.sh`).
- [ ] No sleep, no clock, no private names, no patched attributes.
- [ ] Each guard line has a test that goes red without it.
- [ ] No skip, xfail or retry added.

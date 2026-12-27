---
name: finish-task
description: Use before you push a build or fix branch for review. The self-check (guard table, error paths, same-class grep, claims, fix-round additions) whose answers go in the PR body under "Self-check".
---

# Finish task

Most review rounds come from five gaps the builder could have found alone: a guard with no
test, an error path nobody tried, a missed site of the same pattern, a PR body that is not
true, and a fix that adds a new problem. This self-check closes them before the reviewer looks.

Make the smallest change that fully meets the goal: every point of it, its edge cases and their tests; nothing beyond it (no side refactors, renames, reformatting, extra options or helpers the goal does not need).
**Evidence:** not done until the change was run for real, on top of the tests. UI: Playwright on the running app at phone and desktop width, with a screenshot; backend: 2-3 scenarios on the real server or command, at least one error or edge case; a bug: the old behaviour too. Put an "Evidence" part in the PR body or task report: what was run and what came back (no local paths, hosts or tokens); text-only change: "no runtime change".

**When:** after `scripts/prepush.sh --ci-set` ends with `prepush: PASS`, before `gh pr ready` (or, if
the lead opens your PR, before your `[done]`), and before every push of a fix round. Early
draft pushes may skip it. If the self-check makes you change code or tests, run prepush again.
The answers must be true for the head the reviewer gets.

**Where:** in the PR body, section "Self-check". In a fix round, put a new self-check under
that round's "Round N" section; it covers only that round's diff. A worker that cannot edit
the body sends the section in its `[done]` message.

**How it is read:** the reviewer starts from your answers and re-runs some of them. A missing
item, a missing row, or an answer that is not true for the head is a finding.

Every item is answered. "n/a" needs a reason ("n/a: no call that can fail was added").

## a. Guard table

A guard is any added line that refuses, limits, escapes, catches or filters: `raise`, an early
`return` or `continue`, `except`, a `min`/`max` or slice cap, a regex, an allow-list or deny-list
entry, a check in an `if` that picks the refusal branch.

1. Find them in the diff, not from memory. Read every added line of `git diff origin/main...HEAD`
   under `src/` and `ui/src/`, and give each guard one row.
2. For each row, remove the line in a scratch copy and run its test. Steps and the `.venv` trap:
   "Every guard line has a test" in [write-tests](../write-tests/SKILL.md). One copy serves all
   rows: restore the line before the next one.
3. "red" is `yes` only if you saw the test fail. If it stays green, make the test stronger, not
   the row softer. Write `no: <reason>` only when the line cannot be removed alone (for example
   one half of a lock); the reviewer checks those rows first.

## b. Error paths

For every call you added or changed that can fail (file read or write, yaml, json, git,
subprocess, DB, network, a parse of user or agent text), write one line:
the exceptions it can raise, who catches each, what the user or caller sees, and the state
left behind. Then one test per branch.

- State left: nothing half written, no status stuck at "running" or "queued", no lock or temp
  file left. An `except` that logs and continues says what the next run finds.
- A new file or config read handles missing, unreadable and non-UTF-8 input.
- Text that reaches a user, an event or an audit row has no absolute path and no file content:
  it goes through `scrub_paths` (`src/moshpit/privacy.py`) or is a fixed message.

## c. Same class

- For each changed function: paste the grep for its callers, and say for each caller how it is
  still right.
- For each rule or check you add, and for each finding you fix: paste the grep for other sites
  of the same pattern, with the hit count. Each hit is changed, or named with a reason it is
  safe or out of scope.

The command and its count, not "I checked".

## d. Claims

Read the PR body, and the docstrings, comments, README and docs your diff touches, against the
pushed head. Check each of these, and fix the text, not the reader:

- Every number (tests added, rows in a table, mutants killed, files changed) is recounted.
- Every fail-to-pass exemption reason is true: `main` already has the behaviour.
- Every file, function, key, flag and command named exists with that name.
- Every statement about behaviour points to the test or file:line that shows it.
- Text from an earlier round that is no longer true is updated, not left below the new round.

## e. Fix rounds only

1. List what your fix adds: a new state, flag, lock, cache, cap, branch or retry. Give each one a
   failure-injection test (a crash, an error or a concurrent writer at that point), and add its
   guard lines to the guard table.
2. Map each hunk of the round's diff to a finding number, and list the map. A hunk with no
   number is an extra: it needs its own failing test, or it comes out and is listed for later
   ("No extras" in section 7 of [the brief template](../../../docs/worker-brief-template.md)).
   A new limit, rule or option the review did not name is a spec change, not an extra.

## Example

```
## Self-check
a. Guard table
| # | Guard (file:line) | Test | red |
|---|---|---|---|
| 1 | src/moshpit/queue.py:88 `if len(name) > MAX_NAME: raise` | tests/test_queue.py::test_name_limit[max+1] | yes |
| 2 | src/moshpit/queue.py:97 `except yaml.YAMLError` | tests/test_queue.py::test_bad_yaml | yes |
| 3 | src/moshpit/queue.py:131 `self._lock.release()` | tests/test_queue.py::test_two_writers | no: one half of the lock at :120; with both lines removed the test is red |
b. Error paths
- queue.py:95 `yaml.safe_load`: YAMLError -> caught at :97, task "failed", reason "queue file is not valid YAML"; file untouched. Test: test_bad_yaml. OSError -> caught at :99, same state, scrubbed text. Test: test_unreadable_queue.
c. Same class
- callers of load_queue: `grep -rn "load_queue(" src` -> 3 hits; api.py:40 and worker.py:71 pass the error up, cli.py:22 prints the reason.
- other yaml reads: `grep -rn "yaml.safe_load" src` -> 5 hits; 4 already catch YAMLError, config.py:31 fixed here (row 2 pattern).
d. Claims: 7 new tests (recounted), 7 red on main, no exemptions; README "queue file" names src/moshpit/queue.py, which exists.
e. n/a: build round.
```

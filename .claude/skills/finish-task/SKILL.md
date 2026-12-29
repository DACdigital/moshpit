---
name: finish-task
description: Use before you push a build or fix branch for review. Seven questions (guards, ways in and waits, error paths, same class, texts, fix rounds, checks) whose answers go in the PR body under "Self-check".
---

# Finish task

Answer each question with something the reviewer can rerun: a test id, or a command with its
count or last line. "I checked" is not an answer; "n/a" needs a reason.

**When:** after prepush passed, before `gh pr ready` (or your `[done]` if the lead opens the
PR) and before every push of a fix round. Early draft pushes may skip it. If an answer makes
you change code, run prepush again: answers must be true for the pushed head.

**Where:** the PR body, section "Self-check", unless your brief names another place. Fix
round: under its "Round N", for that round's diff. No body access: in `[done]`.

The reviewer reruns some answers. A missing or untrue one is a finding with the severity of
the gap it hides.

## a. Guards
A guard is an added line that refuses, limits, escapes, catches or filters: `raise`, an early
`return` or `continue`, `except`, a `min`/`max` or slice cap, a regex, an allow-list or
deny-list entry, an `if` condition that picks the refusal branch.

Which test goes red without it? One row per guard. Find them by reading every added line of
`git diff origin/main...HEAD` under `src/` and `ui/src/`, not from memory. A condition with
`and`/`or` gets one row per operand: most false "red" answers were one half of a condition.

`yes` means you saw the test fail (steps: [write-tests](../write-tests/SKILL.md), "Every guard
has a test"). If it stays green, make the test stronger. `no: <reason>` only when the line
cannot be removed alone; the reviewer checks those rows first.

## b. Ways in and waits
Only if the change adds or relies on a hold, limit, approval, stop, lock, flag or status. For
each one:

- **Ways in:** every caller or route that reaches the guarded action, from a pasted grep with
  its count. Each is checked, or you say why it needs no check.
- **Ends:** every event that ends the cause (send-back, cancel, reject, timeout, error, restart,
  a second writer). Each clears it or checks it again.
- **Waits:** every `await`, sleep, subprocess or lock wait between the check and the action.
  The check is made again after each, a stop is also read during a long one, and a slow step
  has an overall time limit.

One test per row. The states in your brief are only the start of this list.

**Judge each row, do not only list it.** End it with what the person then sees or loses, and
"right" or "wrong". A caller that "passes nothing", a second start that replaces the first, a run
that ends without a result: play it through to the end. "Wrong" is fixed before the review.

## c. Error paths
For every call you added or changed that can fail (file, yaml, json, git, subprocess, DB,
network, a parse of user or agent text), one line: what it raises, who catches it, what the
user or caller sees, what state is left. One test per branch.

- State left: nothing half written, no status stuck at "running" or "queued", no lock or temp
  file. For an `except` that logs and continues: what the next run finds.
- A new file or config read handles missing, unreadable and non-UTF-8 input.
- Text for a user, event or audit row has no absolute path and no file content: `scrub_paths`
  (`src/moshpit/privacy.py`) or a fixed message.

## d. Same class
- Each changed function: the grep for its callers, and why each caller is still right.
- Each rule or check you add, each finding you fix: the grep for other sites of the pattern,
  with the count. Each hit is changed, or named with the reason it is safe or out of scope.

## e. Texts
- Each message a person reads that you add or change (UI text, error, hint): the cases that
  lead to it, and the test that shows it is true in each.
- Last, read the PR body and the docstrings, comments and docs you touched against the pushed
  head: numbers recounted; every file, function, key, flag and command exists under that name;
  every statement about behaviour points to a test or file:line; every fail-to-pass exemption
  reason is true; text of an earlier round that is no longer true is updated.

## f. Fix rounds only
1. Map each hunk of the round's diff to a finding number (H1 counts). A hunk with no number
   comes out, or gets its own failing test first. A new limit, rule or option the review did
   not name is a spec change: stop and ask.
2. List what the fix adds: state, flag, lock, cache, cap, branch, retry. Each gets a failure
   test (a crash, an error or a concurrent writer at that point) and its rows in a and b.

## g. Checks
The last line of each:
- the prepush run;
- `scripts/fail-to-pass.sh --base origin/main --pr-body-file <body file>`; each new test that
  passes on main has an exemption line in the body;
- older tests that use what you changed: `grep -rln "<changed function or module>" tests/`,
  then those files through `scripts/test.sh`. The short prepush runs only `test_<module>.py`.

## Example

```
## Self-check
a. | Guard | Test | red |
|---|---|---|
| queue.py:88 `if ended or len(name) > MAX`: `ended` | test_add_after_end | yes |
| queue.py:88: `len(name) > MAX` | test_name_limit[max+1] | yes |
| queue.py:131 `self._lock.release()` | test_two_writers | no: half of the lock at :120 |
b. Hold "queue paused"
- Ways in: `grep -rn "start_next(" src` -> 3. api.py:40, worker.py:71 check it; cli.py:22 only reads.
- Ends: resume (test_resume_clears), cancel (test_cancel_clears), restart (test_restart_keeps_pause).
- Waits: worker.py:75 `await slot()`, checked again at :77 (test_pause_during_wait).
c. queue.py:95 `yaml.safe_load`: YAMLError, caught :97, task "failed", file untouched (test_bad_yaml).
d. `grep -rn "yaml.safe_load" src` -> 5; 4 catch YAMLError, config.py:31 fixed here.
e. "Queue is paused." only from api.py:44 when paused (test_pause_text). Body: 7 new tests, recounted.
f. n/a: build round.
g. prepush: PASS. fail-to-pass: 7 fail on base, 0 exempt. Older: 2 files, 31 passed.
```

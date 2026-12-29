---
name: fix-findings
description: Use when you are the fix worker answering a review round on a pull request. It tells you how to read the review, fix the whole class of each finding, and report back.
---

# Fix findings

You got a review round. Your job: fix the **class** of each finding, prove it with tests,
and answer every finding by number. Do not widen the scope.
Make the smallest change that fully meets the goal: every point of it, its edge cases and their tests; nothing beyond it (no side refactors, renames, reformatting, extra options or helpers the goal does not need). Here the goal is the findings, the nits and the **Fix here too** items.
**Evidence:** not done until the change was run for real, on top of the tests. UI: Playwright on the running app at phone and desktop width, with a screenshot; backend: 2-3 scenarios on the real server or command, at least one error or edge case; a bug: the old behaviour too. Put an "Evidence" part in the PR body or task report: what was run and what came back (no local paths, hosts or tokens); text-only change: "no runtime change".

Read this skill and [write-tests](../write-tests/SKILL.md) before you touch code. Before you
push, run [finish-task](../finish-task/SKILL.md) (section 7). Before the `[done]` of the round,
do the checklist step in [the brief template](../../../docs/worker-brief-template.md).

## 1. Read first

- Read the whole review. Number the findings if the reviewer did not.
- Read the "Class ledger" section in the PR body. Each row has: class, instances, guard,
  closing test.
- For each finding, find its class. Check if the class is already in the ledger.

**Fix here too** items (H1, H2, ...) are part of the round, also in older code: fix each one with
a test, except those marked "not here". In the finish-task hunk map, H1 counts like a finding
number. If a fix changes guard, sandbox, auth or push code, say so in your `[done]` message: the lead
reads that change before merge.

## 2. Stop conditions

Stop and report to the lead. Do not patch.

- The fix needs a **new mechanism** or a redesign. It goes to its own small PR.
- A ledger class repeats (the same class was found in an earlier round).
- The review says "design stop".
- A finding is a new requirement, not in the spec. A new rule goes to the spec and its own PR.

## 3. Fix the class, not the instance

1. List every known instance: the ones in the ledger, the one in the finding, and the ones
   you find yourself (grep, a table of inputs, a small fuzz run).
2. Write ONE table test or property test that covers all of them. A new instance later
   is one new row, not a new test.
3. Add or update the row in the PR body's class ledger.

Fixing only the reported line invites the same finding in the next round.

## 4. Order of commits

1. **Tests first**, in their own commit. They must fail on the current code.
2. **Then the fix**, in a separate commit.
3. Run `scripts/fail-to-pass.sh --base origin/main --pr-body-file <body file>` and check that
   the new tests fail on the base and pass on your head.

One-line commit messages. No tracker ids in code, tests or docs.

## 5. Mutation check, per fix

Prove that the test fails when the fix is removed. Every line your fix adds that refuses,
limits, escapes, catches or filters is a row of the guard table (finish-task item a), with the
steps in [write-tests](../write-tests/SKILL.md). If the test passes with the line removed, the
test is too weak: fix the test.

## 6. Git rules

- Merge the base branch into yours. Merges only. **Never rebase, never force-push.**
- Do not push to the default branch.

## 7. Before you push

1. Run `PR_BODY_FILE=<body file> scripts/prepush.sh --ci-set`. It runs the linters, the tracker-id
   and safe-read checks, the guard tests and the tests of the files you touched. Push only on
   `prepush: PASS`. CI runs the full suite and fail-to-pass, and is the final gate (the guard check runs nightly on `main`);
   `--full` runs more of this locally.
2. Run [finish-task](../finish-task/SKILL.md) on this round's diff and put its answers under
   your "Round N" section. Item e is the one fix rounds miss most: list what your fix adds
   (state, flag, lock, cap, branch) with a failure-injection test for each, and map every hunk
   to a finding number.
3. Update the PR body last, so the claims check (item d) reads the head you push.

## 8. Answer in the PR body

Add a "Round N" section. It answers **every** finding and **Fix here too** item by number:

```
## Round 2
1. Fixed. Cause: <one line>. Fix: <one line>. Test: tests/test_x.py::test_y (table, 12 rows).
2. Fixed with 1 (same class).
3. Not fixed: <reason>. Needs a new mechanism; proposed as a separate PR.
4. Not a bug: <reason with evidence>.
```

Also update the class ledger. Do not leave a finding without an answer.

## 9. Do not

- Do not add rules, checks or refactors the review did not ask for (finish-task item e).
- Do not skip or xfail a test to get green.
- Do not comment on or merge the PR. Report to the lead.

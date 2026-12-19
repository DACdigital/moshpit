---
name: fix-findings
description: Use when you are the fix worker answering a review round on a pull request. It tells you how to read the review, fix the whole class of each finding, and report back.
---

# Fix findings

You got a review round. Your job: fix the **class** of each finding, prove it with tests,
and answer every finding by number. Do not widen the scope.

Read this skill and [write-tests](../write-tests/SKILL.md) before you touch code. Before the
`[done]` of the round, re-answer the [checklist](../review-pr/checklist.md) questions for the
PR's surface tags in the PR body, and update the PR body last, so every claim is true for the head.

## 1. Read first

- Read the whole review. Number the findings if the reviewer did not.
- Read the "Class ledger" section in the PR body. Each row has: class, instances, guard,
  closing test.
- For each finding, find its class. Check if the class is already in the ledger.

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

Prove that the test fails when the fix is removed.

1. Copy the worktree to a scratch folder outside the repo.
2. Run `uv sync` **inside the copy**. A copied `.venv` still imports the original source
   through the editable install, and every mutation then looks like it survived.
3. Confirm the module path: `python -c "import moshpit; print(moshpit.__file__)"` must
   point into the copy.
4. Remove or break the fixed line in the copy (use an editor tool, not `sed -i`).
5. Run the new test in the copy. It must fail. If it passes, the test is too weak: fix the test.
6. Delete the scratch copy when done.

## 6. Git rules

- Merge the base branch into yours. Merges only. **Never rebase, never force-push.**
- Do not push to the default branch.

## 7. Before you push

Run all of these and read the output:

- `scripts/test.sh` with the touched tests only. CI runs the full suite and is the final gate.
- the linters: `uv run ruff check`, `uv run mypy src`
- `scripts/check-tracker-ids.sh` and `scripts/check-safe-reads.sh`
- `scripts/fail-to-pass.sh --base origin/main --pr-body-file <body file>`

## 8. Answer in the PR body

Add a "Round N" section. It answers **every** finding by number:

```
## Round 2
1. Fixed. Cause: <one line>. Fix: <one line>. Test: tests/test_x.py::test_y (table, 12 rows).
2. Fixed with 1 (same class).
3. Not fixed: <reason>. Needs a new mechanism; proposed as a separate PR.
4. Not a bug: <reason with evidence>.
```

Also update the class ledger. Do not leave a finding without an answer.

## 9. Do not

- Do not add rules, checks or refactors the review did not ask for.
- Do not skip or xfail a test to get green.
- Do not comment on or merge the PR. Report to the lead.

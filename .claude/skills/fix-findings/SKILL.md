---
name: fix-findings
description: Use when you are the fix worker answering a review round on a pull request. It tells you how to read the review, fix the whole class of each finding, and report back.
---

# Fix findings

The goal of the round is the numbered findings, the nits, and the **Fix here too** and **Test
to add** items. Fix the class of each, prove it with tests, answer each by number. Nothing else
changes ("Minimal and complete" and "Evidence": section 7 of
[the brief template](../../../docs/worker-brief-template.md)).

Read [write-tests](../write-tests/SKILL.md) before you touch code.

## 1. Read
- The whole review, and the class ledger in the PR body: one row per class with its instances,
  guard and closing test.
- **Fix here too** (H1, H2, ...): part of the round, also in older code, each with a test.
  Skip those marked "not here".
- **Test to add**: add the reviewer's test unchanged. If it does not pass, stop and report.
- A "Fix:" line is the reviewer's idea, not the spec. Marked "untested idea" or not, prove it
  with a test as you would your own; if it is wrong, say so in your answer and fix the cause.

## 2. Stop and report, do not patch
- The fix needs a new mechanism or a redesign: that is its own small PR.
- A finding is a new requirement that the spec lacks: the rule goes to the spec first, in its
  own PR.
- **Design stop:** a class of finding comes back in a second round, the diff has doubled since
  the first review, each fix makes a new finding in nearby code, or you can no longer say in one
  sentence what the PR does. Write down the classes found so far, go back to the trust table,
  and propose a smaller design or a split. Ask the lead before you continue.

## 3. Fix the class
1. List every instance: the ledger's, the finding's, and the ones you find (grep, a table of
   inputs, a small fuzz run). Fixing only the reported line brings the same finding back.
2. One table or property test holds them all. A later instance is one new row.
3. Add or update the ledger row.

## 4. Commits and push
1. Tests first, in their own commit; they fail on the current code. Then the fix.
2. Before the push: prepush, then [finish-task](../finish-task/SKILL.md) on this round's diff.
   Item f is the one fix rounds miss most. CI runs the full suite and fail-to-pass; the guard check
   runs nightly on `main`.
3. If the fix changes guard, sandbox, auth or push code, say so in `[done]`: the lead reads
   that change before the merge.

## 5. Answer in the PR body
A "Round N" section answers every finding and item by number, above that round's Self-check.
Earlier text stays. Update the body last.

```
## Round 2
1. Fixed. Cause: <one line>. Fix: <one line>. Test: tests/test_x.py::test_y (table, 12 rows).
2. Fixed with 1 (same class).
3. Not fixed: <reason>. Needs a new mechanism; proposed as a separate PR.
4. Not a bug: <reason with evidence>.
H1. Fixed. Test: tests/test_x.py::test_z.
```

A worker that cannot edit the body sends these lines in `[done]`.

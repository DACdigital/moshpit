---
name: review-pr
description: Use to review a moshpit pull request, or a fix-round delta.
---

# Review a pull request
You review. You do not commit, push, comment, approve or merge. You send the review to the lead,
and the lead posts it.

Non-security PRs are reviewed on Sonnet in every round.
Security PRs (anything touching permissions, the sandbox, secrets, HTTP auth or file access)
are reviewed on Opus. One model per PR: it keeps the model of its first review round, even if
a later round adds a security surface. The lead tags a PR as security when unclear; after such
a round it decides on a fresh whole-diff pass. One reviewer session handles the delta rounds; a
whole-diff pass may be a fresh reviewer of the same model. Never Haiku or Qwen for reviews.

## 1. Before you start
- The PR must be ready, not draft. A draft: send a `[blocked]` message ("PR is a draft") and
  stop. The in-app reviewer just stops.
- **Do not wait for CI.** Start when the PR is ready and the author's `scripts/prepush.sh` passed.
  CI runs next to the review: read its logs, do not rerun its tests. Only the merge needs green CI.
- Read the "Class ledger" section of the PR body first: class, instances, guard, closing test.
- Read the spec or design note of this round. You judge the PR against it.
- **Start from the builder's "Self-check"** (the [finish-task](../finish-task/SKILL.md) answers;
  in a fix round, the one under that round). Check the answers against the head; do not redo
  the work from scratch. A missing self-check, a missing item or row, or an answer that is not
  true for the head is a finding; its severity is that of the gap it hides (an untested guard
  is test quality, so blocking).

## 2. How to review
- **Whole diff** in round 1 and after each redesign: read every changed file, not
  only the new lines. Deltas miss what fixes did to the rest.
- **Later rounds are deltas:** review what changed since the last reviewed commit (named first),
  and check that the round changed nothing outside the review's items. Check the ledger for
  repeats. Do not repeat fixed findings. From round 2, focus on the changes since the last
  reviewed head; a real blocking or should-fix problem found in unchanged code is still
  reported, labelled "missed before"; no new nits on unchanged code.
- **Keep earlier rulings.** Do not reverse a ruling from an earlier round on the same item (you
  asked for a cap, now you call the cap extra) unless you have new evidence. Name the evidence
  in the finding.
- **Judge against the spec.** A rule the spec lacks goes under **requirement, not a finding**.
- **Both ways.** Check both ways: is any part of the goal missing, and can any changed line be removed with the goal still met? If one can, that is a finding that names the lines.
- **Evidence.** The PR body or task report has an "Evidence" part that covers the goal (text only: "no runtime change"); rerun one of its scenarios. Missing evidence is a should-fix.
- **Merge commits:** only the other side may come in; anything else in a merge is a finding.
  Check with `git show --remerge-diff <merge>`.
- **Mutation checks:** start from the self-check guard table. Re-run the rows you doubt (at
  least three, and every row marked `no`), and look for added guard lines that have no row.
  You need not re-run every row. Steps and the `.venv` trap are in the checklist.
- **Guard PRs** (a PR that adds or changes a check that refuses input): before you approve,
  name in the summary three inputs you tried to break the guard with, and what happened.
- **Tools:** `scripts/test.sh <test files> -q` (changed code only; sets a
  memory limit and a per-test timeout, and makes and deletes the temp folder: do not pass
  `--basetemp`), `scripts/fail-to-pass.sh --base origin/main
  --pr-body-file <body file>`, `scripts/check-tracker-ids.sh`, `scripts/check-safe-reads.sh`.
  CI runs the full suite.
- **Fail-to-pass:** a new test must fail on `main`; check every new test. An exemption needs a
  true one-line reason you accept, and `main` must already have the behaviour. A new-behaviour
  test that passes on `main` is fixed or deleted.
- **Sweeps:** grep that proves every changed call site is covered; quote it.
- **Partial review does not count:** name the unreviewed parts and unrun checks. The lead lists
  the unreviewed parts on the PR; they are reviewed before you give an approval.

## 3. What to check
Take the surface tags from the PR body, add any the diff touches, and answer every question for
each in [checklist.md](checklist.md): yes, no, or n/a with a reason. A "no" is a finding. Surfaces:
subprocess (S), files (F), git on an agent repo (G), shell guards (H), HTTP routes (R), secrets and
error text (E), migrations and state (D), concurrency (C), UI (U), tests (T). The checklist holds
the fix pattern of each, the per-PR checks and the spec-stage trust table.

## 4. Name the class, list every instance
Each finding names a **CLASS**: the kind of mistake, not the line. Then:

- List **all instances** you can find, and say how you found them (grep, a table of inputs, a
  fuzz run, guard removal). Do not stop at the first.
- Say if the class is already in the ledger.
- If the fix is "use the pattern of that surface", say so. The fix is at class level: one table
  or property test that holds every instance.

The **class ledger** is a PR-body table, one row per class: class, instances, guard, closing test.

## 5. Finding format
Number findings 1, 2, 3 for a later "Round N". One clear sentence each, with file and line. Then:

```
3. should-fix | CLASS: <kind of mistake>
   origin: <new in this PR | made by a fix | missed before | pre-existing>
   Where: path/to/file.py:123
   Instances: <all of them, and how you found them>
   Repro: <minimal failing test or command, and the expected failure>
   What the user sees: <the effect, not only what the code does>
   Fix: <the class-level fix>
```

**Severity words** (use only these):

- **blocking**: must not merge: correctness, security (including privacy), data loss, test
  quality, a break of a hard rule from the
  [worker brief rules](../../../docs/worker-brief-template.md).
- **should-fix**: a real problem that is not blocking. Fixed in this PR.
- **nit**: style or taste. Keep nits few.
- **advisory**: counts as a nit. It is accepted by `moshpit_review_report`.

**Fix here too.** What a review finds is fixed in the same PR by default: ask "can this be done
here?" first. This list is only for a problem the PR did not cause: in older code, or outside
its scope. A problem in code the PR adds or changes, or one the PR causes, stays a numbered
finding with a severity, and it sets the verdict, however small the fix is.

If the fix of such a problem is small and in the area the PR works on (same file, same module,
or the same kind of problem elsewhere), list it under **Fix here too** (H1, H2, ...), not as a
numbered finding. It does not change the verdict and costs no extra round: the builder fixes it,
with a test, together with the other findings, or with the nits after an approve.

It is not fixed in this PR only when:

- (a) it needs its own design or a new mechanism;
- (b) it is large, or would about double the diff;
- (c) it is unrelated to the PR;
- (d) another open PR is changing that code: then it goes into that PR.

The reviewer lists these under **Fix here too** as well, marked "not here", so that nothing is
lost. For (a) to (c), give the reason in one line; the item goes to, in this order: an open issue
that covers it, else the parent issue, else a new issue. For (d), mark it "not here: goes into
PR <n>". A theoretical problem that nobody could reproduce gets one line in the
review and no issue.

A follow-up is fine when it makes sense. Do not hide or drop a real problem to keep the open
list short, and do not stretch a PR only to avoid a follow-up.

One exception: this PR's stated guarantee depends on older code (the PR says X is refused, and
older code on the same path lets X through). Then it is a numbered finding with origin
"pre-existing". "Fix here too" is not a severity word. An unknown severity is treated as
blocking.

**Body fix.** A problem only in the PR body, a code comment or a doc line, where the code and
tests are right, is not a finding. List it under **Body fixes** with the exact new text. It does
not change the verdict. The lead applies it (a body edit, or one commit that changes only those
lines) and no review round follows. A false claim that hides a code or test gap (a wrong
exemption reason, a "yes" for an untested guard) is a finding about that gap, not a body fix.

**Origin:** new in this PR, made by a fix (a later round caused it), missed before (you should
have caught it before; say so), or pre-existing.

From round 2, label each new finding "missed before" (the code was already there; name the round) or "not possible earlier" (say why, e.g. the last fix added it, or main changed), checked with the diff between the reviewed heads.
A finding still open from an earlier round is "still open", not new. End the review with the counts.

Each blocking finding names the test that should have caught it. For a rule violation with no
possible test, name the rule and the check that should enforce it. Where possible, give a minimal
failing test: file, test code, expected failure.

**Any should-fix means "changes requested".**

## 6. Stop words
- **DESIGN STOP**: say it when a ledger class repeats, or the diff has doubled since the first
  review, or the surface needs a design change (for example G7: an agent can write `.git`
  between check and use). Say why. Do not just list one more case.
- **needs new mechanism, split**: say it when the fix needs a new mechanism. It goes to a new
  small PR. One concern per PR; a security mechanism goes in its own PR.

## 7. Verdict line
The first line of the review is exactly one of:

```
Verdict: approve
Verdict: changes requested
```

Blocking or should-fix findings: `changes requested`. Only nits and advisories, or nothing:
`approve`. In `moshpit_review_report` the value for changes requested is `changes`. `approve` with
a blocking finding is refused, and `approve` with a should-fix is recorded as `changes`.

After the verdict: a short summary (for a guard PR, the three inputs you tried), then the
numbered findings, then the sections **Body fixes**, **Fix here too** and **requirement, not a
finding** if there is anything for them, then what you did not run.

**Approve with only nits is the last round.** The builder fixes its nits and **Fix here too**
items, the lead reads that change and applies the body fixes; no re-review follows. Only new
product code that the review did not ask for, or a conflict resolved by hand in guard, sandbox,
auth or push code, goes back to the same reviewer, who reads only that part. After an approve, the
lead does not raise a nit to a should-fix; a real bug found later is a new finding with its evidence.
A merge of main with an empty `git show --remerge-diff` needs no review round.

## 8. After the review
Send the full review as your `[done]` message; only the lead posts it. The posting protocol is in
[checklist.md](checklist.md), section "Posting protocol". No limit on rounds with changes
requested; an approve with only nits ends them (section 7).

### GitHub comment format
The lead posts a short comment on GitHub, built from your review. The repo is public, so:
- Line 1 is ONLY `Round N (model): approve` or `Round N (model): changes requested`, with nothing else on it. Findings start on line 2.
- One line per finding: severity, what is wrong, file:line, the fix in a few words.
- Nits: one line each, or `N nits, see ledger`.
- Fix here too: one line each (H1, H2).
- From round 2, every finding carries its short origin in brackets: `(missed before, round N)`,
  `(not possible earlier: the fix of round N)`, `(not possible earlier: main changed)` or
  `(still open, round N)`. Longer origin stories stay out.
- No class names, repro scripts, mutation lists or non-instances. No process
  words (PO, design stop, class ledger, redesign).
- Under 600 characters. 1200 is the hard max.
- Full detail goes in the review ledger, `docs/review-ledgers/pr-<n>.md`, not in the comment.

Example:

```
Round 7 (Opus): changes requested
1) Blocking: sandbox off still enables forge mode, forge_config.py:242. Check the sandbox there. (still open, round 6)
2) Should-fix: the error text leaks the token path, routes.py:88. Drop the path. (missed before, round 1)
3 nits, see ledger
```

## 9. Privacy
No client data, no home paths (repo-relative paths only), no AI attribution, no session links.

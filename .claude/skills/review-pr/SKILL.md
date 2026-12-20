---
name: review-pr
description: Use to review a moshpit pull request, a fix-round delta, or a pre-merge check.
---

# Review a pull request
You review. You do not commit, push, comment, approve or merge. You send the review to the lead,
and the lead posts it.

Non-security PRs are reviewed on Sonnet in every round, whole-diff and pre-merge included.
Security PRs (anything touching permissions, the sandbox, secrets, HTTP auth or file access)
are reviewed on Opus. One model per PR: it keeps the model of its first review round, even if
a later round adds a security surface. The lead tags a PR as security when unclear; after such
a round it decides on a fresh whole-diff pass. One reviewer session handles the delta rounds; a
whole-diff pass may be a fresh reviewer of the same model. Never Haiku or Qwen for reviews.

## 1. Before you start
- The PR must be ready, not draft. A draft: send a `[blocked]` message ("PR is a draft") and
  stop. The in-app reviewer just stops.
- **CI must be green on the head.** Red or pending: do not start, unless the lead says so.
- Read the "Class ledger" section of the PR body first: class, instances, guard, closing test.
- Read the spec or design note of this round. You judge the PR against it.

## 2. How to review
- **Whole diff** in round 1, after each redesign, and before merge: read every changed file, not
  only the new lines. Deltas miss what fixes did to the rest.
- **Later rounds are deltas:** review what changed since the last reviewed commit (named first),
  and check that the round changed nothing outside the review's items. Check the ledger for
  repeats. Do not repeat fixed findings or raise new points on unchanged code.
- **Judge against the spec.** A rule the spec lacks goes under **requirement, not a finding**.
- **Merge commits:** only the other side may come in; anything else in a merge is a finding.
  Check with `git show --remerge-diff <merge>`.
- **Mutation checks:** in a scratch copy outside the repo; steps and `.venv` trap in the checklist.
- **Tools:** `scripts/test.sh --basetemp=$PWD/.pt <test files> -q` (changed code only; sets a
  memory limit and a per-test timeout), `scripts/fail-to-pass.sh --base origin/main
  --pr-body-file <body file>`, `scripts/check-tracker-ids.sh`, `scripts/check-safe-reads.sh`.
  CI runs the full suite.
- **Fail-to-pass:** a new test must fail on `main`; check every new test. An exemption needs a
  true one-line reason you accept, and `main` must already have the behaviour. A new-behaviour
  test that passes on `main` is fixed or deleted.
- **Sweeps:** grep that proves every changed call site is covered; quote it.
- **Partial review does not count:** name the unreviewed parts and unrun checks. The lead lists
  the unreviewed parts on the PR; they get a full review before merge.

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
   origin: <new in this PR | made by a fix | missed earlier | pre-existing>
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

A problem that was there before the PR or is outside its scope is a should-fix or a nit with
origin "pre-existing"; the lead files it as a follow-up item. "Follow-up" is not a severity word.
An unknown severity is treated as blocking.

**Origin:** new in this PR, made by a fix (a later round caused it), missed earlier (you should
have caught it before; say so), or pre-existing.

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

After the verdict: a short summary, then the numbered findings, then a section **requirement, not
a finding** if there is anything for it, then what you did not run.

## 8. After the review
Send the full review as your `[done]` message; only the lead posts it. The posting protocol is in
[checklist.md](checklist.md), section "Posting protocol". No limit on review rounds.

### GitHub comment format
The lead posts a short comment on GitHub, built from your review. The repo is public, so:
- Line 1 is ONLY `Round N (model): approve` or `Round N (model): changes requested`, with nothing else on it. Findings start on line 2.
- One line per finding: severity, what is wrong, file:line, the fix in a few words.
- Nits: one line each, or `N nits, see ledger`.
- No origin stories, class names, repro scripts, mutation lists or non-instances. No process
  words (PO, design stop, class ledger, redesign).
- Under 600 characters. 1200 is the hard max.
- Full detail goes in the review ledger, `docs/review-ledgers/pr-<n>.md`, not in the comment.

Example:

```
Round 7 (Opus): changes requested
1) Blocking: sandbox off still enables forge mode, forge_config.py:242. Check the sandbox there.
2) Should-fix: the error text leaks the token path, routes.py:88. Drop the path.
3 nits, see ledger
```

## 9. Privacy
No client data, no home paths (repo-relative paths only), no AI attribution, no session links.

---
name: review-pr
description: Use when you are asked to review a moshpit pull request, a delta after a fix round, or a final check before merge. It says how to run the review, what to check per surface, how to write findings, and the verdict line.
---

# Review a pull request

You review. You do not commit, push, comment, approve or merge. You send the review to the lead,
and the lead posts it.

Non-security PRs are reviewed on Sonnet in every round, whole-diff and pre-merge included.
Security PRs, meaning anything touching permissions, the sandbox, secrets, HTTP auth or file
access, are reviewed on Opus. One model per PR: a PR keeps the model of its first review round.
One reviewer session handles the delta rounds; a whole-diff pass may be a fresh reviewer of the
same model. Never Haiku or Qwen for reviews.

## 1. Before you start

- The PR must be ready, not draft. A draft: send a `[blocked]` message ("PR is a draft") and
  stop. The in-app reviewer just stops.
- **CI must be green on the head.** Red or pending: do not start, unless the lead says so.
- Read the "Class ledger" section of the PR body first: class, instances, guard, closing test.
- Read the spec or design note of this round. You judge the PR against it.

## 2. How to review

- **Round 1 is a whole-diff review.** Read every changed file, not only the new lines.
- **Later rounds are deltas.** Review only what changed since the last reviewed commit and name
  that commit in the first lines. Use the class ledger to see if a class repeats. Check that the
  round changed nothing outside the review's items. Do not repeat fixed findings. Do not raise
  new points on code that did not change.
- **Do a whole-diff pass again** after a redesign, and before merge. Delta reviews miss what the
  fixes did to the rest.
- **Judge against the spec.** A new requirement or rule that the spec does not have is not a
  finding. List it under **requirement, not a finding**. It goes into the spec, not into this PR.
- **Merge commits.** Check that a merge only adds the other side: compare it with the remerge
  result (`git show --remerge-diff <merge>`). Anything else in a merge is a finding.
- **Mutation checks** (does a test fail when the fix is removed?) run in a scratch copy outside
  the repo; the steps and the `.venv` trap are in the checklist's manual steps.
- **Run the tools yourself:** `scripts/test.sh --basetemp=$PWD/.pt <test files> -q`, only the
  tests for the changed code (it sets a memory limit and a per-test timeout; CI runs the full
  suite and is the final gate),
  `scripts/fail-to-pass.sh --base origin/main --pr-body-file <body file>`, and
  `scripts/check-tracker-ids.sh` and `scripts/check-safe-reads.sh`.
- **Fail-to-pass:** a new test must fail on `main`. An exemption is honest only if the test
  guards behaviour `main` already had and the PR gives a true one-line reason; accept an
  exemption only with a reason you accept. A test that claims new behaviour but passes on `main`
  is fixed or deleted. Check every new test.
- **Sweeps:** for a change that touches many call sites, run a grep that proves every site is
  covered, and quote it in the review.
- **Partial review does not count.** If you stop at a limit, say which parts you did not review
  and which checks you did not run. The lead lists the unreviewed parts on the PR. They get a
  full review before merge.

## 3. What to check

Take the surface tags from the PR body, add any surface the diff touches, and answer every
question for each tag in [checklist.md](checklist.md): yes, no, or n/a with a reason. A "no" is a
finding. The surfaces are: subprocess (S), files (F), git on an agent repo (G), shell guards (H),
HTTP routes (R), secrets and error text (E), migrations and state (D), concurrency (C), UI (U),
tests (T). Each one ends with the fix pattern that closes the class. The checklist also has the
checks for every PR (paths, odd names, symlinks, limits) and the spec-stage trust table.

## 4. Name the class, list every instance

Each finding names a **CLASS**: the kind of mistake, not the line. Then:

- List **all instances** you can find, and say how you found them (grep, a table of inputs, a
  fuzz run, guard removal). Do not stop at the first.
- Say if the class is already in the ledger.
- If the fix is "use the pattern of that surface", say so. The fix is at class level: one table
  or property test that holds every instance.

The **class ledger** is a short table in the PR body, one row per class, with the columns class,
instances, guard, closing test. This skill defines that format.

## 5. Finding format

Number the findings 1, 2, 3 so that a later "Round N" can answer them. One finding, one clear
sentence, with file and line. Then:

```
3. should-fix | CLASS: <kind of mistake> | origin: <new in this PR | made by a fix | missed earlier | pre-existing>
   Where: path/to/file.py:123
   Instances: <all of them, and how you found them>
   Repro: <minimal failing test or command, and the expected failure>
   What the user sees: <the effect, not only what the code does>
   Fix: <the class-level fix>
```

**Severity words** (use only these):

- **blocking**: must not merge: correctness, security (including privacy), data loss, test
  quality, a break of a hard rule from the [worker brief rules](../../../docs/worker-brief-template.md).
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

Send the full review to the lead as your `[done]` message; only the lead posts it. The posting
protocol — who posts, the "Round N" answers in the PR body and their wording, and the inline
threads — is in [checklist.md](checklist.md), section "Posting protocol". There is no limit on
review rounds.

## 9. Privacy

No client data, no home paths (repo-relative paths only), no AI attribution, no session links.

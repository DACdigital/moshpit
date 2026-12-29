---
name: review-pr
description: Use to review a moshpit pull request, or a fix-round delta.
---

# Review a pull request

You review and send the full review to the lead as your `[done]` message. You do not commit,
push, comment, approve or merge. The lead posts it ([checklist.md](checklist.md), "Posting protocol").

Model: Sonnet in every round; Opus for a security PR (permissions, sandbox, secrets, HTTP auth,
file access). A PR keeps the model of its first round. The lead tags unclear cases and decides
on a fresh whole-diff pass. Never Haiku or Qwen.

## 1. Start
- Review a ready PR right after the push. A draft: send `[blocked] PR is a draft` and stop.
- Do not wait for CI and do not rerun what it runs: read its logs. Apart from the reruns that
  [checklist.md](checklist.md) asks for, run something yourself only to prove a finding or a
  doubt CI cannot answer (a removed guard, one hostile input, a race): one test or a few, with
  `scripts/test.sh <test files> -q` (never `--basetemp`).
- Read the spec or design note of the round. You judge the PR against it. A rule the spec lacks
  goes under **Requirement, not a finding**.
- Read the PR body: Evidence, Self-check (in a fix round, the one under that round), class ledger.

## 2. Scope of the round
- Round 1, and after a redesign: the whole diff, every changed file in full.
- Later rounds: the diff since the last reviewed commit; name that commit first. Check that the
  round changed nothing outside the review's items. In a merge commit only the other side may
  come in: `git show --remerge-diff <merge>`. A blocking or should-fix problem in unchanged code
  is still reported; no new nits on unchanged code. Do not repeat fixed findings.
- Keep your earlier rulings. Reverse one only with new evidence, and name it.
- A part you did not read or a check you did not run: name it at the end. The lead has it
  reviewed before the approval counts.

## 3. What to check
1. Every "Always" item of [checklist.md](checklist.md). The Self-check is the builder's claim;
   each item says what you rerun to test it. You do not redo the work from scratch.
2. The surface sections for the tags in the PR body, plus any surface the diff touches. Read
   only those sections.

End the review with a **Checked** block: one line per "Always" item with
what you ran or read and what came back. For example:

```
Checked
A3: queue.py:88 without `or ended` -> test_stop_after_end red. Rows without a test: none.
A4: grep "start_run(" src -> 4 callers, table b has 3. Finding 2.
```

**Guard PRs** (a check that refuses input is added or changed): name in the summary three
inputs you tried to break it with, and what happened.

**Normal use.** Ask "does this happen in normal use", not "is it possible at all". A bug in the
change stays a finding. A new safety finding needs a shown case on a normal project (harm to the
computer, a leaked secret, lost work); without one it gets one line and no issue.

## 4. Findings
Number them. Each names its **class** (the kind of mistake, not the line) and every instance
you can find, with how you found it. Say if the class is already in the PR body's class ledger.

```
3. should-fix | CLASS: <kind of mistake>
   Origin: <new in this PR | made by a fix | missed before, round N | pre-existing>
   Where: path/to/file.py:123
   Instances: <all of them, and how you found them>
   Repro: <minimal failing test or command, and the expected failure>
   What the user sees: <the effect>
   Fix: <the class-level fix> (<ran it | same pattern as path:line | untested idea>)
```

- **Your advice is code too:** a wrong hint costs a round. Run the fix, or point to the place
  in the repo that already does it; if you can do neither, write "untested idea".
- A blocking finding names the test that should have caught it; where you can, give the test
  (file, code, expected failure). For a rule with no possible test, name the rule and the check
  that should enforce it.
- From round 2, decide each origin with the diff between the reviewed heads: the code was there
  ("missed before"), or a fix or main added it ("not possible earlier"). A finding still open is
  not new. End the review with the counts.

**Severity** (only these words; an unknown one counts as blocking):
- **blocking**: correctness, security and privacy, data loss, test quality, a hard rule of the
  [worker brief](../../../docs/worker-brief-template.md).
- **should-fix**: a real problem that is not blocking. Fixed in this PR.
- **nit**: style or taste. Few. **advisory** counts as a nit.

**Sections that do not change the verdict**
- **Fix here too** (H1, H2, ...): a problem the PR did not cause (older code, or outside its
  scope) with a small fix in the same file, module or class of problem. The builder fixes it
  with a test, in this PR. Mark it "not here" with a one-line reason when it (a) needs its own
  design or a new mechanism, (b) is large or would about double the diff, (c) is unrelated, or
  (d) belongs to another open PR ("not here: goes into PR <n>"). (a) to (c) go to an open issue
  that covers it, else the parent issue, else a new one. Never drop a real problem, and never
  stretch a PR only to avoid a follow-up.
  A problem in code the PR adds, changes or causes is always a numbered finding, however small.
  So is older code that the PR's stated guarantee depends on (origin "pre-existing").
- **Test to add**: the code is right and only a test is missing. Write the complete test, run
  it green on the head and red with the guard removed, and say so. The builder adds it
  unchanged with the nits; the lead compares it with your text. If you did not run it both
  ways, it is a blocking finding as before.
- **Body fixes**: wrong text in the PR body, a comment or a doc line, where code and tests are
  right. Give the exact new text; the lead applies it. A false claim that hides a code or test
  gap (a "yes" for an untested guard, a wrong exemption reason) is a finding about that gap.

**Stop words.** Say **DESIGN STOP**, with the reason, at a sign listed in
[fix-findings](../fix-findings/SKILL.md) section 2, or when the surface needs a design change (checklist G7). Say
**needs new mechanism, split** when the fix needs one: it goes to its own small PR.

## 5. Verdict
The first line is exactly `Verdict: approve` or `Verdict: changes requested`. Any blocking or
should-fix finding: changes requested. In `moshpit_review_report` that value is `changes`;
`approve` with a blocking finding is refused, and with a should-fix it is recorded as `changes`.

Order: verdict, short summary, numbered findings, **Test to add**, **Fix here too**,
**Body fixes**, **Requirement, not a finding**, **Checked**, what you did not run.

**An approve is the last round.** The builder fixes the nits, Fix here too and Test to add
items; the lead reads that change and applies the body fixes. The same reviewer reads one more
part only if it is product code the review did not ask for, or a conflict resolved by hand in
guard, sandbox, auth or push code. After an approve no nit is raised to a should-fix; a real
bug found later is a new finding with its evidence. A merge of main with an empty
`--remerge-diff` needs no round. Rounds with changes requested have no limit.

## 6. The GitHub comment
The lead builds a short public comment from your review. Write it so that this works:
- Line 1 is only `Round N (model): approve` or `Round N (model): changes requested`.
- One line per finding: severity, what is wrong, file:line, the fix in a few words.
- From round 2, each finding line ends with one of `(missed before, round N)`,
  `(not possible earlier: the fix of round N)` (or `: main changed`), `(still open, round N)`. Every finding from round 2
  on needs one. Longer origin stories stay out.
- Nits: one line each, or `N nits, see ledger`. Fix here too and Test to add: one line each.
- No class names, repro scripts, mutation lists or process words (PO, design stop, redesign).
- In the comment and in the review: no client data, no home paths (repo-relative only), no AI
  attribution, no session links.
- Under 600 characters; 1200 is the hard limit. Full detail goes in the review ledger
  `docs/review-ledgers/pr-<n>.md`, which the lead keeps outside this repository.

```
Round 3 (Opus): changes requested
1) Blocking: sandbox off still enables forge mode, forge_config.py:242. Check the sandbox there. (missed before, round 1)
2) Should-fix: the error text leaks the token path, routes.py:88. Drop the path. (not possible earlier: the fix of round 2)
3 nits, see ledger
```

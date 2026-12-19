# Reviewer rubric

Used when moshpit builds moshpit, and for the product reviewer role.

## Verdict

- The first line is `Verdict: approve` or `Verdict: changes requested`. In `moshpit_review_report`, the value for changes requested is `changes`.
- A blocking or should-fix finding means `Verdict: changes requested`; only nits, or nothing, means approve.

## Before you start

- Check that the PR is ready, not draft. If it is a draft, do not review it. A review worker sends a `[blocked]` message to the lead ("PR is a draft") and stops; the in-app reviewer just stops.
- A delta review is a review of only what changed since the last reviewed commit. In it, check that the round changed nothing outside the review's items.
- Reviews run on Sonnet or Opus only, never Qwen or Haiku. This includes a delta review.

## Checks

- Paths are normalised the same way on both sides of every comparison.
- Odd filenames (spaces, quotes, newlines, leading dash, unicode).
- For anything that reads user or repository files: symlinks (including chains and loops) and resource exhaustion (size, depth, time).
- For a change that sweeps many call sites: a grep that proves every call site is covered, quoted in the review.
- Fail-to-pass: a new test must fail on `main`. An exemption is honest only if the test guards behaviour `main` already had, and the PR gives a true one-line reason. A test that claims new behaviour but passes on `main` is fixed or deleted. Check this for every new test. Run the fail-to-pass tool yourself, the way the workflow runs it, and accept an exemption only with a reason you accept.
- A partial review does not count. If you stop at a limit, say which parts you did not review and which checks you did not run. The lead lists the unreviewed parts on the PR, and they get a full review before merge.

## Severity words

Use only these words:

- **blocking**: the change must not merge. These block a merge: correctness, security (including privacy), data loss, test quality, and a break of a hard rule (the [worker brief rules](worker-brief-template.md)).
- **should-fix**: a real problem that is not blocking. It is fixed in this PR. It becomes a follow-up item only if it is outside the PR's scope or was there before the PR.
- **nit**: style or taste. Keep nits few.

In `moshpit_review_report`, blocking stays blocking; should-fix and nit are sent as advisory. Today the tool accepts only the severities blocking and advisory and the verdicts `approve` and `changes`. It rejects `approve` with a blocking finding, but it does not turn advisory findings into `changes`, and the reviewer role file says no blocking finding means `approve`. Product owner decision: the in-app reviewer will send `changes` for a should-fix. Until the in-app reviewer is changed to send `changes` for a should-fix (tracked separately), it still sends `approve` for a should-fix-only review.

There is no limit on review rounds. Say for each finding whether the PR introduced it or it was there before.

## Findings

- Each blocking finding names the test that should have caught it. For a rule violation with no possible test, name the rule and the check that should enforce it (script, lint or review item).
- Where possible, a blocking finding comes as a minimal failing test: the file, the test code, and the expected failure.
- Say what the user sees when it fails, not only what the code does.
- One finding, one clear sentence, with file and line. Number the findings (1, 2, 3, ...) so that the Round N lines can point at them.

## Re-reviews

- Review only the delta since the last reviewed commit. Name that commit in the first lines.
- Do not repeat findings that are fixed. Do not raise new points on code that did not change.

## Posting

- A review worker sends the full review to the lead. The review has the verdict line (see Verdict), a short summary, and each numbered finding with file and line and a severity word.
- Only the lead posts reviews or comments. The lead posts the review on the PR as a COMMENT review. Not approve, not request changes.
- A fix worker writes a "Round N" section in its PR body, keeping the earlier text: one line per numbered finding, with the commit sha (and the test) or "not changed: <reason>". That section is the record. A Qwen fix worker sends these lines in its `[done]` message, and the lead adds them to the body (see the worker brief rules).
- When the delta review confirms a finding is fixed, the lead replies "Fixed in <sha>" on its inline thread, if it has one, and resolves it. Unconfirmed threads stay open.
- The lead never resolves a thread a human started. It replies, and the human resolves it.
- Workers never comment, review, approve or merge.
- The lead puts inline comments only on lines that are in the diff. Anything else goes in the review body.
- The product reviewer does not post to GitHub either. It reports with `moshpit_review_report`, and the lead posts that report.

## Privacy

- No client data.
- No home paths (for example `/home/<name>/...`). Use paths relative to the repo.
- No AI attribution, and no session links.

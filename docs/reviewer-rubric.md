# Reviewer rubric

Used when moshpit builds moshpit, and for the product reviewer role.

## Verdict

- The first line is `Verdict: approve` or `Verdict: changes requested`. In `moshpit_review_report`, the value for changes requested is `changes`.
- Any blocking finding means `Verdict: changes requested`.

## Before you start

- Check that the PR is ready, not draft. If it is a draft, do not review it. Report "PR is a draft" to the lead and stop.
- A delta review is a review of only what changed since the last reviewed commit. In it, check that the round changed nothing outside the review's items.
- Reviews are done by Sonnet or Opus, never Haiku.

## Checks

- Paths are normalised the same way on both sides of every comparison.
- Quoted and odd filenames (spaces, newlines, leading dash, unicode).
- For anything that reads user or repository files: symlinks (including chains and loops) and resource exhaustion (size, depth, time).
- For a change that sweeps many call sites: a grep that proves every call site is covered, quoted in the review.

## Severity words

Use only these words:

- **blocking**: the change must not merge. A bug, a missing test for required behaviour, a security or privacy problem, a broken rule.
- **should-fix**: real problem, but the change can merge if the lead agrees.
- **nit**: style or taste. Keep nits few.

In `moshpit_review_report`, blocking stays blocking; should-fix and nit are sent as advisory.

Correctness, security (including privacy), data-loss and test-quality findings, and breaks of the hard rules in AGENTS.md, block a merge. Every should-fix is fixed in the same PR; there is no limit on review rounds. Only findings outside the PR's scope, or that were there before the PR, become follow-up items. Say for each finding whether the PR introduced it or it was there before.

## Findings

- Each blocking finding names the test that should have caught it. For a rule violation with no possible test, name the rule and the check that should enforce it (script, lint or review item).
- Where possible, a blocking finding comes as a minimal failing test: the file, the test code, and the expected failure.
- Say what the user sees when it fails, not only what the code does.
- One finding, one clear sentence, with file and line.

## Re-reviews

- Review only the delta since the last reviewed commit. Name that commit in the first lines.
- Do not repeat findings that are fixed. Do not raise new points on code that did not change.

## Posting

- A review worker never posts on GitHub. It does not comment on any PR, post a review, approve or merge.
- A review worker sends the full review to the lead. The review has the verdict line (`Verdict: approve` or `Verdict: changes requested`), a short summary, and each finding with file and line and a severity word (blocking, should-fix or nit).
- The lead posts the review on the PR as a COMMENT review. Not approve, not request changes.
- The lead puts inline comments only on lines that are in the diff. Anything else goes in the review body.
- The product reviewer does not post to GitHub either. It reports with `moshpit_review_report`, and the lead posts that report.

## Privacy

- No client data.
- No home paths (for example `/home/<name>/...`). Use paths relative to the repo.
- No AI attribution, and no session links.

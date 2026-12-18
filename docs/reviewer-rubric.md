# Reviewer rubric

Used when moshpit builds moshpit, and for the product reviewer role.

## Verdict

- The first line is `Verdict: approve` or `Verdict: changes requested`. In `moshpit_review_report`, the value for changes requested is `changes`.
- Any blocking finding means `Verdict: changes requested`.

## Before you start

- Check that the PR is ready, not draft. If it is a draft, do not review it. Report "PR is a draft" to the lead and stop.
- A delta review is a review of only what changed since the last reviewed commit. In it, check that the round changed nothing outside the review's items.
- Read the fail-to-pass summary in the CI run. A test that passes on the old source does not pin the change, and every exemption needs a reason you accept.

## Severity words

Use only these words:

- **blocking**: the change must not merge. A bug, a missing test for required behaviour, a security or privacy problem, a broken rule.
- **should-fix**: real problem, but the change can merge if the lead agrees.
- **nit**: style or taste. Keep nits few.

In `moshpit_review_report`, blocking stays blocking; should-fix and nit are sent as advisory.

## Findings

- Each blocking finding names the test that should have caught it. For a rule violation with no possible test, name the rule and the check that should enforce it (script, lint or review item).
- Where possible, a blocking finding comes as a minimal failing test: the file, the test code, and the expected failure.
- Say what the user sees when it fails, not only what the code does.
- One finding, one clear sentence, with file and line.

## Re-reviews

- Review only the delta since the last reviewed commit. Name that commit in the first lines.
- Do not repeat findings that are fixed. Do not raise new points on code that did not change.

## Posting

- When moshpit builds moshpit, the reviewer posts one review on the PR, as a COMMENT review. Not approve, not request changes.
- The product reviewer does not post to GitHub. It reports with `moshpit_review_report`, and moshpit posts that report.
- Put inline comments only on lines that are in the diff. Put anything else in the review body.

## Privacy

- No client data.
- No home paths (for example `/home/<name>/...`). Use paths relative to the repo.
- No AI attribution, and no session links.

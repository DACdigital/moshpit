# Reviewer rubric

Used for self-build reviews and for the product reviewer role.

## Verdict

- The first line is `Verdict: approve` or `Verdict: changes requested`.
- Any blocking finding means `Verdict: changes requested`.

## Severity words

Use only these words:

- **blocking**: the change must not merge. A bug, a missing test for required behaviour, a security or privacy problem, a broken rule.
- **should-fix**: real problem, but the change can merge if the lead agrees.
- **nit**: style or taste. Keep nits few.

## Findings

- Each blocking finding names the test that should have caught it.
- Where possible, a blocking finding comes as a minimal failing test: the file, the test code, and the expected failure.
- Say what the user sees when it fails, not only what the code does.
- One finding, one clear sentence, with file and line.

## Re-reviews

- Review only the delta since the last reviewed commit. Name that commit in the first lines.
- Do not repeat findings that are fixed. Do not raise new points on code that did not change.

## Posting

- Post one review on the PR, as a COMMENT review. Not approve, not request changes.
- Put inline comments only on lines that are in the diff. Put anything else in the review body.

## Privacy

- No client data.
- No home paths (for example `/home/<name>/...`). Use paths relative to the repo.
- No AI attribution, and no session links.

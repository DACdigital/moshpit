# Reviewer rubric

The review rules live in the `review-pr` skill: [.claude/skills/review-pr/SKILL.md](../.claude/skills/review-pr/SKILL.md).
It is the source of truth. The per-surface questions and fix patterns are in
[.claude/skills/review-pr/checklist.md](../.claude/skills/review-pr/checklist.md).

Used when moshpit builds moshpit, and for the product reviewer role.

## Checks

See "How to review" and "What to check" in the skill: CI green first, whole-diff and delta
rounds, fail-to-pass, call-site greps, symlinks and odd names, partial reviews.

## Severity words

See "Finding format" in the skill: blocking, should-fix, nit, follow-up.

## Verdict

See "Verdict line" in the skill. Any should-fix means changes requested.

## Posting

See "After the review" in the skill: the lead posts, workers never comment, review or merge.

## Privacy

See "Privacy" in the skill.

# CLAUDE.md

Short entry point for every Claude session in this repo. The full rule set is
[docs/worker-brief-template.md](docs/worker-brief-template.md).

## Skills (in `.claude/skills/`)

- `plan-and-split`: before you code. Write the split analysis; split by default.
- `write-tests`: whenever you write or change a test.
- `fix-findings`: when you answer a review round.
- `finish-task`: before you mark a PR ready and before every fix-round push. Answers go in
  the PR body under "Self-check".
- `review-pr`: when you review a pull request.

## Before a pull request is ready

Answer the review checklist in the PR body: see "Checklist before ready" in section 7 of
[docs/worker-brief-template.md](docs/worker-brief-template.md).

## Commands

- Tests: `scripts/test.sh [pytest args]`. Do not call `pytest` directly.
- Before every push: `scripts/prepush.sh --ci-set`.

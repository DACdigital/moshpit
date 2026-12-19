# CLAUDE.md

Short entry point for every Claude session in this repo. The full rule set is
[docs/worker-brief-template.md](docs/worker-brief-template.md).

## Skills (in `.claude/skills/`)

- `plan-and-split`: before you code. Write the split analysis; split by default.
- `write-tests`: whenever you write or change a test.
- `fix-findings`: when you answer a review round.
- `review-pr`: when you review a pull request.

## Before a pull request is ready

- Get your surface tags from `tools/surface_tags.py`.
- Answer every question of `.claude/skills/review-pr/checklist.md` for those tags, and for
  "Always", in the PR body: yes, no, or n/a with a reason.

## Commands

- Tests: `scripts/test.sh [pytest args]`. Do not call `pytest` directly.
- Before every push: `scripts/prepush.sh`.

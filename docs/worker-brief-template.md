# Worker brief rules

Leads paste sections 1 to 7 unchanged into every worker brief. Where the brief itself says
something else (the check command, who opens the PR, where the Self-check goes), the brief wins.

## 1. Edits and shell commands

- Change files with the Edit tool, not with Python heredocs, `sed -i` or `echo` redirects.
- Allowed shell commands:
  - `git status`, `git diff`, `git add`, `git commit`, `git log`, `git fetch`
  - `scripts/test.sh [pytest args]`: the only way to run tests.
  - `scripts/prepush.sh --ci-set [BASE]`, with `PR_BODY_FILE` set to your PR body file: static
    checks, the guard tests and the tests of the files you touched. CI runs the full suite and
    fail-to-pass; the guard check runs only nightly on `main`.
  - `uv run ruff check .`, `uv run mypy src`, `scripts/check-tracker-ids.sh`
  - `scripts/fail-to-pass.sh --base origin/main --pr N` (or `--pr-body-file <file>`)
  - The Evidence runs of section 7: the app or server on a local test port with a throwaway
    data folder, its commands, Playwright against it. Stop what you started. Never the trial
    instance or its data.
  - Build and fix workers: `git merge origin/main` (a merge commit) and
    `git push origin <your branch>`.
  - With `gh` (Qwen workers have none; the lead runs these for them): `gh pr view`; build
    workers `gh pr create --draft` and `gh pr ready N`; fix workers
    `gh pr edit N --body-file <file>` on their own PR (it replaces the whole body: write the
    full body, earlier text kept, to a file in the job's tmp dir); review workers, read only,
    `gh pr diff N`, `gh pr checks N`, job logs with `gh run view --job <id> --log`, and
    `gh api repos/<owner>/<repo>/pulls/N/reviews` (`/comments` for inline).
  - Review workers: `git show`, with or without `--remerge-diff`.
- Git: your own branch only. Never push `main`, never `--force`, never `--no-verify`, no
  rebase, squash, reset or interactive command. Never `git stash` (all worktrees share it): set
  work aside with a normal commit. Take main in only when GitHub shows a conflict, the base of
  a stacked PR merged, you need something new from main, or the reviewer asks.
- Workers never comment, review, approve or merge. Review workers also never commit or push.
- Anything else: report it to the lead. Do not work around a refusal.

## 2. Messages to the lead

- The tag (`[status]`, `[question]`, `[blocked]`, `[done]`) is the first token.
- `[done]` ends your session at once. Send it only as the very last step; until then use `[status]`.
- A build or fix `[done]` holds the PR link (Qwen: the branch name) and the test output: the
  command and the pass and fail counts. Never done without a test run. Name every failed test.
- A review worker's `[done]` is the review.

## 3. No tracker ids

A tracker id is `MOSH-n`, `MOCK-n` or `L-n`. It goes only in commit messages, branch names and
the PR title, which has the form `feat: Short sentence (XXX-123)`: a type prefix — feat, fix,
chore, docs, test, refactor, perf, ci — and the issue id always at the end in brackets. `feat`
only when a person can newly do or see something; a part that is switched off or has no page yet
is `chore`. The top title of a stack is `feat` when any pull request in the stack is `feat`.
Never an id in code, tests, comments, config, docs or the PR body. `scripts/check-tracker-ids.sh` (CI and
pre-commit) scans `src/`, `tests/`, `ui/src/`, `scripts/`, `.github/` and config, and catches
`MOSH-n`, `MOCK-n`, `(L-n)` and `L-n:`. The rule also covers `docs/`, `README.md` and the
forms the script does not catch.

## 4. Commits and PR bodies

- Commit messages are one line, no body.
- No `Co-Authored-By`, no Claude or Anthropic attribution, no session links, in commits and PR bodies.
- The repository is public: no private paths, hosts or client data. A security fix is never
  described as an attack, and an open limit of a check, sandbox, gate or permission goes to
  the lead in your report, never into the body, a comment or a test name.

## 5. Local Qwen workers

- Run only the tests of your task.
- Read files in ranges, not whole large files.
- One local slot with a 192k context: one Qwen worker at a time.

## 6. Finish

Review workers do only step 5.

1. Commit.
2. Run `scripts/prepush.sh --ci-set`. Go on only when it ends with `prepush: PASS`. A
   `PASS (short: ...; skipped: ...; unmapped: ...)` line is not a full pass: say in `[done]`
   what it lists and why CI covers it.
3. Answer [finish-task](../.claude/skills/finish-task/SKILL.md) and the checklist step of
   section 7. Put both in the PR body. Early draft pushes may skip this step.
4. Push, and send `[status] pushed <sha>` right after each push: the lead starts the review on
   it. One push per review round; no push for a change of the body only.
5. Send `[done]`.

**Who opens the PR.** A build worker with `gh` opens it as a draft early
(`gh pr create --draft`) and runs `gh pr ready N` after the push of step 4: a PR leaves draft
when it is ready for review, and reviewers take only ready PRs. Fix rounds stay on the ready PR. A Qwen
worker pushes and reports; the lead opens the PR and marks it ready.

## 7. Tests and changes

For build and fix workers.

- **First step:** the split analysis of
  [plan-and-split](../.claude/skills/plan-and-split/SKILL.md). Send it to the lead in one
  `[question]`, with every decision this brief leaves open, and the design note if the work
  decides what is allowed. Then wait for the answer.
- **Skills:** build workers read [write-tests](../.claude/skills/write-tests/SKILL.md); fix
  workers read [fix-findings](../.claude/skills/fix-findings/SKILL.md) and write-tests.
- **Minimal and complete:** the smallest change that fully meets the goal: every point of it,
  its edge cases and their tests; no side refactors, renames, reformatting, extra options or
  helpers the goal does not need. The reviewer checks both ways.
- **Evidence:** run the change for real, on top of the tests. UI: Playwright on the running
  app at phone and desktop width, with a screenshot. Backend: 2 or 3 scenarios on the real
  server or command, at least one error or edge case. A bug: the old behaviour too. Put an
  "Evidence" part in the PR body or task report: what was run and what came back (no local
  paths, hosts or tokens). Text-only change: "no runtime change".
- **Fix the class, not the instance.** Hits of the same pattern in files your task already
  changes are fixed; hits elsewhere are listed in the report, except items the review lists
  under Fix here too.
- **Fix rounds** do only what the review names. Any other change needs its own failing test
  first, or it is listed for later. No spec change during review.
- **Checklist before ready:** the brief names your surface tags. Before `gh pr ready`, or the
  `[done]` of a fix round, read the sections of
  [the review checklist](../.claude/skills/review-pr/checklist.md) for those tags and write in
  the PR body, per tag, one line: the test that shows the section's fix pattern is used, and
  each line of the section that is not true, with the reason. Tags that do not apply go on one
  line ("n/a: F, R, C"). A tagged surface left out is
  a finding.

## For the lead

Not part of the worker brief.

- Add to every build and fix brief, made by you before launch:
  - (a) the call sites, callers and routes the change must cover, as pasted grep output;
  - (b) for each hold, limit, approval, stop or state: the three lists of finish-task item b,
    not only the happy steps;
  - (c) the other open PRs on the same files, with their schema number and guards;
  - (d) the owner rules already decided for the area;
  - (e) fix briefs: the ledger classes, each as "all instances, one table test";
  - (f) the surface tags (`tools/surface_tags.py`) and the skills of section 7.
- Give each worker its own schema version number and its own paths.
- Workers do not edit the README: collect their README changes and make them in one change.
- Answer each worker's first `[question]` before it codes.
- Save each review to a file for the PR when it arrives.

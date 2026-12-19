# Worker brief rules

Leads paste sections 1 to 7 into every worker brief. Paste them unchanged.

## 1. Edits and shell commands

- Use the Edit tool for file changes.
- Do not use Python heredocs, `sed -i`, or `echo` with redirects to change files.
- Allowed shell commands:
  - `git status`, `git diff`, `git add`, `git commit`, `git log`
  - `uv run pytest` with a path or `-k`
  - `uv run ruff check .`
  - `uv run mypy src`
  - `scripts/check-tracker-ids.sh`
  - `git push origin <your branch>` (your own branch only; never `main`; never `--force`)
  - `gh pr view` (not for Qwen workers)
  - `gh pr create --draft` (not for Qwen workers; the lead runs it for them)
  - `gh pr ready N` (not for Qwen workers; the lead runs it; see section 6)
- Never use `git stash`. The stash is shared by all worktrees. To set work aside, make a normal commit on your own branch. Do not squash, reset, or use interactive git commands.
- Review workers never post on GitHub: no PR comments, no reviews, no approvals, no merges. They send the review to the lead, and the lead posts it (see [reviewer-rubric.md](reviewer-rubric.md)).
- Fix workers push only their own branch and edit only their own PR body. They never comment, review, approve or merge. A fix worker records its answers in a "Round N" section of the PR body; the format is in Posting in [reviewer-rubric.md](reviewer-rubric.md).
- For anything else: report it to the lead. Do not work around it.

## 2. Done reports

- A done report must include test output: the command, and the pass and fail counts.
- If a command was denied, say so.
- Never report done without running the tests.

## 3. No tracker IDs in code

- Do not put tracker IDs in code, tests, comments or config.
- A tracker ID is the project key (MOSH or MOCK), a dash, and a number. Also `L-` and a number. The script checks only `(L-n)` and `L-n:`; the rule covers all forms.
- Tracker IDs go only in commit messages, branch names and PR titles.
- `scripts/check-tracker-ids.sh` runs in CI and pre-commit. It scans `src/`, `tests/`, `ui/src/`, `pyproject.toml`, `.github/`, `.pre-commit-config.yaml` and `scripts/`. It fails on `MOSH-n`, `MOCK-n`, `(L-n)` and `L-n:`.
- It does not scan `docs/` or `README.md`. The rule still applies there.

## 4. Commits and PR bodies

- Commit messages are one line. No body.
- No `Co-Authored-By` lines.
- No Claude or Anthropic attribution.
- No session links.
- The same rules apply to PR bodies.

## 5. Local Qwen workers

- Run only the tests for your task. Do not run the full suite. CI or the lead runs it.
- Read files in ranges. Do not read whole large files.
- There is one local slot, with a 192k context.
- Run one Qwen worker at a time.

## 6. Finish

1. Commit.
2. Push.
3. Non-Qwen workers: if the PR is still a draft, run `gh pr ready N`. Qwen workers skip this step; the lead opens the PR.
4. Send a short `[done]` message to the lead. Include the PR link (or, for Qwen workers, the branch name) and the test output.

- **PR state, non-Qwen workers:** push your branch early and open the PR as a draft while you build (`gh pr create --draft`). When the work is done and the local checks pass (`uv run ruff check .`, `uv run mypy src`, `scripts/check-tracker-ids.sh`, and the tests you touched), run `gh pr ready N` before any review is requested or run. Fix rounds stay on the ready PR; never switch it back to draft. Reviewers review only ready PRs. Commits pushed early are normal commits with one-line messages; no WIP markers are needed.
- **PR state, Qwen workers:** do not open or change the PR yourself. When the work is done and the local checks pass, push your branch and report. The lead opens the PR as a draft while checks run, and marks it ready when the checks pass, before any review.
- **Who pushes:** every worker pushes only its own branch (never `main`, never force). Qwen workers push and report; the lead opens the PR. Other workers open the PR themselves.
- **Status after push:** send a `[choreo <name> status]` message "pushed <sha>" right after each push. When the lead gets it for a fix round, the lead starts the delta review.

## 7. Tests and changes

Before you code: list every open decision (anything this brief leaves open). Send the list to the lead as one `[question]`. Then wait.

- Tests assert what the user sees: UI text, API response, audit row. Do not assert internals.
- A bug-fix test must fail on `main` before the fix. Say so in the PR body and paste the failing output.
- List the callers of every function you change. For each caller, say how you checked it (paste the grep result).
- Every new file or config read must handle missing, unreadable and non-UTF-8 input. The error text must not contain an absolute path or file content.
- Fix the class of the bug, not only the instance. Grep for the same pattern elsewhere. "Fix each hit" means each hit of the check script that is inside the files your task already changes; a hit elsewhere is listed in the report, not fixed.
- Review rules: [reviewer-rubric.md](reviewer-rubric.md). Expect your PR to be judged by them.
- **No extras:** a fix round does only the items named in the review. Any extra change, even a small one called trivial, needs its own failing test first. If an extra change has no failing test, do not make it: list it in your report as left for later.
- **State, lock and flow code (first build and fix rounds):** the lead writes the list of states and transitions in the brief. Check your work against that list:
  - write a failure-injection test for each (a crash, an error or a concurrent writer at that point);
  - mutation check: for each guard, remove it in a scratch copy and confirm a test fails;
  - re-read your diff against the list before pushing.
- **Fail-to-pass:** every new test must fail on `main` (see Checks in [reviewer-rubric.md](reviewer-rubric.md)).

## For the lead

Not part of the worker brief.

- Reject a done report without test output.
- Save each review report to a file for the PR when it arrives.
- Review reports must not contain client data or AI attribution.
- Give each worker its own schema version number and its own owned paths. Workers touch only those.
- Do not let workers edit the README. Collect their README changes and make them in one change.
- Answer each worker's open-decision `[question]` before it starts to code.

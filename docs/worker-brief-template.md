# Worker brief rules

Leads paste sections 1 to 7 into every worker brief. Paste them unchanged.

## 1. Edits and shell commands

- Use the Edit tool for file changes.
- Do not use Python heredocs, `sed -i`, or `echo` with redirects to change files.
- Allowed shell commands:
  - `git status`, `git diff`, `git add`, `git commit`, `git log`
  - `scripts/test.sh`, with or without targeted args such as a path or `-k` (the only way to run tests; it sets the timeouts and the memory cap, so do not call `pytest` directly)
  - `scripts/prepush.sh [BASE]` (run it before every push, not the full suite: static checks, the tests related to your diff, fail-to-pass; set `PR_BODY_FILE` to your PR body file; CI runs the full suite and is the final gate)
  - `uv run ruff check .`
  - `uv run mypy src`
  - `scripts/check-tracker-ids.sh`
  - `scripts/fail-to-pass.sh --base origin/main --pr N` (review, build and fix workers)
  - `git fetch`
  - Build and fix workers only:
    - `git merge origin/main` (a normal merge commit, no rebase)
    - `git push origin <your branch>` (your own branch only; never `main`; never `--force`)
  - Not for Qwen workers (they have no `gh`; the lead runs these for them):
    - all workers: `gh pr view`
    - build workers: `gh pr create --draft`, `gh pr ready N` (see section 6)
    - fix workers: `gh pr edit N --body-file <file>`. It replaces the whole body, so write the full body, with the earlier text kept, to a file with the Write tool, in the job's tmp dir (outside the repo). Edit your own PR only.
    - review workers, read-only (the review worktree is at the PR head, so you can read whole files): `gh pr diff N` and `gh api repos/<owner>/<repo>/pulls/N/reviews` (add `/comments` for inline comments). Use `gh api` only to read.
- Never use `git stash`. The stash is shared by all worktrees. To set work aside, make a normal commit on your own branch. Do not squash, reset, or use interactive git commands.
- Workers never comment, review, approve or merge.
- Review workers do not commit, push or change the PR. They send the review as their `[done]` message, and the lead posts it (see [the review-pr skill](../.claude/skills/review-pr/SKILL.md)).
- A fix worker records its answers in a "Round N" section of the PR body; the format is in the posting protocol in [the review-pr checklist](../.claude/skills/review-pr/checklist.md). A Qwen fix worker cannot edit the body: it sends its Round N lines in its `[done]` message, and the lead adds them to the body.
- For anything else: report it to the lead. Do not work around it.

## 2. Done reports

- The tag (`[status]`, `[question]`, `[blocked]`, `[done]`) is the first token of every message.
- A done report must include test output: the command, and the pass and fail counts. For a review worker the review is the report; give test output only if you ran tests.
- If a command was denied, say so.
- Build and fix workers never report done without running the tests.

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

Review workers do only step 5: no commit, no push. Build and fix workers do steps 1 to 5.

1. Commit.
2. Before every push run `scripts/prepush.sh` (not the full suite). Push only when it ends with `prepush: PASS`. A `PASS (skipped: ...; unmapped: ...)` line is not a full pass: say in your `[done]` message what it lists and why CI covers it.
3. Push.
4. Non-Qwen build workers: if the PR is still a draft, first answer the checklist for your surface tags in the PR body (see section 7), then run `gh pr ready N`. Fix workers and Qwen workers skip this step; the lead opens the Qwen PR.
5. Send the `[done]` message to the lead. A fix worker first updates the checklist answers in the PR body (section 7). A build or fix worker keeps it short and includes the PR link (or, for Qwen workers, the branch name) and the test output. A Qwen fix worker adds its Round N lines. A review worker sends the review as its `[done]` message.

- **PR state, non-Qwen build workers:** push your branch early and open the PR as a draft while you build (`gh pr create --draft`). When the work is done and the local checks pass (`uv run ruff check .`, `uv run mypy src`, `scripts/check-tracker-ids.sh`, and the tests you touched through `scripts/test.sh`), run `gh pr ready N` before any review is requested or run. Reviewers review only ready PRs. Commits pushed early are normal commits with one-line messages; no WIP markers are needed. Non-Qwen fix workers: fix rounds stay on the ready PR; never switch it back to draft.
- **PR state, Qwen workers:** do not open or change the PR yourself. When the work is done and the local checks pass, push your branch and report. The lead opens the PR as a draft while checks run, and marks it ready when the checks pass, before any review.
- **Who pushes:** build and fix workers push only their own branch (never `main`, never force). Qwen workers push and report; the lead opens the PR. Non-Qwen build workers open the PR themselves.
- **Status after push:** send a `[status]` message "pushed <sha>" right after each push. When the lead gets it for a fix round, the lead starts the delta review. The last push of a round needs both the `[status]` message and the `[done]` message.

## 7. Tests and changes

For build and fix workers. Review workers skip this section.

First step, before any code: the split analysis. Write 5 to 10 lines in the PR body or the issue (or in the [question] for a worker that cannot open a PR): the concerns the work touches, the estimated diff size (src plus tests), the security surfaces, and the decision (split or not) with the PR list. Split when any of these is true: more than one concern; a new security mechanism; an estimated diff over about 400 lines of src plus tests; more than 3 modules. For a big PR that is already open: at a design stop, consider a split first. See [the plan-and-split skill](../.claude/skills/plan-and-split/SKILL.md).

```
Split analysis
- Concerns: <list>
- Estimated diff: <n> lines (src <n>, tests <n>)
- Modules: <n>
- Security surfaces: <list, or none>
- Decision: split / no split
- PRs: <numbered list, one sentence each>
```

Then list every open decision (anything this brief leaves open). Send the list to the lead as one `[question]`. The split analysis goes into that same `[question]`. Then wait.

- **Skills:** a build worker reads [write-tests](../.claude/skills/write-tests/SKILL.md) first, and [plan-and-split](../.claude/skills/plan-and-split/SKILL.md) for small or security-tagged work. A fix worker reads [fix-findings](../.claude/skills/fix-findings/SKILL.md) and write-tests first.
- **Checklist before ready:** the brief names your surface tags (`tools/surface_tags.py` computes them). Before `gh pr ready` (or before the `[done]` of a fix round), answer every question of [the review checklist](../.claude/skills/review-pr/checklist.md) for those tags and for "Always", in the PR body: yes, no, or n/a with a reason.
- **Policy code** (code that decides what is allowed) starts with a design note of about 10 lines and a trust table, sent in the first `[question]` and approved before any code. Remove the capability or use an allow list; never a list of bad forms of a language the attacker writes. See the plan-and-split skill.
- **No spec change during review rounds:** a new owner rule is a new PR.
- **Fix rounds:** update the PR body last. Every claim in it must be true for the head you push.
- Tests assert what the user sees: UI text, API response, audit row. Do not assert internals.
- **Fail-to-pass:** every new test must fail on `main`; say so in the PR body and paste the failing output (a Qwen worker has no PR body: it puts the failing output in `[done]`). Exemptions: see Fail-to-pass in [the review-pr skill](../.claude/skills/review-pr/SKILL.md).
- List the callers of every function you change. For each caller, say how you checked it (paste the grep result).
- Every new file or config read must handle missing, unreadable and non-UTF-8 input. The error text must not contain an absolute path or file content.
- Fix the class of the bug, not only the instance. Grep for the same pattern elsewhere. "Fix each hit" means each hit of the check script that is inside the files your task already changes; a hit elsewhere is listed in the report, not fixed.
- Review rules: [reviewer-rubric.md](reviewer-rubric.md). Expect your PR to be judged by them.
- **No extras:** a fix round does only the items named in the review. Any extra change, even a small one called trivial, needs its own failing test first. If an extra change has no failing test, do not make it: list it in your report as left for later.
- **State, lock and flow code (first build and fix rounds):** the lead writes the list of states and transitions in the brief. Check your work against that list:
  - write a failure-injection test for each (a crash, an error or a concurrent writer at that point);
  - mutation check: for each guard, remove it in a scratch copy and confirm a test fails;
  - re-read your diff against the list before pushing.

## For the lead

Not part of the worker brief.

- Reject a build or fix worker's done report without test output.
- Save each review report to a file for the PR when it arrives.
- Review reports must not contain client data or AI attribution.
- Give each worker its own schema version number and its own owned paths. Workers touch only those.
- Do not let workers edit the README. Collect their README changes and make them in one change.
- Answer each worker's open-decision `[question]` before it starts to code.
- Paste sections 1 to 7 unchanged into every build and fix brief. Add these, made by you before launch:
  - (a) the call sites, callers, routes or states the change must cover (paste the grep output);
  - (b) the other open PRs that touch the same files, with their schema number and guards;
  - (c) the owner rules already decided for the area;
  - (d) fix briefs only: the class ledger classes, each as "all instances, one table test".
- Name the skills in every brief: build, `write-tests` (plus `plan-and-split` for small or security-tagged work); fix, `fix-findings` and `write-tests` first.
- Name the surface tags in every brief (`tools/surface_tags.py` computes them) and point to the checklist rule in section 7.

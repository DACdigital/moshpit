# Worker brief rules

Leads paste sections 1 to 7 into every worker brief. Paste them unchanged.

## 1. Edits and shell commands

- Use the Edit tool for file changes.
- Do not use Python heredocs, `sed -i`, or `echo` with redirects to change files.
- A hook, `.claude/hooks/no_heredoc_edits.py` (registered in `.claude/settings.json` for the Bash tool), is a best-effort tripwire for these two rules. It is not a security boundary: it catches the usual habits, and a determined bypass exists. The rules apply in full either way. Reason: shell writes bypass the Edit and Write tools, so the change is never shown as a reviewed diff and files get clobbered.
  - It covers, judged on the command words and their own options (not on quoted text or heredoc bodies): `sed`/`perl`/`ruby -i`, `awk -i inplace`, `ed`, `ex`, `vim -c`, `patch`, `git apply`, `git checkout --`, `git restore`, `find -delete`; `tee`, `cp`, `mv`, `install`, `ln`, `truncate`, `rm`, `touch`, `mkdir` and `dd of=` when a path is inside the repo or not provably outside it; python, node, perl, ruby and awk one-liners or stdin scripts that call a file write or delete API; redirects (`>`, `>>`, `&>`, `<>` and the like) into the repo or to a target it cannot resolve; computed program names, `eval` and a pipe into a shell. A command it cannot parse is refused.
  - It does not cover: `sed` `w` commands, other interpreters, `git reset --hard` and `git clean`, `curl -o`, or any program it does not know. Scratch paths outside the repo (for example `/tmp`) are allowed.
  - `git commit -m "$(cat <<'EOF' ... EOF)"` is a heredoc into cat and stays allowed. The refusal message points back to this section.
- Allowed shell commands:
  - `git status`, `git diff`, `git add`, `git commit`, `git log`
  - `scripts/test.sh`, with or without targeted args such as a path or `-k` (the only way to run tests; it sets the timeouts and the memory cap, so do not call `pytest` directly)
  - `scripts/prepush.sh [BASE]` (run it before every push, not the full suite: static checks, the tests related to your diff, fail-to-pass; set `PR_BODY_FILE` to your PR body file; CI runs the full suite and is the final gate)
  - `uv run ruff check .`
  - `uv run mypy src`
  - `scripts/check-tracker-ids.sh`
  - `scripts/fail-to-pass.sh --base origin/main --pr N` (review, build and fix workers)
  - `git fetch`
  - Starting the app or server on a local test port with a throwaway data folder, running its commands, and running Playwright against it (the Evidence runs of section 7). The worker stops what it started. Never the trial instance or its data. Also applies to a reviewer rerunning a scenario.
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
2. Before every push run `scripts/prepush.sh` (not the full suite). Push only when it ends with `prepush: PASS`. A `PASS (skipped: ...; unmapped: ...)` line is not a full pass: say in your `[done]` message what it lists and why CI covers it. Then run [the finish-task skill](../.claude/skills/finish-task/SKILL.md) and put its answers in the PR body under "Self-check" (a fix round: under its "Round N"). Do this before `gh pr ready` and before every push of a fix round; early draft pushes may skip it.
3. Push.
4. Non-Qwen build workers: if the PR is still a draft, do the checklist step of section 7 first, then run `gh pr ready N`. Fix workers and Qwen workers skip this step; the lead opens the Qwen PR.
5. Send the `[done]` message to the lead. A fix worker first does the checklist step of section 7. A build or fix worker keeps it short and includes the PR link (or, for Qwen workers, the branch name) and the test output. A Qwen fix worker adds its Round N lines. A review worker sends the review as its `[done]` message.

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

- **Skills:** the split analysis above is the first step for every build and fix worker; [plan-and-split](../.claude/skills/plan-and-split/SKILL.md) is the skill that gives it. A build worker reads [write-tests](../.claude/skills/write-tests/SKILL.md) first, and plan-and-split in full for small or security-tagged work. A fix worker reads [fix-findings](../.claude/skills/fix-findings/SKILL.md) and write-tests first.
- **Checklist before ready:** the brief names your surface tags (`tools/surface_tags.py` computes them). Before `gh pr ready` (or before the `[done]` of a fix round), answer every question of [the review checklist](../.claude/skills/review-pr/checklist.md) for those tags and for "Always", in the PR body: yes, no, or n/a with a reason. A "yes" names the test, the file:line or the Self-check row that proves it. An "n/a" gives a reason for each surface letter. A bare "n/a", a pointer to a section with no row, or a surface left out is a finding.
- **Policy code** (code that decides what is allowed): send the design note and trust table in the first `[question]`; the lead (or one Opus pass) approves it before any code. The rules are in [plan-and-split](../.claude/skills/plan-and-split/SKILL.md#design-note-before-security-sensitive-code).
- **Review rounds:** no spec change (see [plan-and-split](../.claude/skills/plan-and-split/SKILL.md#during-review)); update the PR body last and check it with item d of [finish-task](../.claude/skills/finish-task/SKILL.md).
- Tests assert what the user sees: UI text, API response, audit row. Do not assert internals.
- **Minimal and complete:** Make the smallest change that fully meets the goal: every point of it, its edge cases and their tests; nothing beyond it (no side refactors, renames, reformatting, extra options or helpers the goal does not need).
- **Evidence:** not done until the change was run for real, on top of the tests. UI: Playwright on the running app at phone and desktop width, with a screenshot; backend: 2-3 scenarios on the real server or command, at least one error or edge case; a bug: the old behaviour too. Put an "Evidence" part in the PR body or task report: what was run and what came back (no local paths, hosts or tokens); text-only change: "no runtime change".
- **Fail-to-pass:** every new test must fail on `main`; say so in the PR body and paste the failing output (a Qwen worker has no PR body: it puts the failing output in `[done]`). Exemptions: see Fail-to-pass in [the review-pr skill](../.claude/skills/review-pr/SKILL.md).
- Check every caller of a function you change, every failing call you add, and every guard line you add: items a to c of [finish-task](../.claude/skills/finish-task/SKILL.md).
- Fix the class of the bug, not only the instance. "Fix each hit" means each hit of the check script that is inside the files your task already changes; a hit elsewhere is listed in the report, not fixed.
- Review rules: [reviewer-rubric.md](reviewer-rubric.md). Expect your PR to be judged by them.
- **No extras:** a fix round does only the items named in the review. Any extra change, even a small one called trivial, needs its own failing test first. If an extra change has no failing test, do not make it: list it in your report as left for later.
- **State, lock and flow code (first build and fix rounds):** the lead writes the list of states and transitions in the brief. Check your work against that list:
  - write a failure-injection test for each (a crash, an error or a concurrent writer at that point);
  - re-read your diff against the list before pushing.
  The guard lines go in the finish-task guard table like any other guard.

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
- Name the skills of section 7 and the surface tags in every brief.

# Review checklist: what to check, per surface

Used by the `review-pr` skill. First take the surface tags from the PR. Then add any surface
the diff touches that the PR did not tag (changed paths and imports show it: a `subprocess`
import is S, a routes file is R, a schema file is D). An untagged surface is not a finding by
itself.

For each tag, answer every question with **yes**, **no** or **n/a plus a reason**. A "no" is a
finding. Each surface ends with the **fix pattern** that closes the whole class. When a finding
fits a class, ask "does the change use the pattern?" and list every instance, not only the first.

Checks that a script does today are marked **script**. Checks marked **by hand** are manual steps
for the reviewer; no tool exists for them yet; they are described below.

**For builders.** The builder answers these same questions in the PR body before ready (rule:
"Checklist before ready" in section 7 of [the brief template](../../../docs/worker-brief-template.md)).
The reviewer checks those answers against the diff; a wrong or missing answer is a finding.

## Always, for every PR

- Paths are normalised the same way on both sides of every comparison.
- Odd filenames are handled (spaces, quotes, newlines, leading dash, unicode).
- Anything that reads user or repository files: symlinks (chains and loops) and resource
  exhaustion (size, depth, time).
- No part of the goal is missing, and no changed line can be removed with the goal still met (if one can, name the lines).
- An "Evidence" part shows the change run for real and covers the goal ("no runtime change" for text only); the reviewer reruns one scenario.

## S. Subprocess spawning

| # | Question | How |
|---|---|---|
| S1 | Does every new process start go through an approved starter? Spawning includes `subprocess.*`, `loop.subprocess_*`, `os.system`, `os.exec*`, `os.spawn*`, `posix_spawn*`, `posix`, `pty.spawn`, `asyncio.create_subprocess_*`, `anyio.run_process`, `anyio.open_process`, `anyio.to_process`, `multiprocessing`, process pools, `runpy`, `ctypes`, `cffi`. | grep for each spelling |
| S2 | Is `env=` given on every call, built from a fixed list of names, never `os.environ` minus a prefix? Is `env=None` refused? | script: the default runner refuses `env=None`; grep the rest of `src/` |
| S3 | Is there a test per spawn site that sets FAKE secrets in the parent and checks that the child env is a subset of the allow list? | read the tests |
| S4 | Can the child reach a secret another way: the parent's `/proc/<pid>/environ`, an inherited fd (needs `O_CLOEXEC`), a wrapper or parent shell env? | by hand |
| S5 | Is argv a list with no shell? Does no caller pass a free argv to a starter (`sh -c`, `-c alias.x=!cmd`)? Is each agent value checked with fullmatch and placed after `--`? | grep callers of each starter |
| S6 | Does the process run in a cwd that moshpit owns? Does Python run with `-I`, so that the agent's checkout cannot shadow a module? Is the binary an absolute path? | by hand |
| S7 | Does every spawn have a timeout and an output cap, and kill the whole process group? Does the child die with moshpit? | by hand |
| S8 | Is blocking work (a spawn, a parse, a disk read) kept off the event loop, or bounded? | by hand |

**Fix pattern.** One starter for each kind of child (forge tools use `run_tool` with `tool_env`;
project commands use a sandbox runner; git uses one pinned runner, see G). The env is built from
fixed names and never reads `os.environ`. A structural AST test allows spawning only in the
starter modules, with a table of every known spelling as a failing case, and the known limits
written down. Secrets never live in moshpit's process env: they are read from a 0600 file at the
moment of the call.

## F. File reads and writes

| # | Question | How |
|---|---|---|
| F1 | Does every read of a file that an agent, a repo or a user can write go through `read_text_safe` or `open_safe` (module `safe_read`)? | script: `scripts/check-safe-reads.sh` |
| F2 | Is the file type checked with `fstat` on the open fd (`S_ISREG`), not with a stat of the path before the open? | grep for `is_file()` or `stat()` before `open` |
| F3 | Is a parent folder that is a symlink handled? Either open the folder with `O_DIRECTORY` and `O_NOFOLLOW`, check owner and mode, then open the file with `dir_fd`; or check containment with realpath. | by hand |
| F4 | Is `follow_symlinks=True` used only for operator or package files, never for a file an agent can write? | grep the callers |
| F5 | Does a write use `O_CREAT`, `O_EXCL` and `O_NOFOLLOW`, a unique temp name and `fchmod`? Are two concurrent writers safe? | by hand |
| F6 | Are paths compared after realpath on both sides, component by component (not `startswith`)? Does the check also refuse a path that **contains** a denied folder? | table of inputs |
| F7 | Are odd names refused or handled: newline, lone surrogate, `%FF`, leading `-`, `~user`, spaces, quotes, unicode? | table of inputs |
| F8 | Does every limit (size, depth, links, number of paths, steps) refuse when reached, and does each limit have its own test? | guard removal, by hand |
| F9 | Do secret files and folders need 0600/0700, the right owner and `nlink == 1`, with the checks done on the fd? | by hand |

**Fix pattern.** `safe_read` for every read: `O_NONBLOCK` and `O_NOFOLLOW`, `fstat` before the
first byte, a cap of cap+1. A `dir_fd` walk when the path must stay inside a folder. One path
guard (realpath, component-wise roots, denied folders at or under the path) for every path a user
picks. Invalid config fails closed and never widens access.

## G. Git on a repo that an agent controls

Rule: **nothing an agent can write decides what moshpit's git does.** That covers `.git`, the
`.git` file, `commondir`, config, `config.worktree`, includes, alternates and refs.

| # | Question | How |
|---|---|---|
| G1 | Does every moshpit git call go through one pinned runner, so that no call builds its own argv and env? | grep for git argv built elsewhere |
| G2 | Do the git dir and common dir come from moshpit's own records (the main `.git`, a real folder checked with lstat and with no `commondir`; the worktree record under `.git/worktrees/*/gitdir`), never from the agent's `.git` file, symlink or `commondir`? | by hand |
| G3 | Are `GIT_CEILING_DIRECTORIES`, `GIT_CONFIG_NOSYSTEM` and `GIT_CONFIG_GLOBAL` set, and every git location variable cleared (`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_CONFIG`, `GIT_ALLOW_PROTOCOL`, `GIT_EXEC_PATH`, `GIT_NAMESPACE`)? | assert on the env |
| G4 | Are the dangerous keys overridden on the command line for every call (`core.fsmonitor=`, `core.hooksPath=/dev/null`, `protocol.allow=never`, `gc.auto=0`, `--no-follow-tags`, `--recurse-submodules=no`, `safe.bareRepository=explicit`)? | assert the flags in the runner |
| G5 | If the code reads repo config at all: is it an exact-key allow list with closed value sets, parsed with `-z`, covering includes and `config.worktree`? Does an empty list count as a refusal? | by hand |
| G6 | Is the commit pinned once (`rev-parse <ref>^{commit}`) and then used as `<sha>:<ref>`, so that the agent cannot move the ref between check and use? | by hand |
| G7 | Can an agent write `.git` between the check and the use (alternates, symlinked `objects`, `commondir`, a config race)? If yes, this is a **DESIGN STOP**: use a moshpit-owned mirror or a read-only bind, not one more check. | by hand |
| G8 | Is every agent value placed in a refspec or path (task id, branch) checked with fullmatch or `check-ref-format`? | grep |
| G9 | Before moshpit writes config, does it check that the path is not a linked worktree or a submodule (`--git-dir` equals `--git-common-dir`)? | by hand |
| G10 | Are network operations (push, ls-remote, delete) gated on every public entry point, not only in the caller? | grep the entry points |

**Fix pattern.** One git runner with a pinned `GIT_DIR` and `GIT_COMMON_DIR` taken from moshpit's
records, a fixed env, `-c` overrides and the ceiling. Every push runs only from a moshpit-owned
mirror that agents cannot write. The agent's `.git` and worktree metadata are bound read-only in
the sandbox. A list of bad config keys is never the boundary. Tests that touch git config run in
temporary repos only (`scripts/check-git-config.sh` guards this).

## H. Shell command guards

| # | Question | How |
|---|---|---|
| H1 | Is the guard an allow list (programs, then subcommands, then options per program), where anything unlisted is denied? | read |
| H2 | Does it judge what the shell will run, not the raw text? `$'..'`, braces, `${..}`, globs, `~`, `=word`, history, aliases, traps, `source` and `eval`, zsh options: each one refused or modelled? | table of inputs |
| H3 | When the parser gives up (too long, unknown form, None), does the check fail closed or add a stricter view, and never fall back to a weaker one? | guard removal |
| H4 | Is each limit measured on the text the agent sent, not on the expanded text? | by hand |
| H5 | Can an internal marker or a control character come from the input? | by hand |
| H6 | Does a permission rule such as `Bash(git diff*)` match only one simple command, up to a word boundary (no `&&`, pipe, `;` or redirection)? | table of inputs |
| H7 | Does the run match what the check assumes: the cwd (prefix `builtin cd -- <root> \|\| exit 1`), the real shell (zsh, not bash), `CDPATH`, the operator's aliases? | by hand |
| H8 | Is the guard linear with a hard cap, proven by counted work and not by a timer? | script: the `WORK` counter in `src/moshpit/workers/readonly.py` and ruff `TID251` |
| H9 | Is the test a generated matrix or a differential test (real bash, stdlib shlex), not a hand list of examples? Is there a no-over-denial control list? | read the tests |

**Fix pattern.** An allow list of programs and options. Check several word views (raw, expanded,
quotes and backslashes removed) and deny if any view hits. Every cap refuses. Run the accepted
command behind a fixed prefix, so that the check's assumption is true at run time. Paths built at
run time (`$VAR`, glob matches) belong to the sandbox, and the PR says so. Never list the bad
forms of a language that the attacker writes.

## R. HTTP routes of the local server

| # | Question | How |
|---|---|---|
| R1 | Does every route with a side effect check that Host is loopback **and** that Origin or `Sec-Fetch-Site` is moshpit's own UI (CSRF and DNS rebinding)? | by hand: foreign Host and Origin on every route |
| R2 | Is the check in one middleware that a new route, a mount, a websocket or PUT/PATCH/DELETE cannot skip? | read, then add a route in a scratch copy |
| R3 | Is the token compare exact and constant-time, single use, with an expiry and an HttpOnly, SameSite=Strict cookie? Do the tests send a prefix, an empty Bearer and a wrong cookie? | read the tests |
| R4 | Are the status codes right: no 408 for slow work (browsers retry it), 4xx for bad input and not 500, 403 for a refusal, 409 for invalid config? | read |
| R5 | Does a GET stay read-only (no network call, no audit write, no mode change)? | read |
| R6 | Does an error body hold a fixed code and no `str(e)`? | grep, see E |
| R7 | Is a long side effect (a dialog) one at a time, with a timeout and a lock that is released on timeout or disconnect? | by hand |
| R8 | Can agent code reach the API (project commands on 127.0.0.1)? If yes, is it blocked by the sandbox network rule? | by hand |

**Fix pattern.** One guard (a loopback host set plus an own-origin check) in one middleware. A
test lists all routes from the app object, so a new route is covered without anyone adding it.
Project commands run with the network unshared.

## E. Secrets and error text

| # | Question | How |
|---|---|---|
| E1 | Is every place where an exception becomes text scrubbed **at the source** by the one scrubber, not separately in each consumer? | grep for `str(e)` and `f"{type(e).__name__}: {e}"` |
| E2 | Is raw tool output (git or gh stderr) kept out of audit rows, events and replies, replaced by a fixed category, the exit code and a short hash? | by hand |
| E3 | Are labels built from input (a config subsection, a section name) mapped to a closed set? | by hand |
| E4 | Does one table test send a FAKE path and tokens (Bearer, `sk-ant`, `ghp_`, AKIA, without digits, in upper case) through every route and check that none survive while the exception type name does? | read the tests |
| E5 | Is the secret kept out of argv, out of moshpit's env and out of logs, and read from a 0600 file only at the call? | grep |
| E6 | Is agent text that goes outside (PR title and body) capped, with @mentions and closing keywords made harmless by an ASCII regex? | by hand |
| E7 | Do fixtures use FAKE values and no real token prefixes? | grep `tests/` |
| E8 | Does the deny-read list cover every credential file the change relies on (`~/.netrc`, `~/.git-credentials`, forge CLI config)? | by hand |

**Fix pattern.** One scrubber at each source, anchored rules, and a table test over every route.
Reasons are constants. Tokens come from a file and are passed only to the one child that needs
them.

## D. DB migrations and state machines

| # | Question | How |
|---|---|---|
| D1 | Is the migration additive, with a schema number that does not clash with main or other open PRs, and a test from the last version that keeps old rows? | script: `tools/check_schema_versions.py` |
| D2 | Do tests pin behaviour and not the `SCHEMA_VERSION` number? | read: grep tests/ for a literal schema number |
| D3 | Is each transition a conditional UPDATE on the allowed earlier states, under the write lock, not a read followed by a write? | read |
| D4 | Do closed sets (states, errors, severities) exist as constants and are they checked on write? Does a missing value fail closed? | read |
| D5 | Does the PR body list the states and transitions it adds, with a failure-injection test for each (crash, error, concurrent writer)? Does every failure leave a consistent state? | compare the body list with the diff |
| D6 | Does code that holds a lock or calls the network refuse a transaction the caller left open, instead of committing or rolling it back? | by hand |
| D7 | Is "never raises" still true when the audit write fails (database locked)? | by hand |
| D8 | After a change of vocabulary, do old rows still read and show correctly? | by hand |

**Fix pattern.** `db.begin_write` plus `UPDATE ... WHERE status IN (<allowed earlier states>)`. A
state table in the PR body. One test per transition with failure injection.

## C. Concurrency and locks

| # | Question | How |
|---|---|---|
| C1 | Is there a test with two concurrent calls of the same operation (gather, or a blocked adapter)? | read the tests |
| C2 | Is there no await, network call or subprocess under the DB write lock, and is the order begin_write, then commit, then publish? | read |
| C3 | Does the design avoid relying on an in-process lock against agents, which are other processes? | by hand |
| C4 | Does nothing change process-wide state (`os.environ`, cwd) across an await? Are settings read from a snapshot taken at startup? | grep for `os.environ` writes in `src/` |
| C5 | Does removing each lock make a test fail (hold it from another thread and show that the call waits)? | guard removal |
| C6 | Are cleanups in `finally`, with counters (not sets) for overlapping work, and is `CancelledError` handled? | read |
| C7 | Does the **merged** tree pass with the other open PRs' contracts (import guard entries, lint bans, schema numbers)? | by hand: merge in a scratch copy |

**Fix pattern.** `begin_write` for every write, a counter per task for launches in flight,
settings from a startup snapshot, and the guard-removal check for every lock.

## U. UI

| # | Question | How |
|---|---|---|
| U1 | Is every new refusal or "off" state visible where the user acts, not only in an audit screen or an event no UI shows? | run the UI |
| U2 | Does each message say what to do next, and is that hint true? | read |
| U3 | Does cancel keep the user's input, and is a control disabled while its action runs? | run the UI |
| U4 | Are touch targets at least 44 px, as the body claims? | mobile viewport |
| U5 | Does a dev proxy leave the Origin check intact? | read the proxy config |
| U6 | Is text that comes from an agent or a repo shown as text, never as HTML? | grep for `dangerouslySetInnerHTML` |

**Fix pattern.** One note component for "off" states, filled from a read-only API field.

## T. Tests

| # | Question | How |
|---|---|---|
| T1 | Does a red CI job on the head come from this PR? Do not wait for a pending one | `gh pr checks`, job log |
| T2 | Does each new test fail on main, and is each exemption reason true? | script: `scripts/fail-to-pass.sh` |
| T3 | Does removing each guard line that the PR adds make at least one test fail? | self-check guard table; re-run picked rows by hand |
| T4 | Does the test assert the exact reason or class, not only "refused", which another guard also gives? | read |
| T5 | Does the test go through the public entry point (hook, route, adapter) and not patch private names (`Path.open`, `module.subprocess`)? | read |
| T6 | No wall clock: counted work, `tests/waiting.py` helpers, no SIGALRM, no busy loop? | script: ruff `TID251` |
| T7 | Is the test vacuous somewhere: does it skip on a newer git, pass on an empty input, or skip in CI? | run with `-rs` |
| T8 | Is a class closed by one table, generated or differential test that holds every instance in the class ledger? | read |
| T9 | Is the test hermetic: scratch HOME and XDG, no real gitconfig, FAKE secrets, no CI env such as `GH_TOKEN` leaking in? | script: `scripts/check-git-config.sh` |
| T10 | Is there a control that shows the refused input is really harmful, and a list of normal inputs that must still pass? | read |
| T11 | Do the test's name and docstring match what it asserts? | read |

**Fix pattern.** Failing test first, in its own commit. One table test per class. Counted work in
place of time. Remove each added guard and list the guards that survive, instead of hunting for
them by hand.

## Manual steps for checks with no tool yet

No script exists for these. Do them by hand and quote the result in the review.

- **Guard removal, the mutation check (T3, F8, C5, H3).** Run it in a scratch copy outside the
  repo. A copied `.venv` still imports the real worktree's source through the editable install,
  so every mutation looks like it survived: run `uv sync` inside the copy and check that
  `python -c "import moshpit; print(moshpit.__file__)"` points into the copy. Delete one added
  guard line at a time with an editor tool, not `sed -i`, run the touched tests, and list every
  guard whose removal leaves all tests green. Which lines: the rows of the builder's guard table
  you picked (see "Mutation checks" in the skill) and any added guard line with no row. Delete
  the copy afterwards.
- **Foreign Host and Origin over every route (R1).** List the routes from the app object. Send
  each one a foreign `Host` and a foreign `Origin`. Each side-effect route must refuse. Add a
  route in the scratch copy and check that it is covered without a new test row.
- **Raw exception text (E1, R6).** grep `src/` for `str(e)`, `repr(e)` and
  `f"{type(e).__name__}: {e}"` where the result reaches an event, an audit row or a reply.
- **CI on a merge with other open PRs (C7).** In a scratch copy, merge the other open PR
  branches that touch the same areas, then run the tests touched by either side, or read CI on
  the scratch merge. CI runs the full suite and is the final gate.
- **Surface tags.** Map changed paths and imports to tags by hand (see the top of this file) and
  compare with the tags in the PR.

## Posting protocol

Only the lead posts to the forge. Workers never comment, review, approve or merge: a review
worker sends the full review to the lead as its `[done]` message, and the lead posts it on the
PR as a COMMENT review, not approve and not request changes. The product reviewer does not post
either; it reports with `moshpit_review_report`, and the lead posts that report.

- The lead puts inline comments only on lines that are in the diff. Anything that is not a diff
  line goes in the review body.
- A fix worker records its answers in a "Round N" section of the PR body. Round N keeps the
  earlier text and adds to it; that section is the record. One line per numbered finding and
  **Fix here too** item, in the wording of the fix-findings skill:

  ```
  ## Round 2
  1. Fixed. Cause: <one line>. Fix: <one line>. Test: tests/test_x.py::test_y (table, 12 rows).
  2. Fixed with 1 (same class).
  3. Not fixed: <reason>. Needs a new mechanism; proposed as a separate PR.
  4. Not a bug: <reason with evidence>.
  ```

  A Qwen fix worker cannot edit the body: it sends its Round N lines in its `[done]` message,
  and the lead adds them to the body.
- When a delta review confirms a fix, the lead replies "Fixed in <sha>" on the inline thread and
  resolves it. Unconfirmed threads stay open. The lead never resolves a thread a human started.
- There is no limit on review rounds.

## Spec stage: the trust table

These questions caused many review rounds and a reviewer cannot settle them. They belong in the
spec, in a **trust table**, for every task tagged S, F, G, H, R or E. Check that the table exists
and is true.

| Column | What it holds |
|---|---|
| Inputs an agent controls | worktree files, `.git` and its config, command text, project command code, PR title and body |
| Inputs a user or operator controls | moshpit env, operator dotfiles, configured filesystem roots |
| Assets | forge token, deploy key, operator home, other repos on disk, the database, the main checkout |
| Boundary for each input | sandbox, read-only bind, moshpit-owned mirror, allow list, human gate |
| Owner rules | for example: no config key or value in audit rows; token in a 0600 file, never in env; unlisted options deny |
| Out of scope, with the reason | for example: runtime-built paths go to the sandbox; a process of the same uid between check and exec |

Rule: for each input, either remove the capability or use an allow list. A spec that needs a list
of bad forms in a language the attacker writes (shell, git config) is sent back. A new owner rule
that appears during review goes into the spec, not into the findings.

# Review checklist

Used by the `review-pr` skill. "Always" is for every PR. A surface section is read only when
the PR touches that surface: `tools/surface_tags.py` computes the tags, the PR body names them,
and the reviewer adds any the diff touches (a `subprocess` import is S, a routes file is R, a
schema file is D).

Every line is a statement that must be true. The reviewer checks each line of "Always" and of
the touched surfaces. A false line is a finding. Builders
answer "Always" with the Self-check of [finish-task](../finish-task/SKILL.md), and the
surfaces as "Checklist before ready" says (section 7 of
[the brief template](../../../docs/worker-brief-template.md)).

## Always

| # | Must be true | The reviewer |
|---|---|---|
| A1 | Goal, both ways: no point of the goal is missing, and no changed line can go with the goal still met. | Reads the spec against the diff; names the point or the lines. |
| A2 | Evidence shows the change run for real and covers the goal ("no runtime change" for text only). | Reruns the least happy scenario. No Evidence: should-fix. |
| A3 | Guards (Self-check a): each added guard line, and each operand of an `and`/`or` in it, has a test that goes red without it. | Looks for guard lines with no row. Re-runs three rows or more, compound conditions first, and every `no` row. Steps: [write-tests](../write-tests/SKILL.md). |
| A4 | Ways in and waits (Self-check b): each hold, limit, approval, stop or lock is checked on every way in, ends with every event that ends its cause, and is checked again after every wait; a slow step has an overall limit and reads the stop while it runs. | Greps the callers of the guarded action and the ending events (send-back, cancel, timeout, restart, second writer) and compares with table b. |
| A5 | Error paths (Self-check c): each call that can fail has a test per branch and leaves a clean state. | Picks one call, reads its test, tries one failure the line does not name. |
| A6 | Same class (Self-check d): callers of changed functions are still right; other sites of a new rule are changed or reasoned. | Reruns one grep and compares the count. |
| A7 | Texts (Self-check e): each message a person reads is true in every case that leads to it; each claim in body, docs and comments is true for the head. | Follows every caller of a changed message. Recounts one number, opens one named file. |
| A8 | Tests: section T. | Reads every new test. |
| A9 | A red CI job on the head does not come from this PR. | `gh pr checks`, then the job log. |
| A10 | Fix rounds (Self-check f): every hunk maps to a finding; each thing the fix adds has a failure test. | Reads the map against the delta. |
| A11 | If a name, path or file comes from a user, agent or repository: both sides of a path comparison are normalised alike; odd names work (spaces, quotes, newlines, leading dash, unicode); symlink chains and loops, size, depth and time are bounded. | A table of inputs. |

## T. Tests
1. Each new test fails on main (the fail-to-pass job). An exemption has a true one-line reason and main already has the behaviour; otherwise the test is fixed or deleted.
2. It follows [write-tests](../write-tests/SKILL.md): exact reason, public entry point, no wall clock, safe data (no CI env such as `GH_TOKEN` either), a control.
3. It is not empty somewhere: skipped on a newer git or in CI, passing on empty input. Run with `-rs`.
4. One table, generated or differential test holds every instance of a ledger class.
5. Name and docstring match what it asserts.

## S. Subprocess
Pattern: one starter per kind of child (forge tools: `run_tool` with `tool_env`; project commands: a sandbox runner; git: the runner of G), and an AST test that allows spawning only in the starter modules.
1. Every process start goes through a starter. Grep each spelling: `subprocess.*`, `loop.subprocess_*`, `os.system`, `os.exec*`, `os.spawn*`, `posix_spawn*`, `posix`, `pty.spawn`, `asyncio.create_subprocess_*`, `anyio.run_process`, `anyio.open_process`, `anyio.to_process`, `multiprocessing`, process pools, `runpy`, `ctypes`, `cffi`.
2. `env=` is given on every call, built from fixed names, never `os.environ` minus a prefix. `env=None` is refused.
3. A test per spawn site sets FAKE secrets in the parent and checks the child env is a subset of the allow list.
4. The child cannot reach a secret another way: the parent's `/proc/<pid>/environ`, an inherited fd (`O_CLOEXEC`), a wrapper or parent shell env.
5. argv is a list, no shell. No caller passes a free argv to a starter (`sh -c`, `-c alias.x=!cmd`). Agent values are checked with fullmatch and placed after `--`.
6. The cwd is moshpit's. Python runs with `-I` (the agent's checkout cannot shadow a module). The binary is an absolute path.
7. Every spawn has a timeout and an output cap and kills the whole process group. The child dies with moshpit.
8. Blocking work (spawn, parse, disk read) is off the event loop, or bounded.

## F. File reads and writes
Pattern: `safe_read` for every read; a `dir_fd` walk when the path must stay inside a folder; one path guard for every path a user picks; invalid config fails closed and never widens access.
1. Every read of a file an agent, repo or user can write goes through `read_text_safe` or `open_safe` (`scripts/check-safe-reads.sh`).
2. The file type is checked with `fstat` on the open fd (`S_ISREG`), not with `is_file()` or `stat()` before the open. The read is `O_NONBLOCK`, `O_NOFOLLOW`, capped at cap+1.
3. A symlinked parent folder is handled: open it with `O_DIRECTORY` and `O_NOFOLLOW`, check owner and mode, open the file with `dir_fd`; or check containment with realpath.
4. `follow_symlinks=True` only for operator or package files.
5. A write uses `O_CREAT`, `O_EXCL`, `O_NOFOLLOW`, a unique temp name and `fchmod`. Two writers are safe.
6. Paths are compared after realpath on both sides, component by component (not `startswith`). A path that contains a denied folder is refused too.
7. Odd names are refused or handled: newline, lone surrogate, `%FF`, leading `-`, `~user`, spaces, quotes, unicode.
8. Every limit (size, depth, links, number of paths, steps) refuses when reached and has its own test.
9. Secret files and folders need 0600/0700, the right owner and `nlink == 1`, checked on the fd.

## G. Git on a repo that an agent controls
Rule: nothing an agent can write decides what moshpit's git does (`.git`, the `.git` file, `commondir`, config, `config.worktree`, includes, alternates, refs). A list of bad config keys is never the boundary.
1. Every git call goes through the one pinned runner; none builds its own argv and env.
2. Git dir and common dir come from moshpit's records (the main `.git`, a real folder checked with lstat and without `commondir`; the worktree record under `.git/worktrees/*/gitdir`), never from the agent's `.git` file, symlink or `commondir`.
3. `GIT_CEILING_DIRECTORIES`, `GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL` are set; `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_CONFIG`, `GIT_ALLOW_PROTOCOL`, `GIT_EXEC_PATH`, `GIT_NAMESPACE` are cleared.
4. Every call overrides `core.fsmonitor=`, `core.hooksPath=/dev/null`, `protocol.allow=never`, `gc.auto=0`, `--no-follow-tags`, `--recurse-submodules=no`, `safe.bareRepository=explicit`.
5. Repo config, if read at all: an exact-key allow list with closed value sets, parsed with `-z`, covering includes and `config.worktree`. An empty list refuses.
6. The commit is pinned once (`rev-parse <ref>^{commit}`) and used as `<sha>:<ref>`: the agent cannot move the ref between check and use.
7. An agent cannot write `.git` between check and use (alternates, symlinked `objects`, `commondir`, a config race). If it can: DESIGN STOP. Use a moshpit-owned mirror or a read-only bind, not one more check.
8. Agent values in a refspec or path (task id, branch) are checked with fullmatch or `check-ref-format`.
9. Before writing config, moshpit checks the path is no linked worktree or submodule (`--git-dir` equals `--git-common-dir`).
10. Network operations (push, ls-remote, delete) are gated on every public entry point and run only from a mirror agents cannot write.
11. Tests that touch git config run in temporary repos only (`scripts/check-git-config.sh`).

## H. Shell command guards
Pattern: an allow list; several word views (raw, expanded, quotes and backslashes removed), deny if any view hits. Never list the bad forms of a language the attacker writes.
1. Programs, then subcommands, then options are listed; anything unlisted is denied.
2. The guard judges what the shell will run, not the raw text: `$'..'`, braces, `${..}`, globs, `~`, `=word`, history, aliases, traps, `source`, `eval`, zsh options are each refused or modelled.
3. When the parser gives up (too long, unknown form, None), the check fails closed or adds a stricter view, never a weaker one.
4. Each limit is measured on the text the agent sent, not the expanded text, and refuses when reached.
5. No internal marker or control character can come from the input.
6. A permission rule such as `Bash(git diff*)` matches one simple command up to a word boundary: no `&&`, pipe, `;` or redirection.
7. The run matches what the check assumes: the cwd (prefix `builtin cd -- <root> || exit 1`), the real shell (zsh, not bash), `CDPATH`, the operator's aliases.
8. The guard is linear with a hard cap, proven by counted work, not a timer (`WORK` in `src/moshpit/workers/readonly.py`, ruff `TID251`).
9. The test is a generated matrix or a differential test (real bash, stdlib shlex), with a list of inputs that must not be denied.
10. Paths built at run time (`$VAR`, glob matches) belong to the sandbox, and the PR says so.

## R. HTTP routes of the local server
Pattern: one guard in one middleware, and a test that lists all routes from the app object.
1. Every route with a side effect checks that Host is loopback and that Origin or `Sec-Fetch-Site` is moshpit's own UI (CSRF, DNS rebinding). Send each route a foreign Host and Origin.
2. A new route, a mount, a websocket or PUT/PATCH/DELETE cannot skip the middleware: a route added in a scratch copy is covered without a new test row.
3. The token compare is exact and constant-time, single use, with an expiry and an HttpOnly, SameSite=Strict cookie. Tests send a prefix, an empty Bearer and a wrong cookie.
4. Status codes: no 408 for slow work (browsers retry it), 4xx for bad input, 403 for a refusal, 409 for invalid config.
5. A GET is read-only: no network call, audit write or mode change.
6. An error body holds a fixed code and no `str(e)` (E1).
7. A long side effect (a dialog) runs one at a time, with a timeout and a lock released on timeout or disconnect.
8. Agent code cannot reach the API: project commands run with the network unshared.

## E. Secrets and error text
Pattern: one scrubber at each source, reasons as constants, one table test over every route.
1. An exception becomes text only through the one scrubber, at the source. Grep `src/` for `str(e)`, `repr(e)` and `f"{type(e).__name__}: {e}"` that reach an event, audit row or reply.
2. Raw tool output (git or gh stderr) stays out of audit rows, events and replies: a fixed category, the exit code and a short hash instead.
3. Labels built from input (a config subsection, a section name) map to a closed set.
4. The table test sends a FAKE path and tokens (Bearer, `sk-ant`, `ghp_`, AKIA, without digits, upper case) through every route; none survive, the exception type name does.
5. The secret is not in argv, moshpit's env or logs; it is read from a 0600 file at the call and passed only to the child that needs it.
6. Agent text that goes outside (PR title and body) is capped; @mentions and closing keywords are made harmless by an ASCII regex.
7. The deny-read list covers every credential file the change relies on (`~/.netrc`, `~/.git-credentials`, forge CLI config).

## D. Migrations and state
Pattern: `db.begin_write` plus `UPDATE ... WHERE status IN (<allowed earlier states>)`.
1. The migration is additive, its schema number clashes with neither main nor an open PR, and a test from the last version keeps old rows (`tools/check_schema_versions.py`).
2. Tests pin behaviour, not the `SCHEMA_VERSION` number.
3. Each transition is a conditional UPDATE under the write lock, not a read followed by a write.
4. Closed sets (states, errors, severities) are constants, checked on write. A missing value fails closed.
5. The PR body lists the states and transitions added, each with a failure test (crash, error, concurrent writer) that leaves a consistent state. Ways in: A4.
6. Code that holds a lock or calls the network refuses a transaction the caller left open.
7. "Never raises" still holds when the audit write fails (database locked).
8. After a change of vocabulary, old rows still read and show correctly.

## C. Concurrency and locks
1. A test makes two concurrent calls of the same operation (gather, or a blocked adapter).
2. No await, network call or subprocess under the DB write lock. Order: begin_write, commit, publish.
3. No in-process lock is relied on against agents, which are other processes.
4. Nothing changes process-wide state (`os.environ`, cwd) across an await. Settings come from a startup snapshot.
5. Removing each lock makes a test fail (hold it from another thread; the call waits).
6. Cleanups are in `finally`, with counters (not sets) for overlapping work; `CancelledError` is handled.
7. The merged tree passes with the other open PRs' contracts (import guard entries, lint bans, schema numbers): merge the branches on the same areas in a scratch copy and run the tests either side touches.

## U. UI
1. Every new refusal or "off" state is visible where the user acts, not only in an audit screen. Run the UI. One note component shows "off" states, filled from a read-only API field.
2. Each message says what to do next.
3. Cancel keeps the user's input. A control is disabled while its action runs.
4. Touch targets are at least 44 px at a mobile width.
5. A dev proxy leaves the Origin check intact.
6. Text from an agent or a repo is shown as text, never as HTML (grep `dangerouslySetInnerHTML`).

## Trust table
A task tagged S, F, G, H, R or E has a trust table in its spec
([plan-and-split](../plan-and-split/SKILL.md)). It exists and is true.

## Posting protocol
- Only the lead posts to the forge: a worker's review as a COMMENT review (not approve, not
  request changes), the product reviewer's `moshpit_review_report` likewise.
- Inline comments go only on lines of the diff; everything else in the review body.
- When a delta review confirms a fix, the lead replies "Fixed in <sha>" on the thread and
  resolves it. Unconfirmed threads stay open. The lead never resolves a thread a human started.

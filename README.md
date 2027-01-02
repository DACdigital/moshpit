# moshpit

moshpit is a local control room for a team of Claude Code agents. It takes a project from client notes to merged, tested code: Discovery, Design and Build, with a gate wherever a decision matters, decided by a human or, where you allow it, by the lead agent. Every agent action, gate and decision is recorded.

Stack: Python 3.12, FastAPI, SQLite and uv, with a React and Vite UI.

![The Crew page of moshpit: one card per agent, with its role, state (working, waiting, done or stuck) and current task](docs/img/crew.png)

A short video of moshpit at work:

https://github.com/user-attachments/assets/085ecb60-b979-4f6c-b10a-32c5f4d47dc4

## Install and run

moshpit has no login of its own: run it only where you trust every person and program that can reach it.

You need:

- Python 3.12 and [uv](https://docs.astral.sh/uv/).
- git 2.43 or newer (CI tests 2.43 and the git of GitHub's runner).
- Node.js 22 (the version CI builds the UI with) and npm, to build the UI.
- [Claude Code](https://code.claude.com/docs/en/overview), signed in (see "Sign-in" below). Runs use the CLI that `uv sync` installs, or the `claude` on your `PATH` if there is none. It must be 2.1.299 or newer: no run starts on an older one.
- On Linux, `bubblewrap` (`bwrap`) and `socat`. They run the sandbox that isolates agent Bash commands and project commands such as tests. Agent runs need both; project commands need only `bwrap`. A project's setup command also needs an x86_64 processor and Linux kernel 6.12 or newer with Landlock (Ubuntu 24.04: `linux-generic-hwe-24.04`). moshpit checks the sandbox tools at start: while one is missing, no run starts, and the log and a banner on every page say so. On Debian or Ubuntu: `sudo apt install bubblewrap socat`. Some systems also need a permission for `bwrap`: see [Linux sandbox](#linux-sandbox).

macOS: the server, the UI and `moshpit init` work, but runs do not. moshpit needs `bwrap` to start an agent run or a project command (tests, merge check), and `bwrap` exists only on Linux. Use Linux for real work.

```
uv sync
(cd ui && npm install && npm run build)
uv run moshpit serve                 # http://127.0.0.1:8765, local only
uv run moshpit init /path/to/repo    # write .moshpit/, commit it to the repo's current branch (main when it exists), register the project
```

`moshpit serve --port <n>` serves on another port (default 8765). `moshpit init --name <n>` names the project when `init` writes `.moshpit/` (default: the repo folder's name); it does nothing when `.moshpit/` already exists.

Open http://127.0.0.1:8765 in a browser. Open it by IP address or `localhost`; a computer name is refused. To use it on your phone, see [Open moshpit on a phone](#open-moshpit-on-a-phone).

`moshpit init` changes your repo. The repo must already be a git repository, it needs at least one commit on a branch (moshpit records the branch you are on as the main branch, `main_branch` in `.moshpit/project.yaml`; if the repo has a `main` branch, you must be on it, and a detached HEAD is refused), the branch name may use only letters, digits, `.`, `_`, `-` and `/`, and it must be under your home folder (to use other folders, list them all in `fs: {roots: [/abs/path, ...]}` in `~/.moshpit/config.yaml`; this list replaces the home folder, so add home to it if you still want it). It writes a `.moshpit/` folder (project settings, roles, agents, rules, gates and discovery questions) and, if neither the folder nor the last commit has one, a `.gitignore`. Then it **commits** what it wrote, on that branch, with the message "Add moshpit project definition". If the commit fails, the files stay in the folder, unstaged. A `.gitignore` of your own is not committed. If `.moshpit/` is already committed on the main branch (`main_branch` in its `project.yaml`), it is kept as it is and only registered, also from another branch; a `.moshpit/` that the main branch does not hold is refused. A `.moshpit/` that is in the folder but not in the last commit, or in the last commit but not in the folder, is refused. Use a branch or a throwaway repo if you want to try it first.

moshpit does not run git in a repository whose own git config has one of these: a conditional include (`includeIf`), a plain include of a file among the project's files, a filter other than the standard git-lfs commands, a merge driver, or a git-lfs setting that names a program (`lfs.extension.*`, `lfs.customtransfer.*`, `lfs.standalonetransferagent`). The error names the entry and the folder, and, except for a filter, the command that removes it. Your user and system git config are not checked.

moshpit asks git not to look inside submodules: one with only local edits does not show as a change, and a changed submodule commit does. moshpit does not add a path that holds a submodule.

moshpit does not support a project with its own filter (other than git-lfs) and refuses it. It does not start in a project with a git filter it cannot run: one that a `.gitattributes` on the main branch, in any folder, `.git/info/attributes`, your own attributes file (`core.attributesFile`, or `~/.config/git/attributes`) or `/etc/gitattributes` names, also when only your user config sets it. At every start and resume of a task, the task branch and the files in the task folder are checked too; a refused task keeps its branch and folder. Agents do not see your user config, so their git would skip the filter without an error. The message names the filter and the file. Only if the filter does not protect secrets: take it out of the attributes file, then remove its entry from the project's own git config, if there is one. Leave your user git config as it is. A project whose own git config sets `attr.tree` is refused as well.

git-lfs works when the project's own config sets it up: run `git lfs install --local` in the project (a global `git lfs install` is not enough, and moshpit does not start without it). One exception: `filter=lfs` in an ignored folder of a task folder that holds nothing tracked (a dependency under `node_modules`) does not stop a task, because git adds nothing from it unless forced. `git-lfs` must be installed where agents can run it (under `/usr` or `/opt`); if they cannot, their `git add` and `git commit` fail. Two limits: git-lfs installs hooks in the project, and agents' git runs them inside the sandbox; and moshpit does not push such a project (its push refuses the git-lfs entries in the config and uploads no LFS objects), so push it yourself. Once task folders have their own git folder, new LFS files made by an agent will be refused when the work is taken over.

A project with its own merge driver is refused too: remove the entry with `git config --local --unset-all merge.<name>.driver`, and git uses its normal merge.

moshpit's git calls do not read your user git config, except `safe.directory`, `core.excludesFile`, `core.attributesFile`, the line ending settings (`core.autocrlf`, `core.eol`, `core.safecrlf`) and the standard git-lfs filter. What a project sets itself wins over them.

### Linux sandbox

`bwrap` must be allowed to create user namespaces, also inside a sandbox it made: agent commands run in a sandbox inside a sandbox. Ubuntu 24.04 and later restrict this by default (AppArmor), so installing the packages is not enough there, and no agent run starts until an administrator allows it.

Allow it for `bwrap` only. Do not turn the restriction off for the whole system. On Ubuntu 24.04 and later, run this once from the moshpit folder, then restart moshpit.

These commands give up a protection: Ubuntu blocks user namespaces for most programs by default, and afterwards any program on this computer can get them by starting `bwrap`.

```sh
sudo install -m 644 packaging/apparmor/moshpit-bwrap /etc/apparmor.d/moshpit-bwrap
if [ -e /etc/apparmor.d/bwrap-userns-restrict ]; then sudo ln -sf /etc/apparmor.d/bwrap-userns-restrict /etc/apparmor.d/disable/ && sudo apparmor_parser -R /etc/apparmor.d/bwrap-userns-restrict; fi
sudo apparmor_parser -r /etc/apparmor.d/moshpit-bwrap
```

The commands load the profile in [packaging/apparmor/moshpit-bwrap](packaging/apparmor/moshpit-bwrap). CI runs these commands. moshpit never asks for admin rights and changes no system setting.

If your system has Ubuntu's own profile for `bwrap` (`bwrap-userns-restrict`), the commands turn it off, also after a restart. That profile stops programs started through `bwrap` from using user namespaces to gain extra rights. The file itself is not changed. To undo everything (agent runs then stop working):

```sh
sudo apparmor_parser -R /etc/apparmor.d/moshpit-bwrap
sudo rm /etc/apparmor.d/moshpit-bwrap
if [ -L /etc/apparmor.d/disable/bwrap-userns-restrict ]; then sudo rm /etc/apparmor.d/disable/bwrap-userns-restrict && sudo apparmor_parser -r /etc/apparmor.d/bwrap-userns-restrict; fi
```

### Open moshpit on a phone

Your phone can do everything that the page on the computer does: approve, answer, chat, stop. It signs in once.

1. Start moshpit with `uv run moshpit serve --phone`. It then listens on 127.0.0.1 and on one more address: the one this computer has on your home network. To choose the address, name it: `--phone 192.168.1.20`. It must be a home network address (10.x.x.x, 172.16.x.x to 172.31.x.x or 192.168.x.x). With a VPN on, moshpit can pick the VPN's address: look at the address it prints at the start, and name your home one if it is another.
2. On the computer, choose **Phones** and press **New code**. Or run `uv run moshpit phone` in a terminal.
3. Connect the phone to the same Wi-Fi, point its camera at the code, open the link and tap **Sign in this phone**. A code works once, for 5 minutes.

A phone stays signed in after a restart of moshpit. The sign-in ends after 30 days without use, and after 90 days in any case. To end it earlier, press **End** on the Phones page, or **Sign out this phone** in the phone's menu. When the computer gets another address, sign the phone in again. If the phone cannot open the link, the firewall of the computer may block the port; the Phones page names it.

**What is not protected.** Use this only on a network you trust.

- The connection is plain HTTP, not encrypted. Someone who can read the traffic of your Wi-Fi can take over a signed-in phone, and then do all that you can, until you end that phone.
- Whoever holds your unlocked phone on your network can do the same. End a lost phone on the computer.
- On 127.0.0.1 there is no sign-in: every program and every user of this computer can use moshpit there.

The audit log does not tell a phone from the computer yet: what you decide on a phone is logged as decided by you. Only the sign-in and its end are logged with the phone's name.

Three things work only on the computer: making a code and ending other phones, the "Choose folder" window (on a phone, type the path), and the control MCP.

If you used a port forward or a proxy to open moshpit on a phone, remove it. moshpit now refuses an address of the network that comes in that way. An SSH forward that you open as `127.0.0.1` or `localhost` still works; there, the SSH login protects moshpit.

### Sign-in

- **Claude:** agents run as Claude Code sessions on your Claude account (moshpit calls it the seat). Sign in with the `claude` command before you start moshpit. moshpit never asks for or stores your login.
- **GitHub or GitLab:** not needed to try moshpit. A token is only for posting reviews on pull requests, and a deploy key only for pushing branches. Both are optional. The forge and push settings are in `integrations.yaml`, and the token is in a file under `~/.moshpit/forge/` (see Integrations). Without them nothing is posted or pushed.

The database is `~/.moshpit/moshpit.db`. Change it with `MOSHPIT_DB` or `--db`. Its folder is the data dir: `integrations.yaml`, `read-programs.json`, handoff notes, test logs and evidence are there too. Agents and project commands cannot read it, or `~/.moshpit`.

Each agent run gets its own temporary folder (`TMPDIR`) under `~/.moshpit-scratch`, wherever the database is. moshpit deletes it when the run ends, and deletes leftovers at start. The Bash sandbox needs a short path here: a run fails to start when the folder's path is over 72 bytes, so keep your home folder's path short. The shell of a read-only role is kept in `~/.moshpit-shell`, which stays; so does `~/.moshpit-node`.

The runs of one task share one uv cache under `~/.moshpit-uv-cache`, which moshpit sets as `UV_CACHE_DIR`; another task cannot reach it, and a run without a task has its cache in its temporary folder. A task's cache goes when the task is merged or cancelled. Above 5 GB for one task, or 10 GB for all, moshpit removes caches of tasks with no live run, the least recently used first. A server whose database is not in `~/.moshpit` marks its caches with a tag of its data folder; each server removes and counts only its own, so the two limits hold per server. A server that is never started again leaves its caches behind, up to 10 GB. `ls ~/.moshpit-uv-cache` lists them: `task-<tag>-...` belongs to the server whose data folder gives that tag (`printf %s /full/path/of/the/folder | sha256sum | cut -c1-6`), a name without a tag to the server in `~/.moshpit`. Once that server is gone for good, delete its folders by hand.

Agent Bash reads only:

- the system folders: `/usr`, `/opt`, `/etc`, `/bin`, `/sbin` and `/lib*`
- the run's worktree and the repo's `.git`, or the main checkout for a run without a task
- the run's temporary folder and uv cache
- `uv` and `uvx`, uv's Python builds, the Playwright browsers and the active Node.js (`bin` and `lib` of a folder named after its version, as nvm makes them; of a Node.js in another folder only the program `node` and `lib/node_modules`, never the home folder itself, and `npm` and `npx` start through links in `~/.moshpit-node`, which a run can only read)
- the folders and files you add in the user config (`MOSHPIT_CONFIG`), for tools moshpit does not know:

  ```yaml
  sandbox:
    read_paths: [/home/me/.pyenv, /home/me/.local/bin/just]
  ```

  Give absolute paths of real folders, not of links. Agents of every project can then read all of it, so name the smallest folder that works. The tool must also be on the `PATH` of moshpit. A change counts from the next run start. No run starts when an entry is missing, is a link or passes through one, has one of `* ? [ ] { }` in it, is or holds the home folder, is in or around the project, or is in a folder agents may not read, or when the config file, or a link on the way to it, is inside a project.

The home folder and the rest of the disk are hidden, and so are the git-ignored `.env` and `.env.*` files of the main checkout that exist when the run starts, also those in submodules and other repos inside it. `.env` files in task worktrees are not hidden. `/tmp` is empty for each command. Your global git config does not apply: when a run starts, moshpit gives the repo a neutral git name and email if it has none, and your own commits in that repo then use them too. Agents can still read all of `.git`, with every branch and `.git/config`, so do not keep a token in a remote URL: the project page warns when it finds one. In API key mode the key is not in the environment of agent commands: moshpit hands it to the Claude CLI on a file descriptor. A run starts only when the CLI says it uses that key. An API key or custom headers set in the CLI's own config are not used in such a run.

With the edit tools, agents edit only files inside their task's worktree, and only with the tools their role lists. They cannot edit the following, at any depth; a person makes such a change, and the agent says so in its report:

- everything in these folders: `.git` (also the `.git` file of a worktree), `.claude`, `.vscode`, `.idea`, `.husky`, `.devcontainer`, `.cargo`, `.yarn`, `.mvn`, `.claude-science`
- `.config/git`, `.docker/config.json`, `.docker/contexts`, `.docker/cli-plugins`
- shell and git files: `.bashrc`, `.bash_profile`, `.bash_login`, `.bash_logout`, `.bash_aliases`, `.profile`, `.zshrc`, `.zshenv`, `.zprofile`, `.zlogin`, `.zlogout`, `.envrc`, `.gitconfig`, `.gitmodules`
- tool settings: `.mcp.json`, `.claude.json`, `.ripgreprc`, `.npmrc`, `.yarnrc`, `.yarnrc.yml`, `.pnp.cjs`, `.pnp.js`, `.pnp.loader.mjs`, `.pnp.data.json`, `.pnpmfile.cjs`, `bunfig.toml`, `.bunfig.toml`, `.bazelrc`, `.bazelversion`, `.bazeliskrc`, `.pre-commit-config.yaml`, `lefthook.yml`, `lefthook.yaml`, `.lefthook.yml`, `.lefthook.yaml`, `gradle-wrapper.properties`, `maven-wrapper.properties`, `.devcontainer.json`, `pyrightconfig.json`

A merge needs a person, whatever the approval mode, when it adds, changes or deletes anything in `.moshpit/`, or one of these at any depth:

- `.vscode`, `.idea`, `*.code-workspace`, `.husky`, `.devcontainer`, `.devcontainer.json`, `.envrc`, `.pre-commit-config.yaml`
- `.lefthook`, `.lefthook-local` and the lefthook config files (`lefthook.yml`, `.lefthook-local.toml` and so on)
- mise config: `.mise`, `.config/mise`, `mise.toml`, `.mise.toml`, `mise.*.toml`, `.mise.*.toml`, `mise/config.toml`, `mise/config.*.toml`, `mise/conf.d`
- settings of agent tools: `mcp.json`, `.mcp.json`, `.claude`, `.cursor`, `.codex`, `.gemini`, `.opencode`

When one of them is a link, or has a link in it, every change of the merge counts; a link named `mise` or `.config` counts in the same way. The card names the files. `package.json` and `Makefile` are not on this list.

No run starts when the path of a worktree has characters other than letters, digits, spaces and `. _ - + @ = , ( ) ~ # & '`, or a folder name that ends in a space or a dot.

Main settings, all optional:

| Variable | Meaning |
|---|---|
| `MOSHPIT_MAX_AGENTS` | Most runs at once over all projects. No default: unset means no global cap, and the per-project cap (`max_parallel_agents` in project.yaml) still applies. A value that is not a whole number is ignored, with a warning; one below 1 counts as 1 |
| `MOSHPIT_WARN_AT` | Warn when the seat's usage window reaches this share (default `0.75`). A value that is not above 0 and at most 1 is ignored |
| `MOSHPIT_PAUSE_AT` | Pause runs when the seat's usage window reaches this share (default `0.9`) |
| `MOSHPIT_MIN_FREE_GB` | Free disk, in GiB, that a new run waits for (default 20). `0` turns the check off |
| `MOSHPIT_METER_POLL_S` | Seconds between polls of each seat's usage (default 300) |
| `MOSHPIT_METER_STALE_S` | A reading older than this is stale (default 900, three missed polls). Nothing new starts on a seat with a stale or missing reading, and the panel says why. Running agents are not touched. Local models are exempt. `0` turns the stale rule off. If it is not above the poll interval, moshpit uses 3 times the poll interval. |
| `MOSHPIT_DENY_READ` | Extra paths agents may not read, split by `:` |
| `MOSHPIT_CHROME` | Chrome binary for rendering design screens |
| `MOSHPIT_CONFIG` | User config file outside any repo (default `~/.moshpit/config.yaml`). `hygiene: {no_ai_attribution: true}` makes the merge check and the reviewer block AI attribution in commit messages. Off by default. A project can set the same key in `.moshpit/project.yaml`, and the project value wins. Apart from that rule, the workers are told to add no AI attribution to their commits, PR texts or a session link; `hygiene: {ai_attribution: true}` in `.moshpit/project.yaml` lets them. Both true at once is a definition problem. Build output, home paths and OS user names are always blocked |
| `MOSHPIT_ACTOR` | Actor id in records and repo files (default `po`). The OS user name is never used |
| `MOSHPIT_EXTRA_PATH` | Extra folders to search for tools the Bash sandbox needs (bwrap, socat), split by `:` |
| `MOSHPIT_DONE_GRACE` | Seconds a run that has said done may go on without a turn end before moshpit stops it (default 120) |
| `MOSHPIT_BASH_SANDBOX` | Removed setting: moshpit has no Bash sandbox switch. While it is set, with any value, no run starts. Unset it and restart moshpit |

## First project on GitHub

moshpit opens no pull requests in supervised mode, the default. There, `push.task_branches: true` pushes task branches (and `push.branches` must allow `task/*`), but no pull request ever comes. The switch to autonomous is on the Gates page ("Let it rip"), and the list below ends at it. You can also switch from the top bar of a project: tap the mode there and pick the other one. On a phone there is no top bar: tap the strip above the bottom menu and pick the mode in the panel.

Before you start you need a GitHub repository with a `main` branch that has at least one commit, and a clone of it on this machine. moshpit works in that clone. Neither `moshpit init` nor "New project" connects a folder to GitHub, and a repo made with `git init` shares no history with GitHub's, so do not start from one.

1. **Get moshpit.** Clone the repo and install what [Install and run](#install-and-run) lists:

    ```sh
    git clone https://github.com/DACdigital/moshpit.git
    cd moshpit
    curl -LsSf https://astral.sh/uv/install.sh | sh    # uv
    source $HOME/.local/bin/env                        # puts uv on PATH in this shell
    sudo apt install git                               # 2.43 on Ubuntu 24.04, inside the tested range
    curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
    sudo apt install -y nodejs                         # Node 22: the Node.js of Ubuntu 24.04 is older
    uv sync                                           # installs the Claude CLI the runs use
    (cd ui && npm install && npm run build)          # without it there is no web UI, only a page that says to build it
    ```

2. **Sandbox.** Run `sudo apt install bubblewrap socat`, then, on Ubuntu 24.04 and later, the three commands in [Linux sandbox](#linux-sandbox) once from the moshpit folder (nothing to restart yet, the server starts in step 4). While a sandbox tool is missing, no run starts; the log and a banner on every page say so.

3. **Sign in.** Sign in to your Claude account with the CLI moshpit runs: the one `uv sync` installed, or `claude` on your `PATH` if there is none. When a seat is not signed in, the server's terminal shows the sign-in command (`auth login`, with the CLI's own config dir); run it in a terminal on that machine, then try again.

4. **Serve.** `uv run moshpit serve` serves http://127.0.0.1:8765, local only: open it in a browser. It runs in the foreground; keep that terminal open, it shows the sign-in command and the sandbox warnings.

5. **Add the project.** `uv run moshpit init /path/to/clone`, or "New project" in the UI with the clone's path (do not let it create a new folder). The clone must be under your home folder (or a folder listed in `fs.roots`). Both write `.moshpit/`, commit it on the repo's current branch, and register the project in the same database, `~/.moshpit/moshpit.db`.

6. **Test command.** The architect names one during Discovery. Adopt it under "Commands to review" on the project home page: that commits the one `test_command` line to `.moshpit/project.yaml` and accepts it. To use your own line, type it under "Or type the test command yourself" there, then adopt. If the architect named none, add the line to `.moshpit/project.yaml`, commit it, press "Sync the project" on the card on the project home page (it shows in Build), then accept it under "Commands to review". Build waits without an accepted command: a card says "Set test_command in project.yaml".

7. **Deploy key.** Make a key without a passphrase and add it to the GitHub repo with write access (the repo's Settings, Deploy keys):

    ```sh
    ssh-keygen -t ed25519 -f ~/.ssh/moshpit_deploy -N ""
    chmod 600 ~/.ssh/moshpit_deploy
    ```

    Add `~/.ssh/moshpit_deploy.pub` there. moshpit passes the private key to ssh with no prompt, so a passphrase stops the push, and it refuses a key file open to group or others. Name the path of the private key in `push.key` below.

8. **integrations.yaml.** Create `~/.moshpit/integrations.yaml` (the data dir). Its top key is the project id: the slug of the project name, the repo folder name by default, so a folder `my-project` gives the key `my-project`:

    ```yaml
    my-project:
      push:
        remote: git@github.com:example-org/my-project.git  # the real host: a Host alias from ~/.ssh/config does not work
        key: ~/.ssh/moshpit_deploy
        branches: [task/*]       # not main: the push of main is refused until merges run in the mirror
      forge:
        kind: github             # only github.com for now
        host: github.com         # must equal the host in push.remote
        token: my-project        # the name of the token file: a-z, 0-9, _ and -
        approved: {by: your name, at: 2026-12-27}   # a person signs: who approved and when
    ```

    GitHub is reached through `gh`: install 2.48 or newer from [GitHub's own package source](https://github.com/cli/cli/blob/trunk/docs/install_linux.md) (the package of Ubuntu 24.04 is older). moshpit passes the token to each call, so no `gh auth login` is needed. If any project has a forge section, `GH_TOKEN` and `GITHUB_TOKEN` must be unset in the environment moshpit starts in: it refuses to start and says what to do.

9. **Token file.** The token lives in a file, never in the environment. The folder must be 0700 and the file 0600, with one line. `read -s` keeps the token out of your shell history:

    ```sh
    mkdir -m 700 ~/.moshpit/forge
    read -rs TOKEN    # paste the token, then press Enter
    (umask 077 && printf '%s\n' "$TOKEN" > ~/.moshpit/forge/my-project.token)
    unset TOKEN
    ```

    moshpit refuses a folder or file that group or others can access, a link and a second line. A fine-grained token works: moshpit makes only pull request calls with it (open, update, mark ready, review), so Pull requests: Read and write is what it needs.

10. **Pin the host key.** From a terminal:

    ```
    uv run moshpit mirror trust-host my-project
    ```

    It shows the fingerprint of GitHub's host key. Compare it with the fingerprints GitHub publishes (https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints) and paste it back.

11. **Make the mirror.** `uv run moshpit mirror setup my-project` lists the commits GitHub's main lacks. It waits for you unless GitHub already has the `init` commit ("Add moshpit project definition"): if you pushed it yourself, the output says `main is set to <sha>, the forge's main`, and you skip step 12. Otherwise the output names the next command:

    ```
    not set yet. The commit that waits is 1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b; 1 commit the forge's main lacks:
      1a2b3c4d5e6f  Add moshpit project definition
    Confirm only if you know these commits. Then run:
      moshpit mirror confirm-main my-project 1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b
    ```

12. **Confirm main.** Only if you know those commits, run the `confirm-main` line the setup showed. The mirror is now the source of the pushes.

13. **Switch to autonomous.** On the project's Gates page press "Let it rip". This also lets the lead agent decide most gates for you. moshpit pushes task branches and opens one draft pull request per task, from `task/<id>` to main; it marks the pull request ready when the task is handed over for review. Ready does not mean approved: merge it on GitHub only after the task is merged in moshpit. The pull request is still open on GitHub after that: press "Look at GitHub now" on the project home page to bring GitHub's main back into the project. A task branch also carries moshpit's plan files and earlier approved work that GitHub's main does not have yet; the pull request shows them, and that is normal.

### Merging on GitHub (not switched on yet)

moshpit can merge an approved task by its pull request, so that you do not merge it on GitHub yourself. The code is there but switched off, so step 13 above is what happens today. When it is on, a project also needs:

- **A token that may merge.** Contents and Pull requests: Read and write. Commit statuses: Read-only. moshpit also reads check runs; a fine-grained token may not be able to read them, and then moshpit says that it cannot read the checks and merges nothing. Whether a fine-grained token is enough is not tested against GitHub yet.
- **Review posting on** (`review_posting`, on by default). moshpit merges only a pull request that carries its approving review.
- **No rule on the main branch that asks for an approval on GitHub.** moshpit cannot approve its own pull request.
- **Merge commits allowed** in the repository's settings.
- **Checks, or your word that there are none.** An empty check list is never green. If the repository has no checks, a person adds this to the `forge` section: `no_checks: {by: your name, at: 2026-12-29}`.
- Optional: "Automatically delete head branches" on GitHub. moshpit does not delete the task branch there yet.

Once the merge gate is approved, moshpit waits until the checks are green and unchanged for two minutes, merges, and brings GitHub's main back into the project. After two hours of waiting, or at once when it stops (a check failed, GitHub refused, a local rule refused), the project page and the gate's card say why. If you merge the pull request on GitHub yourself after such a stop, moshpit notices it within a minute and takes the merge over. "Try again" works on the computer that runs moshpit only, not from a phone.

## Main concepts

**Project.** A git repo with a `.moshpit/` folder: `project.yaml`, `roles/`, `agents/`, `rules/` and `gates.yaml`. `moshpit init` writes the default template. moshpit loads the folder into its database and reloads it on `POST /v1/projects/{id}/sync`.

**Roles and agents.** A role is a job description with its tools and rules. The default roles are: lead, analyst, architect, designer, planner, backend-dev, frontend-dev, agentic-engineer, devops, qa, docs-writer, reviewer, advisor, fetcher, po-agent and test-agent. An agent is one worker with a role and a stage name. Each run of an agent is a Claude Code session in a clean environment.

**Flow.** Each project goes through three phases:

1. **Discovery.** The analyst and the architect write the brief, the architecture and the estimate, and then challenge each other. A human signs the result at the Discovery gate; in an autonomous project the lead does, until it has rejected it 3 times in a row.
2. **Design.** The designer saves HTML screens. moshpit renders them, people pin comments, and the designer makes the next version. **Make it clickable** asks for a version whose screens link to each other, so you can click through it. A human approves one version; in an autonomous project the lead does, until it has rejected the design 2 times.
3. **Build.** The planner writes the roadmap, the specs and the tasks. Each task gets its own branch and worktree. A role that may commit (its allow list covers `git commit -m x` in a form such as `git commit*` or `git commit *`; the `git commit:*` form is not read there) can also run `git merge <main>`, `git merge --continue` and `git merge --abort` there; moshpit adds these at the start of the run, unless the role or a gate rule says otherwise. When the builder is done, moshpit runs the tests, a reviewer reviews the branch, and the merge gate decides the merge. An approval is the last review round and counts for the task: a later commit gets the checks but no new review, and the merge gate shows what changed since the review (a clean merge of main is no change). An `auto` merge with such changes goes to the lead. A rejected merge, a review that asks for changes, or a person or the lead who sends the task back starts a new round, and the merge waits for its review.

`GET /v1/projects/{id}/next` always gives the one next action for a human.

**Gates.** A gate is a point where someone must decide: a risky tool call, a spec, a question, a phase exit or a merge. `gates.yaml` sets who decides each gate (human, lead or auto) and which commands are always refused. A merge with files outside the task's `owns` is never `auto`: the lead decides it in autonomous mode, a person in supervised mode. An allow rule (`auto`, or a role's Bash pattern) covers a command of several parts only when every part matches one, and nothing that moshpit cannot read for certain, such as a heredoc or `$(...)`; a rule that names a chain counts only for that exact text, without `*`. Beside a `deny` or `human` Bash rule, a command whose name is not written plainly (built by the shell, run through `eval`, a wrapper with options) is not `auto`. A rule names commands, so it cannot see what a program such as `xargs`, `find -exec` or `python -c`, or a shell builtin such as `hash` or `let`, runs for itself. Every decision is audited. Answers to questions are kept in `.moshpit/decisions.md` as numbered decisions (D-1, D-2, ...), and agents see them in their prompts.

Gate rules on Bash commands match each simple command in the text: `Bash(git push*)` also matches `cd web && git push`. A heredoc body or a quoted argument, such as a commit message, does not count.

When you approve a risky call, a spec or a merge, you can tick "Remember". This writes a decision with a `Covers:` line, for example `risky Bash(npm install*)` or `spec T-35`. From then on, a gate it covers is approved at once, and the approval says "Answered by D-n". To stop that, replace the decision in the inbox. A cover must be narrow: one command (with its subcommand) or one task or spec, never a wider wildcard. Decisions made by the lead agent never cover gates, and advisor proposals, new dependencies and blocking questions are never covered. When several specs wait, "Review specs" shows all of them with their diffs on one page.

An approval with an exception is a decision too. A merge that touches files outside the owns of its task, or a note with `exception: scope`, `exception: spec` or `exception: hours`, writes a decision of the kind `exception`. It names the approval, the kinds, who decided and under which authority (product owner, `mcp_can_decide`, lead mode, gate policy, or the decision that covers it). Gates approved at once by gate policy get an entry too. A reject gets nothing, and deciding the same approval twice does not write a second entry.

**Lead and advisor.** The lead is a long-lived agent that handles approvals sent to it and escalates the rest to a human. The advisor checks the plan against the brief and files proposals. A human accepts or rejects each proposal. In autonomous mode the lead decides first: it may reject any, and accept one only inside the agreed scope and cost; the rest goes to a human. Proposals to add, cut or pivot, with a higher cost, about roles, models, worker types or prompts, or naming the brief or an earlier decision always go to a human. The advisor states the cost (less, the same or more) and what a proposal changes in fixed fields; a missing one goes to a human too. The brief changes only for a proposal a human accepted.

In an autonomous project moshpit starts the analyst, the architect, the designer and the planner itself, and the lead decides for you. A step that fails 3 times is given up (the planner after at most 6 runs when it asks the lead questions), and then a person decides.

**Dispatch.** The dispatcher starts ready tasks by itself, on a free agent of the task's role. It runs a pass when a task, run, gate or seat changes, and once a minute. A task waits when dispatch is paused, the task is held, it waits for an earlier item, a human step or an open gate, its files overlap a task in build or review, the parallel limit is reached, the seat is at its pause point, the seat owner named in `.moshpit/project.yaml` is not accepted yet, or no agent of its role is free. The project home shows the next task and why each other task waits. Pause, resume and holds need a reason and are written to the audit log.

**Plane and git push.** moshpit can sync the roadmap one way to Plane, and push task branches to a git remote. Both are set in `integrations.yaml`, outside the project repo, so agents cannot change them.

**Merged branches.** After a merge, moshpit deletes the task branch locally with `git branch -d`, which refuses an unmerged branch. Only the local branch is deleted today: the delete on the remote runs only after the push of main worked, and the push of main is refused for now (see "Push" below). A failed delete is audited and never undoes the merge. A project can keep its branches only with a recorded PO decision. In `.moshpit/project.yaml` set `branches: {delete_merged: false, decision: D-12}`. The setting counts only if `D-12` exists in `.moshpit/decisions.md` and is not replaced. Without that, the setting is ignored and a warning goes to the audit log.

## Acceptance scenarios

You review outcomes, not code. For every roadmap item, after its spec is approved:

1. The `po-agent` writes Given/When/Then scenarios in `.moshpit/scenarios/<item>.md`. Each scenario names the spec criteria it covers. Criteria with no scenario are flagged. A spec gate (`kind: scenarios`) asks you to approve them. A rejection note goes back to the po-agent, not to the planner. A po-agent run that saves nothing is restarted up to three times, and three refused starts end the retries. A po-agent you stopped waits until you start it. The item on the Outcomes screen says why nothing is being written, and its Try again button (this computer only) starts the po-agent again. A note or an answer for the planner is kept until a planner has it.
2. On approval moshpit creates a task for the `test-agent`. It owns `tests/acceptance/<item>/` and writes one test per scenario, named after the scenario id (`test_s1_...`), with Playwright or, where there is no UI, httpx.
3. A builder task of the item cannot be merged until those tests are on main, or in review with an approval. Its merge check runs them, and a failing scenario fails the check. Builders may not change scenarios or acceptance tests (a merge blocker), and a test-agent task changes only its own item's folder. Every merge check also runs the acceptance tests of the items already on main, on main plus that branch; a scenario that does not pass refuses the merge and is named. Where one fails, main alone is run too: only what main passes is sent back to the builder. A scenario red on main as well, or one that could not run (all earlier items share 30 minutes), stops the task for the lead or a person. Three merge checks that break the same scenario stop it too. The merge card lists the project's tests and, item by item, how many scenarios passed; an item whose tests are not due yet says which tasks they wait for. A task whose merge changes files that steer the test run (`conftest.py`, pytest settings, `tests/__init__.py`, a root module standing in for pytest or unittest) is decided by a person, or by the lead in an autonomous project, never by a gate rule or an earlier decision.
4. Traces, screenshots and videos are kept per scenario in `<data dir>/evidence/<project>/<item>/<scenario>/<run>/`: the newest run and every failing run.

If the scenario writer cannot start, or saves nothing after its restarts, the merge waits and the home page says so. You can try again, or merge without the check with a reason, which is kept in the audit log. Only a person can waive the check.

A merge check can also refuse a task because a scenario of an earlier item does not pass. When the task is stuck on that, its card lets a person ask for the merge anyway, with a reason. This holds for the scenarios that check named and for the commit it checked only, the merge approval lists them, and only a person decides it. The card and the approval say why each did not pass: broken by this change, already failing on main, or could not run. A waiver for one of the last two does not cover a later check that finds the change breaks the scenario.

When a change of behaviour is wanted, the lead orders it (`moshpit_scenario_change`) for the code task that makes it: which scenarios of which earlier item, the new text or "removed", why, and a person's own words that ask for it. A person approves the order, except in an autonomous project where the quoted words check out. The test task of the item being built then writes the new tests, and its review asks whether they ask exactly what was quoted. The merge check lets the old tests fail in the named scenarios only and requires the new ones to pass, and one merge commit takes them and the new scenarios to main with the code. What the test task adds goes through the credential and build-output checks first, and only plain test files pass. The merge approval shows the change, the test files it changes and, for Python tests, those that no named scenario covers; a person decides it, or the lead in an autonomous project. One open order per earlier item. Cancelling the code task withdraws its order, and the test task is told to undo its tests; a person can also withdraw it with `POST /projects/<id>/scenario-changes/<change>/withdraw` from the app (there is no button yet). It needs that test task still open: after its merge, a person can only waive. Not in projects that merge on GitHub.

Read the result with `GET /v1/projects/{pid}/acceptance`, `.../acceptance/items/{item}` and `.../acceptance/tasks/{task}`.

In `.moshpit/project.yaml`:

```yaml
acceptance: true            # default; false switches the flow off
acceptance_command: python3 -m pytest tests/acceptance/{item} -q --junitxml={results}  # only if yours differs
```

The setup command gets this computer's network, on ports 53, 80 and 443 only, so that it can install packages; it cannot listen on a port. A program of yours that answers on port 80 or 443 and passes requests on to moshpit would let setup reach moshpit: do not run one. Setup can also reach other devices on your network on these ports. The other commands have no network. With `uv.lock` or `package-lock.json` on the main branch and no setup command set, moshpit suggests `uv sync` or `npm ci` under "Commands to review"; nothing runs until you accept it. A task whose start failed at setup is not started again by moshpit until you send it or accept another command. Setup runs in a new task folder, and again in the fresh copy that the task check and the merge check test. When it fails there, no test runs: the task is stuck, and the log is in the data folder under `tests/`. So the setup command also runs on an agent's changes before anyone has reviewed them, with internet access, and install scripts can read the project's code and its history. Accept it only if you agree to that.

moshpit runs the setup, test, acceptance, mobile start and eval commands only after you accept them under "Commands to review" on the project home page. A changed command runs only after you accept the new one. No shell runs them, unless the accepted line needs one. When you accept the `test` command, builders then run that command without asking you, also with a quiet or verbose flag after it, and files in the task folder can change what it does (a yes you gave before this text named the flags covers only the exact command); a command that needs a shell, and any gate rule that names it, is still asked. Agents also need no card for plain reads of the repository (such as `git diff` or `git grep`), and a builder needs none to undo its own uncommitted change to one file it may edit in its task folder.

In a new project the architect names the test command during Discovery. It shows under "Commands to review" as soon as it is named, with a field for your own line instead. Adopting it adds that one `test_command` line to `.moshpit/project.yaml`, commits only that file and then accepts it; if the commit fails, nothing is accepted. Your checkout must be on the main branch with no uncommitted changes. A `test_command` line that the file already has is never written over. A task that waits only for this test command goes on by itself, unless the project is stopped or paused: then it goes on when that ends. After moshpit reads a changed line from a merge, the new one waits for you the same way.

Without `acceptance_command`, a pytest `test` command gives the runner; its other flags are dropped, so a project whose acceptance run needs them sets `acceptance_command`. A `python -m unittest` one (also after `uv run`) makes the project's Python run moshpit's own small runner, standard library only, and the test-agent is told to write unittest tests: only a test that ran and passed counts, one `subTest` per screen size. With any other test command (another language) a card asks for one. moshpit does not install pytest. Release note: a project whose test command is neither pytest nor unittest now stops at the merge check. It stays there until a person accepts an `acceptance_command`, or lets the item merge without the check, with a note, on that card.

Placeholders: `{item}`, `{results}` (JUnit file to write), `{evidence}` (folder for artifacts). A scenario passes only when that file has tests named after it and all of them passed: a skipped one, or a viewport missing when the test ids name viewports, does not pass. For Playwright add `--tracing on --screenshot on --video on --output {evidence}`. Keep `tests/acceptance` out of `test_command` (for pytest: `--ignore=tests/acceptance`). Projects created before this feature need the `po-agent` and `test-agent` roles from the template; without them the flow is skipped and the audit log says so. The project page and the merge card say when an item merges unchecked: no agent has or had the `po-agent` role, the project has or had no `test-agent` role, or the spec has no criteria. The merge goes on.

## What a builder ran

On `moshpit_done` a builder gives a report: 2 or 3 scenarios it ran, one of them an error or edge case, each with the command as typed and the result `pass`, `fail` or `not_run` (with the reason). For a change to text files only it says why there is no runtime change. A missing report is refused and the task stays in building. After 3 refusals a gate asks whether the task may go on.

The reviewer, the task page and the merge card show the report. moshpit marks what it cannot match with the run log, for example a command not found there or run before the last change. A mark refuses nothing. moshpit does not check that a scenario tests the goal.

This is on for every project, also for one made before it. To switch it off, put `task_evidence: false` in `.moshpit/project.yaml`. A project made earlier keeps its own role texts.

## Mobile by default

Projects built by moshpit must work on a phone.

- **Rule:** the `mobile` rule is in the `frontend-dev` and `designer` roles: responsive, mobile first, checked at phone 390x844, tablet 820x1180 and desktop 1440x900.
- **Acceptance runs** set `MOSHPIT_VIEWPORTS` (default `phone,desktop`) and `MOSHPIT_VIEWPORT_SIZES` (`phone=390x844,...`). The test-agent parametrizes its Playwright tests over them, so a test id looks like `test_s1_x[phone]`. A scenario fails if any viewport fails, and the message names the viewport. Evidence whose path has `phone`, `tablet` or `desktop` is kept as `<viewport>--<file>` and the item view groups it by viewport (`by_viewport`). Change the list with `acceptance_viewports: [phone, tablet, desktop]`.
- **Mobile check:** the merge check of every frontend task starts the app and checks each page at the phone size (`python -m moshpit.flow.mobilecheck --viewport phone URL...` prints JSON). It looks for sideways scroll, elements past the right edge, text clipped by `overflow: hidden`, touch targets under 44px, text under 12px and a missing meta viewport. Findings fail the merge check. The app and the check run in two sandboxes of their own, and the result comes only from the checker. A frontend task is one with the role `frontend-dev` or `designer`, or that owns files under `ui/` or `web/`. A merge that went through it is never automatic: a person decides it, or the lead in an autonomous project. The lead never decides a task of its own role.
- **Builder's browser** (on; also for projects made before it; `agent_browser: false` in `.moshpit/project.yaml`, any value but `true`, or a file that cannot be read switches it off): the builder of a frontend task can open, click, fill, read and take pictures of the running app. It starts the accepted `mobile_start` command in the task folder, **without asking**, on files the builder can change; a command accepted earlier counts too. The app and the browser run in two sandboxes with no host network. Use made-up test data only: the CLI's own transcript keeps what was typed. To keep one role without it, put `mcp__moshpit__moshpit_browser` in that role's `tools.deny`; denying `Bash` does not stop the browser. The task page ("What the builder ran") and the reviewer get the last 50 browser calls in order, each with how it ended, without the typed text.
- **No browser** (Chrome, Chromium or Playwright's; set `MOSHPIT_CHROME`; moshpit downloads none): the check is skipped with a warning on the merge gate, not a failure. No `mobile_check` config on a frontend task: the same, with "not configured".

```yaml
mobile_check:
  start_command: npm run dev -- --port {port}
  url: http://127.0.0.1:{port}/
  paths: ["/", "/settings"]
  viewports: [phone]                  # optional, default [phone]
mobile:                               # opt-out, for example a desktop-only internal tool
  required: false
  decision: D-4                       # must be a live decision whose question or answer mentions mobile
```

An opt-out without such a decision is ignored and the audit log gets a "mobile opt-out ignored" warning.

## Integrations

`<data dir>/integrations.yaml` (`~/.moshpit/` by default) is read each time it is used. A missing file, project or key turns the feature off. A file that exists but cannot be read (not UTF-8, not YAML, no access) is a config error that names `integrations.yaml`: a push is reported as failed, a Plane sync is audited as failed, and a local model setting is refused with that message. None of these crashes a background task. The sandbox hides every project's `push.key` file, so while one of them cannot be told (the file cannot be read, a project or `push` section is not a mapping, or a key is not the path of a file) no run and no project command starts, in any project. The home page and the project page name the file or entry, and queued runs go on by themselves once it is corrected or removed. A wrong value that is not a key stops only the project it belongs to. A relative `push.key` stops only that project's push (use an absolute path or `~/`). Three exceptions: `review_posting` and `team_findings` are on unless a project switches them off, and in autonomous mode `push.task_branches` is on once `push.remote` and `push.key` are set. An unknown key in the `push` section stops the push of task branches and is a config error.

```yaml
my-project:
  push:
    remote: git@github.com:example-org/my-project.git
    key: ~/.ssh/my_project_deploy       # moshpit passes this path to ssh and never reads the key
    branches: [task/*]                  # not main: the push of main is refused until merges run in the mirror
    task_branches: true                 # push the branch of a task from the moshpit mirror. Default: on in autonomous mode, else off
  plane:
    mcp_config: ~/.claude.json          # where the "plane" MCP server is defined
    # It starts in an empty folder of moshpit: paths in its command, args and env must be absolute.
    server: plane
    project_id: <plane project id>
  review_posting:
    enabled: false                      # default true: post review rounds on the task's pull request
  team_findings:
    enabled: false                      # default true: builders leave short facts for later builders
```

- **Task branches:** in autonomous mode they are pushed by default, as soon as `push.remote`, `push.key` and the [push mirror](#push-mirror) are set up. Until then the project page lists what is missing. `push.task_branches: false` turns the push off. In supervised mode it is off unless `push.task_branches` is `true`. `push.branches` must allow them (`task/*`); in autonomous mode they are also allowed when `push.branches` has no value. A project that pushes task branches in autonomous mode with no `push.branches` value will push plan branches (`plan/<number>`, for plan pull requests) too, once moshpit opens those pull requests. moshpit pushes the branch each time a run of the task ends. A task branch also carries earlier approved work and moshpit's plan files that the server's main does not have yet. Before each push moshpit checks every commit that would leave for credentials, and one finding stops the push. It pushes from its own mirror of the project, never by force, and not while a person's stop, pause or hold is on. After Kill the amps nothing is pushed until the lead is started, also not for a task that a person started alone; what waited is pushed then. The work of a run that was stopped goes with the next push of the task. The project page shows each task whose last push did not happen, with the reason.
- **Shared findings:** on by default. A builder may leave up to three short facts when it reports done. Once its task is merged, a builder of a task with the same files gets them as data, never as instructions, while the files have not changed much. The project page lists each finding with how it was checked, its files, its task and its state (active, not merged, stale, not checked, dropped), and you or the lead can drop one. A run's page says which findings that builder got. A value of `team_findings` that is not `{enabled: true}` or `{enabled: false}` turns it off.
- **Review posting:** on by default. Each review round goes on the task branch's open pull request as one review.
  - The verdict and summary are in the review body. Each finding on a line of the PR diff is an inline comment; the other findings are in the body. The review event is always a comment, because an account cannot approve its own pull request.
  - The review text is saved under `<data dir>/reviews/` when it arrives and posted from that file.
  - When the builder reports a fix, every comment of the earlier rounds, blocking, should-fix or nit, gets a "Fixed in <sha>" reply (or "Fixed in the next push" when the commit is not on the remote yet). Each comment is answered once, also after a retry. An approving review resolves the threads of the earlier rounds.
  - Text is posted without AI attribution and without home paths.
  - GitHub is supported through `gh`, and GitLab merge requests through `glab`. The same `review_posting` switch covers both. No forge section, no pull or merge request, or `enabled: false` means nothing is posted. Each round then gets one audit entry.
  - A round that found no pull request is posted later: after the next push of the task. A round whose post failed for a reason that can pass (no answer, a server error, a rate limit) is tried again after 5 minutes and after 1 hour more, also after a restart: at most 3 tries. The same goes for a round whose first post moshpit did not survive. Before each try moshpit looks for the round on the pull request, and it does not post when that look fails. When the host refuses the post, or all tries failed, the project page says so, for a done task during 7 days.
  - A late round goes out as one text without inline comments, starts with "Verdict for commit <sha> only" and says that it covers no newer commit; on GitHub it is attached to that commit. A round that waited for the end of a stop goes out the same way. Only the newest review of a task goes out late: an older one that still waits is dropped, with an audit entry. A cancelled task gets no late review. Waiting for the end of a stop is not a try, and neither is the time while moshpit is off; a post during which moshpit ends is one. A round skipped because posting was off, there was no forge or token, or its text has a credential, is not posted later.
  - The host and the repository come from the project's `forge` section (`kind`, `host`) and `push.remote`, never from the clone: an agent writes in the clone and could point its `origin` elsewhere. Every `gh` and `glab` call runs in an empty private directory of moshpit, with a fixed environment (no proxy variable, no login of the machine) and the project's token from `<data dir>/forge/<name>.token`.
  - Without a usable forge token (no forge section that is valid and approved, or a refused token file) review posting is off and fails closed: nothing is posted, the review is still saved in moshpit, and the project's audit log gets one `review posting` note, "review posting is off: no forge token that can be used. See forge.token in integrations.yaml and its token file", when that state starts and one when it ends. There is no fallback to the `gh` or `glab` login of the machine.
  - On GitLab the verdict and summary are one note on the merge request; each finding on a line of the diff is its own discussion thread (position from the latest merge request version). A finding whose line is not in the diff, or whose position GitLab rejects, goes in the note. A fix reply is a reply on the thread; an approving review resolves the open threads of the earlier rounds, not its own.
  - GitLab has no single review call, so the order is: the discussions first, each recorded in the database as soon as it exists, then the note. If a call fails midway, the round is audited as failed; posting the same round again continues with the missing discussions and the note, and never repeats the ones that exist. A round that is already posted is not posted again, also after a database error: the review body (GitHub) or the summary note (GitLab) ends with a hidden line `<!-- review-uid:<id> -->`, and before posting, moshpit looks for that line on the pull request or merge request (all pages; on GitLab also in the discussions). A round found there is recorded from it and not posted again. A fix reply or a resolve skips a round that is not posted completely, with one audit entry.
  - Not run against a real GitLab. The glab calls, the position fields (both `old_line` and `new_line` on an unchanged line), the JSON `Content-Type` header and the reading of glab error text are tested with a fake `glab` only. Run one round (note, discussion on an added line and on an unchanged line, reply, resolve) on a throwaway merge request before relying on it. A person runs `uv run python tools/gitlab_sandbox_check.py --host <gitlab host> --project <group/repo> --mr-iid <iid> [--token-file <file>]` (host, project path and merge request required). The token of the sandbox project comes from the file (mode 0600) or a hidden prompt, goes to `glab` only in the env of each call, and is never printed; the login of `glab` on the machine is not used. It picks one added line and, when the diff has one, one unchanged line of the merge request diff (and prints which kind each is; a new file has no unchanged line, so then only the added line gets a comment; it fails at setup when the diff has no added line), posts a round on them, posts it again (nothing new may appear), replies on each thread, and posts an approving round that resolves the earlier threads, and prints one PASS or FAIL line per step. It writes real notes: use a sandbox merge request. Tests and CI never run it.
  - A text with a credential in it is not posted. The project page names the task and the kind of credential, and the review stays in moshpit.
  - After Kill the amps, while the project is paused, or while a person has stopped the task, nothing is posted. The waiting reviews and replies go out once when that ends.
  - The `review_posting` section must be a mapping. The only key is `enabled`, and it must be `true` or `false`; unknown keys are rejected. An empty section counts as missing (on).
  - Any invalid value is reported in the audit log, and nothing is posted.
  - A file that exists but cannot be read or parsed also disables posting, with an audit entry. Only a missing file means on.
- **Git LFS:** a git call of moshpit on your machine downloads no LFS file. In a project that uses git-lfs, task worktrees, check folders and files that a merge brought into your project folder hold LFS pointers. To get the files, run `git lfs pull` in that folder.
- **Pull requests of tasks (GitHub only):** in autonomous mode, moshpit opens one draft pull request per task, from `task/<id>` to the project's main branch, after a push of that task. It is marked ready when the task is handed over for review, and stays ready while findings are fixed. Its text starts with the files the task changed and says what the other commits are when GitHub's main does not have them; each later push writes this part again, between its two markers.
  - It needs `push.remote` on github.com, an approved `forge` section and its token file. The project page says what is missing.
  - A later push updates the same pull request. If a person closes it, moshpit opens no other one.
  - The title and the description of the task are sent. A credential in them stops the step.
  - A failure does not undo the push. The project page shows the reason, and the next push of the task tries again.
  - Once the pull request is open, review rounds are posted on it (`review_posting`, on by default).
- **Push:** runs after a merge.
  - moshpit tries it only when `branches` names the main branch; otherwise the merge writes nothing about a push.
  - It checks that the remote URL equals `remote`.
  - Push also needs the forge host key confirmed (`mirror trust-host`, see "Push mirror" below).
  - The push of main is refused for now: it will run from the mirror, and that step is not built yet. For task branches, see "Task branches" above.
  - A project that uses git-lfs (its own git config sets it up, or an attributes file names `lfs`) is not pushed, task branches neither: push it yourself.
  - It never uses force options.
  - Every attempt is audited.
- **Plane:** a one-way sync, from moshpit to Plane.
  - A milestone becomes a module, a roadmap item a work item, and a task a sub work item. Task states map to Plane states.
  - Only an allow list of Plane tools is called. Each call must carry the configured project id.
  - The Plane token is passed to the MCP server process only. It is never logged.

### Push mirror

The mirror is moshpit's own bare copy of a project, in the data dir, where agents cannot write. Set it up from a terminal. No API route or agent tool runs these commands.

```
uv run moshpit mirror trust-host <project id>          # pin the forge's ssh host key: paste the fingerprint the forge publishes
uv run moshpit mirror setup <project id>               # make the mirror and give it its main branch
uv run moshpit mirror confirm-main <project id> <sha>  # take the commit that `setup` showed as main
```

Each takes `--db <file>` when the database is not `~/.moshpit/moshpit.db`.

- `trust-host` and `setup` with a forge use `push.remote` and `push.key` from `integrations.yaml`. `push.remote` must name the real host: a `Host` alias from `~/.ssh/config` does not work.
- `setup` takes the forge's main when your clone's main is equal to it or behind it. Otherwise it lists the commits the forge does not have and waits for `confirm-main`. With no `push.remote` it always waits. It can be run again: while the mirror has no main, it replaces the waiting commit with your clone's main of now, so to refuse a commit, change your clone and run `setup` again. On a set-up mirror it only fetches the forge's main; the mirror's main does not move.
- In autonomous mode, task branches are pushed once the mirror is set up. Such a branch also carries moshpit's plan files and earlier approved tasks that the server's main does not have yet.
- If you rewrite main on the server, run `setup` again. Until then moshpit may not check the old commits again.
- One import of your clone may send at most 2 GiB (compressed).

## Lead and reviews

The lead coordinates; fresh agents do the hands-on work.

- A review is always a separate reviewer run with a fresh, small context (the diff, the task text, the files it touches). The lead gets the short verdict and decides. The lead cannot file a review report.
- The reviewer model is `model:` in the reviewer role file (default opus). Change it in the project's `.moshpit/roles/reviewer.md`.
- The lead role prompt says: delegate investigation, test runs, conflict resolution and fix loops; compact at milestones (about 150k tokens, soft); keep needed state in files.
- A question the lead does not answer goes to the human after `lead: {answer_timeout_min: 30}` minutes (project.yaml, 1 to 1440; a value that cannot be read or is out of range falls back to 30 and is audited). The question keeps its number and its text and says why it needs you; a late lead answer is refused. Questions that are already overdue go to the human when moshpit starts. A question the lead holds also goes to the human, with "the lead run ended", when the lead run ends and no other lead takes over (a restart or a handoff does); a human stop starts no new run.
- Each model call is recorded: tokens, cache tokens and context size (input + cache read + cache write). `GET /v1/projects/{pid}/usage/roles?since=<iso>` gives per role runs, calls, tokens, avg and max context and share. It also gives `lead_share_ok` (lead share below the workers') and `lead_avg_context_ok` (lead average context per call below `lead: {avg_context_max: 150000}` in project.yaml). The Runs page shows it as "Usage by role". Subagent calls are not counted in calls or context. The Runs table shows calls, tokens, context and tok/s per run. For local runs, tok/s is output tokens over wall time today. llama.cpp timings will be used once a later change feeds `note_local_call`.
- The response also carries `warnings`. They say when project.yaml cannot be read and `lead.avg_context_max` falls back to the default 150000, and when the lead role has no usage while other roles do. The Runs page shows them next to the table.

## Local models

An agent can run on a local model server instead of the Claude seat. Set the endpoints in `integrations.yaml`:

```yaml
my-project:
  models:
    endpoints:
      box:
        url: http://192.0.2.10:8080
        token_env: BOX_TOKEN     # name of an env var; the token itself is never in the file
        context: 131072          # context window of the server, in tokens (64k fits no measured role, see below)
        max_output: 8192         # most tokens one answer may have
```

Then set the agent (or role) model to `local:<endpoint>/<model>`, for example `local:box/qwen-coder`. The crew screen shows each agent as "Claude seat" or "local: <endpoint>/<model>".

- **Token:** read from the env var in `token_env` when the agent starts. It is never stored, logged or shown to agents.
- **Auth variable:** `ANTHROPIC_AUTH_TOKEN` is always set for a local agent. If the env var is empty, it is set to `none`, so the seat login is never sent to the server.
- **Health check:** before a dispatch, moshpit calls `<url>/health` in a background thread (the result is kept for 10 seconds). If it fails within 2 seconds, the agent is skipped with "endpoint <name> down". There is no fallback to Claude for that agent, but the dispatcher tries the next free agent of the same role, which may run on the Claude seat.
- **Cost and meter:** local runs record tokens, wall time and tokens/s. Their cost is 0, and they do not count against the seat meter.
- **Fit:** a role is refused when its peak context is more than the endpoint `context` minus 16k, the space Claude Code uses for its own prompt and tools.

Which roles fit? This is from a study of 113 dogfood runs. It gives peaks as a share of the context window. Those runs had a 400k window (each turn reports `max_tokens` 400000), so a share of 0.22 is about 88k tokens.

| Role | Measured peak | Fits 64k (48k free) | Fits 128k (112k free) |
|---|---|---|---|
| docs-writer | 0.24 (about 96k) | no | yes |
| planner | 0.23 (about 92k) | no | yes |
| architect | 0.22 (about 88k) | no | yes |
| backend-dev | 0.22 (about 88k) | no | yes |
| reviewer, frontend-dev, qa, agentic-engineer, advisor | not measured per role; 0.22 is used as the bound (about 88k) | no | yes |
| designer | not measured | not measured | not measured |

So no measured role fits a 64k server. Run the server with a 128k context (`--ctx-size 131072`), or keep tasks small and measure again on the local model.

## Control MCP

Other agents can drive moshpit through the control MCP server at `/mcp` on the moshpit server (local only).

- Every request needs `Authorization: Bearer <token>`. The token is `MOSHPIT_MCP_TOKEN`, or the file `~/.moshpit/mcp.token`, which is made on the first start.
- Send `X-Moshpit-Caller: <name>`. Changes are audited under that name.
- The read tools cover projects, status, runs, approvals, decisions, the roadmap and the audit log. The change tools create projects, add sources, draft answers, stop runs, and so on.
- `decide` is off until a human turns on `mcp_can_decide` for the project. Until then, use `draft_answer`.
- The control MCP never lifts a stop: after Kill the amps, a stop of the lead run or a stop of one worker, `resume_run` answers `START_STOPPED` until a person starts the lead (or, for one worker, presses Resume run on its run page) in the UI.

```
claude mcp add --transport http moshpit http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer <token>" --header "X-Moshpit-Caller: <name>"
```

## API

All endpoints are under `/v1`. Errors use `{"error": {"code", "message", "details"}}`.

| Endpoint | Purpose |
|---|---|
| `POST /projects`, `GET /projects/{id}` | Create a project from the template; read it |
| `GET /projects/{id}/next` | The next human action and the phase bar |
| `GET /projects/{id}/approvals`, `POST .../approvals/{aid}/decide` | Open gates; approve, reject, answer or withdraw (a gate raised by mistake; refused where it cannot be undone cleanly) |
| `GET /projects/{id}/roadmap`, `GET .../specs/{item}` | Roadmap with status; one spec |
| `GET /projects/{id}/roadmap/view` | What the Roadmap page shows: phases, functionalities, tasks, criteria and waits |
| `PUT /projects/{id}/roadmap/order` | Move a phase, or a functionality inside its phase. In the UI only milestones kept for later have move buttons. See below |
| `PUT /projects/{id}/roadmap/future/{milestone}/go-ahead` | A person lets the lead of an autonomous project start a milestone kept for later, or takes that back. From the moshpit page only |
| `POST /projects/{id}/planning/start` | Start the planner (with a note, a replan; the page's `milestone` lets it fill that milestone kept for later) |
| `POST /projects/{id}/build/dispatch` | Start ready tasks |
| `GET /projects/{id}/build/dispatcher` | Dispatcher state, the next task and why the others wait |
| `POST /projects/{id}/build/dispatcher/pass` | Run one dispatch pass now |
| `POST /projects/{id}/build/dispatcher/pause`, `/resume` | Pause or resume dispatch (body: `reason`) |
| `POST`, `DELETE /projects/{id}/tasks/{task}/dispatch-hold` | Hold or release one task (body: `reason`) |
| `POST /projects/{id}/runs`, `GET .../runs/{rid}` | Start a run; read it with its events |
| `POST .../runs/{rid}/messages`, `redirect`, `interrupt`, `stop`, `resume` | Talk to or control a run. A message sent while a turn runs is queued and sent at turn end (`GET .../messages` lists the queue). `redirect` cuts the turn, keeps the run, and sends the text next |
| `GET /projects/{id}/audit` | Audit log, newest first |
| `GET /projects/{id}/events` | Server-sent events |
| `POST /stop-all` | Stop every live run, drop the queue and set their tasks aside; nothing starts on its own until a person starts the lead |

The routers are in `src/moshpit/gates/routes.py`, `src/moshpit/runs/routes.py` and `src/moshpit/flow/routes.py`.

## Develop

Code layout:

| Path | Contents |
|---|---|
| `src/moshpit/gates/` | Gate engine, approvals, task states |
| `src/moshpit/runs/` | Run manager: queue, usage pause, handoff, transcripts |
| `src/moshpit/workers/` | Claude Code adapter and the worker MCP tools |
| `src/moshpit/flow/` | Discovery, Design, Build, planning, reviews, merges |
| `src/moshpit/integrations/` | Push and Plane |
| `src/moshpit/template/` | The default project template |
| `ui/` | React UI |
| `tests/` | pytest suite (fake Claude SDK, no network) |

Work on one branch per change, `feat/...` or `fix/...`, in its own worktree. Push it and open a pull request to `main`. A change merges after review on the pull request and a green test run.

Checks:

```
uv run ruff check .
uv run mypy src
uv run pre-commit install
```

`pre-commit install` runs ruff and mypy before each commit. CI runs the same checks before the tests. Some rules and modules are switched off in `pyproject.toml` because of old hits; fix them and remove them from the lists. `ruff format` is not enforced yet. Do not put tracker ids (`MOSH-n`) in code, comments or tests; a hook and CI fail on them.

GitHub Actions runs the full pytest suite in the merge queue and on a push to `main` (`.github/workflows/tests.yml`). A push of a commit that the merge queue already passed runs no test again: it only saves the caches, and still tags the version. A push runs everything when there is no such run or GitHub does not answer. The suite runs there once, on the runner's own git, in six parallel jobs; the `pytest` check is green only when every part succeeded and together they ran each test once, with no skipped test outside its short allow list. The Python version comes from `.python-version` and `pyproject.toml`.

**Git versions.** Git 2.43 and newer is the supported range; older gits are not tested and may break. The newer end is the git of GitHub's runner, which every run of the suite above uses. The older end, the apt git 2.43 of Ubuntu 24.04, gets the whole suite as root in an Ubuntu 24.04 container on a schedule: every three hours, when `main` has moved since the last such run (`workflow_dispatch` runs it by hand). It runs on no pull request and not in the merge queue, so a fault that only git 2.43 shows reaches `main` and is found there afterwards, and a version tag says nothing about git 2.43. A red run opens one issue, or rewrites the open one, with the failing tests and the commits since the last green run. A later green run does not close it: a person does. The required checks `git matrix (2.43)` and `git matrix (latest)` pass without running a test everywhere else, and their summaries say so. The `git matrix (latest)` summary names the runner's git and the latest stable git, and warns when the runner's is older: that latest git is then not tested.

A pull request into `main` runs less: the tests `tools/ci_select.py` picks from the diff (the mapped tests, the guard tests, and every UI test when `ui/` changed), in one job for up to 80 test files and in three parts above that or when every test runs. Its summary says `selected tests only: N of M test files`, or why every test ran: a changed workflow, `.python-version`, `pyproject.toml`, `uv.lock`, `conftest.py`, `scripts/test.sh`, selection tool or helper in `tests/`, a source file no test is mapped to, more than half of the test files chosen, or a choice that could not be made. On a pull request into `main` the `git matrix (...)` checks pass with a note (see above), and the whole suite runs in the merge queue, before the merge. This needs the merge queue on `main`; without it a pull request merges after the selected tests only. A pull request whose base is not `main` runs no test or git matrix, the top of a stack included: only `schema-versions`, `audit` and `fail-to-pass` run. Until then the required checks are missing. Moving the base to `main` starts no run by itself: close and reopen the pull request, or push to it. For a stack: when it is reviewed, give its top pull request `main` as base, close and reopen it, so that the tests run once on the whole stack, and only then queue it. An edit of the title or body starts no run of the tests: GitHub counts required checks from the newest run of a workflow alone, so such a run would hide the real one.

A pull request that changes only files under `docs/`, or a merge queue entry with nothing but such files ahead of `main` (its own changes and those queued before it), runs no test: the test jobs are skipped, and the `pytest` and `git matrix (...)` checks pass with a note that says so. Only `.md` files and pictures count: every other type under `docs/`, agent notes (`AGENTS.md`, `CLAUDE.md`, `SKILL.md`), dot folders, links and submodules count as code, as does a list of changed files that cannot be made. The secret scan of `audit.yml` still runs on every pull request and push to `main`. A push of a docs-only queue entry runs no test either. A docs entry queued behind a code change runs the full tests.

The guard check (`tools/guard_mutation.py`: each added guard is removed, and a test must fail) is not a check of pull requests or of the merge queue. `.github/workflows/guard-mutation.yml` runs it once a night on `main`, one job per merged pull request that added a guard (two guards to a job), with every related test file. What survived or could not be checked is one list, in the job summary and in the artifact `guard-mutation-list`; the run is red when the list has entries. An entry stays until a run says a test catches its guard, an exemption line covers it, or the guard is gone: each night checks every entry again, alone, at the head of `main`, with a longer time limit. To work one off, add the test (or remove the guard, or add the exemption line to its pull request's body). Exemption lines in a pull request's body still count. A night goes on where the last list ended. Start it by hand from the Actions tab; a run with a `base` of your own does not move that point.

Before every push run `scripts/prepush.sh --ci-set [BASE]`, from any directory. It runs the static checks CI runs, the repo's guard tests and the tests of the files you touched, and stops at the first failure. `--ci-set` runs more only while GitHub is full. `--full` adds the tests that import a changed module, fail-to-pass and the guard check; on a pull request into `main` CI runs `fail-to-pass` as a job and the selected tests (on one into another branch only `fail-to-pass` of these); the merge queue runs the full suite. The guard check runs in CI only at night (above). It installs nothing beyond `uv sync --locked`.

What prepush does not cover, and how it tells you:

- It does not fetch. BASE is compared as it is now, so run `git fetch` first; a stale `origin/main` gives a different diff than CI sees.
- CI runs more: `audit.yml` (`uv audit`, `npm audit`, gitleaks, zizmor), the UI build and the Playwright tests. Prepush runs none of them.
- Related tests are picked from the diff, uncommitted and untracked files included (the run says so). By default a test is picked when it is a touched test file, is named after a changed module, or names a changed file; `--full` also picks every test that imports a changed module. A test that reaches a changed module only through other modules is not picked; CI finds it. With `--full`, a change to a hub module (the db or api layer) picks most of the suite, so the run is slow.
- A changed file no test is found for is printed as `prepush: unmapped: PATH` (ui/, `conftest.py`, `pyproject.toml`, a module no test names).
- The last line is a bare `prepush: PASS` only when nothing was skipped and nothing is unmapped. Otherwise it reads like `prepush: PASS (skipped: no related tests, fail-to-pass; unmapped: 2 files; CI covers them)`, and without `--full` it starts with `short:`, or with `CI set:` when `--ci-set` runs the CI set. Push on a line with brackets only when you know CI covers what is listed.

```
scripts/prepush.sh                     # the one check before a push (BASE defaults to origin/main; --full for the long version)
scripts/prepush.sh --ci-set            # when more than 10 runs wait on GitHub: run here the tests CI would pick
scripts/test.sh                        # full suite, no model calls (120 s per test, 6 GB cap when systemd-run works)
scripts/test.sh tests/test_flow_e2e.py # one project from Discovery to a merged task
(cd ui && npm run build)             # type check and build the UI
MOSHPIT_LIVE=1 uv run pytest tests/test_live_smoke.py -s   # one tiny real session (uses the seat)
```

Dependency and secret checks:

- `uv run deptry src tools` fails on imports that are not declared in `pyproject.toml` and on declared packages nobody imports. It runs as a hook and in CI. Declare a new direct import; do not rely on a package that arrives through another one.
- `.github/workflows/audit.yml` runs on every pull request and every Monday, apart from the tests: `uv sync --locked`, `uv audit`, `npm audit --audit-level=high` in `ui/`, a `gitleaks` scan of the full git history (binary from the pinned release, checksum checked), and `zizmor` on the workflows.
- Pin every GitHub Action to a full commit SHA with the version in a trailing comment.
- Hooks `gitleaks`, `check-added-large-files` (600 KB) and `check-merge-conflict` run before each commit.

The design docs, lessons and decisions are in the separate docs repo: `docs/concept.md` and `docs/spec/`.

Rules to paste into every worker brief: [docs/worker-brief-template.md](docs/worker-brief-template.md). Review rules: [docs/reviewer-rubric.md](docs/reviewer-rubric.md).

### Reordering the roadmap

`PUT /projects/{id}/roadmap/order` moves a phase, or an item inside its phase. Each move is recorded as a `reorder` decision with the PO's reason. The UI uses it only on the cards of milestones kept for later: the order of the tasks is changed in Order.

- **One commit.** `roadmap.yaml` and `decisions.md` change in one git commit. If any step fails, the files, the git history and the database are put back as they were. The audit row is written last; if it fails, the move still stands.
- **One move at a time per project.** The same move sent twice is refused the second time (409 `NO_CHANGE`) and records no second decision.
- **Dependencies.** A move that goes against an `after` dependency is allowed. The response has `warnings`.
- **`roadmap.yaml` comments are not kept.** The file is read and written as plain YAML, so comments and hand formatting are lost on a move. Keys that moshpit does not know are kept. The planner writes no comments.
- **Not in agent prompts.** `reorder` decisions are left out of task prompts, the lead digest and the advisor prompt.
- **"Human only" means HTTP only.** Nothing checks who calls the route; it is not an MCP tool, and that is the whole boundary. `POST /roadmap/item/{item}/done` is the same. Authentication for human-only routes is a follow-up.

## Versions

The version is the latest git tag `vX.Y.Z`. After each green merge to `main` the last job of the `tests` workflow (it needs every other job, and runs only for a push to `main`) tags the merged commit: when a merge since the latest tag is a `feat` — its pull request title is `feat: Short sentence (XXX-123)` — the minor number goes up (`v0.1.340` -> `v0.2.0`); every other merge, and every merge whose title has no type, raises the last number (`v0.1.340` -> `v0.1.341`). The script reads the titles of all merge commits since the latest tag, so a skipped tag run or a stack loses no feat. To bump the major number, push a tag by hand, for example `v1.0.0`: the next automatic tag continues from the highest tag. Not every merge gets a tag: when several merges land close together, GitHub runs the tag job for the first and the last and drops the ones in between, so a dropped commit stays untagged. The numbers have no gaps, because the next tag is always the highest tag plus one feat step or one patch step.

A checkout without tags shows a development version. A shallow clone (`git clone --depth 1`) builds as `0.0.1.dev1+g<sha>`, and a source archive without `.git` (`git archive`) as `0.0.0`. In a shallow clone, `git fetch --unshallow --tags` and then `uv sync` show the real version.

See the version with `moshpit --version`, in `version` of `GET /v1/overview`, or at the bottom of the UI side bar. After a `git pull` that brings new tags, run `uv sync` so the installed version follows.

## License

MIT. Copyright (c) 2026 DAC.Infomotion Sp. z o.o. See [LICENSE](LICENSE).

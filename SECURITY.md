# Security policy

## Report a vulnerability

Report it privately through GitHub private vulnerability reporting: open the Security tab of this repository and choose "Report a vulnerability". Do not report a vulnerability in a public issue, pull request or discussion.

Please include:

- what the problem is and what an attacker can do with it
- the steps to reproduce it, or a small proof of concept
- the moshpit version or commit, your OS and your Python version
- any logs that help, with secrets and personal paths removed

We answer when we can. We make no promise about response or fix times.

## Supported versions

Only the latest release tag is supported. Until the first release tag, only the latest commit on main is supported.

## Scope

In scope:

- the moshpit server, its HTTP API and its UI
- the agent sandbox and the permission gates
- secrets handling
- the CI workflows in this repository

Out of scope:

- Claude Code itself
- third-party services and tools that moshpit calls
- issues that need an already compromised local account

## What moshpit does on your machine

moshpit runs AI agents that execute commands and edit files on your machine. The Bash sandbox and the permission gates reduce the risk. They do not remove it. Run moshpit on a machine and under an account that you are ready to expose to this. The README lists what agent Bash can read (see "With the Bash sandbox on"). With `MOSHPIT_BASH_SANDBOX=0` it can read everything your account can.

With the edit tools, agents may edit only files inside their task's worktree. The Claude Code CLI enforces it by an allow rule that moshpit gives it for that worktree; moshpit refuses every other edit call. This also refuses `.git`, `.claude` and other files the CLI protects, such as `.mcp.json`, `.vscode`, `.husky` and shell start files. A run is not started when the worktree path has characters that the rule cannot hold, such as `[`.

Keep the server bound to 127.0.0.1. This is the default, and `moshpit serve` has no option to change it. Do not put it behind a proxy or a tunnel that makes it reachable from other machines.

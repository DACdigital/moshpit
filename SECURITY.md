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

moshpit runs AI agents that execute commands and edit files on your machine. The Bash sandbox and the permission gates reduce the risk. They do not remove it. Run moshpit on a machine and under an account that you are ready to expose to this. The README lists what agent Bash can read (see "Agent Bash reads only").

With the edit tools, agents may edit only files inside their task's worktree. The Claude Code CLI enforces it by an allow rule that moshpit gives it for that worktree; moshpit refuses every other edit call. The README lists the files the edit tools refuse inside a worktree, and the worktree paths for which no run starts.

moshpit listens on 127.0.0.1 only. There it asks for no login: every program and user of the computer can use it. Do not put this address behind a proxy, a port forward or a tunnel that other machines can reach. moshpit refuses such a request when it names an address of the network, but not every proxy keeps that name. The same is true for the UI's development server (`vite --host`). An SSH forward that you open as 127.0.0.1 is fine: SSH asks for the login.

`moshpit serve --phone` adds one address of your home network, never all addresses and never a public one. There, only a phone that you signed in on the computer gets an answer; without a sign-in there is only the sign-in page. A signed-in phone can do what you can do on the computer, except sign in or end other phones, open the folder window and use the control MCP.

This connection is plain HTTP. Someone who can read the traffic of the network can take over a signed-in phone until you end it on the Phones page. Use it only on a network you trust.

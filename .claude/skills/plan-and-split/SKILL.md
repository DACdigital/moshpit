---
name: plan-and-split
description: Use when you plan a feature or a fix into pull requests, before you start coding, and when review asks for more than the plan covered. It tells you how to split work and when to stop patching.
---

# Plan and split

## Split analysis, before any code
Write it in the PR body or the issue (no PR yet: in your first `[question]`):

```
Split analysis
- Concerns: <list>
- Estimated diff: <n> changed lines (src <n>, tests <n>)
- Security surfaces: <list, or none>
- Holds, limits, approvals, stops: <list, or none>
- Decision: split / no split
- PRs: <numbered list, one sentence each; what a person can do after each>
```

Split when:
- there is more than one concern (you need "and" to describe the PR);
- it adds a security mechanism (a guard, sandbox, allow list, permission check, secret
  handling): that gets its own PR and its own review, never inside a feature diff;
- the estimate is well over about 600 changed lines. Up to about 600 is fine.

Refactors, new features and tests for old code go in separate PRs. A review's **Fix here too**
item and its test stay in the PR.

For each hold, limit, approval or stop, fill item b of [finish-task](../finish-task/SKILL.md)
now. If you cannot, ask before you code.

## Stacked PRs
- A PR may merge with the feature switched off (a flag, or no caller yet). The mechanism lands
  first and is reviewed alone; the last PR turns it on.
- Each PR passes the checks on its own.
- Check your files against the open PRs (`gh pr list`, `gh pr view N --json files`). If they
  overlap, stack on that branch or tell the lead first.

## Design note before code that decides what is allowed
About 10 lines in the plan or PR body, with a trust table. For work tagged S, F, G, H, R or E
the lead approves it before any code.

| Column | Holds |
|---|---|
| Inputs an agent controls | worktree files, `.git` and its config, command text, project command code, PR title and body |
| Inputs a user or operator controls | moshpit env, operator dotfiles, configured filesystem roots |
| Assets | forge token, deploy key, operator home, other repos on disk, the database, the main checkout |
| Boundary for each input | sandbox, read-only bind, moshpit-owned mirror, allow list, human gate |
| Owner rules | for example: no config key or value in audit rows; token in a 0600 file, never in env; unlisted options deny |
| Out of scope, with the reason | for example: runtime-built paths go to the sandbox; a process of the same uid between check and exec |

- If you cannot name an input and who controls it, the design is not ready.
- One boundary protects each asset.
- Remove the capability if you can; otherwise use an allow list. A design that needs a list of
  bad forms in a language the attacker writes (shell, git config) is sent back: such a list is
  never complete.
- A clear "out of scope" stops endless rounds.

## During review
Requirements are frozen. When to stop patching and rethink the design:
[fix-findings](../fix-findings/SKILL.md), section 2.

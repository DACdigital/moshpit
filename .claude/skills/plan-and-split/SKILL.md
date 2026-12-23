---
name: plan-and-split
description: Use when you plan a feature or a fix into pull requests, before you start coding, and when review asks for more than the plan covered. It tells you how to split work into small PRs and when to stop patching.
---

# Plan and split

Small pull requests get reviewed faster and break less. Plan the split before you code.

Builders use this skill for small or security-tagged work. Answer the checklist questions for
your tags before ready ([rule](../../../docs/worker-brief-template.md)).

## First step: split analysis

Before any code, write 5 to 10 lines in the PR body or the issue:

- the concerns the work touches;
- the estimated diff size (src plus tests);
- the security surfaces;
- the decision (split or not), with the PR list.

Split when any of these is true:

- more than one concern;
- a new security mechanism;
- an estimated diff over about 400 lines of src plus tests;
- more than 3 modules.

The default answer is split. Template:

```
Split analysis
- Concerns: <list>
- Estimated diff: <n> lines (src <n>, tests <n>)
- Modules: <n>
- Security surfaces: <list, or none>
- Decision: split / no split
- PRs: <numbered list, one sentence each>
```

For a big PR that is already open: at a design stop, consider a split first, before
you patch.

## Small PRs

- One concern per PR. If you need "and" to describe it, split it.
- A reviewer should read the whole diff in one sitting.
- Refactors, new features and tests for old code go in separate PRs. A review's **Fix here too**
  item and its test stay in the PR.

## A security mechanism gets its own PR

- A guard, a sandbox, an allow list, a permission check, secret handling: each goes in
  its own PR, with its own review.
- Do not hide a security mechanism inside a feature diff.

## Stacked PRs

- Stacked PRs may merge with the feature **switched off** (a flag, or no caller yet).
  The mechanism lands first and is reviewed alone. The last PR turns it on.
- Each PR in the stack must pass the checks on its own.
- Merge the base into the branch. Do not rebase or force-push.

## Design note before security-sensitive code

Before you write code that decides what is allowed, write a short design note
(about 10 lines) in the plan or PR body. Include a trust table:

| Input | Who controls it | Asset at risk | Boundary | Out of scope |
|---|---|---|---|---|
| example: a file path in a request | the caller | files outside the project | path is resolved and must stay inside the project root | symlinks made by the user on purpose |

Rules for the design:

- Name every input and who controls it. If you cannot say, the design is not ready.
- Name the one boundary that protects the asset.
- Say what is out of scope. A clear "out of scope" stops endless review rounds.
- **Remove a capability** if you can. The safest input is one that is not accepted.
- Otherwise use an **allow list** (what is permitted). Avoid a list of bad inputs
  (what is forbidden): it is never complete.

## During review

- Requirements are **frozen** during review rounds. A finding that adds a new rule, not
  in the spec, is not a bug fix. Put the rule in the spec, in its own PR.
- A fix that needs a **new mechanism** becomes a new small PR. Stop and tell the lead.
  Do not grow the current PR.
- Keep a class ledger in the PR body (class, instances, guard, closing test). It shows
  which classes were closed.

## When to stop patching and redesign

Stop and say "design stop" when one of these is true:

- The same class of finding repeats in a second round.
- The diff has doubled since the first review.
- Each fix creates a new finding in nearby code.
- You can no longer say, in one sentence, what the PR does.

Then: write down the classes found so far, go back to the trust table, and propose a
smaller design or a split. Ask the lead before you continue.

## Checklist

- [ ] A split analysis is written before any code.
- [ ] The plan lists the PRs, one concern each.
- [ ] Security mechanisms are in their own PR.
- [ ] A trust table exists before security code.
- [ ] Allow list or removed capability, not a list of bad inputs.
- [ ] The feature can merge switched off.
- [ ] The stop conditions are known to everyone on the work.

For how to write and run tests, see the write-tests skill.

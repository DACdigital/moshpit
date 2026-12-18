# M0 spike: findings

Date: 2026-12-07. Claude Code CLI 2.1.337 (the same version is bundled in `claude-agent-sdk` 0.2.190).
Model: Sonnet 5.5 (`sonnet`). Seat: Marek's Team seat. The spike script, its
transcript and `findings.json` were run once and are not kept in the repo (the `spike/` folder is gone).

## Result

One session went through all of these steps on a toy repo:
plan, question, plan gate, build, Bash gate, interrupt, resume in a new process, handoff to a
fresh session.
Total API-price estimate: about $0.32 for the whole run. Driver S (SDK) works for v0.

| Check | Result |
|---|---|
| Subscription auth, no API key | Yes. `apiKeySource: none` in `system/init`; `claude auth status`: `authMethod: claude.ai`, `subscriptionType: team`. |
| Plan mode | Works. The agent called `moshpit_status`, `AskUserQuestion` and `moshpit_ask`, then tried `ExitPlanMode`. |
| AskUserQuestion | Answered from Python: allow with `updated_input = {**input, "answers": {question: label}}`. |
| ExitPlanMode | Goes through `can_use_tool` with the full plan in `input.plan`. This is the natural **spec gate**: approve = allow, reject = deny with a note. (The spike denied it by mistake.) |
| moshpit MCP server (in process) | Works with `create_sdk_mcp_server`; tools appear as `mcp__moshpit__<name>`. |
| Permission gate | `can_use_tool` held Bash for 1.5 s while the agent waited; deny with a message makes the agent continue and report it. A dummy `PreToolUse` hook is needed (Python SDK). |
| Writes outside the worktree | Not tried by the agent; the callback checks the path. |
| Interrupt | `client.interrupt()` ends the turn with result `error_during_execution`; the session is usable afterwards. |
| Resume | New process with `resume=<session id>` keeps the same session id and the memory of earlier turns. |
| Handoff | The agent wrote a 689-character note through `moshpit_handoff`; a fresh session (new id) continued from it correctly. |
| Context meter | `client.get_context_usage()` after each turn: `totalTokens`, `maxTokens`, `percentage`. |

## Surprises (change the design)

1. **Workers inherit the user's claude.ai connectors.** Without isolation, the worker had 45 MCP
   servers from Marek's account (Gmail, Drive, Slack...). `strict_mcp_config=True` or
   `ENABLE_CLAUDEAI_MCP_SERVERS=false` brings it to 0 (both checked). moshpit sets both, and
   `setting_sources=[]`, then gives only the moshpit server and the role's own servers.
2. **Workers inherit the parent's environment.** The SDK copies `os.environ` (it drops only
   `CLAUDECODE`). Started from inside a Claude session, a worker would get that session's
   messaging socket and token. moshpit starts workers with a clean env: no `ANTHROPIC_*`, no
   `CLAUDE_*` except `CLAUDE_CONFIG_DIR`.
3. **Plan utilization is in `raw.unifiedWindows`**, not in `rate_limit_info.utilization` (null while
   allowed): `five_hour.utilization` (0.19 at the time) and `seven_day.utilization` (0.23), each
   with `resetsAt`. The queue (`queue_at`) reads these. `overageStatus: rejected` with
   `out_of_credits`: no pay-as-you-go spill-over on this seat, which is what we want.
4. **`total_cost_usd` is cumulative per session**, also across a resume (0.149, 0.189, 0.218,
   0.244, 0.293). Per-run cost = the difference to the previous result.
5. **`maxTokens` can change between turns** (1,000,000, then 400,000 in one turn). The context
   meter must use the `maxTokens` value from each reading, not a constant.
6. **Worktree setup is moshpit's job.** The agent could not run tests because pytest was not
   installed, and the gate rightly did not let it install anything. Each task worktree needs the
   project's setup step (for example `uv sync`) before the agent starts.

## Not done in M0

- Driver B (background sessions) was not tried. The SDK met every M0 check, so Driver B stays
  optional, as the research says.
- Rate-limit `rejected` was not seen; the pause and backoff path is tested with fake events in M2.
- Parallel load: how fast 30 sessions drain one seat is measured in M5 (or a separate run, with
  Marek's OK, because it uses a lot of quota).

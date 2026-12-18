# Lead handoff to a fresh session

## Problem

A session cannot compact itself. The lead lives for days and its context grows to 150k-240k tokens. Every call re-reads all of it (see `docs/research/lead-token-use.md`). A restart at a milestone drops the context to the fixed prefix (about 50k) and saves about half of the cache-read tokens.

## What exists today

- `RunManager.request_handoff` asks the lead to write a note with `moshpit_handoff`. At the turn end the run stops with reason `handoff` and `_handoff_run` starts a new run with `lead_prompt` (intro + digest + note).
- It runs only on a daily timer, or when the context fraction passes `handoff_at` (0.75 of the window, so about 150k on a 200k window). The note is written by the model from memory.
- The new run uses the role model (`opus` for the lead). Nothing sets the model on purpose.

## Design

Smallest change: keep that mechanism, but let moshpit trigger it at milestones, write the note itself, and set the model.

### Milestones (deterministic, seen by moshpit)

A check runs when a merge event arrives and on the 60 s tick. It fires, with a reason, when the lead session has seen any of:

1. **Merged tasks**: `merged_tasks` tasks merged since this session started (default 3).
2. **Phase change**: the project phase differs from the phase at session start.
3. **Context size** (fallback): the context at the last turn end is at least `context_tokens` (default 100000).

The session start values are kept in memory per run. After a moshpit restart the first check takes the current values as the baseline. Nothing fires within `min_age_s` (default 300) of a session start, so a restart can never loop.

### Handoff file (built by code)

`build_handoff(conn, project_id, notes)` is a pure function of the database. It writes Markdown with:

- Why this handoff (the trigger) and the time.
- Workers: each running or paused agent, its task, status and step.
- Open tasks by state, with owner, branch and last audit line.
- Next steps, by rule: approvals waiting for the lead, tasks in review (merge or fix), tasks ready to start, stuck items.
- Decision pointers: ids of the last lead and human decisions, and the path `.moshpit/decisions.md`. Pointers only, no copies.
- Optional **Notes from the previous session**: only if the lead saved a note with `moshpit_handoff`. Cut to 200 words by code.

The file goes to `<data dir>/handoff/lead-<project>/<run>.handoff.md`. The existing digest is still added by `lead_prompt`, so the file leaves out what the digest has (approvals, counts, recent decisions text).

### Starting the fresh lead

`LeadAgent.handoff(project_id, reason)`:

1. Reads the setting (guarded read, see below). Off: audit entry `lead handoff skipped`, stop.
2. Builds the file.
3. Sets the lead agent's model to the setting `model` (default `sonnet`), so the new run gets `--model sonnet` explicitly and never the role or seat default.
4. Calls the additive manager method `handoff_now`. It saves the file as the note and marks the handoff. If the lead is idle it stops at once; if it is in a turn it stops at the turn end. The existing `_handoff_run` then starts the new run with the file as the brief and carries unseen messages over.
5. Writes an audit entry with the trigger, old and new run id.

A coordinator can ask for the same by calling `LeadAgent.handoff(project_id, "requested")` (the existing `request_handoff` path stays for the model-written note).

### Setting

Per project in `integrations.yaml`, like `review_posting`:

```yaml
<project>:
  lead_handoff:
    enabled: true          # default true
    model: sonnet          # default sonnet
    merged_tasks: 3        # default 3
    context_tokens: 100000 # default 100000
    min_age_s: 300         # default 300
```

Read with a guarded read in the handoff module: a missing file, project or section means the defaults; an unreadable file or a bad value is an error that is audited, and the handoff is skipped (an unknown file must not restart the lead). `integrations/config.py` is not changed.

## Changes outside the new module

`runs/manager.py`, additive only (not `_drain` or `_launch`): a `context_tokens` field on the live run set at turn end, `lead_context_tokens()`, and `handoff_now()`.

## Not in this change

- Trimming the lead's tool and skill listing (lever 3 in the research doc).
- Changing the auto-compact threshold of the Claude CLI itself; the token trigger covers that case.

## Done when

The lead passes a milestone, a new session on Sonnet starts from the handoff file with context under about 50k, and nobody types `/compact`.

# Lead handoff to a fresh session

## Problem

A session cannot compact itself. The lead lives for days and its context grows to 150k-240k tokens. Every call re-reads all of it (see `docs/research/lead-token-use.md`). A restart at a milestone drops the context to the fixed prefix (about 50k) and saves about half of the cache-read tokens.

## What exists today

- `RunManager.request_handoff` asks the lead to write a note with `moshpit_handoff`. At the turn end the run stops with reason `handoff` and `_handoff_run` starts a new run with `lead_prompt` (intro + digest + note).
- It runs only on a daily timer, or when the context fraction passes `handoff_at` (0.75 of the window, so about 150k on a 200k window). The note is written by the model from memory.
- The new run uses the lead agent's model, else the role model (`opus` for the lead).

## Design

Smallest change: keep that mechanism, but let moshpit trigger it at milestones, write the note itself, and set the model.

### Milestones (deterministic, seen by moshpit)

A check runs when a merge event arrives and on the 60 s tick. It fires, with a reason, when the lead session has seen any of:

1. **Merged tasks**: `merged_tasks` tasks merged since this session started (default 3).
2. **Phase change**: the project phase differs from the phase at session start.
3. **Context size** (fallback): the context at the last turn end is at least `context_tokens` (default 100000).

The session start values are kept in memory per run. After a moshpit restart the first check takes the current values as the baseline. Nothing fires within `min_age_s` (default and floor 300) of a session start, so a restart cannot loop.

### Handoff file (built by code)

`build_handoff(conn, project_id, reason, notes)` is a function of the database. It is built at the switch, at the turn end when the lead is in a turn, so it shows what that turn did. It writes Markdown with:

- Why this handoff (the trigger) and the time.
- Workers: each running or paused agent, its task, status and step (15 at most).
- Open tasks with owner, branch and last audit line (30 at most, oldest first).
- Next steps, by rule: approvals waiting for the lead (10 at most), tasks in review, ready, or stuck (15 steps in all).
- Decision pointers: ids of the last lead and human decisions, and the path `.moshpit/decisions.md`. Pointers only.
- Optional **Notes from the previous session**: the note the lead saved with `moshpit_handoff`, cut to 200 words. It never replaces the sections above.

Every list that is cut ends with a line "N more ... not shown". Every line is cut to 200 characters and the file to 12000 characters. The text goes through `privacy.scrub_paths`, so home paths show as `~`.

The file goes to `<data dir>/handoff/lead-<project>/<run>.handoff.md`. The digest is still added by `lead_prompt`, so the file leaves out what the digest has.

### Starting the fresh lead

`LeadAgent.handoff(project_id, reason, force=False)`:

1. Reads the setting (guarded read, see below). A bad setting: audit `lead handoff skipped`, stop.
2. Setting off: stop. A coordinator's `requested` also stops, unless `force=True`. The skip is audited once (`lead handoff skipped`, outcome `disabled`) for a `requested` call; the automatic triggers are silent when off.
3. Limits: no handoff within 10 minutes after a failed start, and at most 3 per hour and project (audit `lead handoff skipped`, outcome `cap`, once). `min_age_s` has a floor of 300 s. A smaller value is raised and audited once (`lead handoff config`). The state is kept in memory, so a moshpit restart clears it.
4. Model: the lead agent's own model is kept (`opus`, `local:<endpoint>/<model>`, ...). Only a lead with no model of its own gets the setting `model` (default `sonnet`), written to the agent row when the file is built. The model is checked first (`models.check` for local, else haiku, sonnet or opus); an invalid one is audited as `lead handoff skipped`, outcome `invalid_model`.
5. Calls `RunManager.handoff_now`. At the switch (now when idle, else at the turn end) it builds the file, **starts the fresh run first**, checks that it is live, and only then ends the old run. `_handoff_run` builds the brief and copies the queued messages into the first prompt. The messages leave the old lead's queue only after the fresh run is confirmed live.
6. Success: audit `lead handoff` on the **new** run id (with the old run id, the model and the reason).
7. Failure (the fresh run does not start, for any reason, also a failed login): the old lead keeps running with its agent row untouched (the fresh run is a "shadow" until it is live: it writes no status, step or session to the shared row), its queued messages stay on it as they were, the model is put back only if the column still holds the value the handoff wrote, audit `lead handoff failed` on the old run id, and nothing is tried again for 10 minutes. The failed run does not call the crash-restart hook, so it does not use up the restart budget.
8. Slots: both runs are live for a short time. The fresh run may use one extra slot, in the project limit (`max_parallel_agents`) and in the global cap, because the old lead's slot is released only when the old run ends. A project whose slots are all taken by the lead alone, or by the lead and workers, still hands over. If even the extra slot is not free (for example the limit was lowered, or a seat is paused), the start fails as in step 7: the old lead stays and the 10 minute back-off applies.

9. Overlap rules. A per-project `switching` flag is set before the fresh run starts and cleared on every exit path. While it is set: a second switch cannot start, and a turn end of the old lead does not check for a handoff. Messages for the old lead are queued, not sent. Before the old run is stopped, every queued message that was not in the first prompt is sent to the fresh lead, in order. On failure they go to the old lead, in order and once, before anything newer. A message that arrives while the old run is being stopped is queued too; when the old run ends, what is still in its queue goes to the fresh lead (in order, with its text). Queued messages never depend on a timer: they stay in the lead's queue until sent, at once, at the end of its turn, or when its paused seat resumes (the resume sends the queue of every live run, not only cut ones). A new message to a lead with a queue goes behind the queue. Message ids are unique per lead agent. If the fresh lead dies while the old one is live, the queue goes back to the old lead and is sent without waiting (the dead run ends first). If a lead dies later, its queue goes into the first prompt of the replacement the exit hook starts; it is reported as undelivered only when no replacement is started.
10. Stop and crash in the overlap. If the user stops the old lead or the project during the overlap, the fresh run is stopped too and no lead starts. If the fresh run dies after it is live while the old lead still runs, the handoff is given up and the old lead stays: the carried messages, those of the overlap and those sent to the dead run go back to the old lead in the order they came and are sent, and the lead agent writes `lead handoff failed` and starts the 10 minute back-off. If the old lead was already ending, a replacement is started by the crash-restart hook, called once for that crash.

A coordinator can ask for the same with `LeadAgent.handoff(project_id, "requested")` (the existing `request_handoff` path stays for the model-written note).

Merges that arrive while no lead run is live are not counted; each new run starts its count at 0.

### Setting

Per project in `integrations.yaml`, like `review_posting`:

```yaml
<project>:
  lead_handoff:
    enabled: true          # default true
    model: sonnet          # default sonnet; used only when the lead agent has no model of its own
    merged_tasks: 3        # default 3
    context_tokens: 100000 # default 100000
    min_age_s: 300         # default 300, never below 300
```

Read with a guarded read in the handoff module (it duplicates the guarded read of the review posting setting; merge them when that helper is on main): a missing file, project or section means the defaults; an unreadable file or a bad value is an error that is audited, and the handoff is skipped (an unknown file must not restart the lead). `integrations/config.py` is not changed.

## Changes outside the new module

`runs/manager.py`, additive (not `_drain` or `_launch`): a `context_tokens` field on the live run set at turn end, `lead_context_tokens()`, `handoff_now()` with `_switch()`, and a small change in `_on_turn_end` and `_finish` so the old run ends after the new one is live.

## Not in this change

- Trimming the lead's tool and skill listing (lever 3 in the research doc).
- Changing the auto-compact threshold of the Claude CLI itself; the token trigger covers that case.

## Done when

The lead passes a milestone, a new session on Sonnet starts from the handoff file with context under about 50k, and nobody types `/compact`.

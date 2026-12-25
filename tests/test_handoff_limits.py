"""The size limits of the lead handoff file: the worker, task, approval, step and decision caps at the
boundary and one over, the clip of a long line, the cut of a long file, and the cap on the notes.

The caps use the constants from moshpit.handoff, so a test builds the state from the limit it checks.
tests/test_lead_handoff.py covers the task and step lists far past their caps and the notes far past the
word cap; the boundaries, the worker, approval and decision caps, the line clip and the file cut are not
covered there."""

from moshpit.handoff import (APPROVAL_LIMIT, DECISION_LIMIT, LINE_CHARS, NOTES_WORDS, STEP_LIMIT, TASK_LIMIT,
                             TEXT_CHARS, WORKER_LIMIT, build_handoff, clip)
from tests.test_lead import env  # noqa: F401  (env is a fixture)

CUT = "- [cut: the file is too long. Ask moshpit for the rest.]"


def handoff(env, reason="merged_tasks", notes=None):
    return build_handoff(env.conn, "demo", reason=reason, notes=notes)


def agent_ids(n):
    return [f"A-{i:02d}" for i in range(1, n + 1)]


def as_worker(env, agent_id, task_id, status="running", step="working"):
    env.conn.execute("UPDATE agent SET status = ?, task_id = ?, step = ? WHERE project_id = 'demo' AND id = ?",
                     (status, task_id, step, agent_id))
    env.conn.commit()


def as_approval(env, approval_id, status="open", decided_by=None, decider_kind=None):
    env.conn.execute("INSERT INTO approval (project_id, id, uid, gate, title, payload, configured_mode, mode,"
                     " status, decided_by, decider_kind, created_at)"
                     " VALUES ('demo', ?, ?, 'risky', 'Allow a risky thing', '{}', 'lead', 'lead', ?,"
                     " ?, ?, 'now')", (approval_id, "uid-" + approval_id, status, decided_by, decider_kind))
    env.conn.commit()


# workers -------------------------------------------------------------------------------------------

def test_the_workers_at_the_limit_are_all_shown(env):
    task = env.task("Build the api", status="building")
    for agent_id in agent_ids(WORKER_LIMIT):
        as_worker(env, agent_id, task)
    text = handoff(env)
    assert "- none running" not in text
    for agent_id in agent_ids(WORKER_LIMIT):
        assert f"- {agent_id} (" in text
    assert "more workers not shown" not in text


def test_one_worker_over_the_limit_is_left_out_with_its_number(env):
    task = env.task("Build the api", status="building")
    for agent_id in agent_ids(WORKER_LIMIT + 1):
        as_worker(env, agent_id, task)
    text = handoff(env)
    assert "- 1 more workers not shown. Ask moshpit for the full list." in text
    assert f"- A-{WORKER_LIMIT:02d} (" in text
    assert f"- A-{WORKER_LIMIT + 1:02d} (" not in text


# open tasks ------------------------------------------------------------------------------------------

def test_the_tasks_at_the_limit_are_all_shown(env):
    ids = [env.task(f"Task {i}", status="building") for i in range(TASK_LIMIT)]
    text = handoff(env)
    for task_id in ids:
        assert f"- {task_id} [building]" in text
    assert "more open tasks not shown" not in text


def test_one_task_over_the_limit_is_left_out_with_its_number(env):
    ids = [env.task(f"Task {i}", status="building") for i in range(TASK_LIMIT + 1)]
    text = handoff(env)
    assert "- 1 more open tasks not shown. Ask moshpit for the full list." in text
    assert f"- {ids[-2]} [building]" in text
    assert f"- {ids[-1]} [building]" not in text


# approvals waiting for the lead ---------------------------------------------------------------------

def test_the_approvals_at_the_limit_are_all_shown(env):
    ids = [f"AP-{i}" for i in range(1, APPROVAL_LIMIT + 1)]
    for approval_id in ids:
        as_approval(env, approval_id)
    text = handoff(env)
    for approval_id in ids:
        assert f"Settle approval {approval_id} with moshpit_decide." in text
    assert "more approvals waiting for you are not shown" not in text


def test_one_approval_over_the_limit_is_left_out_with_its_number(env):
    ids = [f"AP-{i}" for i in range(1, APPROVAL_LIMIT + 2)]
    for approval_id in ids:
        as_approval(env, approval_id)
    text = handoff(env)
    assert "- 1 more approvals waiting for you are not shown. See the digest." in text
    assert f"Settle approval AP-{APPROVAL_LIMIT} with moshpit_decide." in text
    assert f"Settle approval AP-{APPROVAL_LIMIT + 1} with moshpit_decide." not in text


# next steps ----------------------------------------------------------------------------------------

def test_the_steps_at_the_limit_are_all_shown(env):
    ids = [env.task(f"Stuck {i}", status="stuck") for i in range(STEP_LIMIT)]
    text = handoff(env)
    for task_id in ids:
        assert f"{task_id} is stuck: find out why, then unblock or escalate." in text
    assert "more next steps not shown" not in text


def test_one_step_over_the_limit_is_left_out_with_its_number(env):
    ids = [env.task(f"Stuck {i}", status="stuck") for i in range(STEP_LIMIT + 1)]
    text = handoff(env)
    assert "- 1 more next steps not shown." in text
    assert f"{ids[-2]} is stuck" in text
    assert f"{ids[-1]} is stuck" not in text


# last approvals decided -----------------------------------------------------------------------------

def test_the_decisions_at_the_limit_are_all_shown(env):
    ids = [f"DA-{i}" for i in range(1, DECISION_LIMIT + 1)]
    for approval_id in ids:
        as_approval(env, approval_id, status="approved", decided_by="A-01", decider_kind="lead")
    text = handoff(env)
    line = next(line for line in text.split("\n") if line.startswith("Last approvals decided:"))
    for approval_id in ids:
        assert f"{approval_id} (approved, lead)" in line


def test_one_decision_over_the_limit_is_left_out_newest_first(env):
    ids = [f"DA-{i}" for i in range(1, DECISION_LIMIT + 2)]
    for approval_id in ids:
        as_approval(env, approval_id, status="approved", decided_by="A-01", decider_kind="lead")
    text = handoff(env)
    line = next(line for line in text.split("\n") if line.startswith("Last approvals decided:"))
    shown = ids[1:]  # the newest DECISION_LIMIT, first inserted last
    assert "DA-1 (approved, lead)" not in line
    for approval_id in shown:
        assert f"{approval_id} (approved, lead)" in line
    positions = [line.index(approval_id) for approval_id in reversed(shown)]
    assert positions == sorted(positions)


# one long line ------------------------------------------------------------------------------------

def test_a_long_line_is_clipped_and_a_short_line_is_not(env):
    long_id = env.task("start " + "x" * 500 + " end", status="building")
    short_id = env.task("Short one", status="building")
    text = handoff(env)
    (long_line,) = [line for line in text.split("\n") if line.startswith(f"- {long_id} ")]
    assert len(long_line) == LINE_CHARS + 2  # the "- " prefix plus the clipped line
    assert long_line.endswith("…")
    assert " end" not in text
    assert f"- {short_id} [building] Short one (branch task/{short_id})" in text


def test_clip_keeps_a_line_at_the_limit_whole_and_clips_one_over():
    assert clip("x" * (LINE_CHARS - 1)) == "x" * (LINE_CHARS - 1)
    assert clip("x" * LINE_CHARS) == "x" * LINE_CHARS
    assert clip("x" * (LINE_CHARS + 1)) == "x" * (LINE_CHARS - 1) + "…"


# the whole file -----------------------------------------------------------------------------------

def test_a_file_over_text_chars_is_cut_at_the_last_line_before_the_limit(env):
    """Every list line is clipped and every list is capped, so the sections alone stay under TEXT_CHARS;
    a long reason is the input that pushes the file past the limit."""
    task = env.task("Build the api", status="building")
    for agent_id in agent_ids(WORKER_LIMIT):
        as_worker(env, agent_id, task, step="x" * 400)
    for i in range(TASK_LIMIT):
        env.task(f"task {i} " + "x" * 400, status="building")
    for i in range(APPROVAL_LIMIT + 1):
        as_approval(env, f"AP-{i + 1}")
    text = handoff(env, reason="r" * 3000, notes="keep this note")
    assert CUT in text
    assert "keep this note" in text.split(CUT, 1)[1]  # the notes follow the cut marker
    kept = text.split(CUT, 1)[0].rstrip("\n")
    full = handoff(env).split("\n")  # the same state with a short reason: no cut, every line whole
    last = kept.split("\n")[-1]
    assert last in full  # the last kept line is whole, not a fragment
    assert len(kept) + 1 + len(full[full.index(last) + 1]) > TEXT_CHARS  # the next line would not fit
    assert "- A-01 (" in kept  # the start of the file is kept
    assert "## Decisions" not in text  # the end of the file is cut away


# the notes ----------------------------------------------------------------------------------------

def test_notes_at_the_word_limit_are_kept_whole(env):
    words = [f"w{i}" for i in range(NOTES_WORDS)]
    text = handoff(env, notes=" ".join(words))
    assert " ".join(words) in text
    assert "[cut]" not in text


def test_one_word_over_the_note_limit_is_cut_with_a_marker(env):
    words = [f"w{i}" for i in range(NOTES_WORDS + 1)]
    text = handoff(env, notes=" ".join(words))
    assert " ".join(words[:NOTES_WORDS]) + " [cut]" in text
    assert words[-1] not in text
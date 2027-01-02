-- moshpit schema v4. Times are UTC ISO 8601 text. Money is integer micro-USD.
-- Short ids are unique per project, so keys are (project_id, id).

CREATE TABLE IF NOT EXISTS user (
  id TEXT PRIMARY KEY,
  uid TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  claude_config_dir TEXT,
  seat_status TEXT NOT NULL DEFAULT 'unknown' CHECK (seat_status IN ('unknown','ok','auth_failed')),
  role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner')),
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project (
  id TEXT PRIMARY KEY,
  uid TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  repo_path TEXT NOT NULL,
  main_branch TEXT NOT NULL DEFAULT 'main',
  worktree_dir TEXT NOT NULL DEFAULT '.worktrees',
  setup_command TEXT,
  test_command TEXT,
  sandbox_hosts TEXT,  -- not used since schema 33: the accepted value is in project_setting
  default_gate_mode TEXT NOT NULL DEFAULT 'human' CHECK (default_gate_mode IN ('human','reviewer','auto')),
  current_phase TEXT,
  max_parallel_agents INTEGER NOT NULL DEFAULT 30,
  share REAL NOT NULL DEFAULT 1,
  queue_at REAL NOT NULL DEFAULT 0.85,
  autonomy TEXT NOT NULL DEFAULT 'supervised' CHECK (autonomy IN ('supervised','autonomous')),
  mcp_can_decide INTEGER NOT NULL DEFAULT 0,
  lead_role TEXT,
  budget_cap TEXT,
  synced_commit TEXT,
  gates_uncommitted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  order_version INTEGER NOT NULL DEFAULT 0  -- moves of a task in the one order; a move names the one it read (schema 39)
);

CREATE TABLE IF NOT EXISTS counter (
  project_id TEXT NOT NULL REFERENCES project(id),
  name TEXT NOT NULL,
  value INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (project_id, name)
);

CREATE TABLE IF NOT EXISTS phase (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  position INTEGER NOT NULL,
  roles TEXT NOT NULL DEFAULT '[]',
  outputs TEXT NOT NULL DEFAULT '[]',
  exit_gate TEXT NOT NULL DEFAULT 'none' CHECK (exit_gate IN ('phase','none')),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','active','at_gate','done','reopened')),
  started_at TEXT,
  ended_at TEXT,
  exit_approval_id TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS role (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  label TEXT NOT NULL,
  band_name TEXT,
  status TEXT NOT NULL CHECK (status IN ('proposed','active','retired')),
  created_by TEXT NOT NULL,
  avatar_family TEXT NOT NULL,
  worker TEXT NOT NULL CHECK (worker IN ('claude','local')),
  model TEXT NOT NULL,
  purpose TEXT NOT NULL,
  mode TEXT NOT NULL CHECK (mode IN ('plan','build')),
  tools TEXT NOT NULL,
  mcp_servers TEXT NOT NULL DEFAULT '[]',
  eval_command TEXT,
  budget TEXT NOT NULL,
  rule_sets TEXT NOT NULL,
  context TEXT NOT NULL,
  gates TEXT NOT NULL DEFAULT '{}',
  prompt TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS rule_set (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS gate_rule (
  project_id TEXT NOT NULL REFERENCES project(id),
  uid TEXT NOT NULL UNIQUE,
  gate TEXT NOT NULL CHECK (gate IN ('phase','spec','risky','merge','budget','stuck','role','question','proposal','dependency','scenario_change')),
  role_id TEXT,
  action_pattern TEXT,
  mode TEXT NOT NULL CHECK (mode IN ('human','lead','reviewer','auto','deny')),
  reviewer_role TEXT,
  level INTEGER NOT NULL CHECK (level BETWEEN 1 AND 4),
  created_at TEXT NOT NULL
);

-- Definition fields come from .moshpit/agents/<id>.md, runtime fields are owned by the scheduler.
CREATE TABLE IF NOT EXISTS agent (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  role_id TEXT NOT NULL,
  stage_name TEXT NOT NULL,
  def_status TEXT NOT NULL CHECK (def_status IN ('proposed','active','retired')),
  created_by TEXT NOT NULL,
  setup TEXT NOT NULL DEFAULT '{}',
  avatar TEXT NOT NULL DEFAULT '{}',
  prompt_additions TEXT NOT NULL DEFAULT '',
  worker TEXT,
  model TEXT,
  task_id TEXT,
  status TEXT NOT NULL DEFAULT 'done' CHECK (status IN ('starting','running','waiting','paused','stuck','done','failed','stopped')),
  step TEXT,
  seat_user_id TEXT REFERENCES user(id),
  auth_mode TEXT NOT NULL DEFAULT 'seat' CHECK (auth_mode IN ('seat','api_key','none')),
  session_id TEXT,
  started_at TEXT,
  ended_at TEXT,
  last_event_at TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id),
  UNIQUE (project_id, stage_name)
);

CREATE TABLE IF NOT EXISTS task (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  item_id TEXT,
  phase_id TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'backlog' CHECK (status IN ('backlog','spec','ready','building','review','done','stuck','cancelled')),
  status_before_stuck TEXT,
  agent_id TEXT,
  role_id TEXT,
  branch TEXT NOT NULL,
  worktree_path TEXT,
  base_commit TEXT,
  budget_usd_micro INTEGER,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  owns TEXT,  -- JSON list of the files and folders the task changes
  covers TEXT,  -- JSON list of the acceptance criteria numbers the task builds; NULL: not known (schema 46)
  pr_number INTEGER,  -- the forge flow: pull request number and link, last good step, last failed step, merge claim time
  pr_url TEXT,
  forge_state TEXT,
  forge_error TEXT,
  forge_claimed_at TEXT,
  place INTEGER,  -- where an open task stands in the one order, 1 at the top; NULL: last (schema 38)
  merges_on_github INTEGER NOT NULL DEFAULT 0,  -- set at a build start; such a task is never merged locally
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS run (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  agent_id TEXT NOT NULL,
  task_id TEXT,  -- the task the run was started for (schema 36); NULL: a run without a task, or not known
  mode TEXT NOT NULL CHECK (mode IN ('plan','build')),
  status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running','finished','failed','interrupted')),
  session_id TEXT,
  resumed_from TEXT,
  handoff_from TEXT,
  handoff_note_ref TEXT,
  context_used REAL,
  context_peak REAL,
  context_tokens INTEGER,
  context_peak_tokens INTEGER,
  context_window INTEGER,
  context_peak_window INTEGER,
  worker_version TEXT,
  definition_commit TEXT,
  setup_hash TEXT,
  exit_reason TEXT,
  model TEXT,
  tokens_in INTEGER,
  tokens_out INTEGER,
  wall_seconds REAL,
  tokens_per_s REAL,
  started_at TEXT NOT NULL,
  ended_at TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS run_event (
  project_id TEXT NOT NULL REFERENCES project(id),
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('system','assistant','tool_call','tool_result','usage','rate_limit','permission_request','question','turn_end','error')),
  payload TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, run_id, seq)
);

CREATE TABLE IF NOT EXISTS approval (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  gate TEXT NOT NULL CHECK (gate IN ('phase','spec','risky','merge','budget','stuck','role','question','proposal','dependency','scenario_change')),
  title TEXT NOT NULL,
  task_id TEXT,
  agent_id TEXT,
  run_id TEXT,
  request_id TEXT,
  payload TEXT NOT NULL DEFAULT '{}',
  configured_mode TEXT NOT NULL CHECK (configured_mode IN ('human','lead','reviewer','auto','deny')),
  mode TEXT NOT NULL CHECK (mode IN ('human','lead','reviewer','auto')),
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','approved','rejected','answered','expired','reversed','withdrawn')),
  decided_by TEXT,
  decider_kind TEXT CHECK (decider_kind IN ('human','lead','reviewer','auto','mcp')),
  decision_note TEXT,
  escalated INTEGER NOT NULL DEFAULT 0,
  lead_at TEXT,  -- when this row became the lead's (schema 27); NULL: it was raised for the lead, so created_at is it
  answer TEXT,
  draft_answer TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT,
  expires_at TEXT,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS usage_record (
  project_id TEXT NOT NULL REFERENCES project(id),
  uid TEXT NOT NULL UNIQUE,
  run_id TEXT NOT NULL,
  ts TEXT NOT NULL,
  model TEXT NOT NULL,
  tokens_in INTEGER NOT NULL DEFAULT 0,
  tokens_out INTEGER NOT NULL DEFAULT 0,
  tokens_cache_read INTEGER,
  tokens_cache_write INTEGER,
  cost_estimate_usd_micro INTEGER NOT NULL DEFAULT 0,
  gpu_seconds INTEGER,
  plan_utilization REAL,
  calls INTEGER,
  context_sum INTEGER,
  context_max INTEGER,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS brief_section (
  project_id TEXT NOT NULL REFERENCES project(id),
  section TEXT NOT NULL,
  doc TEXT NOT NULL DEFAULT 'brief' CHECK (doc IN ('brief','architecture')),
  uid TEXT NOT NULL UNIQUE,
  complete INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, section)
);

CREATE TABLE IF NOT EXISTS design_comment (
  project_id TEXT NOT NULL REFERENCES project(id),
  uid TEXT PRIMARY KEY,
  version INTEGER NOT NULL,
  screen TEXT NOT NULL,
  x REAL NOT NULL CHECK (x BETWEEN 0 AND 1),
  y REAL NOT NULL CHECK (y BETWEEN 0 AND 1),
  author TEXT NOT NULL,
  text TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done','wontfix')),
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_event (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  uid TEXT NOT NULL UNIQUE,
  project_id TEXT,
  ts TEXT NOT NULL,
  actor_type TEXT NOT NULL CHECK (actor_type IN ('human','agent','moshpit','mcp')),
  actor_id TEXT NOT NULL,
  action TEXT NOT NULL,
  object_type TEXT NOT NULL,
  object_id TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '{}',
  prev_hash TEXT,
  hash TEXT,
  created_at TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS audit_event_no_update BEFORE UPDATE ON audit_event
BEGIN SELECT RAISE(ABORT, 'audit_event is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_event_no_delete BEFORE DELETE ON audit_event
BEGIN SELECT RAISE(ABORT, 'audit_event is append-only'); END;

-- M3: design versions, roadmap cache, reviews and test results.
CREATE TABLE IF NOT EXISTS design_version (
  project_id TEXT NOT NULL REFERENCES project(id),
  version INTEGER NOT NULL,
  accepted INTEGER NOT NULL DEFAULT 0,
  feasibility TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, version)
);

-- Discovery progress, one row per project (schema 3).
CREATE TABLE IF NOT EXISTS discovery (
  project_id TEXT PRIMARY KEY REFERENCES project(id),
  stage TEXT NOT NULL DEFAULT 'not_started' CHECK (stage IN ('not_started','working','challenge','verdict','ready')),
  project_type TEXT NOT NULL DEFAULT 'generic',
  ba_ready INTEGER NOT NULL DEFAULT 0,
  architect_ready INTEGER NOT NULL DEFAULT 0,
  ba_challenged INTEGER NOT NULL DEFAULT 0,
  architect_challenged INTEGER NOT NULL DEFAULT 0,
  verdict TEXT,
  lead_silent INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

-- The round of a milestone kept for later (schema 51, flow/rounds.py). One open round per project.
CREATE TABLE IF NOT EXISTS milestone_round (
  project_id TEXT NOT NULL REFERENCES project(id),
  number INTEGER NOT NULL,
  milestone_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('questions','sign','design','plan','closed','dropped')),
  seen TEXT NOT NULL,  -- JSON {section: fingerprint} of the signed texts the agents were shown
  analyst_run TEXT,
  architect_run TEXT,
  architect_seen TEXT,  -- fingerprint of the analyst's proposal the architect was shown
  planner_run TEXT,
  delivers TEXT,
  screens INTEGER,
  data_access INTEGER,  -- 1 yes, 0 no, NULL not known: treat as yes
  brief_changes TEXT,  -- JSON {section: new text}
  architecture_changes TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (project_id, number)
);
CREATE UNIQUE INDEX IF NOT EXISTS milestone_round_open ON milestone_round (project_id)
  WHERE status NOT IN ('closed','dropped');

CREATE TABLE IF NOT EXISTS milestone (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  name TEXT NOT NULL,
  position INTEGER NOT NULL,
  after_items TEXT,  -- JSON list of item ids that must be done before any task of this milestone starts (schema 7)
  goal TEXT,  -- set on a milestone a person kept for later, with features, a JSON list (schema 45)
  features TEXT,
  go_ahead TEXT,  -- a person's, for the lead: the fingerprint of the goal and features it was given for (schema 59)
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS roadmap_item (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  milestone_id TEXT NOT NULL,
  title TEXT NOT NULL,
  position INTEGER NOT NULL,
  spec_path TEXT NOT NULL,
  after_items TEXT,  -- JSON list of item ids that must be done before any task of this item starts (schema 7)
  human_done INTEGER NOT NULL DEFAULT 0,  -- 1: done only when a human marks it (item_mark), not when its tasks are
  criteria_names TEXT,  -- JSON object: criterion number to the planner's short name (schema 46)
  PRIMARY KEY (project_id, id)
);

-- A human marked an item done. Kept apart from roadmap_item, which a replan rebuilds.
CREATE TABLE IF NOT EXISTS item_mark (
  project_id TEXT NOT NULL REFERENCES project(id),
  item_id TEXT NOT NULL,
  note TEXT NOT NULL,
  marked_by TEXT NOT NULL,
  marked_at TEXT NOT NULL,
  PRIMARY KEY (project_id, item_id)
);

CREATE TABLE IF NOT EXISTS spec (
  project_id TEXT NOT NULL REFERENCES project(id),
  item_id TEXT NOT NULL,
  body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','approved')),
  approved_commit TEXT,
  PRIMARY KEY (project_id, item_id)
);

CREATE TABLE IF NOT EXISTS review (
  project_id TEXT NOT NULL REFERENCES project(id),
  uid TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  run_id TEXT,
  verdict TEXT NOT NULL CHECK (verdict IN ('approve','changes')),
  summary TEXT NOT NULL DEFAULT '',
  findings TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  rework INTEGER NOT NULL DEFAULT 0  -- 1: the reviewer says the approach must be redone
);

-- A review round posted on a pull request: the host's review id and the comment id of each finding.
CREATE TABLE IF NOT EXISTS review_post (
  project_id TEXT NOT NULL REFERENCES project(id),
  review_uid TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  pr INTEGER NOT NULL,
  github_review_id INTEGER,                -- the host's id of the round's review (GitLab: summary note); NULL = partial round, not posted completely
  comments TEXT NOT NULL DEFAULT '{}',  -- JSON: finding index -> comment id
  audited INTEGER NOT NULL DEFAULT 0,      -- 1: the "posted review" audit entry is written (best effort, redone by a later call)
  blocking TEXT NOT NULL DEFAULT '[]',     -- JSON: ids of the comments for blocking findings (kept; replies use `comments`)
  replied_ids TEXT NOT NULL DEFAULT '[]',  -- JSON: comment ids that got a fix reply
  replied INTEGER NOT NULL DEFAULT 0,      -- 1: every posted comment has its reply
  resolved INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS test_result (
  project_id TEXT NOT NULL REFERENCES project(id),
  uid TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('tests','eval')),
  command TEXT NOT NULL,
  commit_sha TEXT,
  outcome TEXT NOT NULL CHECK (outcome IN ('pass','fail','error','skipped')),
  exit_code INTEGER,
  log_ref TEXT,
  ran_at TEXT NOT NULL
);

-- M5: advisor triggers, each fired once per key (schema 4).
CREATE TABLE IF NOT EXISTS advisor_trigger (
  project_id TEXT NOT NULL REFERENCES project(id),
  key TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('demand','failures','cost','scope','milestone','phase')),
  reason TEXT NOT NULL,
  run_id TEXT,
  fired_at TEXT NOT NULL,
  PRIMARY KEY (project_id, key)
);

-- Plane sync: which Plane object belongs to which local one (schema 6). kind: module, item, task.
-- fingerprint is a hash of what was last sent, so an unchanged object is not written again.
CREATE TABLE IF NOT EXISTS plane_link (
  project_id TEXT NOT NULL REFERENCES project(id),
  kind TEXT NOT NULL CHECK (kind IN ('module','item','task')),
  local_id TEXT NOT NULL,
  plane_id TEXT NOT NULL,
  fingerprint TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (project_id, kind, local_id)
);

-- The dispatcher's human controls. Pausing is the off switch; no row means on.
CREATE TABLE IF NOT EXISTS dispatch_state (
  project_id TEXT PRIMARY KEY REFERENCES project(id),
  paused_by TEXT,
  paused_reason TEXT,
  paused_at TEXT
);

-- A task a human keeps out of dispatch, with the reason.
CREATE TABLE IF NOT EXISTS dispatch_hold (
  project_id TEXT NOT NULL REFERENCES project(id),
  task_id TEXT NOT NULL,
  held_by TEXT NOT NULL,
  reason TEXT NOT NULL,
  held_at TEXT NOT NULL,
  PRIMARY KEY (project_id, task_id)
);

-- An agent start the flow made and the run manager refused as busy. One row per (project, task, kind);
-- an item id is stored as 'item:<id>'. It is tried again when a run ends, at server start and when an agent is added.
CREATE TABLE IF NOT EXISTS start_queue (
  project_id TEXT NOT NULL REFERENCES project(id),
  task_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('builder_restart','review','scenarios')),
  role TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  failures INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  queued_at TEXT NOT NULL,
  PRIMARY KEY (project_id, task_id, kind)
);

-- A person's stop (schema 28, moshpit/stops.py): scope 'project' is Kill the amps, 'lead' a stopped lead run.
CREATE TABLE IF NOT EXISTS start_stop (
  project_id TEXT NOT NULL REFERENCES project(id),
  scope TEXT NOT NULL CHECK (scope IN ('project','lead')),
  stopped_at TEXT NOT NULL,
  PRIMARY KEY (project_id, scope)
);

-- A worker a person stopped (schema 31, moshpit/stops.py): `work` is its task, or its agent when it has none.
CREATE TABLE IF NOT EXISTS stop_work (
  project_id TEXT NOT NULL REFERENCES project(id),
  work TEXT NOT NULL,
  stopped_at TEXT NOT NULL,
  PRIMARY KEY (project_id, work)
);

-- Tasks a person started work on during a Kill the amps (schema 31, moshpit/stops.py): the Kill no longer holds them.
CREATE TABLE IF NOT EXISTS stop_lift (
  project_id TEXT NOT NULL REFERENCES project(id),
  task_id TEXT NOT NULL,
  PRIMARY KEY (project_id, task_id)
);

-- Steps of the flow a stop or a pause refused (schema 31, moshpit/stops.py): run again when the hold lifts.
CREATE TABLE IF NOT EXISTS held_step (
  project_id TEXT NOT NULL REFERENCES project(id),
  step TEXT NOT NULL,
  args TEXT NOT NULL,
  held_at TEXT NOT NULL,
  PRIMARY KEY (project_id, step, args)
);

-- Why a task was sent back to its builder (schema 31): every builder start reads it, so a start that a stop or a
-- pause dropped does not take the note with it. Gone when the task moves on to review or done.
CREATE TABLE IF NOT EXISTS builder_note (
  project_id TEXT NOT NULL REFERENCES project(id),
  task_id TEXT NOT NULL,
  note TEXT NOT NULL,
  PRIMARY KEY (project_id, task_id)
);

-- acceptance scenarios per roadmap item (schema 13, waived and exempt: 14).
CREATE TABLE IF NOT EXISTS scenario_set (
  project_id TEXT NOT NULL REFERENCES project(id),
  item_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('writing','review','approved','skipped','waived')),
  scenarios TEXT NOT NULL DEFAULT '[]',
  uncovered TEXT NOT NULL DEFAULT '[]',
  no_criteria INTEGER NOT NULL DEFAULT 0,
  note TEXT,
  path TEXT,
  approval_id TEXT,
  test_task_id TEXT,
  exempt TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (project_id, item_id)
);

-- A wanted change of scenarios of an earlier item (schema 49, flow/scenario_change.py).
CREATE TABLE IF NOT EXISTS scenario_change (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  code_task TEXT NOT NULL,
  item_id TEXT NOT NULL,
  scenarios TEXT NOT NULL,
  reason TEXT NOT NULL,
  source TEXT,
  quote TEXT,
  question TEXT,  -- the question, or the section of the brief, the quote answers
  said TEXT,  -- the person's whole words there
  decider TEXT,
  test_task TEXT,  -- the task that writes its new tests
  handed INTEGER,  -- the last audit row when the test task got it: only a later review counts
  failed_before INTEGER NOT NULL DEFAULT 0,  -- failed test runs of the code task when it was ordered
  status TEXT NOT NULL CHECK (status IN ('proposed','approved','rejected','withdrawn','merged')),
  approval_id TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

-- Operator command store (schema 29). Only the operator writes it (commands.py); agent text from the repo becomes a
-- command_proposal and is never run. Names: setup, test, acceptance, mobile_start, eval:<role>.
CREATE TABLE IF NOT EXISTS project_command (
  project_id TEXT NOT NULL REFERENCES project(id),
  name TEXT NOT NULL,
  argv TEXT NOT NULL,  -- JSON list of strings, run without a shell
  set_by TEXT NOT NULL,
  set_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, name)
);

CREATE TABLE IF NOT EXISTS command_proposal (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL REFERENCES project(id),
  name TEXT NOT NULL,
  text TEXT NOT NULL,  -- the command line as written in the repo
  argv TEXT,  -- JSON list from the line; NULL when the line has shell syntax (adopt stores ["sh","-c",text])
  sha256 TEXT NOT NULL,  -- of text, UTF-8, as written
  source_file TEXT,
  source_commit TEXT,
  reason TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','adopted','superseded')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS command_proposal_one_pending ON command_proposal (project_id, name) WHERE state = 'pending';

-- The commands the repository offers, as the last sync read them (schema 32), replaced by each sync. It says which
-- commands the operator still has to accept and which accepted ones the repository dropped. Nothing runs from it.
CREATE TABLE IF NOT EXISTS repo_command (
  project_id TEXT NOT NULL REFERENCES project(id),
  name TEXT NOT NULL,
  text TEXT NOT NULL,
  source_file TEXT,
  source_commit TEXT,
  code TEXT,  -- set when the text cannot be a command, with the reason
  reason TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, name)
);

-- Operator policy settings sandbox_hosts and seat_owner (schema 29, used since 33), written only by commands.py: the
-- operator accepts a proposal. The upgrade to 33 may keep a narrower list of hosts in force (set_by "migration").
CREATE TABLE IF NOT EXISTS project_setting (
  project_id TEXT NOT NULL REFERENCES project(id),
  key TEXT NOT NULL,
  value TEXT NOT NULL,  -- JSON
  set_by TEXT NOT NULL,
  set_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, key)
);

-- Team findings (schema 35): facts a builder reported for later builders. Agent text: data, never a rule.
-- base_commit is the merge commit, NULL until the task merges. Rows are never deleted.
CREATE TABLE IF NOT EXISTS team_finding (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  fact TEXT NOT NULL,
  checked TEXT NOT NULL,
  files TEXT NOT NULL,  -- JSON list of repo-relative files
  created_at TEXT NOT NULL,
  base_commit TEXT,
  state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active','dropped','merged','replaced')),
  state_by TEXT,
  state_reason TEXT,
  merged_into TEXT,
  PRIMARY KEY (project_id, id)
);

-- Time statistics (schema 37): how each ended run split its time, as whole seconds since 1970. Only times and kinds.
CREATE TABLE IF NOT EXISTS run_time (
  project_id TEXT NOT NULL REFERENCES project(id),
  run_id TEXT NOT NULL,
  started INTEGER NOT NULL,
  ended INTEGER NOT NULL,
  kind TEXT NOT NULL,
  PRIMARY KEY (project_id, run_id, started)
);

-- Reviews of the crew (schema 41). numbers, report and evidence are JSON snapshots, so an old review stays readable.
-- since and until are seconds since 1970; no since: everything. report: the writer's checked report without its
-- proposals, which are rows below. evidence: the cleaned excerpts the writer saw, and the agents it could name.
CREATE TABLE IF NOT EXISTS appraisal (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  uid TEXT NOT NULL UNIQUE,
  subject TEXT NOT NULL,  -- 'crew' or an agent id
  period TEXT NOT NULL,
  since INTEGER,
  until INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('running','done','too_few','failed')),
  run_id TEXT,  -- NULL: no run started
  started_by TEXT NOT NULL,
  numbers TEXT NOT NULL,
  report TEXT,
  evidence TEXT NOT NULL,
  created_at TEXT NOT NULL,
  ended_at TEXT,
  PRIMARY KEY (project_id, id)
);

CREATE TABLE IF NOT EXISTS appraisal_proposal (
  project_id TEXT NOT NULL REFERENCES project(id),
  appraisal_id TEXT NOT NULL,
  section TEXT NOT NULL CHECK (section IN ('problems','great')),
  item INTEGER NOT NULL,  -- its place in that list of the report
  agent TEXT NOT NULL,  -- whom the change is for
  kind TEXT NOT NULL,
  text TEXT,  -- the lines to add, or the model
  line TEXT,  -- the line of the present text that `text` replaces; not used yet
  reason TEXT NOT NULL,
  target TEXT,  -- the number the change is to move, and its value at the review
  target_value REAL,
  state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','accepted','rejected')),
  approval_id TEXT,
  decided_by TEXT,
  applied_at TEXT,
  PRIMARY KEY (project_id, appraisal_id, section, item)
);

-- The chat between the person and the lead (schema 42, flow/lead_chat.py). Not tied to a run. Only a message of
-- the person has a delivery state; reply_to is the message an answer belongs to.
CREATE TABLE IF NOT EXISTS chat_message (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id),
  who TEXT NOT NULL CHECK (who IN ('person','lead')),
  text TEXT NOT NULL,
  created_at TEXT NOT NULL,
  reply_to TEXT REFERENCES chat_message(id),
  state TEXT CHECK (state IN ('saved','with_lead','answered')),
  run_id TEXT,  -- the lead run that has it (schema 44)
  asks INTEGER NOT NULL DEFAULT 0,  -- turns of that run that ended with it and no answer
  numbers TEXT  -- under an answer of the lead: the state moshpit counted then, as JSON
);
CREATE INDEX IF NOT EXISTS chat_message_project ON chat_message (project_id);

-- Time statistics (schema 43): when the server did not run although it was started (the computer slept).
CREATE TABLE IF NOT EXISTS server_gap (
  started TEXT NOT NULL,
  ended TEXT NOT NULL
);

-- The person's feedback notes (schema 46). Deleting keeps the row; taken_* say which planner start got the words.
CREATE TABLE IF NOT EXISTS feedback_note (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id),
  text TEXT NOT NULL,
  page TEXT NOT NULL,  -- the UI path the note was written on
  author TEXT NOT NULL,
  created_at TEXT NOT NULL,
  taken_at TEXT,
  taken_run TEXT,
  deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS feedback_note_project ON feedback_note (project_id);

-- Phone sign-in (schema 48, phones.py). Times are seconds since 1970. No secret is here, only its SHA-256.
-- phone_code and phone_address have at most one row. The row of a phone that ended is deleted.
CREATE TABLE IF NOT EXISTS phone_code (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  code_hash TEXT NOT NULL,
  ends_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS phone (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  cookie_hash TEXT NOT NULL UNIQUE,
  key_hash TEXT NOT NULL,
  signed_in_at INTEGER NOT NULL,
  last_used_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS phone_address (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  origin TEXT NOT NULL
);

-- An existing project that is looked at before a yes (schema 50, attach_routes.py). It is not a project yet: no other
-- table and no run knows it, so nothing writes into its folder.
CREATE TABLE IF NOT EXISTS attach (
  id TEXT PRIMARY KEY,  -- the id the project gets
  name TEXT NOT NULL,
  repo_path TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL CHECK (state IN ('looking','reading','to_sign','signed','skipped')),
  branch TEXT NOT NULL,  -- the main branch a yes commits on
  commit_sha TEXT NOT NULL,
  project_type TEXT,  -- a JSON list, the person's choice; with max_agents and share, for .moshpit/ at the yes
  max_agents INTEGER,
  share REAL,
  note TEXT,  -- what the person wrote while waiting
  fetched_at TEXT,
  fetch_problem TEXT,
  created_at TEXT NOT NULL
);

-- The test run of an attached project on main, before its first task (schema 52, flow/first_tests.py). One per
-- project: a new run replaces it.
CREATE TABLE IF NOT EXISTS first_test_run (
  project_id TEXT PRIMARY KEY REFERENCES project(id),
  commit_sha TEXT NOT NULL,  -- the one commit of main that was tested
  command TEXT NOT NULL,  -- the accepted test command that ran, and the accepted setup command before it
  setup TEXT,
  outcome TEXT NOT NULL CHECK (outcome IN ('green','red','not_run')),
  reason TEXT,  -- why it did not run
  runner TEXT,  -- pytest, unittest, jest or vitest when the names of the red tests could be read
  red_tests TEXT,  -- a JSON list of names; NULL when they could not be read
  log_tail TEXT NOT NULL,
  ran_at TEXT NOT NULL
);

-- The lines of "What's built" (schema 53, built_store.py). Append-only: a correction is a new row whose corrects
-- names the line it replaces in the view; the named row stays. Ids are L-1, L-2, ... per project.
CREATE TABLE IF NOT EXISTS built_line (
  project_id TEXT NOT NULL REFERENCES project(id),
  id TEXT NOT NULL,
  area TEXT NOT NULL,
  text TEXT NOT NULL,
  author TEXT NOT NULL CHECK (author IN ('reader','person')),
  commit_sha TEXT NOT NULL,
  corrects TEXT,  -- the line this one replaces in the view; NULL when it corrects nothing
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, id)
);

-- How far "What's built" follows main (schema 56, flow/built_update.py). One row per project, made by the first look
-- after the signature. `to_sha`, `areas` and `run_id` are of the last run.
CREATE TABLE IF NOT EXISTS built_update (
  project_id TEXT PRIMARY KEY REFERENCES project(id),
  commit_sha TEXT NOT NULL,  -- the commit the page matches
  state TEXT NOT NULL CHECK (state IN ('idle','running','too_large','stopped')),
  to_sha TEXT,
  areas TEXT,  -- a JSON list of the names of the areas the run may write
  run_id TEXT,
  failures INTEGER NOT NULL DEFAULT 0
);

-- What an update after a merge would say in place of a person's line (schema 57, built_store.py). The line stays as
-- it is until a person decides. A decided row stays: a text a person declined is not offered for that line again.
CREATE TABLE IF NOT EXISTS built_offer (
  id INTEGER PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id),
  line_id TEXT NOT NULL,  -- the person's line in built_line
  text TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('open','replaced','taken','kept')),
  created_at TEXT NOT NULL
);

-- A merge held until the task `waits_for` has merged.
CREATE TABLE IF NOT EXISTS merge_hold (
  project_id TEXT NOT NULL REFERENCES project(id),
  task_id TEXT NOT NULL,
  waits_for TEXT NOT NULL,
  gate_id TEXT NOT NULL,
  by TEXT NOT NULL,
  note TEXT,
  told INTEGER NOT NULL DEFAULT 0,  -- the lead was told that `waits_for` is stuck
  created_at TEXT NOT NULL,
  PRIMARY KEY (project_id, task_id)
);

-- The first reading of a project (schema 55, flow/reading.py): one reading, its areas, and every run that read one.
-- An area numbered below 0 is the run that joins or checks the page.
CREATE TABLE IF NOT EXISTS reading (
  project_id TEXT PRIMARY KEY REFERENCES project(id),
  commit_sha TEXT NOT NULL,
  limit_usd_micro INTEGER NOT NULL,  -- at this cost no new run starts
  state TEXT NOT NULL CHECK (state IN ('running','stopped','done')),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reading_area (
  project_id TEXT NOT NULL REFERENCES project(id),
  n INTEGER NOT NULL,
  name TEXT NOT NULL,
  files TEXT NOT NULL,  -- a JSON list of the area's files that are in the copy
  state TEXT NOT NULL CHECK (state IN ('waiting','reading','read','failed','not_read')),
  run_id TEXT,  -- the run that reads or read it
  summary TEXT,
  opened INTEGER NOT NULL DEFAULT 0,  -- files of the area that the run read, from its tool calls
  PRIMARY KEY (project_id, n)
);
CREATE TABLE IF NOT EXISTS reading_run (
  project_id TEXT NOT NULL REFERENCES project(id),
  run_id TEXT NOT NULL,
  n INTEGER NOT NULL,
  PRIMARY KEY (project_id, run_id)
);

-- Red tests a person accepted (schema 58, flow/known_red.py): a check passes with them. The list only gets shorter.
CREATE TABLE IF NOT EXISTS red_accept (
  project_id TEXT PRIMARY KEY REFERENCES project(id),
  command TEXT NOT NULL,  -- the test and setup command of the run the list came from: it holds for these only
  setup TEXT,
  names TEXT NOT NULL,  -- a JSON list
  accepted_by TEXT NOT NULL,
  accepted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS red_seen (
  project_id TEXT NOT NULL REFERENCES project(id),
  ref TEXT NOT NULL,  -- a test_result uid, or "merge:<task id>" for the latest merge check of a task
  names TEXT NOT NULL,  -- a JSON list
  PRIMARY KEY (project_id, ref)
);

-- The project's own rules (schema 60, flow/project_rules.py): instruction files a person ticked. body is the
-- accepted text; sha is the git blob it was read from.
CREATE TABLE IF NOT EXISTS project_rule (
  project_id TEXT NOT NULL REFERENCES project(id),
  path TEXT NOT NULL,
  sha TEXT NOT NULL,
  body TEXT NOT NULL,
  accepted_by TEXT NOT NULL,
  accepted_at TEXT NOT NULL,
  PRIMARY KEY (project_id, path)
);

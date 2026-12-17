-- Additive D1 migration 0003: Canonical AgentTaskBroker store (Gemini Connector D1 only)
-- Preserves existing tasks, outputs, owner_queue, gateway_calls, gateway_bridge_state.

CREATE TABLE IF NOT EXISTS agent_tasks (
  task_id TEXT PRIMARY KEY,
  idempotency_key TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  correlation_id TEXT NOT NULL,
  root_task_id TEXT NOT NULL,
  parent_task_id TEXT,
  hop_count INTEGER NOT NULL CHECK (hop_count >= 0),
  max_hops INTEGER NOT NULL CHECK (max_hops >= 1 AND max_hops <= 8),
  revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
  source_agent TEXT NOT NULL CHECK (source_agent IN ('chatgpt', 'gemini', 'owner', 'system')),
  target_agent TEXT NOT NULL CHECK (target_agent IN ('chatgpt', 'gemini', 'owner', 'system')),
  authenticated_principal_json TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN (
    'queued', 'dispatching', 'waiting_for_agent', 'claimed', 'running',
    'awaiting_result', 'completed', 'failed', 'cancelled', 'stalled', 'dispatch_uncertain'
  )),
  instructions TEXT NOT NULL,
  context_json TEXT NOT NULL,
  lease_token TEXT,
  lease_owner_agent TEXT,
  lease_owner_principal TEXT,
  lease_acquired_at INTEGER,
  lease_expires_at INTEGER,
  heartbeat_at INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1 AND max_attempts <= 10),
  dispatch_id TEXT,
  dispatch_receipt_json TEXT,
  dispatch_deadline_at INTEGER,
  claim_deadline_at INTEGER,
  result_idempotency_key TEXT,
  result_sha256 TEXT,
  result_envelope_json TEXT,
  error_envelope_json TEXT,
  cleanup_state TEXT NOT NULL DEFAULT 'none' CHECK (cleanup_state IN ('none', 'pending', 'completed', 'failed')),
  cleanup_receipts_json TEXT NOT NULL DEFAULT '[]',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(task_id, result_idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_agent_tasks_target_state
  ON agent_tasks(target_agent, state, lease_expires_at, updated_at);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_root_hop
  ON agent_tasks(root_task_id, hop_count);

CREATE TABLE IF NOT EXISTS agent_task_events (
  event_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  actor_principal TEXT,
  from_state TEXT,
  to_state TEXT NOT NULL,
  detail_json TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  FOREIGN KEY (task_id) REFERENCES agent_tasks(task_id)
);

CREATE INDEX IF NOT EXISTS idx_agent_task_events_task
  ON agent_task_events(task_id, created_at);

CREATE TABLE IF NOT EXISTS agent_wake_events (
  wake_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  target_agent TEXT NOT NULL CHECK (target_agent IN ('chatgpt', 'gemini', 'owner', 'system')),
  event_type TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'dispatched', 'acked', 'cancelled')),
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(task_id, event_type),
  FOREIGN KEY (task_id) REFERENCES agent_tasks(task_id)
);

CREATE INDEX IF NOT EXISTS idx_agent_wake_events_pending
  ON agent_wake_events(target_agent, status, created_at);

CREATE TABLE IF NOT EXISTS agent_task_artifacts (
  artifact_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  direction TEXT NOT NULL CHECK (direction IN ('input', 'output')),
  path TEXT NOT NULL COLLATE NOCASE,
  sha256 TEXT NOT NULL,
  size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
  media_type TEXT,
  created_at INTEGER NOT NULL,
  UNIQUE(task_id, direction, path),
  FOREIGN KEY (task_id) REFERENCES agent_tasks(task_id)
);

CREATE TABLE IF NOT EXISTS agent_task_cleanups (
  cleanup_id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  target_agent TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'completed', 'failed')),
  receipt_json TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  FOREIGN KEY (task_id) REFERENCES agent_tasks(task_id)
);

CREATE INDEX IF NOT EXISTS idx_agent_task_cleanups_pending
  ON agent_task_cleanups(target_agent, status, created_at);

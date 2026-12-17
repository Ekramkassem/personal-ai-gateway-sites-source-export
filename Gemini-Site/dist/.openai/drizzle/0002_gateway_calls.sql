CREATE TABLE IF NOT EXISTS gateway_calls (
  call_id TEXT PRIMARY KEY,
  queue_hash TEXT NOT NULL,
  request_id TEXT NOT NULL,
  operation TEXT NOT NULL,
  mutating INTEGER NOT NULL CHECK (mutating IN (0,1)),
  args_json TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('queued','leased','completed','cancelled','expired','unknown')),
  result_json TEXT,
  lease TEXT,
  lease_until INTEGER,
  expires INTEGER NOT NULL,
  created INTEGER NOT NULL,
  updated INTEGER NOT NULL,
  UNIQUE(queue_hash, request_id)
);
CREATE INDEX IF NOT EXISTS gateway_calls_dispatch
  ON gateway_calls(queue_hash, status, lease_until, created);
CREATE TABLE IF NOT EXISTS gateway_bridge_state (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  last_seen INTEGER NOT NULL
);

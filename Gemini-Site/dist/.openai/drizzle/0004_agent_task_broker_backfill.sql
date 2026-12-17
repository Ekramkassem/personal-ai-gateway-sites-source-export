-- Additive D1 migration 0004: backfill principal identity and add CAS mutation tokens.
-- This migration fails closed before altering agent_tasks if existing rows contain
-- malformed principals or duplicate (principal_id, idempotency_key) pairs.
-- Drizzle's migration journal ensures this one-shot ALTER TABLE migration runs once.

CREATE TABLE IF NOT EXISTS _agent_task_broker_migration_guard (
  ok INTEGER NOT NULL CHECK (ok = 1)
);

-- Preflight 1: every existing row must contain a valid, non-empty principal_id.
INSERT INTO _agent_task_broker_migration_guard(ok)
SELECT CASE WHEN EXISTS (
  SELECT 1
  FROM agent_tasks
  WHERE json_valid(authenticated_principal_json) = 0
     OR typeof(json_extract(authenticated_principal_json, '$.principal_id')) != 'text'
     OR length(trim(json_extract(authenticated_principal_json, '$.principal_id'))) = 0
) THEN 0 ELSE 1 END;

DELETE FROM _agent_task_broker_migration_guard;

-- Preflight 2: principal-scoped idempotency keys must be unique before indexing.
INSERT INTO _agent_task_broker_migration_guard(ok)
SELECT CASE WHEN EXISTS (
  SELECT 1
  FROM agent_tasks
  GROUP BY trim(json_extract(authenticated_principal_json, '$.principal_id')), idempotency_key
  HAVING COUNT(*) > 1
) THEN 0 ELSE 1 END;

DELETE FROM _agent_task_broker_migration_guard;

ALTER TABLE agent_tasks ADD COLUMN authenticated_principal_id TEXT;
ALTER TABLE agent_tasks ADD COLUMN last_mutation_token TEXT;

UPDATE agent_tasks
SET authenticated_principal_id = trim(json_extract(authenticated_principal_json, '$.principal_id'))
WHERE authenticated_principal_id IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_tasks_principal_idempotency
  ON agent_tasks(authenticated_principal_id, idempotency_key);

-- SQLite cannot add NOT NULL to an existing column without rebuilding the table.
-- These triggers enforce the same invariant for all future inserts/updates.
CREATE TRIGGER IF NOT EXISTS trg_agent_tasks_principal_required_insert
BEFORE INSERT ON agent_tasks
WHEN NEW.authenticated_principal_id IS NULL OR length(trim(NEW.authenticated_principal_id)) = 0
BEGIN
  SELECT RAISE(ABORT, 'authenticated_principal_id required');
END;

CREATE TRIGGER IF NOT EXISTS trg_agent_tasks_principal_required_update
BEFORE UPDATE OF authenticated_principal_id ON agent_tasks
WHEN NEW.authenticated_principal_id IS NULL OR length(trim(NEW.authenticated_principal_id)) = 0
BEGIN
  SELECT RAISE(ABORT, 'authenticated_principal_id required');
END;

DROP TABLE _agent_task_broker_migration_guard;

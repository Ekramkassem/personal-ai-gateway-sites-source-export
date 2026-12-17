import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';

const MIGRATION_0003 = fs.readFileSync(
  path.join(import.meta.dirname, '0003_agent_task_broker.sql'),
  'utf8'
);
const MIGRATION_0004 = fs.readFileSync(
  path.join(import.meta.dirname, '0004_agent_task_broker_backfill.sql'),
  'utf8'
);

const LEGACY_AGENT_TASKS_DDL = `
CREATE TABLE agent_tasks (
  task_id TEXT PRIMARY KEY,
  idempotency_key TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,
  correlation_id TEXT NOT NULL,
  root_task_id TEXT NOT NULL,
  parent_task_id TEXT,
  hop_count INTEGER NOT NULL,
  max_hops INTEGER NOT NULL,
  source_agent TEXT NOT NULL,
  target_agent TEXT NOT NULL,
  authenticated_principal_json TEXT NOT NULL,
  state TEXT NOT NULL,
  instructions TEXT NOT NULL,
  context_json TEXT NOT NULL,
  lease_expires_at INTEGER,
  revision INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
`;

const PREFLIGHT_MISSING_PRINCIPAL_SQL = `
SELECT task_id FROM agent_tasks
WHERE json_valid(authenticated_principal_json) = 0
   OR typeof(json_extract(authenticated_principal_json, '$.principal_id')) != 'text'
   OR length(trim(json_extract(authenticated_principal_json, '$.principal_id'))) = 0;
`;

test('Migration 0003 -> 0004: sequential execution on fresh DB creates schema, columns, and unique index', () => {
  const db = new DatabaseSync(':memory:');
  db.exec(MIGRATION_0003);
  db.exec(MIGRATION_0004);
  const cols = db.prepare(`PRAGMA table_info(agent_tasks)`).all().map((c) => c.name);
  assert.ok(cols.includes('authenticated_principal_id'));
  assert.ok(cols.includes('last_mutation_token'));
  const idxs = db.prepare(`PRAGMA index_list(agent_tasks)`).all().map((i) => i.name);
  assert.ok(idxs.includes('idx_agent_tasks_principal_idempotency'));
});

test('Migration 0003 -> 0004: sequential execution on legacy DB backfills authenticated_principal_id', () => {
  const db = new DatabaseSync(':memory:');
  db.exec(LEGACY_AGENT_TASKS_DDL);
  db.prepare(
    `INSERT INTO agent_tasks (
      task_id, idempotency_key, request_sha256, correlation_id, root_task_id,
      hop_count, max_hops, source_agent, target_agent, authenticated_principal_json,
      state, instructions, context_json, created_at, updated_at
    ) VALUES (?, ?, ?, ?, ?, 0, 8, 'chatgpt', 'gemini', ?, 'queued', 'Run', '{}', 1, 1)`
  ).run('t1', 'k1', 'sha1', 'c1', 't1', JSON.stringify({ principal_id: 'p:chatgpt:1', agent_id: 'chatgpt', role: 'peer', auth_method: 'mcp_oauth' }));

  const badRows = db.prepare(PREFLIGHT_MISSING_PRINCIPAL_SQL).all();
  assert.equal(badRows.length, 0);

  db.exec(MIGRATION_0003);
  db.exec(MIGRATION_0004);
  const row = db.prepare('SELECT authenticated_principal_id, last_mutation_token FROM agent_tasks WHERE task_id = ?').get('t1');
  assert.equal(row.authenticated_principal_id, 'p:chatgpt:1');
  assert.equal(row.last_mutation_token, null);
});

test('Migration 0004: one-shot ALTER TABLE requires migration ledger (raw re-run fails with duplicate column)', () => {
  const db = new DatabaseSync(':memory:');
  db.exec(MIGRATION_0003);
  db.exec(MIGRATION_0004);
  assert.throws(() => db.exec(MIGRATION_0004), /duplicate column name/);
});

test('Migration 0004: malformed principal fails closed before adding broker columns', () => {
  const db = new DatabaseSync(':memory:');
  db.exec(LEGACY_AGENT_TASKS_DDL);
  db.prepare(
    `INSERT INTO agent_tasks (
      task_id, idempotency_key, request_sha256, correlation_id, root_task_id,
      hop_count, max_hops, source_agent, target_agent, authenticated_principal_json,
      state, instructions, context_json, created_at, updated_at
    ) VALUES (?, ?, ?, ?, ?, 0, 8, 'chatgpt', 'gemini', ?, 'queued', 'Run', '{}', 1, 1)`
  ).run('t-bad', 'k-bad', 'sha1', 'c1', 't-bad', '{not-json');

  assert.throws(() => db.exec(MIGRATION_0004), /CHECK constraint failed/);
  const cols = db.prepare('PRAGMA table_info(agent_tasks)').all().map((c) => c.name);
  assert.equal(cols.includes('authenticated_principal_id'), false);
  assert.equal(db.prepare('SELECT COUNT(*) AS cnt FROM agent_tasks').get().cnt, 1);
});

test('Migration 0004: duplicate principal-scoped idempotency keys fail before schema mutation', () => {
  const db = new DatabaseSync(':memory:');
  db.exec(LEGACY_AGENT_TASKS_DDL);
  const prin = JSON.stringify({ principal_id: 'p:dup:1', agent_id: 'chatgpt', role: 'peer', auth_method: 'mcp_oauth' });
  for (const id of ['t-dup-1', 't-dup-2']) {
    db.prepare(
      `INSERT INTO agent_tasks (
        task_id, idempotency_key, request_sha256, correlation_id, root_task_id,
        hop_count, max_hops, source_agent, target_agent, authenticated_principal_json,
        state, instructions, context_json, created_at, updated_at
      ) VALUES (?, 'same-key', 'sha', 'c1', ?, 0, 8, 'chatgpt', 'gemini', ?, 'queued', 'Run', '{}', 1, 1)`
    ).run(id, id, prin);
  }

  assert.throws(() => db.exec(MIGRATION_0004), /CHECK constraint failed/);
  const cols = db.prepare('PRAGMA table_info(agent_tasks)').all().map((c) => c.name);
  assert.equal(cols.includes('authenticated_principal_id'), false);
  const count = db.prepare('SELECT COUNT(*) AS cnt FROM agent_tasks').get();
  assert.equal(count.cnt, 2);
});

test('Migration 0004: principal identity triggers reject null or empty values after backfill', () => {
  const db = new DatabaseSync(':memory:');
  db.exec(MIGRATION_0003);
  db.exec(MIGRATION_0004);
  assert.throws(
    () => db.prepare(`INSERT INTO agent_tasks (
      task_id, idempotency_key, request_sha256, correlation_id, root_task_id,
      hop_count, max_hops, source_agent, target_agent, authenticated_principal_json,
      state, instructions, context_json, created_at, updated_at
    ) VALUES ('t-no-principal', 'k-no-principal', 'sha', 'c', 't-no-principal',
      0, 4, 'chatgpt', 'gemini', '{}', 'queued', 'Run', '{}', 1, 1)`).run(),
    /authenticated_principal_id required/
  );
});

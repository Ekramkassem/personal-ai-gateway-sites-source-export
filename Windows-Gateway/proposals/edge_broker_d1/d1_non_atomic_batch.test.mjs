import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { EdgeBroker } from './edge_broker.mjs';

const MIGRATION_SQL = [
  fs.readFileSync(path.join(import.meta.dirname, '0003_agent_task_broker.sql'), 'utf8'),
  fs.readFileSync(path.join(import.meta.dirname, '0004_agent_task_broker_backfill.sql'), 'utf8'),
].join('\n');

class NonAtomicD1BatchBinding {
  constructor() {
    this.raw = new DatabaseSync(':memory:');
    this.raw.exec(MIGRATION_SQL);
    this.beforeBatch = null;
  }
  prepare(sql) {
    const stmt = this.raw.prepare(sql);
    let bound = [];
    const wrapper = {
      bind(...args) { bound = args; return wrapper; },
      async first() { return stmt.get(...bound) ?? null; },
      async all() { return { results: stmt.all(...bound) }; },
      async run() {
        const info = stmt.run(...bound);
        return { meta: { changes: info.changes } };
      },
      _exec() {
        const info = stmt.run(...bound);
        return { meta: { changes: info.changes } };
      },
    };
    return wrapper;
  }
  async batch(statements) {
    // Cloudflare D1 executes the batch in order; a conditional UPDATE affecting
    // zero rows does not make later statements magically transactional.
    if (this.beforeBatch) {
      const hook = this.beforeBatch;
      this.beforeBatch = null;
      await hook();
    }
    return statements.map((statement) => statement._exec());
  }
}

const CHATGPT = { principal_id: 'principal:chatgpt:race', agent_id: 'chatgpt', role: 'peer', auth_method: 'mcp_oauth' };
const GEMINI = { principal_id: 'principal:gemini:race', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };

function makeBroker() {
  let now = 1_800_000_000_000;
  const db = new NonAtomicD1BatchBinding();
  const broker = new EdgeBroker(db, { now: () => now });
  return { db, broker };
}

test('D1 non-atomic batch: stale cancel CAS creates no event, wake cancellation, or cleanup row', async () => {
  const { db, broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, {
    idempotency_key: 'd1-nonatomic:cancel:1',
    target_agent: 'gemini',
    instructions: 'Race a cancellation update.',
  });

  db.beforeBatch = async () => {
    db.raw.prepare('UPDATE agent_tasks SET revision = revision + 1 WHERE task_id = ?').run(task.task_id);
  };

  await assert.rejects(
    () => broker.cancelTask(CHATGPT, task.task_id, 'CAS race'),
    (err) => err.code === 'STALE_REVISION'
  );

  const row = db.raw.prepare('SELECT state FROM agent_tasks WHERE task_id = ?').get(task.task_id);
  const events = db.raw.prepare("SELECT COUNT(*) AS cnt FROM agent_task_events WHERE task_id = ? AND event_type = 'task.cancelled'").get(task.task_id);
  const cleanups = db.raw.prepare('SELECT COUNT(*) AS cnt FROM agent_task_cleanups WHERE task_id = ?').get(task.task_id);
  const wakeEvents = db.raw.prepare("SELECT COUNT(*) AS cnt FROM agent_wake_events WHERE task_id = ? AND status = 'cancelled'").get(task.task_id);
  assert.equal(row.state, 'queued');
  assert.equal(events.cnt, 0);
  assert.equal(cleanups.cnt, 0);
  assert.equal(wakeEvents.cnt, 0);
});

test('D1 non-atomic batch: stale submitResult CAS creates no completed event or artifacts', async () => {
  const { db, broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, {
    idempotency_key: 'd1-nonatomic:submit:1',
    target_agent: 'gemini',
    instructions: 'Race a result submission.',
  });
  const dispatching = await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, {
    dispatch_id: dispatching.dispatch_id,
    outcome: 'ack',
  });
  const claimed = await broker.claimTask(GEMINI, task.task_id);

  db.beforeBatch = async () => {
    db.raw.prepare('UPDATE agent_tasks SET revision = revision + 1 WHERE task_id = ?').run(task.task_id);
  };

  await assert.rejects(
    () => broker.submitResult(GEMINI, task.task_id, {
      lease_token: claimed.lease_token,
      result_idempotency_key: 'd1-nonatomic:result:1',
      summary: 'This must not commit.',
      payload: { ok: true },
      artifacts: [{ path: 'result.txt', sha256: 'a'.repeat(64), size_bytes: 1, media_type: 'text/plain' }],
    }),
    (err) => err.code === 'STALE_REVISION'
  );

  const row = db.raw.prepare('SELECT state, result_envelope_json FROM agent_tasks WHERE task_id = ?').get(task.task_id);
  const events = db.raw.prepare("SELECT COUNT(*) AS cnt FROM agent_task_events WHERE task_id = ? AND event_type = 'task.completed'").get(task.task_id);
  const artifacts = db.raw.prepare('SELECT COUNT(*) AS cnt FROM agent_task_artifacts WHERE task_id = ? AND direction = ?').get(task.task_id, 'output');
  assert.equal(row.state, 'claimed');
  assert.equal(row.result_envelope_json, null);
  assert.equal(events.cnt, 0);
  assert.equal(artifacts.cnt, 0);
});

test('D1 non-atomic batch: stale cleanup receipt CAS leaves cleanup row pending', async () => {
  const { db, broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, {
    idempotency_key: 'd1-nonatomic:cleanup:1',
    target_agent: 'gemini',
    instructions: 'Race a cleanup receipt.',
  });
  await broker.cancelTask(CHATGPT, task.task_id, 'Prepare cleanup outbox');
  const cleanup = db.raw.prepare('SELECT cleanup_id FROM agent_task_cleanups WHERE task_id = ?').get(task.task_id);

  db.beforeBatch = async () => {
    db.raw.prepare('UPDATE agent_tasks SET revision = revision + 1 WHERE task_id = ?').run(task.task_id);
  };

  await assert.rejects(
    () => broker.recordCleanupReceipt(GEMINI, task.task_id, {
      cleanup_id: cleanup.cleanup_id,
      status: 'completed',
      details: { cleaned: true },
    }),
    (err) => err.code === 'STALE_REVISION'
  );

  const taskRow = db.raw.prepare('SELECT cleanup_state, cleanup_receipts_json FROM agent_tasks WHERE task_id = ?').get(task.task_id);
  const cleanupRow = db.raw.prepare('SELECT status FROM agent_task_cleanups WHERE cleanup_id = ?').get(cleanup.cleanup_id);
  assert.equal(taskRow.cleanup_state, 'pending');
  assert.deepEqual(JSON.parse(taskRow.cleanup_receipts_json), []);
  assert.equal(cleanupRow.status, 'pending');
});

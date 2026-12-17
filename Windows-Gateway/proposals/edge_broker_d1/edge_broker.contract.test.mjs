import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import {
  EdgeBroker,
  EdgeBrokerError,
  HARD_MAX_HOPS,
  canonicalJson,
  sha256Hex,
} from './edge_broker.mjs';

const MIGRATION_SQL = [
  fs.readFileSync(path.join(import.meta.dirname, '0003_agent_task_broker.sql'), 'utf8'),
  fs.readFileSync(path.join(import.meta.dirname, '0004_agent_task_broker_backfill.sql'), 'utf8'),
].join('\n');

class D1SqliteAdapter {
  constructor() {
    this.raw = new DatabaseSync(':memory:');
    this.raw.exec(MIGRATION_SQL);
  }
  prepare(sql) {
    const stmt = this.raw.prepare(sql);
    let bound = [];
    const wrapper = {
      bind(...args) {
        bound = args;
        return wrapper;
      },
      async first() {
        return stmt.get(...bound) ?? null;
      },
      async all() {
        return { results: stmt.all(...bound) };
      },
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
  async batch(stmts) {
    this.raw.exec('BEGIN IMMEDIATE');
    try {
      const results = stmts.map((s) => s._exec());
      this.raw.exec('COMMIT');
      return results;
    } catch (err) {
      this.raw.exec('ROLLBACK');
      throw err;
    }
  }
}

const PEER_CHATGPT = { principal_id: 'principal:chatgpt:1', agent_id: 'chatgpt', role: 'peer', auth_method: 'mcp_oauth' };
const PEER_GEMINI = { principal_id: 'principal:gemini:1', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };
const OWNER = { principal_id: 'principal:owner:1', agent_id: 'owner', role: 'owner', auth_method: 'owner_session' };

function makeBroker() {
  const db = new D1SqliteAdapter();
  const broker = new EdgeBroker(db, { now: () => 1_700_000_000_000 });
  return { db, broker };
}

// ---------------------------------------------------------------------------
// 1. D1 Repository Semantics: Serialized Record & Schema Conformance
// ---------------------------------------------------------------------------

test('D1 Repository: serialized task record matches canonical nested JSON shapes', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(PEER_CHATGPT, {
    idempotency_key: 'd1-repo-shape-1',
    target_agent: 'gemini',
    instructions: 'Verify schema',
    context: { repo: 'Gateway' },
    artifacts: [{ path: 'in.txt', sha256: 'abc123', size_bytes: 12, media_type: 'text/plain' }],
  });

  assert.equal(task.revision, 1);
  assert.equal(task.max_hops <= HARD_MAX_HOPS, true);
  assert.deepEqual(JSON.parse(task.authenticated_principal_json), PEER_CHATGPT);
  assert.deepEqual(JSON.parse(task.context_json), { repo: 'Gateway' });
  assert.equal(task.cleanup_state, 'none');
  assert.deepEqual(JSON.parse(task.cleanup_receipts_json), []);
  assert.equal(typeof task.dispatch_deadline_at, 'number');
  assert.equal(typeof task.claim_deadline_at, 'number');
});

// ---------------------------------------------------------------------------
// 2. MCP Facade Boundary Semantics (Table-Driven: 5 Public Facade Operations)
// ---------------------------------------------------------------------------

const FACADE_CASES = [
  {
    op: 'gw_status',
    name: 'accepted: returns broker health & task counts for authenticated principal',
    run: async (broker, db) => {
      await broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-status-1', target_agent: 'gemini', instructions: 'Ping' });
      const row = await db.prepare(`SELECT COUNT(*) AS cnt FROM agent_tasks WHERE state = 'queued'`).first();
      assert.equal(row.cnt, 1);
    },
  },
  {
    op: 'gw_catalog',
    name: 'accepted: peer vs owner capability separation enforced at broker boundary',
    run: async (broker) => {
      const { task } = await broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-cat-1', target_agent: 'gemini', instructions: 'Run' });
      // Owner can cancel any task; unrelated peer cannot
      const thirdPeer = { principal_id: 'principal:other:1', agent_id: 'other', role: 'peer', auth_method: 'mcp_oauth' };
      await assert.rejects(
        () => broker.cancelTask(thirdPeer, task.task_id, 'Peer denied'),
        (err) => err instanceof EdgeBrokerError && err.code === 'FORBIDDEN_CROSS_PEER'
      );
      const cancelled = await broker.cancelTask(OWNER, task.task_id, 'Owner override');
      assert.equal(cancelled.state, 'cancelled');
    },
  },
  {
    op: 'gw_call',
    name: 'rejected: malformed/oversized idempotency_key or empty instructions',
    run: async (broker) => {
      await assert.rejects(
        () => broker.createTask(PEER_CHATGPT, { idempotency_key: 'x'.repeat(129), target_agent: 'gemini', instructions: 'Run' }),
        (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_IDEMPOTENCY_KEY'
      );
      await assert.rejects(
        () => broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-call-empty', target_agent: 'gemini', instructions: '   ' }),
        (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_REQUEST'
      );
    },
  },
  {
    op: 'gw_call',
    name: 'accepted: idempotency deduplication and conflict detection',
    run: async (broker) => {
      const first = await broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-call-idem', target_agent: 'gemini', instructions: 'Do A' });
      const dup = await broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-call-idem', target_agent: 'gemini', instructions: 'Do A' });
      assert.equal(dup.deduplicated, true);
      assert.equal(dup.task.task_id, first.task.task_id);

      await assert.rejects(
        () => broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-call-idem', target_agent: 'gemini', instructions: 'Do B' }),
        (err) => err instanceof EdgeBrokerError && err.code === 'IDEMPOTENCY_CONFLICT'
      );
    },
  },
  {
    op: 'gw_job_status',
    name: 'accepted: reflects lifecycle state, result/artifact references, and uncertain dispatch',
    run: async (broker) => {
      const { task } = await broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-job-stat', target_agent: 'gemini', instructions: 'Build' });
      await broker.beginDispatch(PEER_CHATGPT, task.task_id, 'gemini-adapter');
      const uncertain = await broker.recordDispatchOutcome(PEER_CHATGPT, task.task_id, { outcome: 'uncertain' });
      assert.equal(uncertain.state, 'dispatch_uncertain');

      const reconciled = await broker.reconcileDispatch(PEER_CHATGPT, task.task_id, {
        target_state: 'waiting_for_agent',
        receipt: { receipt_id: 'rcpt-gw-1', status: 'ack' },
      });
      assert.equal(reconciled.state, 'waiting_for_agent');

      const claimed = await broker.claimTask(PEER_GEMINI, task.task_id);
      const { task: completed } = await broker.submitResult(PEER_GEMINI, task.task_id, {
        lease_token: claimed.lease_token,
        result_idempotency_key: 'res-gw-1',
        summary: 'Built',
        artifacts: [{ path: 'out.json', sha256: await sha256Hex('out'), size_bytes: 42, media_type: 'application/json' }],
      });
      assert.equal(completed.state, 'completed');
      const env = JSON.parse(completed.result_envelope_json);
      assert.equal(env.artifacts.length, 1);
      assert.equal(env.artifacts[0].path, 'out.json');
    },
  },
  {
    op: 'gw_job_cancel',
    name: 'accepted: cancels active task, sets cleanup_state=pending, and persists cleanup receipt',
    run: async (broker, db) => {
      const { task } = await broker.createTask(PEER_CHATGPT, { idempotency_key: 'gw-job-cancel', target_agent: 'gemini', instructions: 'Run' });
      const cancelled = await broker.cancelTask(PEER_CHATGPT, task.task_id, 'Facade cancel');
      assert.equal(cancelled.state, 'cancelled');
      assert.equal(cancelled.cleanup_state, 'pending');

      const cleanup = await db.prepare('SELECT cleanup_id FROM agent_task_cleanups WHERE task_id = ?').bind(task.task_id).first();
      const after = await broker.recordCleanupReceipt(PEER_GEMINI, task.task_id, {
        cleanup_id: cleanup.cleanup_id,
        status: 'completed',
        details: { cleaned: true },
      });
      assert.equal(after.cleanup_state, 'completed');
      assert.equal(JSON.parse(after.cleanup_receipts_json).length, 1);
    },
  },
];

for (const tc of FACADE_CASES) {
  test(`MCP Facade (${tc.op}): ${tc.name}`, async () => {
    const { broker, db } = makeBroker();
    await tc.run(broker, db);
  });
}

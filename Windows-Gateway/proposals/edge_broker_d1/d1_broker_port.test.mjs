import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { D1BrokerPort, META_RPC_ERROR_ENUM, toMetaRpcErrorEnvelope } from './d1_broker_port.mjs';
import { EdgeBrokerError } from './edge_broker.mjs';

const MIGRATION_SQL = [
  fs.readFileSync(path.join(import.meta.dirname, '0003_agent_task_broker.sql'), 'utf8'),
  fs.readFileSync(path.join(import.meta.dirname, '0004_agent_task_broker_backfill.sql'), 'utf8'),
].join('\n');

class FakeD1Binding {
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

const CHATGPT = { principal_id: 'principal:chatgpt:1', agent_id: 'chatgpt', role: 'peer', auth_method: 'mcp_oauth' };
const GEMINI = { principal_id: 'principal:gemini:1', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };

function makePort(startMs = 1_700_000_000_000) {
  let nowMs = startMs;
  const db = new FakeD1Binding();
  const port = new D1BrokerPort(db, { now: () => nowMs });
  return {
    db,
    port,
    advance(ms) {
      nowMs += ms;
    },
  };
}

test('D1BrokerPort: getStatusSummary is principal-scoped and never exposes queue_hash', async () => {
  const { port } = makePort();
  await port.createTask(CHATGPT, { idempotency_key: 'port.status:1', target_agent: 'gemini', instructions: 'Run 1' });
  await port.createTask(GEMINI, { idempotency_key: 'port.status:1', target_agent: 'chatgpt', instructions: 'Run 2' });

  const summary = await port.getStatusSummary(CHATGPT.principal_id);
  assert.equal(summary.principal_id, CHATGPT.principal_id);
  assert.deepEqual(summary.counts_by_state, { queued: 1 });
  assert.equal('queue_hash' in summary, false);
});

test('D1BrokerPort: full facade lifecycle sequence and sanitized task output', async () => {
  const { port } = makePort();
  const { task } = await port.createTask(CHATGPT, {
    idempotency_key: 'port.lifecycle:1',
    target_agent: 'gemini',
    instructions: 'Execute',
  });
  assert.equal('last_mutation_token' in task, false);

  await port.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await port.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await port.claimTask(GEMINI, task.task_id);
  await port.heartbeat(GEMINI, task.task_id, claimed.lease_token);
  const { task: completed } = await port.submitResult(GEMINI, task.task_id, {
    lease_token: claimed.lease_token,
    result_idempotency_key: 'res.port:1',
    summary: 'OK',
  });
  assert.equal(completed.state, 'completed');

  const fetched = await port.getTask(CHATGPT, task.task_id);
  assert.equal(fetched.state, 'completed');
  assert.equal('last_mutation_token' in fetched, false);
});

test('D1BrokerPort: lease expiry, stale owner, malformed input, and canonical error envelope', async () => {
  const { port, db, advance } = makePort();
  const { task } = await port.createTask(CHATGPT, {
    idempotency_key: 'port.err:1',
    target_agent: 'gemini',
    instructions: 'Execute',
  });
  const claimed = await port.claimTask(GEMINI, task.task_id, { leaseTtlMs: 5_000 });
  advance(6_000);

  let caught = null;
  try {
    await port.submitResult(GEMINI, task.task_id, {
      lease_token: claimed.lease_token,
      result_idempotency_key: 'res.late:1',
      summary: 'Late',
    });
  } catch (err) {
    caught = err;
  }
  assert.ok(caught instanceof EdgeBrokerError);
  const env = toMetaRpcErrorEnvelope(caught, { now: () => 1_700_000_000_000 });
  assert.deepEqual(Object.keys(env).sort(), ['code', 'message', 'occurred_at', 'retryable']);
  assert.equal(env.code, 'LEASE_MISMATCH');
  assert.equal(env.retryable, false);
  assert.equal(env.occurred_at, '2023-11-14T22:13:20.000Z');

  const events = await db.prepare(`SELECT * FROM agent_task_events WHERE task_id = ? AND event_type = 'task.completed'`).bind(task.task_id).all();
  assert.equal(events.results.length, 0);
});

test('D1BrokerPort: source participant cannot read lease_token; private columns stripped', async () => {
  const { port } = makePort();
  const { task } = await port.createTask(CHATGPT, {
    idempotency_key: 'port.redact:1',
    target_agent: 'gemini',
    instructions: 'Execute',
  });
  assert.equal('authenticated_principal_json' in task, false);
  assert.equal('last_mutation_token' in task, false);

  const claimed = await port.claimTask(GEMINI, task.task_id);
  assert.ok(claimed.lease_token);

  const sourceView = await port.getTask(CHATGPT, task.task_id);
  assert.equal(sourceView.lease_token, null);
  assert.equal('authenticated_principal_json' in sourceView, false);
  assert.equal('last_mutation_token' in sourceView, false);

  const ownerView = await port.getTask(GEMINI, task.task_id);
  assert.equal(ownerView.lease_token, claimed.lease_token);
});

test('D1BrokerPort: unknown SQL/runtime error maps safely without leaking stack or SQL', () => {
  const env = toMetaRpcErrorEnvelope(new Error('SQLITE_ERROR: near "SELECT * FROM secret"'), {
    now: () => 1_700_000_000_000,
  });
  assert.deepEqual(Object.keys(env).sort(), ['code', 'message', 'occurred_at', 'retryable']);
  assert.equal(env.code, 'EXECUTION_FAILED');
  assert.equal(env.message, 'Unexpected broker error.');
  assert.equal(env.retryable, true);
  assert.equal(env.message.includes('SQLITE'), false);
});

test('D1BrokerPort: exported BrokerPort method contract fixture', () => {
  const { port } = makePort();
  const expectedMethods = [
    'getStatusSummary',
    'getTask',
    'createTask',
    'beginDispatch',
    'recordDispatchOutcome',
    'reconcileDispatch',
    'claimTask',
    'heartbeat',
    'submitResult',
    'failTask',
    'cancelTask',
    'recordCleanupReceipt',
  ];
  for (const m of expectedMethods) {
    assert.equal(typeof port[m], 'function', `Missing BrokerPort method: ${m}`);
  }
});

test('D1BrokerPort: every EdgeBrokerError code maps into META_RPC_ERROR_ENUM', () => {
  const allCodes = [
    'UNAUTHORIZED',
    'FORBIDDEN_CROSS_PEER',
    'FORBIDDEN_ROLE',
    'IDENTITY_SPOOF_REJECTED',
    'WRONG_TARGET_AGENT',
    'INVALID_LEASE',
    'IDEMPOTENCY_CONFLICT',
    'RESULT_CONFLICT',
    'MAX_HOPS_EXCEEDED',
    'NOT_FOUND',
    'INVALID_PARENT_TASK',
    'INVALID_REQUEST',
    'INVALID_IDEMPOTENCY_KEY',
    'INVALID_MAX_HOPS',
    'INVALID_MAX_ATTEMPTS',
    'INVALID_DISPATCH_OUTCOME',
    'INVALID_RECONCILE_TARGET',
    'INVALID_CLEANUP_STATUS',
    'RECEIPT_REQUIRED',
    'INVALID_TRANSITION',
    'TERMINAL_IMMUTABLE',
    'DISPATCH_UNCERTAIN_NO_REPLAY',
    'CLAIM_CONFLICT',
    'STALE_REVISION',
    'MAX_ATTEMPTS_EXCEEDED',
  ];
  for (const code of allCodes) {
    const env = toMetaRpcErrorEnvelope(new EdgeBrokerError(code, 'test', 400));
    assert.ok(META_RPC_ERROR_ENUM.has(env.code), `Unmapped code ${code} -> ${env.code}`);
  }
  const expiredEnv = toMetaRpcErrorEnvelope(new EdgeBrokerError('INVALID_LEASE', 'Lease expired.', 409));
  assert.equal(expiredEnv.code, 'LEASE_EXPIRED');
});

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { EdgeBroker, EdgeBrokerError, HARD_MAX_HOPS, canonicalJson, sha256Hex } from './edge_broker.mjs';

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

const CHATGPT = { principal_id: 'principal:chatgpt:1', agent_id: 'chatgpt', role: 'peer', auth_method: 'mcp_oauth' };
const GEMINI = { principal_id: 'principal:gemini:1', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };

function makeBroker(startMs = 1_700_000_000_000) {
  let nowMs = startMs;
  const db = new D1SqliteAdapter();
  const broker = new EdgeBroker(db, { now: () => nowMs });
  return {
    db,
    broker,
    advance(ms) {
      nowMs += ms;
    },
  };
}

test('1. Duplicate idempotency_key: same hash deduplicates, different hash throws IDEMPOTENCY_CONFLICT', async () => {
  const { broker } = makeBroker();
  const req = { idempotency_key: 'idem-1', target_agent: 'gemini', instructions: 'Audit D1' };
  const first = await broker.createTask(CHATGPT, req);
  assert.equal(first.deduplicated, false);

  const second = await broker.createTask(CHATGPT, req);
  assert.equal(second.deduplicated, true);
  assert.equal(second.task.task_id, first.task.task_id);

  await assert.rejects(
    () => broker.createTask(CHATGPT, { ...req, instructions: 'Different' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'IDEMPOTENCY_CONFLICT'
  );
});

test('2. Concurrent claims: only one succeeds, second fails with CLAIM_CONFLICT', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-claim', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });

  const [r1, r2] = await Promise.allSettled([
    broker.claimTask(GEMINI, task.task_id),
    broker.claimTask(GEMINI, task.task_id),
  ]);
  const fulfilled = [r1, r2].filter((r) => r.status === 'fulfilled');
  const rejected = [r1, r2].filter((r) => r.status === 'rejected');
  assert.equal(fulfilled.length, 1);
  assert.equal(rejected.length, 1);
  assert.equal(rejected[0].reason.code, 'CLAIM_CONFLICT');
});

test('3. Lease expiry transitions claimed task to stalled and blocks stale heartbeat', async () => {
  const { broker, advance } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-lease', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await broker.claimTask(GEMINI, task.task_id, { leaseTtlMs: 5000 });

  advance(5001);
  const swept = await broker.sweepExpiredLeases();
  assert.equal(swept, 1);

  await assert.rejects(
    () => broker.heartbeat(GEMINI, task.task_id, claimed.lease_token),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_LEASE'
  );
});

test('4. Terminal immutability: completed task rejects cancel and conflicting submitResult', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-term', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await broker.claimTask(GEMINI, task.task_id);

  const res = await broker.submitResult(GEMINI, task.task_id, {
    lease_token: claimed.lease_token,
    result_idempotency_key: 'res-1',
    summary: 'Done',
  });
  assert.equal(res.task.state, 'completed');

  await assert.rejects(
    () => broker.cancelTask(CHATGPT, task.task_id),
    (err) => err instanceof EdgeBrokerError && err.code === 'TERMINAL_IMMUTABLE'
  );
  await assert.rejects(
    () => broker.submitResult(GEMINI, task.task_id, {
      lease_token: claimed.lease_token,
      result_idempotency_key: 'res-2',
      summary: 'Different',
    }),
    (err) => err instanceof EdgeBrokerError && err.code === 'RESULT_CONFLICT'
  );
});

test('5. Hop limits enforce MAX_HOPS_EXCEEDED', async () => {
  const { broker } = makeBroker();
  const root = await broker.createTask(CHATGPT, {
    idempotency_key: 'idem-hop-0',
    target_agent: 'gemini',
    instructions: 'Root',
    max_hops: 1,
  });
  const child = await broker.createTask(GEMINI, {
    idempotency_key: 'idem-hop-1',
    target_agent: 'chatgpt',
    instructions: 'Child',
    parent_task_id: root.task.task_id,
  });
  assert.equal(child.task.hop_count, 1);

  await assert.rejects(
    () => broker.createTask(CHATGPT, {
      idempotency_key: 'idem-hop-2',
      target_agent: 'gemini',
      instructions: 'Grandchild',
      parent_task_id: child.task.task_id,
    }),
    (err) => err instanceof EdgeBrokerError && err.code === 'MAX_HOPS_EXCEEDED'
  );
});

test('6. Cancel writes cleanup outbox and cancels pending wake_events atomically', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cancel', target_agent: 'gemini', instructions: 'Run' });
  const cancelled = await broker.cancelTask(CHATGPT, task.task_id, 'User abort');
  assert.equal(cancelled.state, 'cancelled');

  const wake = await db.prepare('SELECT status FROM agent_wake_events WHERE task_id = ?').bind(task.task_id).first();
  assert.equal(wake.status, 'cancelled');

  const cleanup = await db.prepare('SELECT status, target_agent FROM agent_task_cleanups WHERE task_id = ?').bind(task.task_id).first();
  assert.equal(cleanup.status, 'pending');
  assert.equal(cleanup.target_agent, 'gemini');
});

test('7. No-replay after dispatch_uncertain: beginDispatch blocked, reconcileDispatch allowed', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-uncertain', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  const uncertain = await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'uncertain' });
  assert.equal(uncertain.state, 'dispatch_uncertain');

  await assert.rejects(
    () => broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter'),
    (err) => err instanceof EdgeBrokerError && err.code === 'DISPATCH_UNCERTAIN_NO_REPLAY'
  );

  const reconciled = await broker.reconcileDispatch(CHATGPT, task.task_id, {
    target_state: 'waiting_for_agent',
    receipt: { receipt_id: 'rcpt-1', status: 'ack', checked_at: 1700000000000 },
  });
  assert.equal(reconciled.state, 'waiting_for_agent');
});

test('8. Forged or incomplete principal rejected', async () => {
  const { broker } = makeBroker();
  await assert.rejects(
    () => broker.createTask({ principal_id: 'p1', agent_id: 'chatgpt' }, { idempotency_key: 'idem-forged-1', target_agent: 'gemini', instructions: 'Run' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'UNAUTHORIZED'
  );
  await assert.rejects(
    () => broker.createTask(CHATGPT, { idempotency_key: 'idem-forged-2', source_agent: 'gemini', target_agent: 'gemini', instructions: 'Run' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'IDENTITY_SPOOF_REJECTED'
  );
});

test('9. Cross-peer mutation rejected', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cross', target_agent: 'gemini', instructions: 'Run' });
  const thirdPeer = { principal_id: 'principal:other:1', agent_id: 'other', role: 'peer', auth_method: 'mcp_oauth' };
  await assert.rejects(
    () => broker.cancelTask(thirdPeer, task.task_id, 'Unauthorized'),
    (err) => err instanceof EdgeBrokerError && err.code === 'FORBIDDEN_CROSS_PEER'
  );
  await assert.rejects(
    () => broker.beginDispatch(thirdPeer, task.task_id, 'adapter'),
    (err) => err instanceof EdgeBrokerError && err.code === 'FORBIDDEN_CROSS_PEER'
  );
});

test('10. failTask without active lease rejected', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-fail-nolease', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });

  await assert.rejects(
    () => broker.failTask(GEMINI, task.task_id, { lease_token: 'missing', code: 'ERR', message: 'boom' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_LEASE'
  );
});

test('11. Stale revision CAS rejected', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cas', target_agent: 'gemini', instructions: 'Run' });
  assert.equal(task.revision, 1);

  const dispatched = await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter', { expected_revision: 1 });
  assert.equal(dispatched.revision, 2);

  await assert.rejects(
    () => broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack', expected_revision: 1 }),
    (err) => err instanceof EdgeBrokerError && err.code === 'STALE_REVISION'
  );
});

test('12. Expired lease rejected on submitResult and failTask', async () => {
  const { broker, advance } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-exp-lease', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await broker.claimTask(GEMINI, task.task_id, { leaseTtlMs: 5_000 });

  advance(6_000);
  await assert.rejects(
    () => broker.submitResult(GEMINI, task.task_id, { lease_token: claimed.lease_token, result_idempotency_key: 'res-exp-1', summary: 'late' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_LEASE'
  );
  await assert.rejects(
    () => broker.failTask(GEMINI, task.task_id, { lease_token: claimed.lease_token, code: 'LATE', message: 'late' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_LEASE'
  );
});

test('13. max_attempts enforced', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-max-att', target_agent: 'gemini', instructions: 'Run', max_attempts: 1 });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await db.prepare(`UPDATE agent_tasks SET state = 'queued' WHERE task_id = ?`).bind(task.task_id).run();

  await assert.rejects(
    () => broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter'),
    (err) => err instanceof EdgeBrokerError && err.code === 'MAX_ATTEMPTS_EXCEEDED'
  );
});

test('14. Unicode hash vectors match ensure_ascii=true canonical JSON', async () => {
  const obj = { z: 'café', a: [1, '🚀'] };
  const serialized = canonicalJson(obj);
  assert.equal(serialized, '{"a":[1,"\\ud83d\\ude80"],"z":"caf\\u00e9"}');
  assert.equal(await sha256Hex(obj), await sha256Hex(serialized));
});

test('15. 8-hop cap enforced', async () => {
  assert.equal(HARD_MAX_HOPS, 8);
  const { broker } = makeBroker();
  await assert.rejects(
    () => broker.createTask(CHATGPT, { idempotency_key: 'idem-hop-9', target_agent: 'gemini', instructions: 'Run', max_hops: 9 }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_MAX_HOPS'
  );
});

test('16. Invalid reconcile rejected (missing receipt or claimed/completed target)', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-bad-rec', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'uncertain' });

  await assert.rejects(
    () => broker.reconcileDispatch(CHATGPT, task.task_id, { target_state: 'waiting_for_agent' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'RECEIPT_REQUIRED'
  );
  await assert.rejects(
    () => broker.reconcileDispatch(CHATGPT, task.task_id, { target_state: 'completed', receipt: { receipt_id: 'r1' } }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_RECONCILE_TARGET'
  );
});

test('17. Cleanup receipt persistence', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cleanup-rcpt', target_agent: 'gemini', instructions: 'Run' });
  const cancelled = await broker.cancelTask(CHATGPT, task.task_id, 'Abort');
  assert.equal(cancelled.cleanup_state, 'pending');

  const cleanup = await db.prepare('SELECT cleanup_id FROM agent_task_cleanups WHERE task_id = ?').bind(task.task_id).first();
  const updated = await broker.recordCleanupReceipt(GEMINI, task.task_id, {
    cleanup_id: cleanup.cleanup_id,
    status: 'completed',
    details: { killed_pid: 1234 },
  });
  assert.equal(updated.cleanup_state, 'completed');
  const receipts = JSON.parse(updated.cleanup_receipts_json);
  assert.equal(receipts.length, 1);
  assert.equal(receipts[0].cleanup_id, cleanup.cleanup_id);
  assert.equal(receipts[0].status, 'completed');
});

test('18. Idempotency key regex enforced', async () => {
  const { broker } = makeBroker();
  await assert.rejects(
    () => broker.createTask(CHATGPT, { idempotency_key: 'bad key with spaces!', target_agent: 'gemini', instructions: 'Run' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_IDEMPOTENCY_KEY'
  );
});

test('19. Stale result after re-claim rejected', async () => {
  const { broker, advance } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-reclaim', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });

  const firstClaim = await broker.claimTask(GEMINI, task.task_id, { leaseTtlMs: 5_000 });
  advance(6_000);
  await broker.sweepExpiredLeases();

  const gemini2 = { principal_id: 'principal:gemini:2', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };
  const secondClaim = await broker.claimTask(gemini2, task.task_id, { leaseTtlMs: 5_000 });
  assert.notEqual(secondClaim.lease_token, firstClaim.lease_token);

  await assert.rejects(
    () => broker.submitResult(GEMINI, task.task_id, { lease_token: firstClaim.lease_token, result_idempotency_key: 'res-stale-1', summary: 'stale' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_LEASE'
  );
});

test('20. Cancellation vs completion race enforces terminal immutability', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cancel-race', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await broker.claimTask(GEMINI, task.task_id);

  await broker.cancelTask(CHATGPT, task.task_id, 'Cancelled before result');
  await assert.rejects(
    () => broker.submitResult(GEMINI, task.task_id, { lease_token: claimed.lease_token, result_idempotency_key: 'res-after-cancel', summary: 'too late' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'TERMINAL_IMMUTABLE'
  );
});

test('21. Outbox wake events are idempotent and do not imply claim/execution', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-wake-outbox', target_agent: 'gemini', instructions: 'Run' });
  assert.equal(task.state, 'queued');

  const wakes = await db.prepare('SELECT * FROM agent_wake_events WHERE task_id = ?').bind(task.task_id).all();
  assert.equal(wakes.results.length, 1);
  assert.equal(wakes.results[0].status, 'pending');

  // Duplicate wake event for same (task_id, event_type) is ignored
  await db
    .prepare(
      `INSERT OR IGNORE INTO agent_wake_events (wake_id, task_id, target_agent, event_type, payload_json, status, created_at, updated_at)
       VALUES ('dup-wake', ?, 'gemini', 'task.queued', '{}', 'pending', 1, 1)`
    )
    .bind(task.task_id)
    .run();
  const wakesAfter = await db.prepare('SELECT * FROM agent_wake_events WHERE task_id = ?').bind(task.task_id).all();
  assert.equal(wakesAfter.results.length, 1);
});

test('22. Stale revision CAS miss in cancelTask batch produces zero side effects', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cas-cancel-0', target_agent: 'gemini', instructions: 'Run' });

  // Simulate concurrent revision bump right before batch executes
  const origGet = broker._getTask.bind(broker);
  broker._getTask = async (id) => {
    const row = await origGet(id);
    await db.prepare('UPDATE agent_tasks SET revision = revision + 1 WHERE task_id = ?').bind(id).run();
    return row;
  };

  await assert.rejects(
    () => broker.cancelTask(CHATGPT, task.task_id, 'Stale cancel'),
    (err) => err instanceof EdgeBrokerError && err.code === 'STALE_REVISION'
  );

  const events = await db.prepare(`SELECT * FROM agent_task_events WHERE task_id = ? AND event_type = 'task.cancelled'`).bind(task.task_id).all();
  assert.equal(events.results.length, 0);
  const cleanups = await db.prepare(`SELECT * FROM agent_task_cleanups WHERE task_id = ?`).bind(task.task_id).all();
  assert.equal(cleanups.results.length, 0);
  const wake = await db.prepare(`SELECT status FROM agent_wake_events WHERE task_id = ?`).bind(task.task_id).first();
  assert.equal(wake.status, 'pending');
});

test('23. Stale revision CAS miss in submitResult batch produces zero events or artifacts', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cas-res-0', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await broker.claimTask(GEMINI, task.task_id);

  const origGet = broker._getTask.bind(broker);
  broker._getTask = async (id) => {
    const row = await origGet(id);
    await db.prepare('UPDATE agent_tasks SET revision = revision + 1 WHERE task_id = ?').bind(id).run();
    return row;
  };

  await assert.rejects(
    () => broker.submitResult(GEMINI, task.task_id, {
      lease_token: claimed.lease_token,
      result_idempotency_key: 'res-cas-0',
      summary: 'Done',
      artifacts: [{ path: 'out.txt', sha256: 'deadbeef', size_bytes: 5 }],
    }),
    (err) => err instanceof EdgeBrokerError && err.code === 'STALE_REVISION'
  );

  const events = await db.prepare(`SELECT * FROM agent_task_events WHERE task_id = ? AND event_type = 'task.completed'`).bind(task.task_id).all();
  assert.equal(events.results.length, 0);
  const arts = await db.prepare(`SELECT * FROM agent_task_artifacts WHERE task_id = ? AND direction = 'output'`).bind(task.task_id).all();
  assert.equal(arts.results.length, 0);
});

test('24. Stale revision CAS miss in recordCleanupReceipt leaves cleanup row pending', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-cas-cln-0', target_agent: 'gemini', instructions: 'Run' });
  await broker.cancelTask(CHATGPT, task.task_id, 'Cancel');
  const cleanup = await db.prepare('SELECT cleanup_id FROM agent_task_cleanups WHERE task_id = ?').bind(task.task_id).first();

  const origGet = broker._getTask.bind(broker);
  broker._getTask = async (id) => {
    const row = await origGet(id);
    await db.prepare('UPDATE agent_tasks SET revision = revision + 1 WHERE task_id = ?').bind(id).run();
    return row;
  };

  await assert.rejects(
    () => broker.recordCleanupReceipt(GEMINI, task.task_id, { cleanup_id: cleanup.cleanup_id, status: 'completed' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'STALE_REVISION'
  );

  const after = await db.prepare('SELECT status, receipt_json FROM agent_task_cleanups WHERE cleanup_id = ?').bind(cleanup.cleanup_id).first();
  assert.equal(after.status, 'pending');
  assert.equal(after.receipt_json, null);
});

test('25. Concurrent claimTask race produces exactly one task.claimed event', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-claim-evt', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });

  const g1 = { principal_id: 'principal:gemini:1', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };
  const g2 = { principal_id: 'principal:gemini:2', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };
  const results = await Promise.allSettled([broker.claimTask(g1, task.task_id), broker.claimTask(g2, task.task_id)]);
  assert.equal(results.filter((r) => r.status === 'fulfilled').length, 1);
  assert.equal(results.filter((r) => r.status === 'rejected').length, 1);

  const events = await db.prepare(`SELECT * FROM agent_task_events WHERE task_id = ? AND event_type = 'task.claimed'`).bind(task.task_id).all();
  assert.equal(events.results.length, 1);
});

test('26. Concurrent same-state cancelTask race: loser produces zero duplicate events or cleanups', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-race-cancel', target_agent: 'gemini', instructions: 'Run' });

  const results = await Promise.allSettled([
    broker.cancelTask(CHATGPT, task.task_id, 'Cancel A'),
    broker.cancelTask(GEMINI, task.task_id, 'Cancel B'),
  ]);
  assert.equal(results.filter((r) => r.status === 'fulfilled').length, 1);
  assert.equal(results.filter((r) => r.status === 'rejected').length, 1);

  const events = await db.prepare(`SELECT * FROM agent_task_events WHERE task_id = ? AND event_type = 'task.cancelled'`).bind(task.task_id).all();
  assert.equal(events.results.length, 1);
  const cleanups = await db.prepare(`SELECT * FROM agent_task_cleanups WHERE task_id = ?`).bind(task.task_id).all();
  assert.equal(cleanups.results.length, 1);
});

test('27. Concurrent same-state failTask race: loser produces zero duplicate events', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-race-fail', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await broker.claimTask(GEMINI, task.task_id);

  const results = await Promise.allSettled([
    broker.failTask(GEMINI, task.task_id, { lease_token: claimed.lease_token, code: 'E1', message: 'Fail 1' }),
    broker.failTask(GEMINI, task.task_id, { lease_token: claimed.lease_token, code: 'E2', message: 'Fail 2' }),
  ]);
  assert.equal(results.filter((r) => r.status === 'fulfilled').length, 1);
  assert.equal(results.filter((r) => r.status === 'rejected').length, 1);

  const events = await db.prepare(`SELECT * FROM agent_task_events WHERE task_id = ? AND event_type = 'task.failed'`).bind(task.task_id).all();
  assert.equal(events.results.length, 1);
});

test('28. Concurrent same-state reconcileDispatch race: loser produces zero duplicate events', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-race-rec', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'uncertain' });

  const results = await Promise.allSettled([
    broker.reconcileDispatch(CHATGPT, task.task_id, { target_state: 'waiting_for_agent', receipt: { receipt_id: 'r1', status: 'ack' } }),
    broker.reconcileDispatch(GEMINI, task.task_id, { target_state: 'waiting_for_agent', receipt: { receipt_id: 'r2', status: 'ack' } }),
  ]);
  assert.equal(results.filter((r) => r.status === 'fulfilled').length, 1);
  assert.equal(results.filter((r) => r.status === 'rejected').length, 1);

  const events = await db.prepare(`SELECT * FROM agent_task_events WHERE task_id = ? AND event_type = 'dispatch.reconciled'`).bind(task.task_id).all();
  assert.equal(events.results.length, 1);
});

test('29. Canonical idempotency_key regex: 128-char and dot/colon accepted; 129-char rejected', async () => {
  const { broker } = makeBroker();
  const key128 = 'a.b:c_d-e' + 'x'.repeat(119);
  assert.equal(key128.length, 128);
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: key128, target_agent: 'gemini', instructions: 'Run' });
  assert.equal(task.idempotency_key, key128);

  await assert.rejects(
    () => broker.createTask(CHATGPT, { idempotency_key: 'x'.repeat(129), target_agent: 'gemini', instructions: 'Run' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_IDEMPOTENCY_KEY'
  );
});

test('30. Principal-scoped idempotency: different principals reuse same key; same principal replays or conflicts', async () => {
  const { broker } = makeBroker();
  const sharedKey = 'shared.key:v1';
  const r1 = await broker.createTask(CHATGPT, { idempotency_key: sharedKey, target_agent: 'gemini', instructions: 'Task 1' });
  const r2 = await broker.createTask(GEMINI, { idempotency_key: sharedKey, target_agent: 'chatgpt', instructions: 'Task 2' });
  assert.notEqual(r1.task.task_id, r2.task.task_id);
  assert.equal(r1.deduplicated, false);
  assert.equal(r2.deduplicated, false);

  const replay = await broker.createTask(CHATGPT, { idempotency_key: sharedKey, target_agent: 'gemini', instructions: 'Task 1' });
  assert.equal(replay.deduplicated, true);
  assert.equal(replay.task.task_id, r1.task.task_id);

  await assert.rejects(
    () => broker.createTask(CHATGPT, { idempotency_key: sharedKey, target_agent: 'gemini', instructions: 'Task 1 modified' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'IDEMPOTENCY_CONFLICT'
  );
});

test('31. Canonical submitResult replay requires matching submitted_by principal', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-res-prin', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');
  await broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'ack' });
  const claimed = await broker.claimTask(GEMINI, task.task_id);

  const res1 = await broker.submitResult(GEMINI, task.task_id, {
    lease_token: claimed.lease_token,
    result_idempotency_key: 'res.key:1',
    summary: 'Done',
  });
  assert.equal(res1.deduplicated, false);

  const replaySame = await broker.submitResult(GEMINI, task.task_id, {
    lease_token: claimed.lease_token,
    result_idempotency_key: 'res.key:1',
    summary: 'Done',
  });
  assert.equal(replaySame.deduplicated, true);

  const otherGemini = { principal_id: 'principal:gemini:other', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };
  await assert.rejects(
    () => broker.submitResult(otherGemini, task.task_id, {
      lease_token: claimed.lease_token,
      result_idempotency_key: 'res.key:1',
      summary: 'Done',
    }),
    (err) => err instanceof EdgeBrokerError && err.code === 'RESULT_CONFLICT'
  );
});

test('32. Direct queued -> claimed transition via claimTask with CAS + mutationToken', async () => {
  const { broker, db } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-direct-claim', target_agent: 'gemini', instructions: 'Run' });
  assert.equal(task.state, 'queued');

  const claimed = await broker.claimTask(GEMINI, task.task_id);
  assert.equal(claimed.state, 'claimed');
  assert.equal(claimed.revision, 2);
  assert.ok(claimed.last_mutation_token);

  const events = await db.prepare(`SELECT from_state, to_state FROM agent_task_events WHERE task_id = ? AND event_type = 'task.claimed'`).bind(task.task_id).all();
  assert.equal(events.results.length, 1);
  assert.equal(events.results[0].from_state, 'queued');
  assert.equal(events.results[0].to_state, 'claimed');
});

test('33. recordDispatchOutcome rejects unrecognized outcome enum', async () => {
  const { broker } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-bad-outcome', target_agent: 'gemini', instructions: 'Run' });
  await broker.beginDispatch(CHATGPT, task.task_id, 'gemini-adapter');

  await assert.rejects(
    () => broker.recordDispatchOutcome(CHATGPT, task.task_id, { outcome: 'bogus_status' }),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_DISPATCH_OUTCOME'
  );
});

test('34. Heartbeat renewal extends lease; wrong token or stale owner rejected', async () => {
  const { broker, advance } = makeBroker();
  const { task } = await broker.createTask(CHATGPT, { idempotency_key: 'idem-hb-renew', target_agent: 'gemini', instructions: 'Run' });
  const claimed = await broker.claimTask(GEMINI, task.task_id, { leaseTtlMs: 10_000 });

  advance(5_000);
  const renewed = await broker.heartbeat(GEMINI, task.task_id, claimed.lease_token, { extendMs: 20_000 });
  assert.ok(renewed.lease_expires_at > claimed.lease_expires_at);

  await assert.rejects(
    () => broker.heartbeat(GEMINI, task.task_id, 'wrong-token'),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_LEASE'
  );
  const otherGemini = { principal_id: 'principal:gemini:other', agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' };
  await assert.rejects(
    () => broker.heartbeat(otherGemini, task.task_id, claimed.lease_token),
    (err) => err instanceof EdgeBrokerError && err.code === 'INVALID_LEASE'
  );
});

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { MetaRpcD1BrokerPort } from './meta_rpc_d1_broker_port.mjs';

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
      const results = stmts.map((stmt) => stmt._exec());
      this.raw.exec('COMMIT');
      return results;
    } catch (err) {
      this.raw.exec('ROLLBACK');
      throw err;
    }
  }
}

const CHATGPT_ID = 'prin_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const GEMINI_ID = 'prin_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';

function makePort() {
  let nowMs = 1_800_000_000_000;
  const db = new FakeD1Binding();
  const port = new MetaRpcD1BrokerPort(db, { now: () => nowMs });
  return {
    db,
    port,
    advance(ms) {
      nowMs += ms;
    },
  };
}

function request(agent, principalId, toolName, args, idempotencyKey = 'stage2:invoke:001', correlation = {}) {
  return { principalId, agent, roles: ['peer'], toolName, args, idempotencyKey, correlation };
}

test('MetaRpcD1BrokerPort: creates a D1 task with opaque trusted principal and verified root correlation', async () => {
  const { port } = makePort();
  const req = request('chatgpt', CHATGPT_ID, 'agent_task_create', {
    target_agent: 'gemini',
    instructions: 'Review the integration branch.',
    context: { source: 'worker-v3' },
  }, 'stage2:create:root', {
    correlation_id: 'corr:root:1',
    hop_count: 0,
    max_hops: 4,
  });

  const first = await port.invoke(req);
  assert.equal(first.ok, true);
  assert.equal(first.plane, 'd1_broker_port');
  assert.equal(first.result.task.state, 'queued');
  assert.equal(first.result.task.source_agent, 'chatgpt');
  assert.equal(first.result.task.target_agent, 'gemini');
  assert.equal(first.result.task.correlation_id, 'corr:root:1');
  assert.equal(first.result.task.hop_count, 0);
  assert.equal(first.result.task.max_hops, 4);
  assert.equal(first.result.task.authenticated_principal_id, CHATGPT_ID);

  const replay = await port.invoke(req);
  assert.equal(replay.result.deduplicated, true);
  assert.equal(replay.result.task.task_id, first.result.task.task_id);
});

test('MetaRpcD1BrokerPort: full dispatch, claim, heartbeat, submit_result and status lifecycle', async () => {
  const { port } = makePort();
  const created = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_create', {
    target_agent: 'gemini',
    instructions: 'Execute a bounded operation.',
  }, 'stage2:lifecycle:1'));
  const taskId = created.result.task.task_id;

  const dispatching = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_dispatch', {
    task_id: taskId,
    adapter_id: 'gemini-desktop',
  }, 'stage2:dispatch:1'));
  assert.equal(dispatching.result.state, 'dispatching');
  const dispatchId = dispatching.result.dispatch_id;

  const ack = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_dispatch', {
    task_id: taskId,
    dispatch_id: dispatchId,
    outcome: 'acknowledged',
    details: { acknowledged: true },
  }, 'stage2:dispatch-ack:1'));
  assert.equal(ack.result.state, 'waiting_for_agent');

  const claimed = await port.invoke(request('gemini', GEMINI_ID, 'agent_task_claim', {
    task_id: taskId,
    lease_ttl_ms: 60_000,
  }, 'stage2:claim:1'));
  assert.equal(claimed.result.state, 'claimed');
  assert.match(claimed.result.lease_token, /^[0-9a-f]{32}$/);
  const leaseToken = claimed.result.lease_token;

  const heartbeat = await port.invoke(request('gemini', GEMINI_ID, 'agent_task_heartbeat', {
    task_id: taskId,
    lease_token: leaseToken,
    extend_ms: 60_000,
  }, 'stage2:heartbeat:1'));
  assert.equal(heartbeat.result.state, 'claimed');

  const completed = await port.invoke(request('gemini', GEMINI_ID, 'agent_task_submit_result', {
    task_id: taskId,
    lease_token: leaseToken,
    result_idempotency_key: 'result:lifecycle:1',
    summary: 'Completed successfully.',
    payload: { verified: true },
  }, 'stage2:submit:1'));
  assert.equal(completed.result.task.state, 'completed');

  const status = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_status', {
    task_id: taskId,
  }, 'stage2:status:1'));
  assert.equal(status.result.state, 'completed');
  assert.equal(status.result.lease_token, null);
});

test('MetaRpcD1BrokerPort: rejects stale or forged dispatch receipts before mutation', async () => {
  const { port } = makePort();
  const created = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_create', {
    target_agent: 'gemini',
    instructions: 'Do not accept a forged dispatch receipt.',
  }, 'stage2:dispatch-guard:create'));
  const taskId = created.result.task.task_id;
  const dispatching = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_dispatch', {
    task_id: taskId,
  }, 'stage2:dispatch-guard:start'));
  assert.equal(JSON.parse(dispatching.result.dispatch_receipt_json).adapter_id, 'gemini-adapter');

  await assert.rejects(
    () => port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_dispatch', {
      task_id: taskId,
      dispatch_id: 'f'.repeat(32),
      outcome: 'ack',
    }, 'stage2:dispatch-guard:bad')),
    (err) => err.code === 'INVALID_ARGUMENTS'
  );

  const status = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_status', {
    task_id: taskId,
  }, 'stage2:dispatch-guard:status'));
  assert.equal(status.result.state, 'dispatching');
  assert.equal(status.result.dispatch_id, dispatching.result.dispatch_id);
});

test('MetaRpcD1BrokerPort: recover sweeps expired leases and never requeues or redispatches uncertain work', async () => {
  const { port, advance } = makePort();
  const created = await port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_create', {
    target_agent: 'gemini',
    instructions: 'Recover by claiming only after the old lease expires.',
  }, 'stage2:recover:create'));
  const taskId = created.result.task.task_id;
  await port.invoke(request('gemini', GEMINI_ID, 'agent_task_claim', {
    task_id: taskId,
    lease_ttl_ms: 1_000,
  }, 'stage2:recover:claim'));
  advance(1_001);

  const recovered = await port.invoke(request('gemini', GEMINI_ID, 'agent_task_recover', {}, 'stage2:recover:list'));
  assert.equal(recovered.result.length, 1);
  assert.equal(recovered.result[0].task_id, taskId);
  assert.equal(recovered.result[0].state, 'stalled');
  assert.equal(recovered.result[0].recommended_action, 'claim_without_redispatch');

  const reclaimed = await port.invoke(request('gemini', GEMINI_ID, 'agent_task_claim', {
    task_id: taskId,
  }, 'stage2:recover:reclaim'));
  assert.equal(reclaimed.result.state, 'claimed');
});

test('MetaRpcD1BrokerPort: rejects caller authority fields and untrusted artifact metadata', async () => {
  const { port } = makePort();
  await assert.rejects(
    () => port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_create', {
      target_agent: 'gemini',
      instructions: 'Spoof attempt.',
      actor: 'forged',
    }, 'stage2:spoof:1')),
    (err) => err.code === 'IDENTITY_SPOOF_REJECTED'
  );
  await assert.rejects(
    () => port.invoke(request('chatgpt', CHATGPT_ID, 'agent_task_create', {
      target_agent: 'gemini',
      instructions: 'Artifact metadata spoof.',
      artifacts: [{
        path: 'out.txt',
        sha256: 'a'.repeat(64),
        size_bytes: 1,
        bytes_verified_by_trusted_source: true,
      }],
    }, 'stage2:artifact-spoof:1')),
    (err) => err.code === 'INVALID_ARGUMENTS'
  );
});

import assert from 'node:assert/strict';
import { test } from 'node:test';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import worker, { hash } from '../../dist/server/index.js';
import { deriveWorkerPrincipalId } from '../../dist/server/connector-meta-rpc-v3.mjs';
import { MetaRpcD1BrokerPort } from '../../dist/server/agent-task-broker/meta_rpc_d1_broker_port.mjs';

const MIGRATION_SQL = [
  fs.readFileSync(path.resolve(import.meta.dirname, '../../dist/.openai/drizzle/0003_agent_task_broker.sql'), 'utf8'),
  fs.readFileSync(path.resolve(import.meta.dirname, '../../dist/.openai/drizzle/0004_agent_task_broker_backfill.sql'), 'utf8'),
].join('\n');

class FakeD1Binding {
  constructor() {
    this.raw = new DatabaseSync(':memory:');
    this.raw.exec(MIGRATION_SQL);
    this.raw.exec('CREATE TABLE owner_queue (slot INTEGER PRIMARY KEY CHECK(slot=1), queue_hash TEXT NOT NULL UNIQUE, task_id TEXT)');
  }
  prepare(sql) {
    const stmt = this.raw.prepare(sql);
    let bound = [];
    const wrapper = {
      bind(...args) { bound = args; return wrapper; },
      async first() { return stmt.get(...bound) ?? null; },
      async all() { return { results: stmt.all(...bound) }; },
      async run() { const info = stmt.run(...bound); return { meta: { changes: info.changes } }; },
      _exec() { const info = stmt.run(...bound); return { meta: { changes: info.changes } }; },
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

const BRIDGE_KEY = 'b'.repeat(64);
const QUEUE_TOKEN = 'c'.repeat(64);
const CHATGPT_ID = 'prin_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
const GEMINI_ID = 'prin_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';

async function makeEnv() {
  const db = new FakeD1Binding();
  const queueHash = await hash(QUEUE_TOKEN);
  db.raw.prepare('INSERT INTO owner_queue(slot,queue_hash,task_id) VALUES(1,?,NULL)').run(queueHash);
  const bridgeSeed = await hash('personal-ai-gateway:bridge-peer-principal:v3:' + BRIDGE_KEY + ':chatgpt');
  const bridgePrincipalId = await deriveWorkerPrincipalId(bridgeSeed);
  return { db, env: { DB: db, BRIDGE_KEY }, queueHash, bridgePrincipalId };
}

async function mcpCall(env, name, args, idempotencyKey, correlation = {}) {
  const body = {
    jsonrpc: '2.0',
    id: 1,
    method: 'tools/call',
    params: {
      name: 'gw_call',
      arguments: {
        tool_name: name,
        arguments: args,
        idempotency_key: idempotencyKey,
        correlation,
      },
    },
  };
  const response = await worker.fetch(new Request(
    'https://connector.test/gemini/q/' + QUEUE_TOKEN + '/mcp',
    { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) },
  ), env.env);
  const data = await response.json();
  assert.equal(response.status, 200, JSON.stringify(data));
  assert.equal(data.jsonrpc, '2.0');
  assert.ok(data.result?.structuredContent, JSON.stringify(data));
  return data.result.structuredContent;
}

async function bridgeCall(env, method, params, authOverride = {}) {
  const auth = {
    principal_id: env.bridgePrincipalId,
    agent_id: 'chatgpt',
    role: 'peer',
    auth_method: 'bridge_peer_relay',
    ...authOverride,
  };
  const response = await worker.fetch(new Request('https://connector.test/bridge', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      authorization: 'Bearer ' + BRIDGE_KEY,
    },
    body: JSON.stringify({ action: 'broker_rpc', auth, method, params }),
  }), env.env);
  return { status: response.status, body: await response.json() };
}

test('Worker /bridge broker_rpc completes Gemini -> ChatGPT D1 lifecycle with canonical wire DTO', async () => {
  const env = await makeEnv();

  const created = await mcpCall(env, 'agent_task_create', {
    target_agent: 'chatgpt',
    instructions: 'gw_call:gne_fs_stat',
    context: { payload: { operation: 'gne_fs_stat', arguments: { path: 'hello.txt' } } },
  }, 'stage2.bridge.create.001', {
    correlation_id: 'corr.bridge.e2e.001',
    hop_count: 0,
    max_hops: 4,
  });
  assert.equal(created.ok, true);
  const taskId = created.result.task.task_id;
  assert.match(taskId, /^[a-f0-9]{32}$/);
  assert.equal(created.result.task.state, 'queued');
  assert.deepEqual(created.result.task.payload, { operation: 'gne_fs_stat', arguments: { path: 'hello.txt' } });
  assert.equal(typeof created.result.task.created_at, 'string');
  assert.equal(created.result.task.lease, null);

  const begun = await mcpCall(env, 'agent_task_dispatch', {
    task_id: taskId,
    adapter_id: 'chatgpt-windows-bridge',
  }, 'stage2.bridge.dispatch.begin.001');
  assert.equal(begun.result.state, 'dispatching');
  assert.match(begun.result.dispatch_id, /^[a-f0-9]{32}$/);

  const acknowledged = await mcpCall(env, 'agent_task_dispatch', {
    task_id: taskId,
    outcome: 'ack',
    dispatch_id: begun.result.dispatch_id,
  }, 'stage2.bridge.dispatch.ack.001');
  assert.equal(acknowledged.result.state, 'waiting_for_agent');

  const claimed = await bridgeCall(env, 'claimTask', { task_id: taskId, leaseTtlMs: 300000 });
  assert.equal(claimed.status, 200, JSON.stringify(claimed.body));
  assert.equal(claimed.body.ok, true);
  assert.equal(claimed.body.result.state, 'claimed');
  assert.equal(claimed.body.result.lease.owner_agent, 'chatgpt');
  assert.equal(claimed.body.result.lease.owner_principal_id, env.bridgePrincipalId);
  assert.match(claimed.body.result.lease.lease_token, /^[a-f0-9]{32}$/);
  assert.match(claimed.body.result.lease.expires_at, /^\d{4}-\d\d-\d\dT/);

  const sourceView = await mcpCall(env, 'agent_task_status', { task_id: taskId }, 'stage2.bridge.status.source.001');
  assert.equal(sourceView.result.lease.lease_token, null, 'source peer must not see the target lease token');

  const leaseToken = claimed.body.result.lease.lease_token;
  const started = await bridgeCall(env, 'startRunning', { task_id: taskId, lease_token: leaseToken });
  assert.equal(started.status, 200, JSON.stringify(started.body));
  assert.equal(started.body.result.state, 'running');

  const heartbeat = await bridgeCall(env, 'heartbeat', {
    task_id: taskId,
    lease_token: leaseToken,
    extendMs: 300000,
  });
  assert.equal(heartbeat.status, 200, JSON.stringify(heartbeat.body));
  assert.equal(heartbeat.body.result.state, 'running');

  const artifact = { path: 'results/hello.txt', sha256: 'a'.repeat(64), size_bytes: 2, media_type: 'text/plain' };
  const submitted = await bridgeCall(env, 'submitResult', {
    task_id: taskId,
    lease_token: leaseToken,
    result_idempotency_key: 'result.bridge.001',
    summary: 'GNE stat completed',
    data: { exists: true, path: 'hello.txt' },
    artifacts: [artifact],
  });
  assert.equal(submitted.status, 200, JSON.stringify(submitted.body));
  assert.equal(submitted.body.result?.state, 'completed');
  assert.equal(submitted.body.result?.result_envelope?.data?.exists, true);
  assert.match(submitted.body.result?.result_sha256 ?? '', /^[a-f0-9]{64}$/);
  assert.equal(submitted.body.result?.lease, null);
  assert.ok(submitted.body.result?.artifacts.some((a) => a.path === artifact.path && a.sha256 === artifact.sha256));
});

test('Worker /bridge broker_rpc rejects forged principals and clamps role to peer', async () => {
  const env = await makeEnv();
  const badPrincipal = await bridgeCall(env, 'getTask', { task_id: 'd'.repeat(32) }, {
    principal_id: 'prin_ffffffffffffffffffffffffffffffff',
  });
  assert.equal(badPrincipal.status, 403);
  assert.equal(badPrincipal.body.error.code, 'FORBIDDEN_CAPABILITY');

  const wrongAgent = await bridgeCall(env, 'getTask', { task_id: 'd'.repeat(32) }, {
    agent_id: 'gemini',
  });
  assert.equal(wrongAgent.status, 403);

  const forgedParams = await bridgeCall(env, 'getTask', {
    task_id: 'd'.repeat(32),
    principal_id: 'prin_ffffffffffffffffffffffffffffffff',
  });
  assert.equal(forgedParams.status, 403);
  assert.equal(forgedParams.body.error.code, 'IDENTITY_SPOOF_REJECTED');

  const outsiderBroker = new MetaRpcD1BrokerPort(env.db);
  const outsiderTask = await outsiderBroker.createTask(
    { principal_id: GEMINI_ID, agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' },
    { idempotency_key: 'outsider.peer.task.001', target_agent: 'gemini', instructions: 'Not a ChatGPT task.', context: {} },
  );
  const deniedEvenWithOwnerClaim = await bridgeCall(env, 'getTask', {
    task_id: outsiderTask.task.task_id,
  }, { role: 'owner' });
  assert.equal(deniedEvenWithOwnerClaim.status, 403);
  assert.equal(deniedEvenWithOwnerClaim.body.error.code, 'FORBIDDEN_CAPABILITY');
});

test('Worker /bridge broker_rpc requires the existing Bearer bridge credential', async () => {
  const env = await makeEnv();
  const response = await worker.fetch(new Request('https://connector.test/bridge', {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: 'Bearer ' + 'x'.repeat(64) },
    body: JSON.stringify({
      action: 'broker_rpc',
      auth: { principal_id: env.bridgePrincipalId, agent_id: 'chatgpt', role: 'peer', auth_method: 'bridge_peer_relay' },
      method: 'getTask',
      params: { task_id: 'd'.repeat(32) },
    }),
  }), env.env);
  assert.equal(response.status, 401);
});


test('Worker /bridge broker_rpc recoverTasks returns only ChatGPT-targeted tasks', async () => {
  const env = await makeEnv();
  const created = await mcpCall(env, 'agent_task_create', {
    target_agent: 'chatgpt',
    instructions: 'Execute a guarded GNE stat task.',
    context: { payload: { operation: 'gne_fs_stat', arguments: { path: 'hello.txt' } } },
  }, 'stage2.bridge.recover.chatgpt.001');
  const chatgptTaskId = created.result.task.task_id;
  const dispatch = await mcpCall(env, 'agent_task_dispatch', {
    task_id: chatgptTaskId,
    adapter_id: 'chatgpt-windows-bridge',
  }, 'stage2.bridge.recover.dispatch.chatgpt.001');
  const ack = await mcpCall(env, 'agent_task_dispatch', {
    task_id: chatgptTaskId,
    outcome: 'ack',
    dispatch_id: dispatch.result.dispatch_id,
  }, 'stage2.bridge.recover.ack.chatgpt.001');
  assert.equal(ack.result.state, 'waiting_for_agent');

  const chatgptAuth = {
    principal_id: env.bridgePrincipalId,
    agent_id: 'chatgpt',
    role: 'peer',
    auth_method: 'bridge_peer_relay',
  };
  const broker = new MetaRpcD1BrokerPort(env.db);
  const geminiTask = await broker.createTask(chatgptAuth, {
    idempotency_key: 'stage2.bridge.recover.gemini.001',
    target_agent: 'gemini',
    instructions: 'This task belongs to Gemini, not the Windows bridge.',
    context: { payload: { operation: 'gne_fs_stat', arguments: { path: 'other.txt' } } },
  });
  const geminiDispatch = await broker.beginDispatch(chatgptAuth, geminiTask.task.task_id, 'gemini-adapter', {});
  await broker.recordDispatchOutcome(chatgptAuth, geminiTask.task.task_id, {
    dispatch_id: geminiDispatch.dispatch_id,
    outcome: 'ack',
  });

  const recovered = await bridgeCall(env, 'recoverTasks', {});
  assert.equal(recovered.status, 200, JSON.stringify(recovered.body));
  assert.equal(recovered.body.ok, true);
  assert.deepEqual(recovered.body.result.map((task) => task.task_id), [chatgptTaskId]);
  assert.equal(recovered.body.result[0].state, 'waiting_for_agent');
  assert.equal(recovered.body.result[0].recommended_action, 'claim_without_redispatch');
  assert.equal(Object.hasOwn(recovered.body.result[0], 'lease_token'), false);
  assert.equal(Object.hasOwn(recovered.body.result[0], 'queue_hash'), false);

  const malformed = await bridgeCall(env, 'recoverTasks', { task_id: chatgptTaskId });
  assert.equal(malformed.status, 400);
  const wrongAgent = await bridgeCall(env, 'recoverTasks', {}, { agent_id: 'gemini' });
  assert.equal(wrongAgent.status, 403);
});

async function mcpToolCall(env, toolName, toolArgs, queueToken = QUEUE_TOKEN) {
  const body = {
    jsonrpc: '2.0',
    id: 1,
    method: 'tools/call',
    params: {
      name: toolName,
      arguments: toolArgs,
    },
  };
  const response = await worker.fetch(new Request(
    'https://connector.test/gemini/q/' + queueToken + '/mcp',
    { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) },
  ), env.env);
  const data = await response.json();
  assert.equal(response.status, 200, JSON.stringify(data));
  assert.equal(data.jsonrpc, '2.0');
  return data.result;
}

test('Task 1: canonical agent_task_status retrieval, unknown ID, authorization, UUID rejection, and agent_task_get rejection', async () => {
  const env = await makeEnv();
  const geminiPrincipalId = await deriveWorkerPrincipalId(env.queueHash);

  const created = await mcpCall(env, 'gne_fs_stat', { path: 'hello.txt' }, 'stage2.status.test.001');
  assert.equal(created.ok, true);
  const taskId = created.result.task.task_id;
  assert.match(taskId, /^[0-9a-f]{32}$/);

  // 1. Canonical status retrieval via gw_call(agent_task_status), gw_call(broker_task_status), and gw_job_status(32-hex)
  const viaAgentTaskStatus = await mcpCall(env, 'agent_task_status', { task_id: taskId }, 'stage2.status.read.001');
  assert.equal(viaAgentTaskStatus.ok, true);
  assert.equal(viaAgentTaskStatus.operation, 'agent_task_status');
  assert.equal(viaAgentTaskStatus.result.task_id, taskId);
  assert.equal(viaAgentTaskStatus.result.authenticated_principal_id, geminiPrincipalId);
  assert.equal(viaAgentTaskStatus.result.local_gne, true);

  const viaBrokerTaskStatus = await mcpCall(env, 'broker_task_status', { task_id: taskId }, 'stage2.status.read.002');
  assert.equal(viaBrokerTaskStatus.ok, true);
  assert.equal(viaBrokerTaskStatus.operation, 'broker_task_status');
  assert.equal(viaBrokerTaskStatus.result.task_id, taskId);

  const viaGwJobStatus = await mcpToolCall(env, 'gw_job_status', { job_id: taskId });
  assert.equal(viaGwJobStatus.isError, undefined);
  assert.equal(viaGwJobStatus.structuredContent.ok, true);
  assert.equal(viaGwJobStatus.structuredContent.result.task_id, taskId);
  assert.deepEqual(JSON.parse(viaGwJobStatus.content[0].text), viaGwJobStatus.structuredContent);

  // 2. Nonexistent / legacy agent_task_get and broker_task_get are rejected as UNKNOWN_TOOL
  for (const legacyOp of ['agent_task_get', 'broker_task_get']) {
    const legacyRes = await mcpCall(env, legacyOp, { task_id: taskId }, `stage2.legacy.${legacyOp}`);
    assert.equal(legacyRes.ok, false);
    assert.equal(legacyRes.error.code, 'UNKNOWN_TOOL');
  }

  // 3. Unknown 32-hex task_id returns JOB_NOT_FOUND
  const unknownId = 'f'.repeat(32);
  const unknownViaCall = await mcpCall(env, 'agent_task_status', { task_id: unknownId }, 'stage2.status.unknown.001');
  assert.equal(unknownViaCall.ok, false);
  assert.equal(unknownViaCall.error.code, 'JOB_NOT_FOUND');

  const unknownViaGwJob = await mcpToolCall(env, 'gw_job_status', { job_id: unknownId });
  assert.equal(unknownViaGwJob.isError, true);
  assert.equal(unknownViaGwJob.structuredContent.error.code, 'JOB_NOT_FOUND');

  //Unknown ID via /bridge getTask returns 404 JOB_NOT_FOUND
  const unknownViaBridge = await bridgeCall(env, 'getTask', { task_id: unknownId });
  assert.equal(unknownViaBridge.status, 404);
  assert.equal(unknownViaBridge.body.error.code, 'JOB_NOT_FOUND');

  // 4. Arbitrary UUID is NEVER silently normalized to a 32-hex task_id
  const dashedUuidOfTaskId = `${taskId.slice(0, 8)}-${taskId.slice(8, 12)}-4${taskId.slice(13, 16)}-8${taskId.slice(17, 20)}-${taskId.slice(20, 32)}`;
  const uuidToBrokerStatus = await mcpCall(env, 'agent_task_status', { task_id: dashedUuidOfTaskId }, 'stage2.status.uuid.reject');
  assert.equal(uuidToBrokerStatus.ok, false);
  assert.equal(uuidToBrokerStatus.error.code, 'INVALID_ARGUMENTS');

  // 5. Cross-peer authorization enforcement on status read
  const broker = new MetaRpcD1BrokerPort(env.db);
  await assert.rejects(
    () => broker.invoke({
      principalId: 'prin_cccccccccccccccccccccccccccccccc',
      agent: 'gemini',
      roles: ['peer'],
      toolName: 'agent_task_status',
      args: { task_id: unknownId },
      idempotencyKey: 'stage2.status.notfound',
      correlation: {},
    }),
    (err) => err.code === 'JOB_NOT_FOUND',
  );
  // Insert a task where neither source_agent nor target_agent is 'gemini' (e.g. chatgpt -> chatgpt peer check via EdgeBroker)
  const selfChatgptTask = await broker.createTask(
    { principal_id: CHATGPT_ID, agent_id: 'chatgpt', role: 'peer', auth_method: 'bridge_peer_relay' },
    { idempotency_key: 'chatgpt.internal.001', target_agent: 'chatgpt', instructions: 'Internal chatgpt task', context: {} },
  );
  const crossPeerDenied = await mcpCall(env, 'agent_task_status', { task_id: selfChatgptTask.task.task_id }, 'stage2.status.authz.001');
  assert.equal(crossPeerDenied.ok, false);
  assert.equal(crossPeerDenied.error.code, 'FORBIDDEN_CAPABILITY');
});

test('Task 2: create -> recover -> claim auto-claim regression for local_gne queued tasks vs ordinary queued CUA tasks', async () => {
  const env = await makeEnv();

  // 1. Ordinary queued CUA task (created via agent_task_create without local_gne)
  const ordinaryCreated = await mcpCall(env, 'agent_task_create', {
    target_agent: 'chatgpt',
    instructions: 'Ordinary CUA task requiring dispatch ack before claim.',
    context: { payload: { operation: 'cua_wake_test', arguments: {} } },
  }, 'stage2.autoclaim.ordinary.001');
  assert.equal(ordinaryCreated.ok, true);
  const ordinaryTaskId = ordinaryCreated.result.task.task_id;
  assert.equal(ordinaryCreated.result.task.state, 'queued');
  assert.equal(ordinaryCreated.result.task.local_gne, false);

  // Ordinary queued task MUST NOT appear in recoverTasks and MUST NOT be claimable while queued
  const recoverBeforeGne = await bridgeCall(env, 'recoverTasks', {});
  assert.equal(recoverBeforeGne.status, 200);
  assert.deepEqual(recoverBeforeGne.body.result, []);

  const prematureClaim = await bridgeCall(env, 'claimTask', { task_id: ordinaryTaskId, leaseTtlMs: 300000 });
  assert.equal(prematureClaim.status, 409);
  assert.equal(prematureClaim.body.ok, false);
  assert.equal(prematureClaim.body.error.code, 'CLAIM_CONFLICT');

  // Caller attempting to spoof context.local_gne = true via agent_task_create is rejected
  const spoofedLocalGne = await mcpCall(env, 'agent_task_create', {
    target_agent: 'chatgpt',
    instructions: 'gw_call:gne_fs_stat',
    context: { local_gne: true, payload: { operation: 'gne_fs_stat', arguments: { path: 'hello.txt' } } },
  }, 'stage2.autoclaim.spoof.001');
  assert.equal(spoofedLocalGne.ok, false);
  assert.equal(spoofedLocalGne.error.code, 'IDENTITY_SPOOF_REJECTED');

  // Even if context_json in DB has string "true" instead of boolean true, recoverTasks & claimTask reject it
  const broker = new MetaRpcD1BrokerPort(env.db);
  const stringFlagTask = await broker.createTask(
    { principal_id: GEMINI_ID, agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' },
    {
      idempotency_key: 'stage2.autoclaim.stringflag.001',
      target_agent: 'chatgpt',
      instructions: 'gw_call:gne_fs_stat',
      context: { local_gne: 'true', payload: { operation: 'gne_fs_stat', arguments: { path: 'hello.txt' } } },
    },
  );
  const recoverWithStringFlag = await bridgeCall(env, 'recoverTasks', {});
  assert.deepEqual(recoverWithStringFlag.body.result, []);
  const claimStringFlag = await bridgeCall(env, 'claimTask', { task_id: stringFlagTask.task.task_id, leaseTtlMs: 300000 });
  assert.equal(claimStringFlag.status, 409);
  assert.equal(claimStringFlag.body.error.code, 'CLAIM_CONFLICT');

  // 2. Local GNE queued task created via gw_call(gne_*) with idempotency deduplication
  const gneCreated = await mcpCall(env, 'gne_fs_read', { path: 'README.md', offset: 0, length: 128 }, 'stage2.autoclaim.gne.001');
  assert.equal(gneCreated.ok, true);
  assert.equal(gneCreated.result.deduplicated, false);
  const gneTaskId = gneCreated.result.task.task_id;
  assert.equal(gneCreated.result.task.state, 'queued');
  assert.equal(gneCreated.result.task.local_gne, true);

  const gneDedup = await mcpCall(env, 'gne_fs_read', { path: 'README.md', offset: 0, length: 128 }, 'stage2.autoclaim.gne.001');
  assert.equal(gneDedup.ok, true);
  assert.equal(gneDedup.result.deduplicated, true);
  assert.equal(gneDedup.result.task.task_id, gneTaskId);

  // Manual beginDispatch on a local_gne task is blocked (auto-claim only)
  const manualDispatch = await mcpCall(env, 'agent_task_dispatch', { task_id: gneTaskId }, 'stage2.autoclaim.nodispatch.001');
  assert.equal(manualDispatch.ok, false);

  // 3. recoverTasks surfaces ONLY the local_gne === true queued task (both via /bridge RPC and D1BrokerPort.recoverTasks)
  const directRecovered = await broker.recoverTasks({
    principal_id: env.bridgePrincipalId,
    agent_id: 'chatgpt',
    role: 'peer',
    auth_method: 'bridge_peer_relay',
  });
  assert.deepEqual(directRecovered.map((t) => t.task_id), [gneTaskId]);

  const bridgeRecovered = await bridgeCall(env, 'recoverTasks', {});
  assert.equal(bridgeRecovered.status, 200);
  assert.deepEqual(bridgeRecovered.body.result.map((t) => t.task_id), [gneTaskId]);
  assert.equal(bridgeRecovered.body.result[0].state, 'queued');
  assert.equal(bridgeRecovered.body.result[0].recommended_action, 'claim_without_redispatch');

  // Wrong target agent cannot claim the queued local_gne task
  await assert.rejects(
    () => broker.claimTask(
      { principal_id: GEMINI_ID, agent_id: 'gemini', role: 'peer', auth_method: 'connector_token' },
      gneTaskId,
      { leaseTtlMs: 300000 },
    ),
    (err) => err.code === 'WRONG_TARGET_AGENT',
  );

  // 4. First claim succeeds atomically, increments attempts to 1, acks wake event, and binds lease
  const firstClaim = await bridgeCall(env, 'claimTask', { task_id: gneTaskId, leaseTtlMs: 300000 });
  assert.equal(firstClaim.status, 200, JSON.stringify(firstClaim.body));
  assert.equal(firstClaim.body.ok, true);
  assert.equal(firstClaim.body.result.state, 'claimed');
  assert.equal(firstClaim.body.result.attempts, 1);
  assert.equal(firstClaim.body.result.lease.owner_agent, 'chatgpt');
  assert.equal(firstClaim.body.result.lease.owner_principal_id, env.bridgePrincipalId);
  assert.match(firstClaim.body.result.lease.lease_token, /^[0-9a-f]{32}$/);

  const wakeRow = env.db.raw.prepare('SELECT status FROM agent_wake_events WHERE task_id = ?').get(gneTaskId);
  assert.equal(wakeRow.status, 'acked');

  // 5. Second claim is rejected (no replay / CAS conflict)
  const secondClaim = await bridgeCall(env, 'claimTask', { task_id: gneTaskId, leaseTtlMs: 300000 });
  assert.equal(secondClaim.status, 409);
  assert.equal(secondClaim.body.ok, false);
  assert.equal(secondClaim.body.error.code, 'CLAIM_CONFLICT');

  // 6. Ordinary CUA task becomes claimable ONLY after dispatch -> ack transitions it to waiting_for_agent
  const disp = await mcpCall(env, 'agent_task_dispatch', { task_id: ordinaryTaskId, adapter_id: 'cua-adapter' }, 'stage2.autoclaim.ord.disp');
  await mcpCall(env, 'agent_task_dispatch', { task_id: ordinaryTaskId, outcome: 'ack', dispatch_id: disp.result.dispatch_id }, 'stage2.autoclaim.ord.ack');
  const ordinaryClaim = await bridgeCall(env, 'claimTask', { task_id: ordinaryTaskId, leaseTtlMs: 300000 });
  assert.equal(ordinaryClaim.status, 200);
  assert.equal(ordinaryClaim.body.result.state, 'claimed');
});

test('Task 3: requester identity contract binds server-authenticated principal, blocks context_json override, and fixes bridge peer identity', async () => {
  const env = await makeEnv();
  const geminiPrincipalId = await deriveWorkerPrincipalId(env.queueHash);

  // 1. Task created by Gemini MCP carries Gemini's server-derived principal in D1 and wire DTO
  const geminiCreated = await mcpCall(env, 'gne_fs_stat', { path: 'hello.txt' }, 'stage2.identity.gemini.001');
  assert.equal(geminiCreated.ok, true);
  const geminiTaskId = geminiCreated.result.task.task_id;
  assert.equal(geminiCreated.result.task.authenticated_principal_id, geminiPrincipalId);
  assert.equal(geminiCreated.result.task.source_agent, 'gemini');
  assert.equal(Object.hasOwn(geminiCreated.result.task, 'authenticated_principal_json'), false, 'wire DTO must strip raw authenticated_principal_json');

  const d1GeminiRow = env.db.raw.prepare('SELECT authenticated_principal_id, authenticated_principal_json FROM agent_tasks WHERE task_id = ?').get(geminiTaskId);
  assert.equal(d1GeminiRow.authenticated_principal_id, geminiPrincipalId);
  assert.deepEqual(JSON.parse(d1GeminiRow.authenticated_principal_json), {
    principal_id: geminiPrincipalId,
    agent_id: 'gemini',
    role: 'peer',
    auth_method: 'connector_token',
  });

  // 2. Task created by Windows Bridge via /bridge broker_rpc fixes identity to ChatGPT peer (bridge_peer_relay), ignoring role/auth_method spoofing
  const bridgeCreated = await bridgeCall(env, 'createTask', {
    idempotency_key: 'stage2.identity.bridge.001',
    target_agent: 'gemini',
    instructions: 'Bridge peer task to Gemini',
    context: { payload: { note: 'safe' } },
  }, {
    role: 'owner',
    auth_method: 'spoofed_owner_token',
  });
  assert.equal(bridgeCreated.status, 200, JSON.stringify(bridgeCreated.body));
  const bridgeTaskId = bridgeCreated.body.result.task_id;
  assert.equal(bridgeCreated.body.result.authenticated_principal_id, env.bridgePrincipalId);
  assert.equal(bridgeCreated.body.result.source_agent, 'chatgpt');
  assert.equal(Object.hasOwn(bridgeCreated.body.result, 'authenticated_principal_json'), false);

  const d1BridgeRow = env.db.raw.prepare('SELECT authenticated_principal_id, authenticated_principal_json FROM agent_tasks WHERE task_id = ?').get(bridgeTaskId);
  assert.equal(d1BridgeRow.authenticated_principal_id, env.bridgePrincipalId);
  assert.deepEqual(JSON.parse(d1BridgeRow.authenticated_principal_json), {
    principal_id: env.bridgePrincipalId,
    agent_id: 'chatgpt',
    role: 'peer',
    auth_method: 'bridge_peer_relay',
  });

  // 3. Deeply nested identity spoofing in context is rejected at MetaRpcD1BrokerPort boundary
  for (const badKey of ['authenticated_principal_id', 'authenticated_principal_json', 'requester_principal_id', 'principal_id', 'role', 'agent_id']) {
    const nestedSpoof = await mcpCall(env, 'agent_task_create', {
      target_agent: 'chatgpt',
      instructions: 'Nested spoof attempt',
      context: { payload: { meta: { [badKey]: 'prin_ffffffffffffffffffffffffffffffff' } } },
    }, `stage2.identity.nested.${badKey}`);
    assert.equal(nestedSpoof.ok, false);
    assert.equal(nestedSpoof.error.code, 'IDENTITY_SPOOF_REJECTED');
  }

  // 4. Even if context_json in D1 contains forged identity keys, hydrateWireTask / getTask never allows context_json to override authenticated_principal_id or source_agent
  env.db.raw.prepare('UPDATE agent_tasks SET context_json = ? WHERE task_id = ?').run(
    JSON.stringify({
      authenticated_principal_id: 'prin_00000000000000000000000000000000',
      authenticated_principal_json: '{"principal_id":"prin_00000000000000000000000000000000","agent_id":"owner","role":"owner"}',
      source_agent: 'owner',
      payload: {
        operation: 'gne_fs_stat',
        arguments: { path: 'hello.txt' },
        authenticated_principal_id: 'prin_00000000000000000000000000000000',
      },
    }),
    geminiTaskId,
  );
  const fetchedByBridge = await bridgeCall(env, 'getTask', { task_id: geminiTaskId });
  assert.equal(fetchedByBridge.status, 200);
  assert.equal(fetchedByBridge.body.result.authenticated_principal_id, geminiPrincipalId);
  assert.equal(fetchedByBridge.body.result.source_agent, 'gemini');
  assert.equal(Object.hasOwn(fetchedByBridge.body.result, 'authenticated_principal_json'), false);
});

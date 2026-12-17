import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import {
  createConnectorMetaRpcAdapterV3,
  LEGACY_TOOL_COUNT,
  TOTAL_TOOLS_EXPOSED,
} from '../stage2_meta_rpc_v3/connector-meta-rpc-v3.mjs';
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

function makeBridgePort() {
  const taskTools = [
    'get_task', 'read_context', 'list_task_files', 'read_task_file',
    'write_output_file', 'get_file_hash', 'submit_result',
  ].map((name) => ({ name }));
  const queueTool = { name: 'get_next_task' };
  const cancelTool = { name: 'gateway_call_cancel' };
  const gatewayTools = [{
    name: 'gateway_system_status',
    description: 'Read system status.',
    inputSchema: { type: 'object', properties: {}, additionalProperties: false },
  }];
  const opByToolName = new Map([['gateway_system_status', 'system_status']]);
  for (let i = 0; i < 76; i++) {
    const name = `gateway_stub_${i}`;
    gatewayTools.push({
      name,
      description: `Stub ${i}`,
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    });
    opByToolName.set(name, `stub_${i}`);
  }
  const existing86Tools = [queueTool, ...taskTools, ...gatewayTools, cancelTool];
  assert.equal(existing86Tools.length, LEGACY_TOOL_COUNT);
  const forwarded = [];
  const bridgePort = {
    existing86Tools,
    gatewayTools,
    opByToolName,
    deniedOperations: new Set(['gemini_queue_enqueue']),
    mutatingOperations: new Set(),
    async getBridgeHealth() {
      return { device_id: 'yosif-pc', online: true, last_seen: '2026-12-16T00:00:00.000Z', pending_count: 0 };
    },
    async callGatewayTool(_db, name, args) {
      forwarded.push({ name, args });
      return { content: [{ type: 'text', text: JSON.stringify({ ok: true, name, args }) }], structuredContent: { ok: true, name, args } };
    },
    async cancelGatewayJob(_db, jobId) {
      return { content: [{ type: 'text', text: jobId }], structuredContent: { job_id: jobId, status: 'cancelled' } };
    },
  };
  return { bridgePort, forwarded };
}

test('Worker v3 + MetaRpcD1BrokerPort: Meta-RPC gw_call reaches persistent D1 task lifecycle', async () => {
  let nowMs = 1_800_000_000_000;
  const db = new FakeD1Binding();
  const brokerPort = new MetaRpcD1BrokerPort(db, { now: () => nowMs });
  const { bridgePort, forwarded } = makeBridgePort();
  const adapter = createConnectorMetaRpcAdapterV3({ bridgePort, brokerPort });
  const queue = { queue_hash: 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90' };

  const listed = adapter.listTools({ isQueueRoute: true, taskTools: [] });
  assert.equal(listed.length, TOTAL_TOOLS_EXPOSED);

  const created = await adapter.handleToolCall({
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'chatgpt', now: nowMs,
    args: {
      tool_name: 'agent_task_create',
      arguments: { target_agent: 'gemini', instructions: 'Run the integrated D1 broker test.' },
      idempotency_key: 'stage2:worker:d1:001',
      correlation: { correlation_id: 'corr:worker:d1:001', hop_count: 0, max_hops: 4 },
    },
  });
  assert.equal(created.isError, undefined);
  assert.equal(created.structuredContent.ok, true);
  assert.equal(created.structuredContent.plane, 'd1_broker_port');
  const taskId = created.structuredContent.result.task.task_id;
  assert.match(taskId, /^[0-9a-f]{32}$/);
  assert.equal(created.structuredContent.result.task.state, 'queued');

  const status = await adapter.handleToolCall({
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'chatgpt', now: nowMs,
    args: {
      tool_name: 'agent_task_status',
      arguments: { task_id: taskId },
      idempotency_key: 'stage2:worker:d1:002',
    },
  });
  assert.equal(status.structuredContent.result.state, 'queued');

  const health = await adapter.handleToolCall({
    db, queue, name: 'gw_status', roles: ['peer'], agent: 'chatgpt', now: nowMs, args: {},
  });
  assert.equal(health.structuredContent.total_tools_exposed, TOTAL_TOOLS_EXPOSED);
  assert.equal(health.structuredContent.broker_port.counts_by_state.queued, 1);

  const legacy = await adapter.handleToolCall({
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'chatgpt', now: nowMs,
    args: {
      tool_name: 'gateway_system_status',
      arguments: {},
      idempotency_key: 'stage2:legacy:001',
    },
  });
  assert.equal(legacy.structuredContent.name, 'gateway_system_status');
  assert.equal(forwarded.length, 1);
  assert.match(forwarded[0].args.request_id, /^gw_[a-f0-9]{40}$/);
});

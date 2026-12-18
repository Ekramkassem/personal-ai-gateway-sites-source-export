import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import {
  createConnectorMetaRpcAdapterV3,
  GNE_TOOL_SCHEMAS,
  LEGACY_TOOL_COUNT,
  TOTAL_TOOLS_EXPOSED,
} from '../../dist/server/connector-meta-rpc-v3.mjs';
import {
  gatewayTools,
  gatewayCallCancelTool,
  gatewayToolCall,
  gatewayCallCancel,
  gatewayOpByToolName,
  DENIED_OPERATIONS,
  MUTATING_OPERATIONS,
} from '../../dist/server/gateway-bridge.mjs';
import { MetaRpcD1BrokerPort } from '../../dist/server/agent-task-broker/meta_rpc_d1_broker_port.mjs';

const MIGRATION_SQL = [
  fs.readFileSync(path.resolve(import.meta.dirname, '../../dist/.openai/drizzle/0003_agent_task_broker.sql'), 'utf8'),
  fs.readFileSync(path.resolve(import.meta.dirname, '../../dist/.openai/drizzle/0004_agent_task_broker_backfill.sql'), 'utf8'),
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

const taskTools = [
  { name: 'get_task' },
  { name: 'read_context' },
  { name: 'list_task_files' },
  { name: 'read_task_file' },
  { name: 'write_output_file' },
  { name: 'get_file_hash' },
  { name: 'submit_result' },
];
const queueTool = { name: 'get_next_task' };
const existing86Tools = [queueTool, ...taskTools, ...gatewayTools, gatewayCallCancelTool];
assert.equal(gatewayTools.length, 77);
assert.equal(existing86Tools.length, LEGACY_TOOL_COUNT);

function makeBridgePort() {
  const bridgePort = {
    existing86Tools,
    gatewayTools,
    opByToolName: gatewayOpByToolName,
    deniedOperations: DENIED_OPERATIONS,
    mutatingOperations: MUTATING_OPERATIONS,
    async getBridgeHealth(_db, _queueHash, _now) {
      return {
        device_id: 'yosif-pc',
        online: true,
        last_seen: '2026-12-16T00:00:00.000Z',
        pending_count: 0,
      };
    },
    callGatewayTool: gatewayToolCall,
    async cancelGatewayJob(db, jobId, now, queueHash) {
      return gatewayCallCancel(db, { job_id: jobId }, now, queueHash);
    },
  };
  return bridgePort;
}

test('Worker v3 + actual Gateway registry + MetaRpcD1BrokerPort: queue route preserves 86 and adds five', async () => {
  let nowMs = 1_800_000_000_000;
  const db = new FakeD1Binding();
  const brokerPort = new MetaRpcD1BrokerPort(db, { now: () => nowMs });
  const bridgePort = makeBridgePort();
  const adapter = createConnectorMetaRpcAdapterV3({ bridgePort, brokerPort });
  const queue = { queue_hash: 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90' };

  const listed = adapter.listTools({ isQueueRoute: true, taskTools });
  assert.equal(listed.length, TOTAL_TOOLS_EXPOSED);
  assert.equal(listed.filter((tool) => tool.name === 'gw_status').length, 1);
  assert.equal(listed.filter((tool) => tool.name === 'gateway_remote_ping').length, 1);
  assert.equal(adapter.listTools({ isQueueRoute: false, taskTools }).length, taskTools.length);

  const created = await adapter.handleToolCall({
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: {
      tool_name: 'agent_task_create',
      arguments: { target_agent: 'chatgpt', instructions: 'Run the integrated D1 broker test.' },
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
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: {
      tool_name: 'agent_task_status',
      arguments: { task_id: taskId },
      idempotency_key: 'stage2:worker:d1:002',
    },
  });
  assert.equal(status.structuredContent.result.state, 'queued');

  const health = await adapter.handleToolCall({
    db, queue, name: 'gw_status', roles: ['peer'], agent: 'gemini', now: nowMs, args: {},
  });
  assert.equal(health.structuredContent.total_tools_exposed, TOTAL_TOOLS_EXPOSED);
  assert.equal(health.structuredContent.broker_port.counts_by_state.queued, 1);

  const catalog = await adapter.handleToolCall({
    db, queue, name: 'gw_catalog', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: { include_schemas: true },
  });
  assert.equal(catalog.structuredContent.count, gatewayTools.length + Object.keys(GNE_TOOL_SCHEMAS).length);
  assert.equal(catalog.structuredContent.total_tools_exposed, TOTAL_TOOLS_EXPOSED);
  assert.equal(catalog.structuredContent.brokered_gne_operations, Object.keys(GNE_TOOL_SCHEMAS).length);
  assert.equal(catalog.structuredContent.tools.filter((tool) => tool.scope === 'brokered_gne').length, Object.keys(GNE_TOOL_SCHEMAS).length);
  assert.equal(catalog.structuredContent.tools.some((tool) => tool.operation === 'gemini_queue_enqueue'), false);
  assert.equal(adapter.listTools({ isQueueRoute: true, taskTools }).length, TOTAL_TOOLS_EXPOSED);

  const gneCatalog = await adapter.handleToolCall({
    db, queue, name: 'gw_catalog', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: { category: 'gne', include_schemas: true },
  });
  assert.equal(gneCatalog.structuredContent.count, Object.keys(GNE_TOOL_SCHEMAS).length);
  assert.equal(
    GNE_TOOL_SCHEMAS.gne_coding_project_discover.properties.max_files.maximum,
    2500,
  );
  const statTool = gneCatalog.structuredContent.tools.find((tool) => tool.name === 'gne_fs_stat');
  assert.equal(statTool.scope, 'brokered_gne');
  assert.equal(statTool.mutating, false);
  assert.deepEqual(statTool.input_schema.required, ['path']);

  const uiceNames = [
    'gne_coding_project_discover',
    'gne_coding_task_classify',
    'gne_coding_plan_build',
    'gne_coding_session_create',
    'gne_coding_session_status',
    'gne_coding_session_record',
  ];
  for (const name of uiceNames) {
    const tool = gneCatalog.structuredContent.tools.find((entry) => entry.name === name);
    assert.ok(tool, `missing brokered UICE tool: ${name}`);
    assert.equal(tool.scope, 'brokered_gne');
    assert.equal(tool.local_policy_enforced, true);
  }
  assert.equal(gneCatalog.structuredContent.tools.find((entry) => entry.name === 'gne_coding_session_create').mutating, true);
  assert.equal(gneCatalog.structuredContent.tools.find((entry) => entry.name === 'gne_coding_session_record').mutating, true);
  assert.equal(gneCatalog.structuredContent.tools.find((entry) => entry.name === 'gne_coding_session_status').mutating, false);
  assert.deepEqual(
    gneCatalog.structuredContent.tools.find((entry) => entry.name === 'gne_coding_project_discover').input_schema.required,
    ['project_root'],
  );

  const hostFileCatalog = await adapter.handleToolCall({
    db, queue, name: 'gw_catalog', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: { category: 'host_file' },
  });
  assert.equal(hostFileCatalog.structuredContent.tools.some((tool) => tool.name === 'gne_fs_stat'), true);

  const queryCatalog = await adapter.handleToolCall({
    db, queue, name: 'gw_catalog', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: { query: 'gne_fs_stat' },
  });
  assert.equal(queryCatalog.structuredContent.count, 1);

  // A GNE gw_call must create a real D1 AgentTaskBroker task, not gateway_calls.
  const uiceBrokerCall = await adapter.handleToolCall({
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: {
      tool_name: 'gne_coding_task_classify',
      arguments: { description: 'UICE AgentTaskBroker integration regression' },
      idempotency_key: 'stage2:worker:d1:uice-gne:001',
      correlation: { correlation_id: 'corr:worker:d1:uice-gne:001', hop_count: 0, max_hops: 4 },
    },
  });
  assert.equal(uiceBrokerCall.isError, undefined);
  assert.equal(uiceBrokerCall.structuredContent.ok, true);
  assert.equal(uiceBrokerCall.structuredContent.plane, 'd1_broker_port');
  const uiceTaskId = uiceBrokerCall.structuredContent.result.task.task_id;
  assert.match(uiceTaskId, /^[0-9a-f]{32}$/);
  assert.equal(uiceBrokerCall.structuredContent.result.task.state, 'queued');
  assert.equal(uiceBrokerCall.structuredContent.result.task.target_agent, 'chatgpt');

  const uiceTaskStatus = await adapter.handleToolCall({
    db, queue, name: 'gw_job_status', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: { job_id: uiceTaskId },
  });
  assert.equal(uiceTaskStatus.structuredContent.result.state, 'queued');

  const uiceTaskCancelled = await adapter.handleToolCall({
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: {
      tool_name: 'agent_task_cancel',
      arguments: { task_id: uiceTaskId, reason: 'Synthetic integration test cleanup.' },
      idempotency_key: 'stage2:worker:d1:uice-gne:cancel',
    },
  });
  assert.equal(uiceTaskCancelled.structuredContent.result.state, 'cancelled');

  const legacy = await adapter.handleToolCall({
    db, queue, name: 'gw_call', roles: ['peer'], agent: 'gemini', now: nowMs,
    args: {
      tool_name: 'gateway_remote_ping',
      arguments: { challenge: 'actual-gateway-bridge-ping' },
      idempotency_key: 'stage2:legacy:001',
    },
  });
  assert.equal(legacy.structuredContent.challenge, 'actual-gateway-bridge-ping');
  assert.equal(legacy.structuredContent.connection_status, 'connected');
});

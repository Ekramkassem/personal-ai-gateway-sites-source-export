import test from 'node:test';
import assert from 'node:assert/strict';
import { createConnectorMetaRpcAdapterV3 } from '../../dist/server/connector-meta-rpc-v3.mjs';

test('gw_call routes gne_* operations through brokerPort.invoke as agent_task_create', async () => {
  let brokerCalls = [];
  let legacyCalls = [];
  const existing86Tools = [
    {
      name: 'gateway_device_status',
      description: 'status',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    },
    ...Array.from({ length: 85 }, (_, i) => ({
      name: `gateway_dummy_${i}`,
      description: 'dummy',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    })),
  ];
  const adapter = createConnectorMetaRpcAdapterV3({
    bridgePort: {
      existing86Tools,
      gatewayTools: [existing86Tools[0]],
      opByToolName: new Map(),
      mutatingOperations: new Set(),
      deniedOperations: new Set(),
      getMetaRpcTools: () => [
        { name: 'gw_status', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
        { name: 'gw_catalog', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
        {
          name: 'gw_call',
          inputSchema: {
            type: 'object',
            required: ['tool_name', 'arguments', 'idempotency_key'],
            properties: {
              tool_name: { type: 'string' },
              arguments: { type: 'object' },
              idempotency_key: { type: 'string' },
              correlation: { type: 'object' },
            },
            additionalProperties: false,
          },
        },
        { name: 'gw_job_status', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
        { name: 'gw_job_cancel', inputSchema: { type: 'object', properties: {}, additionalProperties: false } },
      ],
      async getBridgeHealth() {
        return { ok: true };
      },
      async callGatewayTool(_db, toolName, args) {
        legacyCalls.push({ toolName, args });
        return { content: [{ type: 'text', text: JSON.stringify({ ok: true }) }], structuredContent: { ok: true } };
      },
      async cancelGatewayJob(_db, jobId) {
        legacyCalls.push({ toolName: 'cancelGatewayJob', args: { job_id: jobId } });
        return { content: [{ type: 'text', text: JSON.stringify({ ok: true }) }], structuredContent: { ok: true } };
      },
    },
    brokerPort: {
      async invoke(req) {
        brokerCalls.push(req);
        return { ok: true, task_id: 'a'.repeat(32), status: 'queued' };
      },
    },
  });
  const legacyTools = [
    {
      name: 'gateway_device_status',
      description: 'status',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    },
  ];

  const statusLocal = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_status',
    args: {},
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.ok(statusLocal.structuredContent.principal_id);
  const catalogLocal = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_catalog',
    args: {},
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.ok(Array.isArray(catalogLocal.structuredContent.tools));
  assert.equal(brokerCalls.length, 0);
  assert.equal(legacyCalls.length, 0);

  const gneRes = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_call',
    args: {
      tool_name: 'gne_fs_stat',
      arguments: { path: 'hello.txt' },
      idempotency_key: 'idem-gne-1',
    },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.equal(gneRes.structuredContent.ok, true);
  assert.equal(legacyCalls.length, 0);
  assert.equal(brokerCalls.length, 1);
  assert.equal(brokerCalls[0].toolName, 'agent_task_create');
  assert.equal(brokerCalls[0].args.target_agent, 'chatgpt');
  assert.equal(brokerCalls[0].args.instructions, 'gw_call:gne_fs_stat');
  assert.deepEqual(brokerCalls[0].args.context, {
    payload: { operation: 'gne_fs_stat', arguments: { path: 'hello.txt' } },
  });

  const legacyRes = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_call',
    args: {
      tool_name: 'gateway_device_status',
      arguments: {},
      idempotency_key: 'idem-legacy-1',
    },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.equal(legacyRes.structuredContent.ok, true);
  assert.equal(legacyCalls.length, 1);

  const unknownRes = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_call',
    args: {
      tool_name: 'nonexistent_tool',
      arguments: {},
      idempotency_key: 'idem-unknown-1',
    },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.equal(unknownRes.structuredContent.ok, false);
  assert.equal(unknownRes.structuredContent.error.code, 'UNKNOWN_TOOL');

  const statusRes = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_job_status',
    args: { job_id: 'a'.repeat(32) },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.equal(statusRes.structuredContent.ok, true);
  assert.equal(brokerCalls[1].toolName, 'agent_task_status');
  assert.equal(brokerCalls[1].args.task_id, 'a'.repeat(32));

  const cancelRes = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_job_cancel',
    args: { job_id: 'a'.repeat(32), reason: 'stop' },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.equal(cancelRes.structuredContent.ok, true);
  assert.equal(brokerCalls[2].toolName, 'agent_task_cancel');
  assert.equal(brokerCalls[2].args.task_id, 'a'.repeat(32));
  assert.equal(brokerCalls[0].principalId, brokerCalls[1].principalId);
  assert.equal(brokerCalls[1].principalId, brokerCalls[2].principalId);

  const uuid = '11111111-1111-4111-8111-111111111111';
  const legacyStatus = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_job_status',
    args: { job_id: uuid },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.equal(legacyStatus.structuredContent.ok, true);
  const legacyCancel = await adapter.handleToolCall({
    isQueueRoute: true,
    name: 'gw_job_cancel',
    args: { job_id: uuid },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
    legacyTools,
  });
  assert.equal(legacyCancel.structuredContent.ok, true);
  assert.equal(legacyCalls[1].toolName, 'gateway_job_status');
  assert.equal(legacyCalls[2].toolName, 'cancelGatewayJob');
});

test('gw_job_status and gw_call strictly route 32-hex task_id to canonical agent_task_status, reject arbitrary UUID as task_id, and never call agent_task_get', async () => {
  const brokerCalls = [];
  const legacyCalls = [];
  const existing86Tools = [
    {
      name: 'gateway_device_status',
      description: 'status',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    },
    ...Array.from({ length: 85 }, (_, i) => ({
      name: `gateway_dummy_${i}`,
      description: 'dummy',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    })),
  ];
  const makeBridge = () => ({
    existing86Tools,
    gatewayTools: [existing86Tools[0]],
    opByToolName: new Map(),
    mutatingOperations: new Set(),
    deniedOperations: new Set(),
    async getBridgeHealth() { return { ok: true }; },
    async callGatewayTool(_db, toolName, args) {
      legacyCalls.push({ toolName, args });
      return {
        isError: true,
        content: [{ type: 'text', text: JSON.stringify({ ok: false, error: { code: 'JOB_NOT_FOUND', message: 'Unknown job', retryable: false } }) }],
        structuredContent: { ok: false, error: { code: 'JOB_NOT_FOUND', message: 'Unknown job', retryable: false } },
      };
    },
    async cancelGatewayJob(_db, jobId) {
      legacyCalls.push({ toolName: 'cancelGatewayJob', args: { job_id: jobId } });
      return { content: [{ type: 'text', text: '{}' }], structuredContent: {} };
    },
  });

  // Without brokerPort, 32-hex task_id fails closed with PLANE_MISMATCH rather than silently falling back to gateway_calls.
  const noBrokerAdapter = createConnectorMetaRpcAdapterV3({ bridgePort: makeBridge(), brokerPort: null });
  const planeErr = await noBrokerAdapter.handleToolCall({
    name: 'gw_job_status',
    args: { job_id: 'f'.repeat(32) },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
  });
  assert.equal(planeErr.isError, true);
  assert.equal(planeErr.structuredContent.error.code, 'PLANE_MISMATCH');
  assert.equal(legacyCalls.length, 0);

  // With brokerPort throwing error (e.g. JOB_NOT_FOUND / FORBIDDEN_CAPABILITY), gw_job_status returns structured dualErr.
  const errAdapter = createConnectorMetaRpcAdapterV3({
    bridgePort: makeBridge(),
    brokerPort: {
      async invoke(req) {
        brokerCalls.push(req);
        if (req.args.task_id === '0'.repeat(32)) {
          throw Object.assign(new Error('Task not found.'), { code: 'JOB_NOT_FOUND', retryable: false, status: 404 });
        }
        if (req.args.task_id === '1'.repeat(32)) {
          throw Object.assign(new Error('Forbidden cross-peer access.'), { code: 'FORBIDDEN_CAPABILITY', retryable: false, status: 403 });
        }
        return { ok: true, plane: 'd1_broker_port', operation: req.toolName, result: { task_id: req.args.task_id, state: 'queued' } };
      },
    },
  });

  const notFound = await errAdapter.handleToolCall({
    name: 'gw_job_status',
    args: { job_id: '0'.repeat(32) },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
  });
  assert.equal(notFound.isError, true);
  assert.equal(notFound.structuredContent.error.code, 'JOB_NOT_FOUND');

  const forbidden = await errAdapter.handleToolCall({
    name: 'gw_job_status',
    args: { job_id: '1'.repeat(32) },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
  });
  assert.equal(forbidden.isError, true);
  assert.equal(forbidden.structuredContent.error.code, 'FORBIDDEN_CAPABILITY');

  assert.ok(brokerCalls.every((c) => c.toolName === 'agent_task_status'));
  assert.ok(brokerCalls.every((c) => c.toolName !== 'agent_task_get'));

  // Arbitrary UUID passed to gw_job_status routes explicitly to gateway_job_status, NEVER normalized to 32-hex task_id.
  const arbitraryUuid = '22222222-2222-4222-8222-222222222222';
  const beforeBrokerCount = brokerCalls.length;
  await errAdapter.handleToolCall({
    name: 'gw_job_status',
    args: { job_id: arbitraryUuid },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
  });
  assert.equal(brokerCalls.length, beforeBrokerCount);
  assert.equal(legacyCalls.length, 1);
  assert.equal(legacyCalls[0].toolName, 'gateway_job_status');
  assert.equal(legacyCalls[0].args.job_id, arbitraryUuid);

  // All 19 canonical GNE tools route via localGne: true, while unknown gne_* fails closed.
  const writeGne = await errAdapter.handleToolCall({
    name: 'gw_call',
    args: {
      tool_name: 'gne_fs_write',
      arguments: { path: 'notes.txt', content: 'hello' },
      idempotency_key: 'idem-gne-write-1',
    },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
  });
  assert.equal(writeGne.structuredContent.ok, true);
  assert.equal(brokerCalls.at(-1).toolName, 'agent_task_create');
  assert.equal(brokerCalls.at(-1).args.instructions, 'gw_call:gne_fs_write');

  const unknownGne = await errAdapter.handleToolCall({
    name: 'gw_call',
    args: {
      tool_name: 'gne_nonexistent_op',
      arguments: {},
      idempotency_key: 'idem-gne-bad-1',
    },
    queue: { queue_hash: 'a'.repeat(64) },
    db: {},
    now: 1700000000,
  });
  assert.equal(unknownGne.isError, true);
  assert.equal(unknownGne.structuredContent.error.code, 'UNKNOWN_TOOL');
});

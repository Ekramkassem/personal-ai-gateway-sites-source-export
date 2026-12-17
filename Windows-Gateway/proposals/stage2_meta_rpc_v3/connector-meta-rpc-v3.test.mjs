import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import {
  createConnectorMetaRpcAdapterV3,
  deriveWorkerPrincipalId,
  deriveWorkerGatewayRequestId,
  GATEWAY_REQUEST_ID_RE,
  LEGACY_TOOL_COUNT,
  TOTAL_TOOLS_EXPOSED,
} from './connector-meta-rpc-v3.mjs';

const RAW_QUEUE_HASH = 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90';

function makeBridgePortFixture() {
  const queueTool = { name: 'get_next_task' };
  const taskTools = [
    'get_task', 'read_context', 'list_task_files', 'read_task_file',
    'write_output_file', 'get_file_hash', 'submit_result',
  ].map((name) => ({ name }));
  const cancelTool = { name: 'gateway_call_cancel' };

  const gatewayTools = [
    {
      name: 'gateway_device_status',
      description: 'Read last contact and online status (empty {} args only)',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    },
    {
      name: 'gateway_remote_ping',
      description: 'Echo challenge',
      inputSchema: {
        type: 'object',
        required: ['challenge'],
        properties: { challenge: { type: 'string', minLength: 1, maxLength: 256 } },
        additionalProperties: false,
      },
    },
    {
      name: 'gateway_system_status',
      description: 'Read system status',
      inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    },
    {
      name: 'gateway_desktop_job_submit',
      description: 'Nested desktop schema tool',
      inputSchema: {
        type: 'object',
        required: ['job_id', 'operation', 'args'],
        properties: {
          job_id: { type: 'string', pattern: '^[0-9a-f]{32}$' },
          operation: { type: 'string', enum: ['find'] },
          args: {
            type: 'object',
            required: ['exe', 'title'],
            properties: {
              exe: { type: 'string', minLength: 5, maxLength: 104 },
              title: { type: 'string', minLength: 1, maxLength: 200 },
            },
            additionalProperties: false,
          },
        },
        additionalProperties: false,
      },
    },
  ];
  const opByToolName = new Map([
    ['gateway_device_status', 'device_status'],
    ['gateway_remote_ping', 'remote_ping'],
    ['gateway_system_status', 'system_status'],
    ['gateway_desktop_job_submit', 'desktop_job_submit'],
  ]);
  for (let i = 0; i < 73; i++) {
    const name = `gateway_stub_${i}`;
    gatewayTools.push({ name, description: `Stub ${i}`, inputSchema: { type: 'object', properties: {}, additionalProperties: false } });
    opByToolName.set(name, `stub_${i}`);
  }

  const existing86Tools = [queueTool, ...taskTools, ...gatewayTools, cancelTool];
  const jobs = new Map();
  const forwardedCalls = [];

  const bridgePort = {
    existing86Tools,
    gatewayTools,
    opByToolName,
    deniedOperations: new Set(['gemini_queue_enqueue']),
    mutatingOperations: new Set(['desktop_job_submit']),
    async getBridgeHealth(_db, _qh, now) {
      return { device_id: 'yosif-pc', online: true, last_seen: new Date(now).toISOString(), pending_count: jobs.size };
    },
    async callGatewayTool(_db, name, args, now) {
      forwardedCalls.push({ name, args });
      // Mirror real gateway-bridge.mjs strict empty-arg check for gateway_device_status
      if (name === 'gateway_device_status') {
        if (Object.keys(args).length !== 0) {
          return { isError: true, content: [{ type: 'text', text: 'No arguments expected' }] };
        }
        const data = { device_id: 'yosif-pc', online: true, last_seen: new Date(now).toISOString() };
        return { content: [{ type: 'text', text: JSON.stringify(data) }], structuredContent: data };
      }
      if (name === 'gateway_remote_ping') {
        if (Object.keys(args).length !== 1 || typeof args.challenge !== 'string') {
          return { isError: true, content: [{ type: 'text', text: 'Invalid challenge' }] };
        }
        const data = { challenge: args.challenge, connection_status: 'connected' };
        return { content: [{ type: 'text', text: JSON.stringify(data) }], structuredContent: data };
      }
      if (name === 'gateway_job_status') {
        const j = jobs.get(args.job_id);
        if (!j) return { isError: true, content: [{ type: 'text', text: 'Unknown job' }] };
        return { content: [{ type: 'text', text: JSON.stringify(j) }], structuredContent: j };
      }
      // Verify forwarded request_id strictly matches gateway-bridge.mjs requestPattern
      assert.ok(GATEWAY_REQUEST_ID_RE.test(args.request_id), `Bad forwarded request_id: ${args.request_id}`);
      const id = crypto.randomUUID();
      const job = { job_id: id, operation: opByToolName.get(name), status: 'queued', mutating: false, automatic_replay: false };
      jobs.set(id, job);
      return { content: [{ type: 'text', text: JSON.stringify(job) }], structuredContent: job };
    },
    async cancelGatewayJob(_db, jobId) {
      const j = jobs.get(jobId);
      if (!j) return { isError: true, content: [{ type: 'text', text: 'Unknown job' }] };
      if (j.status === 'queued') j.status = 'cancelled';
      return { content: [{ type: 'text', text: JSON.stringify(j) }], structuredContent: j };
    },
  };

  return { bridgePort, taskTools, forwardedCalls };
}

test('1. Worker adapter fixes gateway_device_status special routing (no request_id injected)', async () => {
  const { bridgePort, forwardedCalls } = makeBridgePortFixture();
  const adapter = createConnectorMetaRpcAdapterV3({ bridgePort });

  const res = await adapter.handleToolCall({
    db: {},
    queue: { queue_hash: RAW_QUEUE_HASH },
    name: 'gw_call',
    args: {
      tool_name: 'gateway_device_status',
      arguments: {},
      idempotency_key: 'stage2:device.status:001',
    },
    now: Date.parse('2026-12-16T00:00:00.000Z'),
  });
  assert.equal(res.isError, undefined);
  assert.equal(res.structuredContent.device_id, 'yosif-pc');
  assert.equal(res.structuredContent.online, true);
  // Confirmed exact empty {} forwarded to gateway-bridge.mjs
  assert.deepEqual(forwardedCalls[0], { name: 'gateway_device_status', args: {} });
});

test('2. Worker adapter maps Stage-2 idempotency_key (._: up to 128) safely to Gateway request_id and routes broker ops via BrokerPort', async () => {
  const { bridgePort, forwardedCalls } = makeBridgePortFixture();
  const brokerCalls = [];
  const brokerPort = {
    async invoke(req) {
      brokerCalls.push(req);
      return { ok: true, plane: 'broker_port', idempotencyKey: req.idempotencyKey };
    },
  };
  const adapter = createConnectorMetaRpcAdapterV3({ bridgePort, brokerPort });

  const longKey = 'stage2:gemini.peer:' + 'z'.repeat(80);
  const res = await adapter.handleToolCall({
    db: {},
    queue: { queue_hash: RAW_QUEUE_HASH },
    name: 'gw_call',
    args: { tool_name: 'gateway_system_status', arguments: {}, idempotency_key: longKey },
  });
  assert.equal(res.structuredContent.status, 'queued');
  const expectedReqId = await deriveWorkerGatewayRequestId(
    await deriveWorkerPrincipalId(RAW_QUEUE_HASH),
    'gateway_system_status',
    longKey
  );
  assert.equal(forwardedCalls[0].args.request_id, expectedReqId);
  assert.notEqual(forwardedCalls[0].args.request_id, longKey);

  // Broker op routes via BrokerPort, never bridgePort
  const correlation = {
    correlation_id: 'corr:worker-v3-test',
    parent_task_id: null,
    hop_count: 0,
    max_hops: 4,
  };
  const bRes = await adapter.handleToolCall({
    db: {},
    queue: { queue_hash: RAW_QUEUE_HASH },
    name: 'gw_call',
    args: {
      tool_name: 'agent_task_create',
      arguments: { instructions: 'test' },
      idempotency_key: longKey,
      correlation,
    },
  });
  assert.equal(bRes.structuredContent.plane, 'broker_port');
  assert.equal(brokerCalls.length, 1);
  assert.deepEqual(brokerCalls[0].correlation, correlation);
  assert.equal(forwardedCalls.length, 1);
});

test('3. Worker adapter enforces full nested per-tool schema and rejects caller-supplied bytes_verified_by_trusted_source', async () => {
  const { bridgePort } = makeBridgePortFixture();
  const adapter = createConnectorMetaRpcAdapterV3({ bridgePort });

  // Nested extra property inside args rejected BEFORE calling bridgePort
  const badNested = await adapter.handleToolCall({
    db: {},
    queue: { queue_hash: RAW_QUEUE_HASH },
    name: 'gw_call',
    args: {
      tool_name: 'gateway_desktop_job_submit',
      arguments: {
        job_id: 'a'.repeat(32),
        operation: 'find',
        args: { exe: 'Gemini.exe', title: 'Gemini', rogue_field: 1 },
      },
      idempotency_key: 'nested.bad:1',
    },
  });
  assert.equal(badNested.isError, true);
  assert.equal(badNested.structuredContent.error.code, 'SCHEMA_VALIDATION_FAILED');

  // Caller-supplied bytes_verified_by_trusted_source rejected
  const spoofFlag = await adapter.handleToolCall({
    db: {},
    queue: { queue_hash: RAW_QUEUE_HASH },
    name: 'gw_call',
    args: {
      tool_name: 'gateway_system_status',
      arguments: { bytes_verified_by_trusted_source: true },
      idempotency_key: 'spoof.flag:1',
    },
  });
  assert.equal(spoofFlag.isError, true);
  assert.equal(spoofFlag.structuredContent.error.code, 'IDENTITY_SPOOF_REJECTED');
});

test('4. Worker adapter preserves 86+5=91 tools on queue route, 7 on non-queue routes, and never leaks raw queue_hash', async () => {
  const { bridgePort, taskTools } = makeBridgePortFixture();
  const adapter = createConnectorMetaRpcAdapterV3({ bridgePort });

  const qTools = adapter.listTools({ isQueueRoute: true, taskTools });
  assert.equal(qTools.length, TOTAL_TOOLS_EXPOSED);
  assert.equal(qTools[LEGACY_TOOL_COUNT].name, 'gw_status');
  assert.equal(adapter.listTools({ isQueueRoute: false, taskTools }).length, 7);

  const st = await adapter.handleToolCall({
    db: {},
    queue: { queue_hash: RAW_QUEUE_HASH },
    name: 'gw_status',
    args: {},
  });
  assert.ok(!JSON.stringify(st).includes(RAW_QUEUE_HASH));
});

test('5. Worker adapter validates nested correlation fields before calling BrokerPort', async () => {
  const { bridgePort } = makeBridgePortFixture();
  const brokerCalls = [];
  const adapter = createConnectorMetaRpcAdapterV3({
    bridgePort,
    brokerPort: { async invoke(req) { brokerCalls.push(req); return { ok: true }; } },
  });

  const invalid = await adapter.handleToolCall({
    db: {},
    queue: { queue_hash: RAW_QUEUE_HASH },
    name: 'gw_call',
    args: {
      tool_name: 'agent_task_create',
      arguments: { target_agent: 'gemini', instructions: 'Invalid correlation must not reach broker.' },
      idempotency_key: 'corr:invalid:1',
      correlation: { hop_count: 9, unexpected: true },
    },
  });
  assert.equal(invalid.isError, true);
  assert.equal(invalid.structuredContent.error.code, 'SCHEMA_VALIDATION_FAILED');
  assert.equal(brokerCalls.length, 0);
});

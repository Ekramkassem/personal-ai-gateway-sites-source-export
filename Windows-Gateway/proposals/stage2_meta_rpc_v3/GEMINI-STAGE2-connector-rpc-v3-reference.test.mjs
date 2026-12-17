import test from 'node:test';
import assert from 'node:assert/strict';
import {
  HardenedMetaRpcFacadeV3,
  MetaRpcError,
  deriveOpaquePrincipalId,
  deriveGatewayRequestId,
  hashAndVerifyArtifactBytes,
  GATEWAY_REQUEST_ID_RE,
  LEGACY_TOOL_COUNT,
  TOTAL_TOOLS_WITH_FACADE,
  sha256Hex,
} from './GEMINI-STAGE2-connector-rpc-v3-reference.mjs';

const RAW_QUEUE_HASH = 'f1e2d3c4b5a697887766554433221100ffeeddccbbaa99887766554433221100';
const OTHER_QUEUE_HASH = '00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff';

const GEMINI_AUTH = Object.freeze({ queue_hash: RAW_QUEUE_HASH, agent: 'gemini', roles: ['peer'] });
const OTHER_PEER_AUTH = Object.freeze({ queue_hash: OTHER_QUEUE_HASH, agent: 'chatgpt', roles: ['peer'] });

function makeFacade({ startMs = Date.parse('2026-12-16T00:00:00.000Z'), brokerPort = null } = {}) {
  let nowMs = startMs;
  const facade = new HardenedMetaRpcFacadeV3({ now: () => nowMs, brokerPort });
  return {
    facade,
    advance(ms) {
      nowMs += ms;
    },
  };
}

test('1. Stage-2 idempotency_key (._: up to 128) is separated from Gateway request_id (^[-_A-Za-z0-9]{1,64}$) and mapped safely', () => {
  const brokerCalls = [];
  const brokerPort = {
    invoke(req) {
      brokerCalls.push(req);
      return { ok: true, plane: 'broker_port', idempotency_key: req.idempotency_key };
    },
  };
  const { facade } = makeFacade({ brokerPort });

  // Stage-2 key with dots, colons, and >64 chars is accepted and safely mapped to valid Gateway request_id
  const longStage2Key = 'stage2:peer.task:' + 'a'.repeat(80);
  const res = facade.gw_call(GEMINI_AUTH, {
    tool_name: 'gateway_system_status',
    arguments: {},
    idempotency_key: longStage2Key,
  }).structuredContent;

  assert.equal(res.idempotency_key, longStage2Key);
  assert.notEqual(res.gateway_request_id, longStage2Key);
  assert.ok(GATEWAY_REQUEST_ID_RE.test(res.gateway_request_id));
  assert.equal(
    res.gateway_request_id,
    deriveGatewayRequestId(deriveOpaquePrincipalId(RAW_QUEUE_HASH), 'gateway_system_status', longStage2Key)
  );

  // Different principal with same idempotency_key derives a distinct gateway_request_id
  const otherRes = facade.gw_call(OTHER_PEER_AUTH, {
    tool_name: 'gateway_system_status',
    arguments: {},
    idempotency_key: longStage2Key,
  }).structuredContent;
  assert.notEqual(otherRes.gateway_request_id, res.gateway_request_id);

  // Broker operation routes through BrokerPort, never gateway_calls
  const brokerRes = facade.gw_call(GEMINI_AUTH, {
    tool_name: 'agent_task_create',
    arguments: { instructions: 'Sync broker test' },
    idempotency_key: longStage2Key,
  }).structuredContent;
  assert.equal(brokerRes.plane, 'broker_port');
  assert.equal(brokerCalls.length, 1);
  assert.equal(brokerCalls[0].idempotency_key, longStage2Key);
});

test('2. bridgeReportResult validates outcome, artifacts, and 48KB budget BEFORE any lease/status mutation', () => {
  const { facade } = makeFacade();
  const job = facade.gw_call(GEMINI_AUTH, {
    tool_name: 'gateway_system_status',
    arguments: {},
    idempotency_key: 'pre_mut_01',
  }).structuredContent;
  const leased = facade.bridgePoll();
  assert.equal(leased.call_id, job.job_id);

  // (a) Invalid/unrecognized outcome must reject WITHOUT mutating status or clearing lease
  assert.throws(
    () => facade.bridgeReportResult({ call_id: leased.call_id, lease: leased.lease, outcome: 'bogus_outcome' }),
    (e) => e instanceof MetaRpcError && e.code === 'INVALID_ARGUMENTS'
  );
  let st = facade.gw_job_status(GEMINI_AUTH, { job_id: job.job_id }).structuredContent;
  assert.equal(st.status, 'leased');
  assert.equal(st.lease.lease_id, leased.lease);

  // (b) Invalid artifact must reject WITHOUT mutating status or clearing lease
  assert.throws(
    () =>
      facade.bridgeReportResult({
        call_id: leased.call_id,
        lease: leased.lease,
        outcome: 'completed',
        summary: 'Bad artifact',
        artifacts: [{ path: '../escape.txt', sha256: sha256Hex('x'), size_bytes: 1 }],
      }),
    (e) => e instanceof MetaRpcError && e.code === 'INVALID_ARGUMENTS'
  );
  st = facade.gw_job_status(GEMINI_AUTH, { job_id: job.job_id }).structuredContent;
  assert.equal(st.status, 'leased');
  assert.equal(st.lease.lease_id, leased.lease);

  // (c) Oversized >48KB result must reject WITHOUT mutating status or clearing lease
  assert.throws(
    () =>
      facade.bridgeReportResult({
        call_id: leased.call_id,
        lease: leased.lease,
        outcome: 'completed',
        summary: 'Too large',
        data: { blob: 'x'.repeat(50_000) },
      }),
    (e) => e instanceof MetaRpcError && e.code === 'RESULT_BUDGET_EXCEEDED'
  );
  st = facade.gw_job_status(GEMINI_AUTH, { job_id: job.job_id }).structuredContent;
  assert.equal(st.status, 'leased');
  assert.equal(st.lease.lease_id, leased.lease);

  // (d) Valid report now succeeds using the intact lease
  const ok = facade.bridgeReportResult({
    call_id: leased.call_id,
    lease: leased.lease,
    outcome: 'completed',
    summary: 'Clean completion',
  });
  assert.equal(ok.status, 'completed');
  assert.equal(ok.lease, null);
});

test('3. bytes_verified_by_trusted_source cannot be caller-supplied; only trusted byte hashing sets true', () => {
  const { facade } = makeFacade();
  const job = facade.gw_call(GEMINI_AUTH, {
    tool_name: 'gateway_system_status',
    arguments: {},
    idempotency_key: 'trusted_art_01',
  }).structuredContent;
  const leased = facade.bridgePoll();
  const validSha = sha256Hex('hello');

  // Caller-supplied bytes_verified_by_trusted_source: true is REJECTED (and lease stays intact)
  assert.throws(
    () =>
      facade.bridgeReportResult({
        call_id: leased.call_id,
        lease: leased.lease,
        outcome: 'completed',
        summary: 'Spoofed verification flag',
        artifacts: [{ path: 'out/a.txt', sha256: validSha, size_bytes: 5, bytes_verified_by_trusted_source: true }],
      }),
    (e) => e instanceof MetaRpcError && e.code === 'IDENTITY_SPOOF_REJECTED'
  );
  assert.equal(facade.gw_job_status(GEMINI_AUTH, { job_id: job.job_id }).structuredContent.status, 'leased');

  // Unverified reference (flag omitted) records bytes_verified_by_trusted_source: false;
  // Trusted byte hashing via hashAndVerifyArtifactBytes records bytes_verified_by_trusted_source: true.
  const trustedArt = hashAndVerifyArtifactBytes('out/verified.txt', Buffer.from('verified-bytes', 'utf8'));
  const unverifiedArt = { path: 'out/ref-only.txt', sha256: validSha, size_bytes: 5 };

  const done = facade.bridgeReportResult({
    call_id: leased.call_id,
    lease: leased.lease,
    outcome: 'completed',
    summary: 'Mixed artifacts',
    artifacts: [trustedArt, unverifiedArt],
  });
  assert.equal(done.result_envelope.artifacts[0].bytes_verified_by_trusted_source, true);
  assert.equal(done.result_envelope.artifacts[0].size_bytes, 14);
  assert.equal(done.result_envelope.artifacts[1].bytes_verified_by_trusted_source, false);
});

test('4. Full nested per-tool JSON Schema enforcement rejects invalid nested desktop steps/properties', () => {
  const { facade } = makeFacade();

  // Valid nested desktop execute call passes
  const ok = facade.gw_call(GEMINI_AUTH, {
    tool_name: 'gateway_desktop_job_submit',
    arguments: {
      job_id: 'a'.repeat(32),
      operation: 'execute',
      args: { exe: 'Gemini.exe', title: 'Gemini', hwnd: 100, steps: [{ action: 'observe' }] },
    },
    idempotency_key: 'nested.ok:1',
  });
  assert.equal(ok.structuredContent.status, 'queued');

  // Invalid nested step action enum fails schema validation
  assert.throws(
    () =>
      facade.gw_call(GEMINI_AUTH, {
        tool_name: 'gateway_desktop_job_submit',
        arguments: {
          job_id: 'b'.repeat(32),
          operation: 'execute',
          args: { exe: 'Gemini.exe', title: 'Gemini', hwnd: 100, steps: [{ action: 'unknown_action' }] },
        },
        idempotency_key: 'nested.bad:1',
      }),
    (e) => e instanceof MetaRpcError && e.code === 'SCHEMA_VALIDATION_FAILED'
  );

  // Unexpected nested property inside args fails additionalProperties:false
  assert.throws(
    () =>
      facade.gw_call(GEMINI_AUTH, {
        tool_name: 'gateway_desktop_job_submit',
        arguments: {
          job_id: 'c'.repeat(32),
          operation: 'find',
          args: { exe: 'Gemini.exe', title: 'Gemini', extra_nested: true },
        },
        idempotency_key: 'nested.bad:2',
      }),
    (e) => e instanceof MetaRpcError && e.code === 'SCHEMA_VALIDATION_FAILED'
  );
});

test('5. gateway_device_status special synchronous routing succeeds with {} and rejects extra args', () => {
  const { facade } = makeFacade();

  const devStatus = facade.gw_call(GEMINI_AUTH, {
    tool_name: 'gateway_device_status',
    arguments: {},
    idempotency_key: 'dev.status:1',
  }).structuredContent;
  assert.equal(devStatus.device_id, 'yosif-pc');
  assert.equal(devStatus.online, true);
  assert.equal(devStatus.routed_synchronously, true);
  // Did NOT queue into async bridge poll
  assert.equal(facade.bridgePoll(), null);

  // Rejects unexpected arguments on gateway_device_status
  assert.throws(
    () =>
      facade.gw_call(GEMINI_AUTH, {
        tool_name: 'gateway_device_status',
        arguments: { unexpected: 1 },
        idempotency_key: 'dev.status:2',
      }),
    (e) => e instanceof MetaRpcError && e.code === 'SCHEMA_VALIDATION_FAILED'
  );
});

test('6. P0 regression & 86+5=91 preservation: raw queue_hash never appears anywhere', () => {
  const { facade } = makeFacade();
  assert.equal(facade.getMergedTools().length, TOTAL_TOOLS_WITH_FACADE);
  assert.equal(facade.getMergedTools()[LEGACY_TOOL_COUNT].name, 'gw_status');

  const st = facade.gw_status(GEMINI_AUTH, {});
  assert.ok(!JSON.stringify(st).includes(RAW_QUEUE_HASH));
});

import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import worker from '../dist/server/index.js';

const capability = 'a'.repeat(64);
const queueHash = createHash('sha256').update(capability).digest('hex');

function makeDb() {
  return {
    prepare(sql) {
      let bound = [];
      return {
        bind(...args) { bound = args; return this; },
        async first() {
          assert.match(sql, /FROM owner_queue/);
          return bound[0] === queueHash ? { task_id: null, queue_hash: queueHash } : null;
        },
      };
    },
  };
}

async function rpc(path, method, params = {}) {
  const response = await worker.fetch(new Request(`https://connector.test${path}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }),
  }), { DB: makeDb() });
  return { status: response.status, body: await response.json() };
}

test('unified endpoint exposes one tool while the original queue route retains all 91', async () => {
  const unified = await rpc(`/gemini/u/${capability}/mcp`, 'tools/list');
  assert.equal(unified.status, 200);
  assert.deepEqual(unified.body.result.tools.map((tool) => tool.name), ['gateway']);

  const legacy = await rpc(`/gemini/q/${capability}/mcp`, 'tools/list');
  assert.equal(legacy.status, 200);
  assert.equal(legacy.body.result.tools.length, 91);
});

test('unified catalog discovers all 91 operations and can return matching schemas', async () => {
  const result = await rpc(`/gemini/u/${capability}/mcp`, 'tools/call', {
    name: 'gateway',
    arguments: { operation: 'catalog', arguments: { query: 'gateway_remote_ping', include_schemas: true } },
  });
  const data = result.body.result.structuredContent;
  assert.equal(data.total_tools_exposed, 91);
  assert.equal(data.returned, 1);
  assert.equal(data.tools[0].name, 'gateway_remote_ping');
  assert.equal(data.tools[0].inputSchema.type, 'object');
});

test('unified dispatcher routes through the existing Gateway handler', async () => {
  const result = await rpc(`/gemini/u/${capability}/mcp`, 'tools/call', {
    name: 'gateway',
    arguments: {
      operation: 'gateway_remote_ping',
      arguments: { challenge: 'unified-route-smoke-test' },
    },
  });
  assert.equal(result.body.result.structuredContent.challenge, 'unified-route-smoke-test');
  assert.equal(result.body.result.structuredContent.connection_status, 'connected');
});

test('unified endpoint rejects direct legacy tool names and unknown operations', async () => {
  const direct = await rpc(`/gemini/u/${capability}/mcp`, 'tools/call', {
    name: 'gateway_remote_ping',
    arguments: { challenge: 'should-not-bypass-wrapper' },
  });
  assert.equal(direct.body.result.isError, true);

  const unknown = await rpc(`/gemini/u/${capability}/mcp`, 'tools/call', {
    name: 'gateway',
    arguments: { operation: 'not_a_registered_tool', arguments: {} },
  });
  assert.equal(unknown.body.result.isError, true);
});

test('unified endpoint still requires the existing private queue capability', async () => {
  const response = await worker.fetch(new Request(`https://connector.test/gemini/u/${'b'.repeat(64)}/mcp`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }),
  }), { DB: makeDb() });
  assert.equal(response.status, 404);
});

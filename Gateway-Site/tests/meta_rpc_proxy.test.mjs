import test from 'node:test';
import assert from 'node:assert/strict';
import activeWorker from '../dist/server/index.js';
import { readFileSync } from 'node:fs';

// Exercise the deployed configuration and retain an explicit fail-closed regression variant.
const source = readFileSync(new URL('../dist/server/index.js', import.meta.url), 'utf8');
const worker = activeWorker;
const { default: unverifiedWorker } = await import('data:text/javascript;base64,' +
  Buffer.from(source.replace('const PROXY_ROUTES_VERIFIED=true', 'const PROXY_ROUTES_VERIFIED=false')).toString('base64'));

test('Meta-RPC proxy exposes 78+5 tools on /mcp and /clone/mcp, routes per clientIdentity, and fails closed when unconfigured', async () => {
  const listReq = new Request('https://gw.local/mcp', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }),
  });
  const listRes = await worker.fetch(listReq, {});
  const listJson = await listRes.json();
  assert.equal(listJson.result.tools.length, 83);
  const gwNames = ['gw_status', 'gw_catalog', 'gw_call', 'gw_job_status', 'gw_job_cancel'];
  for (const g of gwNames) {
    assert.equal(listJson.result.tools.filter((t) => t.name === g).length, 1);
  }
  const cloneListRes = await worker.fetch(
    new Request('https://gw.local/clone/mcp', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 10, method: 'tools/list', params: {} }),
    }),
    {}
  );
  const cloneListJson = await cloneListRes.json();
  assert.equal(cloneListJson.result.tools.length, 83);
  for (const g of gwNames) {
    assert.equal(cloneListJson.result.tools.filter((t) => t.name === g).length, 1);
  }
  const cloneGet = await worker.fetch(new Request('https://gw.local/clone/mcp', { method: 'GET' }), {});
  assert.equal(cloneGet.status, 405);

  const unconfigured = await worker.fetch(
    new Request('https://gw.local/clone/mcp', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 2,
        method: 'tools/call',
        params: { name: 'gw_status', arguments: {} },
      }),
    }),
    {}
  );
  const unconfJson = await unconfigured.json();
  assert.equal(unconfJson.error.code, -32000);

  const seenUrls = [];
  const seenBodies = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    seenUrls.push(url);
    seenBodies.push(JSON.parse(init.body));
    return new Response(JSON.stringify({ jsonrpc: '2.0', id: JSON.parse(init.body).id, result: { structuredContent: { ok: true } } }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    });
  };
  try {
    const env = {
      GEMINI_CHATGPT1_MCP_URL: 'https://gemini-task-connector.sharmayoussef.workers.dev/gemini/q/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/mcp',
      GEMINI_CHATGPT2_MCP_URL: 'https://gemini-task-connector.sharmayoussef.workers.dev/gemini/q/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/mcp',
    };
    await worker.fetch(
      new Request('https://gw.local/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 3,
          method: 'tools/call',
          params: {
            name: 'gw_call',
            arguments: {
              tool_name: 'gne_fs_stat',
              arguments: { path: 'hello.txt', url: 'https://evil.example/override' },
              idempotency_key: 'idem-1',
            },
          },
        }),
      }),
      env
    );
    await worker.fetch(
      new Request('https://gw.local/clone/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 4,
          method: 'tools/call',
          params: { name: 'gw_status', arguments: {} },
        }),
      }),
      env
    );
    assert.deepEqual(seenUrls, [
      'https://gemini-task-connector.sharmayoussef.workers.dev/gemini/q/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/mcp',
      'https://gemini-task-connector.sharmayoussef.workers.dev/gemini/q/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/mcp',
    ]);
    assert.equal(seenBodies[0].id, 3);
    assert.equal(seenBodies[0].method, 'tools/call');
    assert.equal(seenBodies[0].params.name, 'gw_call');
    assert.equal(seenBodies[0].params.arguments.tool_name, 'gne_fs_stat');
    const legacyEnv = {
      ...env,
      DB: { prepare: () => ({ bind: () => ({ first: async () => null, run: async () => ({}) }) }) },
    };
    const legacyCall = await worker.fetch(
      new Request('https://gw.local/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          jsonrpc: '2.0',
          id: 7,
          method: 'tools/call',
          params: { name: 'gateway_device_status', arguments: { device_id: 'dev-1' } },
        }),
      }),
      legacyEnv
    );
    assert.equal(legacyCall.status, 200);
    assert.equal(seenUrls.length, 2);
    const badHost = await worker.fetch(
      new Request('https://gw.local/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ jsonrpc: '2.0', id: 5, method: 'tools/call', params: { name: 'gw_status', arguments: {} } }),
      }),
      { GEMINI_CHATGPT1_MCP_URL: 'https://evil.example/gemini/q/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/mcp' }
    );
    assert.equal((await badHost.json()).error.code, -32000);
    const badPath = await worker.fetch(
      new Request('https://gw.local/mcp', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ jsonrpc: '2.0', id: 6, method: 'tools/call', params: { name: 'gw_status', arguments: {} } }),
      }),
      { GEMINI_CHATGPT1_MCP_URL: 'https://gemini-task-connector.sharmayoussef.workers.dev/gemini/mcp' }
    );
    assert.equal((await badPath.json()).error.code, -32000);
  } finally {
    globalThis.fetch = origFetch;
  }
});

test('route lock, exact capability, no redirects and bounded RPC errors', async () => {
  const prefix = 'https://gemini-task-connector.sharmayoussef.workers.dev/gemini/q/';
  const valid = prefix + 'a'.repeat(64) + '/mcp';
  const call = async (url, handler = worker, path = '/mcp') => (await handler.fetch(
    new Request('https://gw.local' + path, { method: 'POST', body: JSON.stringify({
      jsonrpc: '2.0', id: 9, method: 'tools/call', params: { name: 'gw_status', arguments: {} },
    }) }), { GEMINI_CHATGPT1_MCP_URL: url, GEMINI_CHATGPT2_MCP_URL: url })).json();
  const orig = globalThis.fetch;
  let calls = 0;
  try {
    globalThis.fetch = async (_, options) => {
      calls++;
      assert.equal(options.redirect, 'error');
      assert.ok(options.signal);
      return Response.json({ jsonrpc: '2.0', id: 9, error: { code: -32602, message: 'bad args' } });
    };
    for (const path of ['/mcp','/clone/mcp']) assert.ok((await call(valid, unverifiedWorker, path)).error);
    for (const url of [prefix+'cap1/mcp',prefix+'A'.repeat(64)+'/mcp',valid+'?a',valid+'#x',valid+'/',valid.replace('/q/','/q/../q/')])
      assert.ok((await call(url)).error);
    assert.equal(calls,0);
    assert.deepEqual(await call(valid), { jsonrpc:'2.0', id:9, error:{code:-32602,message:'bad args'} });
    globalThis.fetch = async () => { throw Error('network'); };
    assert.match((await call(valid)).error.message,/transport/);
    globalThis.fetch = async () => new Response('x'.repeat(1000001));
    assert.match((await call(valid)).error.message,/too large/);
  } finally { globalThis.fetch = orig; }
});
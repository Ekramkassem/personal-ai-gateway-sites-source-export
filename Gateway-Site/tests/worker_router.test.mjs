import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createWorkerRouter } from "../src/router.mjs";

const KEY = "a".repeat(64); // synthetic test fixture, never a production credential
const ENV = { GATEWAY_MCP_CAPABILITY_SHA256: createHash("sha256").update(KEY).digest("hex") };
const origin = "https://gw.test";
const request = (path, options) => new Request(origin + path, options);

test("Windows device API still goes to the existing device-key handler", async () => {
  const seen = [];
  const router = createWorkerRouter({ async fetch(req) { seen.push(new URL(req.url).pathname); return new Response("device"); } });
  for (const path of ["/api/v1/register", "/api/v1/heartbeat", "/api/v1/poll", "/api/v1/result", "/api/v1/status"]) {
    assert.equal(await (await router.fetch(request(path), {}, {})).text(), "device");
  }
  assert.equal(seen.length, 5);
});

test("private links route both MCP identities, preserving request body", async () => {
  const seen = [];
  const router = createWorkerRouter({ async fetch(req) {
    seen.push([new URL(req.url).pathname, req.method, await req.json()]);
    return Response.json({ ok: true });
  } });
  for (const path of ["/mcp", "/clone/mcp"]) {
    const res = await router.fetch(request("/private/" + KEY + path, { method: "POST", headers: {"Content-Type":"application/json"}, body: '{"id":1}' }), ENV, {});
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("Cache-Control"), "no-store");
  }
  assert.deepEqual(seen, [["/mcp", "POST", {id:1}], ["/clone/mcp", "POST", {id:1}]]);
});

test("missing, wrong, malformed or unconfigured capability fails closed", async () => {
  const router = createWorkerRouter({ async fetch() { assert.fail("unauthorized request reached Gateway"); } });
  for (const path of ["/mcp", "/clone/mcp", "/authorize", "/callback", "/oauth/token", "/oauth/register", "/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource", "/private/" + "b".repeat(64) + "/mcp", "/private/" + KEY + "/mcp/extra", "/private/" + KEY + "/mcp?x=1", "/api/v10/register", "/api/v1evil/register"]) {
    assert.equal((await router.fetch(request(path), ENV, {})).status, 404);
  }
  assert.equal((await router.fetch(request("/private/" + KEY + "/mcp"), {}, {})).status, 404);
  assert.equal((await router.fetch(request("/private/" + KEY + "/mcp"), {GATEWAY_MCP_CAPABILITY_SHA256:"invalid"}, {})).status, 404);
  assert.equal((await router.fetch(request("/healthz"), {}, {})).status, 200);
});

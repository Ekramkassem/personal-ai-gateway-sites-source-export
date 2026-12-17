import test from "node:test";
import assert from "node:assert/strict";
import { createWorkerRouter } from "../src/router.mjs";

test("Windows device API is routed to the device-key handler, not OAuth", async () => {
  const seen = [];
  const provider = {
    async fetch(request) {
      seen.push(["oauth", new URL(request.url).pathname]);
      return new Response("oauth");
    },
  };
  const gateway = {
    async fetch(request) {
      seen.push(["device", new URL(request.url).pathname]);
      return new Response("device");
    },
  };
  const router = createWorkerRouter(provider, gateway);

  for (const path of ["/api/v1/register", "/api/v1/heartbeat", "/api/v1/poll", "/api/v1/result", "/api/v1/status"]) {
    const response = await router.fetch(new Request("https://gw.test" + path), {}, {});
    assert.equal(await response.text(), "device");
  }

  for (const path of ["/mcp", "/clone/mcp", "/authorize", "/callback", "/oauth/token", "/.well-known/oauth-authorization-server"]) {
    const response = await router.fetch(new Request("https://gw.test" + path), {}, {});
    assert.equal(await response.text(), "oauth");
  }

  assert.equal(seen.filter(([kind]) => kind === "device").length, 5);
  assert.equal(seen.filter(([kind]) => kind === "oauth").length, 6);
});

test("lookalike paths do not bypass OAuth routing", async () => {
  const provider = { async fetch() { return new Response("oauth"); } };
  const gateway = { async fetch() { return new Response("device"); } };
  const router = createWorkerRouter(provider, gateway);

  for (const path of ["/api", "/api/v1", "/api/v10/register", "/api/v1evil/register"]) {
    const response = await router.fetch(new Request("https://gw.test" + path), {}, {});
    assert.equal(await response.text(), "oauth");
  }
});

const PATH = /^\/private\/([a-f0-9]{64})(\/mcp|\/clone\/mcp)$/;
const DIGEST = /^[a-f0-9]{64}$/;
const noStore = { "Cache-Control": "no-store", "Referrer-Policy": "no-referrer" };

async function matchesCapability(candidate, expected) {
  if (typeof expected !== "string" || !DIGEST.test(expected)) return false;
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(candidate)));
  let diff = 0;
  for (let i = 0; i < hash.length; i++) diff |= hash[i] ^ parseInt(expected.slice(i * 2, i * 2 + 2), 16);
  return diff === 0;
}

export function createWorkerRouter(gatewayWorker) {
  if (!gatewayWorker || typeof gatewayWorker.fetch !== "function") throw new TypeError("gatewayWorker.fetch is required");
  return {
    async fetch(request, env, ctx) {
      const url = new URL(request.url);
      if (url.pathname.startsWith("/api/v1/")) return gatewayWorker.fetch(request, env, ctx);
      if (url.pathname === "/healthz" && request.method === "GET") {
        return Response.json({ status: "ok", service: "personal-ai-gateway" }, { headers: noStore });
      }
      const match = PATH.exec(url.pathname);
      if (!match || url.search || !await matchesCapability(match[1], env.GATEWAY_MCP_CAPABILITY_SHA256)) {
        return new Response(null, { status: 404, headers: noStore });
      }
      url.pathname = match[2];
      const forwarded = new Request(url, request);
      const response = await gatewayWorker.fetch(forwarded, env, ctx);
      const headers = new Headers(response.headers);
      for (const [key, value] of Object.entries(noStore)) headers.set(key, value);
      return new Response(response.body, { status: response.status, statusText: response.statusText, headers });
    },
  };
}

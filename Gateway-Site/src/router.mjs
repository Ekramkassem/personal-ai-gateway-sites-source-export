export function createWorkerRouter(provider, gatewayWorker) {
  if (!provider || typeof provider.fetch !== "function") {
    throw new TypeError("provider.fetch is required");
  }
  if (!gatewayWorker || typeof gatewayWorker.fetch !== "function") {
    throw new TypeError("gatewayWorker.fetch is required");
  }

  return {
    fetch(request, env, ctx) {
      const pathname = new URL(request.url).pathname;

      // Windows Provider Bridge uses its own DPAPI-backed device key.
      // It is intentionally separate from the owner OAuth used by ChatGPT MCP.
      if (pathname.startsWith("/api/v1/")) {
        return gatewayWorker.fetch(request, env, ctx);
      }

      return provider.fetch(request, env, ctx);
    },
  };
}

import { env } from "cloudflare:workers";
import { OAuthProvider } from "@cloudflare/workers-oauth-provider";
import gatewayWorker from "./dist/server/index.js";
import { createGatewayApiHandler, createDefaultHandler, OWNER_SCOPE, REFRESH_SCOPE } from "./src/handlers.mjs";
import { createScheduledMaintenance } from "./src/maintenance.mjs";
import { createWorkerRouter } from "./src/router.mjs";

const issuer = new URL(env.MCP_RESOURCE).origin;

const provider = new OAuthProvider({
  apiRoute: ["/mcp", "/clone/mcp"],
  apiHandler: createGatewayApiHandler(gatewayWorker),
  defaultHandler: createDefaultHandler(),
  authorizeEndpoint: "/authorize",
  tokenEndpoint: "/oauth/token",
  clientRegistrationEndpoint: "/oauth/register",
  scopesSupported: [OWNER_SCOPE, REFRESH_SCOPE],
  requiredScopes: [OWNER_SCOPE],
  clientIdMetadataDocumentEnabled: true,
  resourceMetadata: {
    resource: env.MCP_RESOURCE,
    authorization_servers: [issuer],
    resource_name: "Personal AI Gateway",
  },
});

const router = createWorkerRouter(provider, gatewayWorker);

export default {
  fetch(request, bindings, ctx) {
    return router.fetch(request, bindings, ctx);
  },
  scheduled: createScheduledMaintenance(provider),
};
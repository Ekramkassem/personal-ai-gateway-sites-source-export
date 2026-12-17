# Deployment handoff — Gateway Site to Cloudflare

Branch: gateway-cloudflare-migration-20261217

The source package is split into Gateway-Site/, Gemini-Site/, and Windows-Gateway/. Keep these deployments and databases separate.

## Current state

- Gateway D1 provisioned: gateway-remote-probe, ID 92169ec9-d1e1-4cb7-81a1-a4eed05cc242.
- OAuth KV provisioned: gateway-oauth-kv, ID 3d376609f1504114807946edf4b7a832.
- IDs are recorded in Gateway-Site/wrangler.jsonc.
- Gemini Connector is already deployed and must remain unchanged.
- GitHub Actions secrets CLOUDFLARE_API_TOKEN, GEMINI_CHATGPT1_MCP_URL, and GEMINI_CHATGPT2_MCP_URL are present.
- The two Gemini URL secrets point to the same current /gemini/q/ owner-queue URL because Gemini D1 has a single owner_queue slot.
- GitHub OAuth Client ID and Client Secret are stored as THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET; deployment maps them to Worker bindings GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET.
- Gateway D1 migrations 0000_bridge.sql and 0001_operations.sql were applied successfully in run 50090711729; devices/jobs tables and jobs operation columns were verified. No old Site rows were imported.
- Gateway Worker is deployed (version 0cf205a1-fded-4f6f-8782-8b3e82b315ba); deployment run 50100735059 passed all 13 steps including 12/12 tests, OAuth metadata, both unauthenticated route challenges, and the Windows device API route smoke test.
- The existing ChatGPT Site and D1 remain active and must stay available as rollback.

## Live endpoint

- Connection 1: `https://personal-ai-gateway.sharmayoussef.workers.dev/mcp`
- Connection 2: `https://personal-ai-gateway.sharmayoussef.workers.dev/clone/mcp`
- OAuth issuer: `https://personal-ai-gateway.sharmayoussef.workers.dev`
- Required scope: `gateway:owner`.
- Proxy gate is enabled after live 401 + `WWW-Authenticate` verification on both routes. Authenticated `tools/list` and upstream `gw_*` calls have not yet been exercised with a real owner OAuth session.

## ChatGPT custom MCP connection

- The owner confirmed that a separate custom MCP server (Gemini MCP) already connects from the same ChatGPT Plus account. Do not treat the Plus plan as a blocker or require an upgrade.
- Add the Cloudflare Worker as a separate custom MCP connection using the same account flow. The existing Gateway Remote Probe Sites plugin remains a rollback path and its underlying Sites app binding is separate.
- Keep the old Site available until the new endpoint completes owner OAuth, discovers 83 tools, and passes a read-only Gateway status call.
- GitHub OAuth callback URI matches `/callback`; the GitHub app has not yet completed a user authorization. Wildcard matching was enabled in the GitHub app settings; turn it off before production authorization if the GitHub app configuration permits exact redirect matching.

## OAuth refresh-token support

- The authorization server must advertise `offline_access` in authorization-server metadata, while the protected-resource metadata must continue to advertise only `gateway:owner`.
- The consent page must display the scopes requested by the client and pass the selected scopes through `approveConsent()` and `completeAuthorization()`.
- Cloudflare OAuth Provider defaults to a 30-day refresh-token lifetime. The live refresh-token flow still requires an end-to-end ChatGPT authorization test after deployment.

## Windows agent compatibility

- The packaged Windows agent supports `GATEWAY_REMOTE_PROBE_BASE` with a strict allowlist. Its default remains the existing ChatGPT Site `/api/v1` URL.
- Cloudflare mode uses `User-Agent: Personal-AI-Gateway/8.0`, sends the DPAPI device key, and does not forward the legacy `OAI-Sites-Authorization` bearer.
- A separate process imported the actual Windows agent module, loaded the existing DPAPI credential, and completed `register` + `heartbeat` against the new Worker successfully. The running service was not restarted or switched.

## Windows device registration

- `/api/v1/*` is routed to the device-key handler separately from OAuth MCP routes.
- `yosif-pc` was registered in the new Gateway D1 with its existing DPAPI device key; `register` and `heartbeat` both returned HTTP 200. The raw key was not printed or copied into source.
- The packaged Windows agent now supports the allowlisted `GATEWAY_REMOTE_PROBE_BASE` override and sends `User-Agent: Personal-AI-Gateway/8.0`; it omits the old Site bearer when calling Cloudflare. Its actual module passed register + heartbeat against Cloudflare with the existing DPAPI key (HTTP 200 for both). The live Windows service still uses the old ChatGPT Site origin. No cutover has occurred and no old queued/leased jobs were copied.

## Steps

1. Gateway D1 schema migration is complete (run 50090711729). It created only the new empty schema; it did not copy data from the old Site.
2. The GitHub OAuth App is configured:
   - Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
   - Callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
   - Scope: read:user
   Its callback URL was verified in GitHub settings. Client ID and Client Secret are stored as repository Actions secrets THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET. The app has not yet completed an owner OAuth sign-in.
3. Deployment run 50100735059 completed successfully with 12/12 tests. OAuth discovery, both MCP 401 challenges, and the device API route were verified on the live Worker.
4. PROXY_ROUTES_VERIFIED=true is now enabled after the live route-protection checks. Authenticated owner OAuth and upstream Meta-RPC calls still need an end-to-end session test.
5. Same-key re-registration of `yosif-pc` into the new D1 is complete. Do not switch the Windows Gateway origin yet. Old Site job rows and outstanding local plan/run/dispatch state have not been copied; preserve or reconcile queued, leased, waiting, and `needs_review` work before cutover. Do not replay uncertain mutations.
6. After connecting ChatGPT to the new endpoint, verify owner-only token issuance, both MCP routes, the expected 83 tools, Windows heartbeat, and read-only status.
7. Keep the old ChatGPT Site and its D1 intact as rollback until sealed-result recovery is proven.

The Windows runtime source is in Windows-Gateway/. Its original release checkpoint is 640d675dddc6257307a94d8532f318842e331fb6 and it includes the later tested Terminal hardlink fix. Do not replace the live Windows runtime or alter its DPAPI state as part of provisioning.

Do not change the Gemini Connector Worker, its D1, BRIDGE_KEY, queue capability, or Windows DPAPI-stored Gemini bridge key during this cutover.

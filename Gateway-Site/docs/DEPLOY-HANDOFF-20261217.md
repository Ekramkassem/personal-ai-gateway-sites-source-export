# Deployment handoff — Gateway Site to Cloudflare

> **Current access model:** Private capability links replace interactive GitHub OAuth in the new Worker revision. The public MCP routes and OAuth endpoints are disabled. The Windows device-key API is unchanged. The capability is provisioned via a dedicated GitHub Actions secret; only its SHA-256 digest is deployed to the Worker. Never commit, print, or share the private URL. The previous OAuth configuration below is historical rollback evidence, not current connection instructions. The new revision requires a successful deployment run before it is live.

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
- Gateway Worker is deployed (version 609b9e9e-a02d-48d6-aebf-e894fcb076d3); deployment run 50107585669 passed all 13 steps including 12/12 tests, OAuth metadata including offline_access, both unauthenticated route challenges, and the Windows device API route smoke test.
- The existing ChatGPT Site and D1 remain active and must stay available as rollback.

## Live endpoint

- Connection 1: `https://personal-ai-gateway.sharmayoussef.workers.dev/mcp`
- Connection 2: `https://personal-ai-gateway.sharmayoussef.workers.dev/clone/mcp`
- OAuth issuer: `https://personal-ai-gateway.sharmayoussef.workers.dev`
- Required scope: `gateway:owner`.
- Proxy gate is enabled after live 401 + `WWW-Authenticate` verification on both routes. Authenticated `tools/list` and upstream `gw_*` calls have not yet been exercised with a real owner OAuth session.

## ChatGPT custom MCP connection

- The owner confirmed that a separate custom MCP server (Gemini MCP) already connects from the same ChatGPT Plus account. Do not treat the Plus plan as a blocker or require an upgrade.
- Add the Cloudflare Worker as a separate custom MCP connection using the same account flow that already worked for Gemini MCP. The existing Gateway Remote Probe Sites plugin remains a rollback path and its underlying Sites app binding is separate.
- The Windows agent has already been switched to Cloudflare. Keep the old Site available until the new endpoint completes owner OAuth, discovers 83 tools, and passes a read-only Gateway status call.
- GitHub OAuth callback URI matches `/callback`; the GitHub app has not yet completed a user authorization. Wildcard matching was enabled in the GitHub app settings; turn it off before production authorization if the GitHub app configuration permits exact redirect matching.

## OAuth refresh-token support

- Deployed authorization-server metadata now advertises `offline_access` and `grant_types_supported` includes `refresh_token`; protected-resource metadata still requires only `gateway:owner`.
- The consent page displays the scopes requested by the client and passes selected scopes through `approveConsent()` and `completeAuthorization()`.
- Cloudflare OAuth Provider defaults to a 30-day refresh-token lifetime. Deployment run 50107585669 verified metadata and passed 12/12 tests; the actual ChatGPT authorization/refresh exchange remains pending the first connection.

## Windows agent compatibility

- The packaged Windows agent supports `GATEWAY_REMOTE_PROBE_BASE` with a strict allowlist. Its default remains the existing ChatGPT Site `/api/v1` URL.
- Cloudflare mode uses `User-Agent: Personal-AI-Gateway/8.0`, sends the DPAPI device key, and does not forward the legacy `OAI-Sites-Authorization` bearer.
- The actual Windows scheduled task `AI Workspace Gateway Remote Probe` is Running with the persistent user override `GATEWAY_REMOTE_PROBE_BASE=https://personal-ai-gateway.sharmayoussef.workers.dev/api/v1`. The live `state.json` reports `state=online` and the exact Cloudflare API base, proving the active agent has switched. The Gemini Provider Sync task was not changed.

## Windows device registration

- `/api/v1/*` is routed to the device-key handler separately from OAuth MCP routes.
- `yosif-pc` was registered in the new Gateway D1 with its existing DPAPI device key; `register` and `heartbeat` both returned HTTP 200. The raw key was not printed or copied into source.
- The packaged Windows agent uses the allowlisted `GATEWAY_REMOTE_PROBE_BASE` override and `User-Agent: Personal-AI-Gateway/8.0`; it omits the old Site bearer when calling Cloudflare. The scheduled task was restarted and is Running; its live state reports the Cloudflare API base and `online`. Same-key registration and heartbeat are successful. Old Site queued/leased/waiting/needs_review work was not migrated or replayed, per owner direction.

## Steps

1. Gateway D1 schema migration is complete (run 50090711729). It created only the new empty schema; it did not copy data from the old Site.
2. The GitHub OAuth App is configured:
   - Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
   - Callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
   - Scope: read:user
   Its callback URL was verified in GitHub settings. Client ID and Client Secret are stored as repository Actions secrets THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET. The app has not yet completed an owner OAuth sign-in.
3. Deployment run 50107585669 completed successfully with 12/12 tests. OAuth discovery including offline_access, both MCP 401 challenges, and the device API route were verified on the live Worker.
4. `PROXY_ROUTES_VERIFIED=true` is enabled after live route-protection checks. The consent flow now carries offline_access. Authenticated owner OAuth, refresh-token renewal, and upstream Meta-RPC calls still need an end-to-end ChatGPT session test.
5. Windows cutover is complete: `AI Workspace Gateway Remote Probe` now runs against Cloudflare, and `state.json` confirms `gateway_api_base` plus `online`. Same-key re-registration of `yosif-pc` is complete. Old Site job rows and local plan/run/dispatch state were not copied, as explicitly authorized; the old Site remains rollback and no uncertain mutations were replayed.
6. After connecting ChatGPT to the new endpoint, verify owner-only token issuance, both MCP routes, the expected 83 tools, Windows heartbeat, and read-only status.
7. Keep the old ChatGPT Site and its D1 intact as rollback until sealed-result recovery is proven.

The Windows runtime source is in Windows-Gateway/. Its original release checkpoint is 640d675dddc6257307a94d8532f318842e331fb6 and it includes the later tested Terminal hardlink fix. Do not replace the live Windows runtime or alter its DPAPI state as part of provisioning.

Do not change the Gemini Connector Worker, its D1, BRIDGE_KEY, queue capability, or Windows DPAPI-stored Gemini bridge key during this cutover.

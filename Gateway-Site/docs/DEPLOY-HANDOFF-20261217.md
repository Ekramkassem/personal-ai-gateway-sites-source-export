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
- Gateway Worker is deployed (version f2903f7d-4305-4fc7-a51a-74e8e41468f9); deployment run 50099193584 passed all 13 steps including 10/10 tests, OAuth metadata, and both unauthenticated route challenges.
- The existing ChatGPT Site and D1 remain active and must stay available as rollback.

## Live endpoint

- Connection 1: `https://personal-ai-gateway.sharmayoussef.workers.dev/mcp`
- Connection 2: `https://personal-ai-gateway.sharmayoussef.workers.dev/clone/mcp`
- OAuth issuer: `https://personal-ai-gateway.sharmayoussef.workers.dev`
- Required scope: `gateway:owner`.
- Proxy gate is enabled after live 401 + `WWW-Authenticate` verification on both routes. Authenticated `tools/list` and upstream `gw_*` calls have not yet been exercised with a real owner OAuth session.

## Windows device registration

- `/api/v1/*` is routed to the device-key handler separately from OAuth MCP routes.
- `yosif-pc` was registered in the new Gateway D1 with its existing DPAPI device key; `register` and `heartbeat` both returned HTTP 200. The raw key was not printed or copied into source.
- The live Windows agent still uses the old ChatGPT Site origin. No cutover has occurred and no old queued/leased jobs were copied.

## Steps

1. Gateway D1 schema migration is complete (run 50090711729). It created only the new empty schema; it did not copy data from the old Site.
2. Create the GitHub OAuth App:
   - Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
   - Callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
   - Scope: read:user
   Its Client ID and Client Secret are already stored in repository Actions secrets named THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET.
3. Deployment run 50100735059 completed successfully with 12/12 tests. OAuth discovery, both MCP 401 challenges, and the device API route were verified on the live Worker.
4. PROXY_ROUTES_VERIFIED=true is now enabled after the live route-protection checks. Authenticated owner OAuth and upstream Meta-RPC calls still need an end-to-end session test.
5. Do not switch the Windows Gateway origin yet. First preserve/export old Site D1 devices and jobs, or verify a same-key re-registration procedure. Preserve queued, leased, and incomplete jobs; do not replay uncertain mutations.
6. After connecting ChatGPT to the new endpoint, verify owner-only token issuance, both MCP routes, the expected 83 tools, Windows heartbeat, and read-only status.
7. Keep the old ChatGPT Site and its D1 intact as rollback until sealed-result recovery is proven.

The Windows runtime source is in Windows-Gateway/. Its original release checkpoint is 640d675dddc6257307a94d8532f318842e331fb6 and it includes the later tested Terminal hardlink fix. Do not replace the live Windows runtime or alter its DPAPI state as part of provisioning.

Do not change the Gemini Connector Worker, its D1, BRIDGE_KEY, queue capability, or Windows DPAPI-stored Gemini bridge key during this cutover.

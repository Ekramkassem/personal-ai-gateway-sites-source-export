# Personal AI Gateway — Cloudflare Worker candidate

> **Current access model:** Private capability links replace interactive GitHub OAuth in the new Worker revision. The public MCP routes and OAuth endpoints are disabled. The Windows device-key API is unchanged. The capability is provisioned via a dedicated GitHub Actions secret; only its SHA-256 digest is deployed to the Worker. Never commit, print, or share the private URL. The previous OAuth configuration below is historical rollback evidence, not current connection instructions. The new revision requires a successful deployment run before it is live.

This is the ChatGPT-facing Gateway Worker deployed to Cloudflare. It is separate from Gemini-Site/ and Windows-Gateway/. The Windows Gateway agent has been switched to this Worker. The existing ChatGPT Site and its D1 remain available as rollback; old nonterminal jobs were not migrated.

## MCP endpoints and authentication

- POST /mcp — ChatGPT connection 1.
- POST /clone/mcp — ChatGPT connection 2.
- Both paths use the same owner-only OAuth resource and require gateway:owner.
- The Worker keeps separate ChatGPT route identities and selects GEMINI_CHATGPT1_MCP_URL or GEMINI_CHATGPT2_MCP_URL for the upstream call.
- Both upstream Actions secrets currently contain the same existing Gemini owner-queue URL. This is intentional: Gemini D1 has one owner_queue slot. Do not mint a second queue capability or rotate the existing one.
- /authorize, /callback, /oauth/token, /oauth/register, and OAuth discovery are handled by Workers OAuth Provider.

The Worker requires a GitHub OAuth login matching OWNER_GITHUB_LOGIN before issuing a Gateway token. The upstream GitHub token is used only to read /user; it is not stored in OAuth props. OAuth grants and tokens are stored in the dedicated OAUTH_KV namespace.

## Live Cloudflare endpoint

- ChatGPT connection 1: `https://personal-ai-gateway.sharmayoussef.workers.dev/mcp`
- ChatGPT connection 2: `https://personal-ai-gateway.sharmayoussef.workers.dev/clone/mcp`
- OAuth issuer: `https://personal-ai-gateway.sharmayoussef.workers.dev`
- Required owner scope: `gateway:owner`.
- GitHub owner identity: `Ekramkassem`.
- Five Meta-RPC proxy tools are enabled after both live MCP routes passed unauthenticated OAuth challenge verification. The 83-tool inventory is covered by regression tests; authenticated live `tools/list` and upstream calls still require the first owner OAuth session from ChatGPT.

## Windows Provider Bridge routing

- `/api/v1/*` is routed directly to the Gateway device handler, separately from the OAuth-protected `/mcp` and `/clone/mcp` routes.
- The device API requires the existing `X-Device-Key`, rejects browser `Origin` and `oai-authenticated-user-id` headers, and never receives the ChatGPT OAuth token.
- `yosif-pc` was registered in the new D1 with its existing DPAPI key; the real scheduled Windows agent now runs with the persistent user override `GATEWAY_REMOTE_PROBE_BASE=https://personal-ai-gateway.sharmayoussef.workers.dev/api/v1`.
- The `AI Workspace Gateway Remote Probe` scheduled task is Running. Its live `state.json` reports `state=online` and `gateway_api_base` equal to the Cloudflare Worker URL. The agent's Cloudflare register + heartbeat path is therefore active; the old Site bearer is omitted.
- The Gemini Site Provider Sync task and Gemini Connector were not changed. The old ChatGPT Site remains available as rollback; its outstanding queued/leased jobs and the old local plan/run/dispatch state were not migrated.

## ChatGPT client connection

The owner has already connected another custom MCP endpoint from the same ChatGPT Plus account. Do not treat the plan tier as a blocker or require a Business upgrade. Add the Cloudflare Worker as a separate custom MCP connection using the same account flow that already worked for the owner. The existing `Gateway Remote Probe` Sites plugin remains a separate rollback path and its app binding is not retargeted by editing the plugin archive. Do not disable the old Site until the new connection completes owner OAuth, discovers all 83 tools, and passes a read-only Gateway status call.

## Cloudflare resources — provisioned

The dedicated resources were created successfully by GitHub Actions run 50089925799. The workflow verified the Cloudflare token and D1/KV read/write access before creating either resource.

| Resource | Name | ID |
|---|---|---|
| D1 | gateway-remote-probe | 92169ec9-d1e1-4cb7-81a1-a4eed05cc242 |
| KV | gateway-oauth-kv | 3d376609f1504114807946edf4b7a832 |

These IDs are already recorded in wrangler.jsonc.

Do not bind this Worker to the Gemini Connector D1 database. The Gemini Worker and Gateway Worker have separate data models and must remain separate.

Current state:
- D1 and KV exist.
- Gateway D1 migrations 0000_bridge.sql and 0001_operations.sql were applied successfully by GitHub Actions run 50090711729. The migration ledger now reports no pending migrations, and the devices/jobs schema was verified.
- The Worker is deployed at https://personal-ai-gateway.sharmayoussef.workers.dev (version 609b9e9e-a02d-48d6-aebf-e894fcb076d3).
- No old Site rows were copied. The device `yosif-pc` was newly registered in the new D1 using its existing DPAPI-stored device key; registration and heartbeat both returned HTTP 200. Only the key digest is stored by the Worker.
- No queued, leased, or incomplete jobs were copied from the old Site.
- The existing ChatGPT Site and its D1 remain available as rollback. Windows Gateway now points to Cloudflare; old Site job rows were intentionally left in the old D1 and were not replayed.

The new Gateway schema is now created and verified by run 50090711729. No old Site data was copied and the old Site database was not touched.

## Current verification (2026-12-17)

- Gateway-Site regression suite: 12/12 passed after the offline_access compatibility patch.
- Wrangler deploy --dry-run: passed using the actual provisioned D1 and KV IDs.
- Dry-run bundle: 305.86 KiB, 71.25 KiB gzip.
- Cloudflare bindings resolved as env.DB = gateway-remote-probe and env.OAUTH_KV = gateway-oauth-kv.
- The Worker is deployed; authorization-server metadata advertises `gateway:owner` and `offline_access`, protected-resource metadata requires only `gateway:owner`, and both MCP routes return the expected 401 challenge without a token. Deployment run 50107585669 passed 12/12 tests, OAuth metadata checks, both MCP challenges, and the Windows device-key route smoke test.

## GitHub OAuth App — configured

Registered GitHub OAuth App settings:

- Application name: Personal AI Gateway Cloudflare
- Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
- Authorization callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
- Requested GitHub scope: read:user only.
- OWNER_GITHUB_LOGIN is currently Ekramkassem.

The OAuth App secrets are present as THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET in GitHub Actions. The deploy workflow maps them to the Worker bindings GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET. The callback URL was checked in GitHub settings and matches `/callback`; no ChatGPT owner sign-in has been completed yet.

## GitHub Actions secrets and Cloudflare permissions

Present in the repository:
- CLOUDFLARE_API_TOKEN
- GEMINI_CHATGPT1_MCP_URL
- GEMINI_CHATGPT2_MCP_URL

Also present:
- THE_GITHUB_CLIENT_ID
- THE_GITHUB_CLIENT_SECRET

The two Gemini URL secrets were populated from the current Windows DPAPI queue capability without printing or committing the value. They point to the existing /gemini/q/ endpoint. Do not rotate the capability or BRIDGE_KEY as part of this migration.

The Cloudflare token was successfully verified by the provisioning workflow and has the required access for:
- Account Settings Read
- Workers Scripts Write
- D1 Read/Write
- Workers KV Storage Read/Write

## D1 data migration and cutover result

The new schema creates devices and jobs. No old Site rows were copied.

1. Same-key registration of `yosif-pc` into the new D1 is complete. The raw device key remains in Windows DPAPI; Cloudflare stores only its SHA-256 digest.
2. The Windows scheduled task `AI Workspace Gateway Remote Probe` has been switched to the Cloudflare API base through the persistent user environment variable. Live `state.json` confirms `online` and the exact Cloudflare `gateway_api_base`.
3. Old Site queued, leased, waiting, and `needs_review` job/plan/run/dispatch state was intentionally not migrated, per owner direction. It remains on the old Site/D1 and is not automatically replayed.
4. Keep the old ChatGPT Site and its D1 available as rollback until ChatGPT owner OAuth, 83-tool discovery, upstream Meta-RPC calls, and a read-only Gateway status roundtrip pass.

## OAuth refresh-token support

- Authorization-server metadata advertises `offline_access` and `grant_types_supported` includes `refresh_token`.
- Protected-resource metadata advertises only `gateway:owner`; `offline_access` is not a resource permission.
- The consent page renders the client-requested scopes, and the selected scopes pass through `approveConsent()` and `completeAuthorization()`.
- Deployment run 50107585669 verified both metadata documents and passed 12/12 tests. A real ChatGPT authorization/refresh roundtrip remains pending until the new custom MCP connection is added.

## Meta-RPC proxy gate

`PROXY_ROUTES_VERIFIED=true` is enabled because both live routes returned 401 with the correct protected-resource metadata and `gateway:owner` scope challenge. The regression suite checks both the enabled proxy path and an explicit fail-closed configuration.

## Deployment sequence

1. Gateway D1 migrations are complete (run 50090711729); verify the ledger before deployment.
2. GitHub OAuth App is configured and its Client ID/Secret are stored as THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET repository secrets.
3. deploy-gateway-worker.yml ran successfully (GitHub Actions run 50107585669). It passed 12/12 tests, dry-run, D1 ledger checks, deployment, `offline_access` metadata checks, both MCP 401 challenges, and the Windows device API route smoke test.
4. PROXY_ROUTES_VERIFIED=true is enabled only after the live route-protection checks passed. Authenticated upstream tool calls still require a real owner OAuth session.
5. Windows Gateway origin is now Cloudflare and the live task reports online. The old Site remains active as rollback; its nonterminal jobs were intentionally left there and not replayed.

## Source provenance

- Existing ChatGPT Gateway Site project: appgprj_6b1f188962548191994229752edfc476.
- Existing Gateway Site source included here: 78 tools plus 5 additive Meta-RPC proxy tools (83 expected).
- Gemini Connector source remains under ../Gemini-Site/ and is not rebuilt or redeployed by this Worker.
- Windows Gateway source is exported separately in ../Windows-Gateway/ from release branch gateway-release-integration-20261217 at HEAD 640d675dddc6257307a94d8532f318842e331fb6, including the post-release Terminal hardlink fix and current terminal source-pin manifest.

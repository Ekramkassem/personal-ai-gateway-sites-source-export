# Personal AI Gateway — Cloudflare Worker candidate

This is the ChatGPT-facing Gateway Worker deployed to Cloudflare. It is separate from Gemini-Site/ and Windows-Gateway/. The existing ChatGPT Site remains active as rollback until the Windows device and outstanding job state are safely migrated.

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
- Five Meta-RPC proxy tools are enabled after both live MCP routes passed unauthenticated OAuth challenge verification. The 83-tool inventory is covered by regression tests; authenticated live `tools/list` and upstream calls still require an owner OAuth session.

## Windows Provider Bridge routing

- `/api/v1/*` is routed directly to the Gateway device handler, separately from the OAuth-protected `/mcp` and `/clone/mcp` routes.
- The device API requires the existing `X-Device-Key`, rejects browser `Origin` and `oai-authenticated-user-id` headers, and never receives the ChatGPT OAuth token.
- A shadow registration of `yosif-pc` into the new D1 using the existing DPAPI key succeeded; heartbeat also succeeded. The packaged Windows agent module was then tested against Cloudflare with the allowlisted origin override and `User-Agent: Personal-AI-Gateway/8.0`; both register and heartbeat returned HTTP 200 without forwarding the old Site bearer. The running service's origin was not changed, so it still polls the old ChatGPT Site.
- Do not switch the Windows agent until the old Site's outstanding jobs are reconciled or preserved and a new authenticated ChatGPT MCP session has been verified.

## ChatGPT client limitation — direct cutover blocked on Plus

The current account is ChatGPT Plus. OpenAI's current Help Center says custom MCP server connections are available for Business and Enterprise/Edu, not Plus. The existing `Gateway Remote Probe` plugin is a Sites-generated app bound to the old `gateway-remote-probe.lilacstoat8192.chatgpt.site` app ID; updating its plugin archive does not retarget the underlying App binding. Therefore the Cloudflare Worker is deployed and ready, but this Plus account cannot directly add it as a new custom MCP app using the supported ChatGPT UI. Direct ChatGPT cutover requires an eligible Business/Enterprise/Edu workspace, or a separately maintained Sites-hosted compatibility app. Do not disable the old Site until a supported client connection has completed authenticated tool discovery and a `gw_status` call.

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
- The Worker is deployed at https://personal-ai-gateway.sharmayoussef.workers.dev (version 0cf205a1-fded-4f6f-8782-8b3e82b315ba).
- No old Site rows were copied. The device `yosif-pc` was newly registered in the new D1 using its existing DPAPI-stored device key; registration and heartbeat both returned HTTP 200. Only the key digest is stored by the Worker.
- No queued, leased, or incomplete jobs were copied from the old Site.
- The existing ChatGPT Site and its D1 remain the active production endpoint and rollback. Windows Gateway still points to the old Site; do not switch it until old device/job state is preserved.

The new Gateway schema is now created and verified by run 50090711729. No old Site data was copied and the old Site database was not touched.

## Current verification (2026-12-17)

- Gateway-Site regression suite: 12/12 passed.
- Wrangler deploy --dry-run: passed using the actual provisioned D1 and KV IDs.
- Dry-run bundle: 305.86 KiB, 71.25 KiB gzip.
- Cloudflare bindings resolved as env.DB = gateway-remote-probe and env.OAUTH_KV = gateway-oauth-kv.
- The Worker is deployed; OAuth authorization-server and protected-resource metadata are live, and both MCP routes return the expected 401 challenge without a token. Deployment run 50100735059 passed after adding the Windows device API route. The run passed 12/12 tests, OAuth metadata checks, both MCP challenges, and the device-key route smoke test.

## GitHub OAuth App — configured

Registered GitHub OAuth App settings:

- Application name: Personal AI Gateway Cloudflare
- Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
- Authorization callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
- Requested GitHub scope: read:user only.
- OWNER_GITHUB_LOGIN is currently Ekramkassem.

The OAuth App secrets are present as THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET in GitHub Actions. The deploy workflow maps them to the Worker bindings GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET. The callback URL was checked in GitHub settings and matches `/callback`; no owner sign-in has been completed yet.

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

## D1 data migration and safe cutover

The new schema creates devices and jobs; it does not copy live rows from the current ChatGPT Site database.

Before changing the Windows Gateway origin or disabling the old ChatGPT Site:

1. Same-key re-registration of `yosif-pc` into the new D1 is complete. The old Site's job rows have not been copied.
2. Preserve or reconcile any old Site queued, leased, or incomplete jobs before changing the running agent origin. The new D1 stores only the SHA-256 device-key digest; the raw key remains in Windows DPAPI.
3. Reconcile nonterminal jobs without replaying uncertain mutations.
4. Verify the new Worker heartbeat, /mcp, /clone/mcp, OAuth discovery, token issuance, tool discovery (83 tools), and a read-only Gateway status call.
5. Keep the old ChatGPT Site and its D1 intact as rollback until all checks pass.

The old Gateway dashboard currently has one queued plan, one waiting run, and one dispatch marked needs_review. These local Gateway records must remain untouched during the Cloudflare resource setup.

## Meta-RPC proxy gate

`PROXY_ROUTES_VERIFIED=true` is enabled because both live routes returned 401 with the correct protected-resource metadata and `gateway:owner` scope challenge. The regression suite checks both the enabled proxy path and an explicit fail-closed configuration.

## Deployment sequence

1. Gateway D1 migrations are complete (run 50090711729); verify the ledger before deployment.
2. GitHub OAuth App is configured and its Client ID/Secret are stored as THE_GITHUB_CLIENT_ID and THE_GITHUB_CLIENT_SECRET repository secrets.
3. deploy-gateway-worker.yml ran successfully (GitHub Actions run 50100735059). It passed 12/12 tests, dry-run, D1 ledger checks, deployment, OAuth metadata checks, both MCP 401 challenges, and the Windows device API route smoke test.
4. PROXY_ROUTES_VERIFIED=true is enabled only after the live route-protection checks passed. Authenticated upstream tool calls still require a real owner OAuth session.
5. Do not change the Windows Gateway origin or disable the old ChatGPT Site until device identity and nonterminal jobs are migrated and verified.

## Source provenance

- Existing ChatGPT Gateway Site project: appgprj_6b1f188962548191994229752edfc476.
- Existing Gateway Site source included here: 78 tools plus 5 additive Meta-RPC proxy tools (83 expected).
- Gemini Connector source remains under ../Gemini-Site/ and is not rebuilt or redeployed by this Worker.
- Windows Gateway source is exported separately in ../Windows-Gateway/ from release branch gateway-release-integration-20261217 at HEAD 640d675dddc6257307a94d8532f318842e331fb6, including the post-release Terminal hardlink fix and current terminal source-pin manifest.

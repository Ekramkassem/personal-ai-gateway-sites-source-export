# Personal AI Gateway — Cloudflare Worker candidate

This is the ChatGPT-facing Gateway Worker. It is separate from Gemini-Site/ and Windows-Gateway/. It is not yet the production replacement for the existing ChatGPT Site.

## MCP endpoints and authentication

- POST /mcp — ChatGPT connection 1.
- POST /clone/mcp — ChatGPT connection 2.
- Both paths use the same owner-only OAuth resource and require gateway:owner.
- The Worker keeps separate ChatGPT route identities and selects GEMINI_CHATGPT1_MCP_URL or GEMINI_CHATGPT2_MCP_URL for the upstream call.
- Both upstream Actions secrets currently contain the same existing Gemini owner-queue URL. This is intentional: Gemini D1 has one owner_queue slot. Do not mint a second queue capability or rotate the existing one.
- /authorize, /callback, /oauth/token, /oauth/register, and OAuth discovery are handled by Workers OAuth Provider.
- GET /healthz is a minimal non-sensitive health response.

The Worker requires a GitHub OAuth login matching OWNER_GITHUB_LOGIN before issuing a Gateway token. The upstream GitHub token is used only to read /user; it is not stored in OAuth props. OAuth grants and tokens are stored in the dedicated OAUTH_KV namespace.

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
- The Worker has not yet been deployed.
- No device or job rows have been imported from the existing ChatGPT Site.
- The existing ChatGPT Site and its D1 remain the active production endpoint and rollback.

The new Gateway schema is now created and verified by run 50090711729. No old Site data was copied and the old Site database was not touched.

## Current verification (2026-12-17)

- Gateway-Site regression suite: 10/10 passed.
- Wrangler deploy --dry-run: passed using the actual provisioned D1 and KV IDs.
- Dry-run bundle: 305.86 KiB, 71.25 KiB gzip.
- Cloudflare bindings resolved as env.DB = gateway-remote-probe and env.OAUTH_KV = gateway-oauth-kv.
- The Worker is still not deployed; the missing GitHub OAuth App secrets are the remaining deployment blocker.

## GitHub OAuth App — still required

Create a dedicated GitHub OAuth App for this Worker:

- Application name: Personal AI Gateway Cloudflare
- Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
- Authorization callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
- Requested GitHub scope: read:user only.
- OWNER_GITHUB_LOGIN is currently Ekramkassem.

The GitHub Actions secrets GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET are not present yet. They must be created from the OAuth App before the deploy workflow can run.

## GitHub Actions secrets and Cloudflare permissions

Present in the repository:
- CLOUDFLARE_API_TOKEN
- GEMINI_CHATGPT1_MCP_URL
- GEMINI_CHATGPT2_MCP_URL

Still missing:
- GITHUB_CLIENT_ID
- GITHUB_CLIENT_SECRET

The two Gemini URL secrets were populated from the current Windows DPAPI queue capability without printing or committing the value. They point to the existing /gemini/q/ endpoint. Do not rotate the capability or BRIDGE_KEY as part of this migration.

The Cloudflare token was successfully verified by the provisioning workflow and has the required access for:
- Account Settings Read
- Workers Scripts Write
- D1 Read/Write
- Workers KV Storage Read/Write

## D1 data migration and safe cutover

The new schema creates devices and jobs; it does not copy live rows from the current ChatGPT Site database.

Before changing the Windows Gateway origin or disabling the old ChatGPT Site:

1. Export the existing Gateway Site D1 rows for devices and jobs, or use a verified same-key re-registration procedure for the device.
2. Preserve the registered yosif-pc device digest and any queued, leased, or incomplete jobs. Do not copy or expose the raw device key.
3. Reconcile nonterminal jobs without replaying uncertain mutations.
4. Verify the new Worker heartbeat, /mcp, /clone/mcp, OAuth discovery, token issuance, tool discovery (83 tools), and a read-only Gateway status call.
5. Keep the old ChatGPT Site and its D1 intact as rollback until all checks pass.

The old Gateway dashboard currently has one queued plan, one waiting run, and one dispatch marked needs_review. These local Gateway records must remain untouched during the Cloudflare resource setup.

## Meta-RPC proxy gate

dist/server/index.js deliberately keeps PROXY_ROUTES_VERIFIED=false. The five Meta-RPC tools are discoverable, but calls fail closed until both /mcp and /clone/mcp have been verified as OAuth-protected on the live Cloudflare Worker.

The tests/meta_rpc_proxy.test.mjs test simulates the post-verification state in memory; it does not enable the production proxy gate. Do not set the flag to true before live verification.

## Deployment sequence

1. Gateway D1 migrations are complete (run 50090711729); verify the ledger before deployment.
2. Create the GitHub OAuth App and add GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET as repository secrets.
3. Run deploy-gateway-worker.yml with confirmation DEPLOY_GATEWAY. It runs tests, dry-run, applies any pending migrations, uploads secrets, deploys the Worker, and checks unauthenticated rejection on both MCP routes.
4. Keep PROXY_ROUTES_VERIFIED=false until the OAuth routes have been independently verified.
5. Do not change the Windows Gateway origin or disable the old ChatGPT Site during this deployment.

## Source provenance

- Existing ChatGPT Gateway Site project: appgprj_6b1f188962548191994229752edfc476.
- Existing Gateway Site source included here: 78 tools plus 5 additive Meta-RPC proxy tools (83 expected).
- Gemini Connector source remains under ../Gemini-Site/ and is not rebuilt or redeployed by this Worker.
- Windows Gateway source is exported separately in ../Windows-Gateway/ from release branch gateway-release-integration-20261217 at HEAD 640d675dddc6257307a94d8532f318842e331fb6, including the post-release Terminal hardlink fix and current terminal source-pin manifest.

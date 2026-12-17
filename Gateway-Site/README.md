# Personal AI Gateway — Cloudflare Worker candidate

This folder is the deployable Cloudflare Worker candidate for the existing ChatGPT Gateway Site. It preserves the existing Gateway MCP handler and D1 schema, adds owner-only OAuth 2.1, and keeps the existing Gemini Connector as the upstream Meta-RPC service.

## Endpoints

- POST /mcp — ChatGPT connection 1.
- POST /clone/mcp — ChatGPT connection 2.
- Both paths are protected by the same owner-only OAuth resource and require gateway:owner.
- The Gateway handler distinguishes ChatGPT connection 1 and connection 2, selecting GEMINI_CHATGPT1_MCP_URL or GEMINI_CHATGPT2_MCP_URL. Both GitHub Actions secrets currently point to the same existing Gemini owner-queue URL because Gemini D1 has a single owner_queue slot; the two ChatGPT route identities remain separate at this Worker.
- /authorize, /callback, /oauth/token, /oauth/register, and OAuth discovery are handled by Workers OAuth Provider.
- GET /healthz is a minimal non-sensitive health response.

The Worker requires a GitHub OAuth login matching OWNER_GITHUB_LOGIN before it issues a Gateway token. The upstream GitHub token is used only to read /user; it is not stored in OAuth props. The OAuth provider stores its own token and grant records in OAUTH_KV.

## Cloudflare resources — create new resources, do not reuse Gemini D1

wrangler.jsonc contains placeholder IDs until the deployer creates the new resources:

1. Create a new D1 database named gateway-remote-probe.
2. Create a new KV namespace for OAUTH_KV.
3. Replace the placeholder IDs in wrangler.jsonc.
4. Apply the two existing Gateway D1 migrations from dist/.openai/drizzle.

Do not bind this Worker to the Gemini Connector D1 database. The Gemini Worker and Gateway Worker have separate data models and must remain separate.

## GitHub OAuth App

Create a dedicated GitHub OAuth App for this Worker:

- Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
- Authorization callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
- Requested GitHub scope: read:user only.
- OWNER_GITHUB_LOGIN is currently Ekramkassem; change it only if the owner account changes.

Set these as Cloudflare Worker secrets (and GitHub Actions secrets if using the workflow):

- GITHUB_CLIENT_ID
- GITHUB_CLIENT_SECRET
- GEMINI_CHATGPT1_MCP_URL
- GEMINI_CHATGPT2_MCP_URL

The Gemini queue URL is a capability and must remain secret. The two Actions secret names are provisioned from the current Windows DPAPI queue capability and currently contain the same existing /gemini/q/ URL; this matches the single owner_queue slot in Gemini D1. Do not rotate the capability or BRIDGE_KEY as part of this migration.

## D1 data migration and safe cutover

The schema migrations create devices and jobs; they do not copy live rows from the current ChatGPT Site database.

Before changing the Windows Provider Bridge origin or disabling the old ChatGPT Site:

1. Export the existing Gateway Site D1 rows for devices and jobs.
2. Preserve the registered yosif-pc device digest and any queued, leased, or incomplete jobs. Do not copy or expose the raw device key.
3. Import those rows into the new Gateway D1, or explicitly re-register the same existing device key and reconcile each nonterminal job without replaying uncertain mutations.
4. Verify the new Worker heartbeat, /mcp, /clone/mcp, OAuth discovery, token issuance, tool discovery (83 tools), and a read-only Gateway status call.
5. Keep the old ChatGPT Site and its D1 intact as rollback until all checks pass.

The last pre-migration dashboard snapshot showed nonterminal work in the old Gateway. Treat those rows as live state; do not discard them.

## Meta-RPC proxy gate

dist/server/index.js deliberately keeps PROXY_ROUTES_VERIFIED=false. The five Meta-RPC tools are discoverable, but calls fail closed until the deployer verifies that both /mcp and /clone/mcp are protected by OAuth on the live Cloudflare Worker. Only after that live verification should the flag be changed to true.

The tests/meta_rpc_proxy.test.mjs test simulates the post-verification state in memory; it does not enable the production proxy gate.

## Deployment prerequisites

- GitHub Actions secrets CLOUDFLARE_API_TOKEN, GEMINI_CHATGPT1_MCP_URL, and GEMINI_CHATGPT2_MCP_URL are present.
- GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET are still required from a GitHub OAuth App whose callback URL is https://personal-ai-gateway.sharmayoussef.workers.dev/callback.
- Cloudflare API token permissions must include Account Settings Read, Workers Scripts Write, D1 Read/Write, and Workers KV Storage Read/Write.
- The provision workflow creates a dedicated D1 and KV namespace only. The deploy workflow remains blocked until OAuth secrets exist.

## Local checks

Run npm ci, npm test, then npm run deploy:dry-run.

wrangler deploy --dry-run requires the D1 and KV IDs to be replaced first. The full deploy and remote D1 migration are manual-only.

## Source provenance

- Existing ChatGPT Gateway Site project: appgprj_6b1f188962548191994229752edfc476.
- Existing Gateway Site source included here: 78 tools plus 5 additive Meta-RPC proxy tools (83 expected).
- Existing Gemini Connector source remains under ../Gemini-Site/; it is not rebuilt or redeployed by this Worker.
- The Windows Gateway source is exported separately in ../Windows-Gateway/ from branch gateway-release-integration-20261217 at HEAD 640d675dddc6257307a94d8532f318842e331fb6, including the post-release Terminal hardlink fix and current terminal source-pin manifest. The Windows runtime remains separate from this Cloudflare Worker.
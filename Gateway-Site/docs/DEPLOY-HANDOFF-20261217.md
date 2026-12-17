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
- GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET are still missing.
- Gateway D1 migrations 0000_bridge.sql and 0001_operations.sql were applied successfully in run 50090711729; devices/jobs tables and jobs operation columns were verified. No old Site rows were imported. Gateway Worker is not deployed.
- The existing ChatGPT Site and D1 remain active and must stay available as rollback.

## Steps

1. Gateway D1 schema migration is complete (run 50090711729). It created only the new empty schema; it did not copy data from the old Site.
2. Create the GitHub OAuth App:
   - Homepage: https://personal-ai-gateway.sharmayoussef.workers.dev
   - Callback: https://personal-ai-gateway.sharmayoussef.workers.dev/callback
   - Scope: read:user
   Add its Client ID and Client Secret to repository Actions secrets named GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET.
3. Run .github/workflows/deploy-gateway-worker.yml with confirmation DEPLOY_GATEWAY. It runs regression tests, dry-run, migrations, uploads secrets, deploys, and verifies that unauthenticated requests to both /mcp and /clone/mcp are rejected.
4. Keep PROXY_ROUTES_VERIFIED=false until both routes have passed live OAuth verification.
5. Do not switch the Windows Gateway origin yet. First preserve/export old Site D1 devices and jobs, or verify a same-key re-registration procedure. Preserve queued, leased, and incomplete jobs; do not replay uncertain mutations.
6. Verify OAuth discovery, owner-only token issuance, both MCP routes, the expected 83 tools, Windows heartbeat, and read-only status.
7. Only after all checks pass, open the Meta-RPC proxy gate and redeploy.
8. Keep the old ChatGPT Site and its D1 intact as rollback until sealed-result recovery is proven.

The Windows runtime source is in Windows-Gateway/. Its original release checkpoint is 640d675dddc6257307a94d8532f318842e331fb6 and it includes the later tested Terminal hardlink fix. Do not replace the live Windows runtime or alter its DPAPI state as part of provisioning.

Do not change the Gemini Connector Worker, its D1, BRIDGE_KEY, queue capability, or Windows DPAPI-stored Gemini bridge key during this cutover.

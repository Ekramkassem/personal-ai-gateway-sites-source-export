# Deployment handoff — Gateway Site to Cloudflare

Branch: gateway-cloudflare-migration-20261217

Deploy only Gateway-Site/. Preserve the existing Gemini-Site/ Worker and its D1 unchanged.

The Windows runtime remains separate on local branch gateway-release-integration-20261217 at HEAD 640d675dddc6257307a94d8532f318842e331fb6 (which includes integration commit c946a26938364faf0e91e88e0c7282b281b7fc98). Do not replace it during the Cloudflare Site cutover.
Its source is now included in the repository at Windows-Gateway/; that package adds the already-tested Terminal hardlink fix and source-pin manifest without replacing the local runtime.

1. Inspect Gateway-Site/README.md and wrangler.jsonc.
2. Create a dedicated Gateway D1 and OAuth KV namespace; replace the placeholder IDs.
3. Create the GitHub OAuth App with callback /callback; set GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET.
4. Set the two existing Gemini capability URLs as Worker secrets GEMINI_CHATGPT1_MCP_URL and GEMINI_CHATGPT2_MCP_URL. Never write them to GitHub.
5. Run npm ci, npm test, then npm run deploy:dry-run.
6. Apply Gateway D1 migrations only to the new Gateway D1.
7. Export/import the old Site D1 devices and jobs rows before changing the Windows bridge origin. Preserve nonterminal jobs and the current device key.
8. Verify OAuth and owner rejection on both /mcp and /clone/mcp. Confirm the two paths still route to separate Gemini capability URLs.
9. Only after live verification, set PROXY_ROUTES_VERIFIED=true, redeploy, and verify all 83 tools.
10. Keep the old ChatGPT Site and D1 online as rollback until heartbeat, tool calls, and sealed-result recovery are verified.

Do not change the Gemini Connector Worker, its D1, BRIDGE_KEY, or the Windows DPAPI-stored device key during this cutover.
# Windows Gateway V13 + GNE + AgentTaskBroker

This is the Windows-side source package that was missing from the initial GitHub export. It is kept separate from Gemini-Site/ and Gateway-Site/ because those are independent Cloudflare Workers.

## Source provenance

- Release branch: gateway-release-integration-20261217
- Release checkpoint: 640d675dddc6257307a94d8532f318842e331fb6
- Integration commit included in its history: c946a26938364faf0e91e88e0c7282b281b7fc98
- The release worktree was clean when exported.
- Only the terminal hardlink compatibility change was overlaid from the live Windows workspace; no unrelated dirty main files were copied.

## Terminal hardlink fix — included and retested

The release checkpoint had the older st_nlink == 1 restriction. The live, Gemini-tested version changes only Gateway/code_collaboration.py so regular files with multiple hard links can be hashed; the regular-file and reparse-point checks remain. The companion test file was updated too.

- Gateway/code_collaboration.py SHA-256: 55def80d9e0f76ff699500a9a5ae57c280f1aae93a3b8088724a68454797782c
- Gateway/code_collaboration_test.py: 18/18 tests passed on the packaged source.
- The Windows test confirmed cmd.exe has multiple hard links and that sha_file() hashes it successfully.
- The current Logs/terminal-owner-v1.json source-pin manifest is included. Its pythonw.exe hash was checked against the actual installed interpreter on the source PC; the executable itself is intentionally not stored in GitHub.
- Gemini Desktop's actual Terminal regression had already completed through the Gemini Task Connector: job 20261217140500000000000000000001, exit code 0, empty stderr, and output GEMINI_CONNECTOR_TERMINAL_HARDLINK_FIX_OK. This is recorded evidence; the live test is not being replayed.

## Cloudflare transition readiness

The Windows Provider Bridge candidate supports the Cloudflare Gateway Worker through the allowlisted `GATEWAY_REMOTE_PROBE_BASE` override. The user-scope environment variable is now set to `https://personal-ai-gateway.sharmayoussef.workers.dev/api/v1`, and the scheduled task `AI Workspace Gateway Remote Probe` was restarted. Its live `state.json` reports `state=online` and the Cloudflare API base. The existing DPAPI device key is unchanged. The old ChatGPT Site remains available as rollback; old queued/leased/waiting/needs_review jobs were intentionally not migrated or replayed.

## Included components

- Gateway/gateway_v13.py and its V13 import closure.
- Five V13 MCP registration modules: Code Collaboration, Native Code Jobs, Native Code Worker Control, Parallel Managed, and Advanced Workspace.
- GNE core and FastMCP adapter (19 canonical GNE operations).
- AgentTaskBroker adapter, Worker Bridge, recovery runner, principal binding and pending-result checkpoint logic.
- Focused regression tests and integration notes.
- proposals/: D1 AgentTaskBroker migrations 0003/0004 and the Stage 2 Meta-RPC v3 source/reference tests.
- Config/workspace.example.json and the device-specific terminal source-pin manifest.

## Verified release evidence

These are separate scopes; do not add the counts together.

| Check | Result | Scope |
|---|---:|---|
| Gateway aggregate | 306/306 | Release checkpoint 640d675 before the terminal overlay |
| Focused AgentTaskBroker/GNE regression | 47/47 | Release checkpoint |
| GNE/Broker unittest discovery | 164 passed, 1 skipped | Release checkpoint; Windows symlink-privilege skip |
| Gateway V13 FastMCP registration | 97 tools | Release checkpoint |
| Canonical GNE operations | 19 tools | Kept behind GwCallGneAdapter and broker policy |
| Code Collaboration after hardlink overlay | 18/18 | Re-run on this exported package |
| Gemini Terminal hardlink regression | Completed, exit 0 | Actual Gemini Desktop via Gemini Task Connector |

## Runtime and activation state

- Gemini Connector is the already-deployed Cloudflare Worker and remains the Windows Provider Bridge origin.
- Gemini D1 migrations 0000_provider through 0004_agent_task_broker_backfill were reported applied in the release checkpoint; all five AgentTaskBroker tables were present.
- agent_task_broker_enabled=false remains intentional until the first authenticated ChatGPT OAuth session discovers the 83 tools and completes upstream Meta-RPC calls against the deployed Cloudflare Gateway.
- No live AgentTaskBroker task was dispatched in the release checkpoint.
- Gateway-Site/ is the deployed Cloudflare Worker. Its `PROXY_ROUTES_VERIFIED=true` gate was enabled only after both MCP routes passed live OAuth protection checks; authenticated owner tool calls remain to be verified.
- Keep the existing ChatGPT Site and its D1 as rollback until the new ChatGPT custom MCP connection completes OAuth, tool discovery, upstream result roundtrips, and status recovery.

## Excluded from this public source package

No DPAPI blobs, BRIDGE_KEY, Gemini queue capability, Cloudflare API token, GitHub OAuth secret, SQLite runtime databases, local root grants, user logs, or installed Python executable are included. The terminal source-pin JSON contains only file hashes and is specific to the current Windows installation.

## Restore layout

The code expects Gateway/, Config/, and Logs/ to be siblings at the AI-Workspace root. To reconstruct the source layout, copy the contents of this Windows-Gateway/ directory into the workspace root, not the Windows-Gateway directory itself. The terminal pin belongs at Logs/terminal-owner-v1.json. Keep the actual local root-grant and DPAPI state files in place; do not replace them with templates from this repository.

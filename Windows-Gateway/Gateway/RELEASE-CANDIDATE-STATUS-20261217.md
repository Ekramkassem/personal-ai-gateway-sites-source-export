# Gateway V13 + GNE + AgentTaskBroker ? Release Candidate

Date: 2026-12-17
Branch: gateway-release-integration-20261217
Base: agenttaskbroker-integration-20261216 (64caa23)

## Included

- Gateway V13 entrypoint and its complete local import closure from the current AI-Workspace working copy.
- Five V13 MCP registration modules: Code Collaboration, Native Code Jobs, Native Code Worker Control, Parallel Managed, and Advanced Workspace.
- GNE core (19 tools) and FastMCP adapter.
- AgentTaskBroker adapter, Worker Bridge, recovery runner, principal-binding checks, and pending-result checkpoint handling.
- Focused tests and integration notes.

## Tool surfaces ? keep distinct

- Local Gateway V13: 97 tools successfully registered by FastMCP import/list smoke.
- GNE: 19 local execution tools, intentionally kept behind GwCallGneAdapter and broker policy. They are not registered directly on the peer-facing MCP surface.
- ChatGPT Gateway Site: 78 existing tools + 5 Meta-RPC proxy tools = 83 expected after its Site/Worker source is deployed. The Meta-RPC calls remain fail-closed while PROXY_ROUTES_VERIFIED=false.

## AgentTaskBroker runtime state (updated 2026-12-17)

- windows_provider_bridge.py contains agent_task_broker_tick and the DPAPI-backed runner integration.
- Current Windows bridge reports online against gemini-task-connector.sharmayoussef.workers.dev.
- The bridge principal derived from DPAPI BRIDGE_KEY successfully authenticated against the deployed Worker.
- The Gemini requester principal is separately derived from the owner-queue URL token via its D1 queue hash; the existing profile=gemini binding matches that identity and grants user rw + terminal.
- D1 migrations 0000_provider through 0004_agent_task_broker_backfill are all applied on the remote gemini-task-connector database.
- All five AgentTaskBroker tables are present; the current agent_tasks table has zero rows.
- No pending broker receipt is present.
- agent_task_broker_enabled=false remains intentional until the separate Gateway Site Cloudflare OAuth/MCP endpoint is deployed and verified.
- No live broker task has been dispatched or executed.

## Verification (updated 2026-12-17)

- Full Gateway aggregate: 306 tests ran, 306 passed, zero failures; runtime 122.777 seconds.
- Focused AgentTaskBroker/GNE policy and bridge regression: 47/47 passed.
- GNE/Broker unittest discovery: 165 tests ran, 164 passed and 1 skipped (the existing Windows symlink-privilege skip).
- Gateway V13 FastMCP registration smoke: 97 tools.
- GNE MCP cold initialize + tools/list smoke: 0.735 seconds.
- The Gemini profile now receives all 19 canonical GNE operations when the D1 task's requester_principal_id matches its configured binding and the bound root is rw + terminal.
- The six terminal/search follow-up operations remain denied to other peer profiles.
- Cloudflare D1 migration ledger explicitly reports 0000_provider, 0001_owner_queue, 0002_gateway_calls, 0003_agent_task_broker, and 0004_agent_task_broker_backfill as applied. All five AgentTaskBroker tables are present.

## Branch reconciliation decisions

- The hydrogen-agenttaskbroker-adapter branch was not merged wholesale. Its parallel gw_call_adapter/HTTP bridge implementation removes the current Worker Bridge execute_broker_task result-checkpoint path and uses a different broker API. The current integration branch already has recursive forged-identity rejection and principal binding propagation; its at-most-once result checkpoint was preserved.
- The separate D1 audit proposal was not merged into the Windows Gateway branch. The deployed Gemini Cloudflare source already contains the required D1 task hydration and start-running behavior. Keep Gemini-Site as the source of truth for the deployed Worker implementation.

## Cloudflare / ChatGPT Site migration

- Gemini Connector is already deployed on Cloudflare and remains the Windows bridge origin.
- The Gateway Site source checkout has the Meta-RPC proxy patch pointing to the new Gemini Cloudflare host.
- The proxy route gate remains PROXY_ROUTES_VERIFIED=false; it must not be enabled until the Cloudflare Gateway Worker has proper ChatGPT-compatible OAuth protection and both MCP routes are verified.
- Gateway Site currently has two D1 migrations (0000_bridge.sql, 0001_operations.sql). A separate Gateway D1 database and OAuth KV namespace are required for a Cloudflare deployment.
- Preserve the existing ChatGPT Site and its D1 as rollback until Cloudflare OAuth, D1 migration, device re-registration, and MCP discovery are verified.
- The last live Gateway dashboard snapshot showed one queued plan, one waiting run, and one dispatch needing review. Resolve or explicitly preserve these host-side items before any destructive cutover.

## Next steps

1. Finish Gateway-Site Cloudflare OAuth 2.1 using an established identity provider (GitHub owner login is the current candidate).
2. Provision a dedicated Gateway D1 database and OAuth KV namespace.
3. Deploy with the Meta-RPC route gate still closed; verify OAuth and both /mcp and /clone/mcp paths.
4. Transfer the current Windows device registration to the new Gateway Worker without rotating the existing device key.
5. Enable AgentTaskBroker only after the new Gateway MCP is live; then run one synthetic end-to-end task and verify sealed-result recovery.
6. Keep the old ChatGPT Site available until all checks pass.

## Post-release Terminal hardlink compatibility overlay

The exported package includes the already Gemini-tested Terminal fix that was applied after the 640d675 release checkpoint:

- code_collaboration.py now accepts regular files with multiple hard links for hashing; the regular-file and reparse-point checks remain.
- code_collaboration_test.py now verifies both hardlink workspace snapshots and hashing of the Windows system cmd.exe.
- The packaged Code Collaboration suite passed 18/18 on 2026-12-17.
- Logs/terminal-owner-v1.json is the current source-pin manifest. Its source hashes match the packaged files; the installed pythonw.exe hash was also verified on the source PC.
- Gemini Desktop had already completed the real Terminal regression through Gemini Task Connector with exit code 0 and the expected success marker. The job is recorded in Windows-Gateway/README.md.

The release checkpoint's 306/306 and 47/47 results remain baseline evidence from before this narrowly scoped overlay; they were not rerun as part of the source export.

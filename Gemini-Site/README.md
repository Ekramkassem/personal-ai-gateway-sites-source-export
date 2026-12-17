# Gemini Connector — deployed Cloudflare Worker source

## Production status

- Cloudflare account ID: 756836693310cf60123fea7f81b5cc16.
- Worker: gemini-task-connector.
- Production URL: https://gemini-task-connector.sharmayoussef.workers.dev
- D1 database: gemini-task-connector.
- D1 database ID: 4386a898-12da-458e-b8f8-6cb989e804f9.
- Worker version deployed by GitHub Actions run 50065722183: 46254210-9b94-4704-9fa7-27fdd49e36fa.
- Deployed source commit: 6f27058809f876ed0dbfed9bf054fe47a71ac4e3.
- Deployment run completed successfully on 2026-12-17. The workflow checked both required secrets without printing their values, ran the unified MCP regression suite, completed the Wrangler dry run, uploaded the existing BRIDGE_KEY as a Worker secret, and deployed the Worker.

Do not rotate BRIDGE_KEY or the Windows DPAPI-stored bridge key as part of the separate ChatGPT Gateway migration.

## MCP routes

The Worker retains both MCP interfaces:

- Legacy route: /gemini/q/{capability}/mcp — exposes all 91 original tools.
- Unified route: /gemini/u/{capability}/mcp — exposes one tool named gateway.

The unified gateway tool accepts:
- operation=catalog to discover the existing 91 operations and their input schemas.
- operation=<original_tool_name> to dispatch through the existing Gateway handler with the original arguments.

The unified route does not bypass the existing private queue capability. Unknown operations and direct legacy tool names are rejected. The old 91-tool route remains available for rollback and compatibility.

## Unified MCP deployment verification

GitHub Actions deployment run 50065722183 completed successfully from commit 6f27058809f876ed0dbfed9bf054fe47a71ac4e3.

All five unified MCP regression tests passed:
1. Unified endpoint exposes one tool while the original queue route retains all 91.
2. Unified catalog discovers all 91 operations and matching schemas.
3. Unified dispatcher routes through the existing Gateway handler.
4. Direct legacy tool names and unknown operations are rejected.
5. The existing private queue capability is still required.

The workflow also completed Wrangler dry-run and production deployment. Cloudflare reported Worker version ID 46254210-9b94-4704-9fa7-27fdd49e36fa.

## D1 migration state

The full fresh-database migration chain is included:

- 0000_provider.sql
- 0001_owner_queue.sql
- 0002_gateway_calls.sql
- 0003_agent_task_broker.sql
- 0004_agent_task_broker_backfill.sql

The initial migration workflow run 50049513668 succeeded. Follow-up read-only migration audits 50073491880 and 50074676208 completed successfully. The latest audit found no migrations pending, verified all five AgentTaskBroker tables, and inspected current task states without mutation.

The D1 migration ledger reports all five migrations applied. The Worker and D1 are separate from the ChatGPT Gateway Site's future Cloudflare database.

## GitHub Actions workflows

- .github/workflows/migrate-gemini-d1.yml — manual-only migration workflow. It inspects the remote migration ledger before applying anything.
- .github/workflows/deploy-gemini-worker.yml — manual-only deployment workflow. It checks CLOUDFLARE_API_TOKEN and BRIDGE_KEY without printing them, runs the unified MCP tests and dry-run, uploads BRIDGE_KEY as a Worker secret, then deploys.

Secrets are managed through GitHub Actions and Cloudflare. Their values are not stored in this repository.

## Windows Provider Bridge and Terminal

The existing Windows Provider Bridge remains connected to this Worker. The current Windows Gateway source and its post-release Terminal hardlink fix are exported separately in ../Windows-Gateway/.

Gemini Desktop completed the actual Terminal regression through the Gemini Task Connector:
- Job: 20261217140500000000000000000001
- State: completed
- Exit code: 0
- stderr: empty
- stdout marker: GEMINI_CONNECTOR_TERMINAL_HARDLINK_FIX_OK

The DPAPI state, bridge key, queue capability URL, local root grants, and runtime databases are not included in this source export.

## Separation from ChatGPT Gateway

Gemini-Site is already deployed and must remain unchanged while the ChatGPT Gateway moves separately.

Gateway-Site/ is the separate ChatGPT-facing Cloudflare Worker candidate. It requires its own D1 database and OAuth KV namespace, migration of the old Gateway Site's device/job state, and live OAuth verification of both /mcp and /clone/mcp before its Meta-RPC proxy gate is opened.

Never reuse this Gemini D1 database for Gateway-Site.


## Brokered GNE operations

The Meta-RPC `gw_catalog` now discovers the 19 brokered GNE operations. Use `category: "gne"` to list all of them, or the existing `host_file`, `host_terminal`, `code`, and `diagnostics` categories to filter by function. Each entry is marked `scope: "brokered_gne"` and includes its input schema on request.

Invoke a GNE operation through `gw_call` with its `gne_*` name. The call creates an AgentTaskBroker task; the Windows Gateway validates the authenticated principal and local root grants before execution. Poll `gw_job_status` with the returned 32-character task ID to collect the result. GNE operations are discoverable catalog entries, not additional top-level MCP tools, so the existing 91-tool surface is unchanged.


# Gemini MCP Gateway Tool Expansion â Design

## Intent
Extend the already-connected Gemini queue MCP endpoint so Gemini can call the existing Gateway V8 tool catalog, including CUA/Desktop, terminal, host files, coding jobs, workspaces, processes, services, and job management. The current Gemini task workflow must continue working unchanged.

## Goals
- Preserve the exact configured Gemini connection URL, capability, transport, BRIDGE_KEY, D1 database, and seven task tools.
- Expose 77 of the 78 existing Gateway V8 MCP tool definitions only on the authenticated permanent queue-capability endpoint. Exclude `gateway_gemini_queue_enqueue` because its current literal approval flag lets Gemini self-approve an upload.
- Reuse the exact Gateway V8 local dispatcher, `remote_probe_agent_v8_gemini_candidate.job_payload`, and its existing `remote_unified_operations_v8_gemini_candidate` / `remote_operations` routing.
- Dispatch requests outbound from the existing limited interactive Windows bridge; never expose Gateway credentials to the hosted Worker or Gemini.
- Use queue-hash-scoped durable per-call IDs, stable canonical arguments, request_id deduplication, explicit mutating classification, leases, DPAPI-cached result receipts, owner-side status reconciliation, and a status tool. Never replay uncertain mutations.
- Preserve the current Gateway V8 owner policy, CUA target identity checks, bounded roots, and worker pinning. Do not add a new approval bypass or silently change the existing policy.

## Non-goals
- Do not create or reconnect a Gemini Connected App.
- Do not change the Gemini URL, queue capability, BRIDGE_KEY, current task connector behavior, or Gateway V8 deployment.
- Do not add generic shell, arbitrary filesystem, unrestricted desktop, or new privilege bypasses.
- Do not alter the existing Gateway terminal/CUA approval and privilege policy; the bridge inherits the current configured behavior.

## Approaches
1. **Direct public Worker-to-Gateway connection:** rejected because it would require exposing Gateway credentials or inbound Windows access.
2. **Separate replacement MCP endpoint:** rejected because the user explicitly requires the existing Gemini connection to remain unchanged.
3. **Additive owner-side RPC over the existing /bridge channel (selected):** the queue-capability MCP endpoint accepts Gateway tool calls and stores durable requests in D1. The already-running Windows bridge polls outbound using its existing BRIDGE_KEY, invokes the existing Gateway V8 dispatcher locally, and posts a bounded result receipt. This preserves the current URL and credentials while keeping Gateway execution local.

## Tool and authorization behavior
- Existing anonymous synthetic endpoint and per-task capability endpoints retain their current tool lists and behavior.
- Only the permanent queue-capability endpoint advertises the Gateway V8 tools.
- The 77 advertised Gateway tools use the exact schemas and validation from the existing Gateway V8 Site worker; device_id is bound locally to `yosif-pc`, while request_id remains explicit for retry identity. The self-approval upload tool is withheld.
- The four connection/status helper operations are handled locally; `gateway_job_status` reads the new queue-scoped durable call ledger.
- Add a narrow `gateway_call_cancel` helper that cancels only calls still queued. A leased/running call cannot be force-killed by this layer.
- The bridge's /bridge calls remain authenticated with the existing DPAPI-protected BRIDGE_KEY. No new credential or public endpoint is introduced.

## Async and idempotency
- Tool submission returns a job_id immediately. Gemini polls `gateway_job_status` until completed/unknown/expired.
- request_id is unique within the authenticated queue hash. Stable canonical arguments make exact retries return the same job; conflicting reuse is rejected.
- The bridge passes the stable UUID job_id to Gateway V8. Its mutating-operation set is pinned to and regression-tested against the local Gateway V8 `MUTATIONS` set (41 operations). The existing Gateway V8 mutation ledger handles completed receipts and returns UnknownOutcomeDoNotReplay for uncertain mutations.
- A lease expiration never re-leases a mutating operation; it becomes `unknown`. Read-only operations may be re-leased with the same stable job ID. The local bridge persists exact DPAPI receipts and reconciles `gateway_status` before any resend.
- Results are capped at 48 KiB; oversized results become explicit bounded errors. The queue is capped at 32 pending calls; completed/cancelled/expired rows are pruned after 24 hours and unknown outcomes after seven days.

## Files
- `dist/server/gateway-tools.mjs`: extracted, reusable 78-tool schema/validation registry from the current Gateway V8 Worker.
- `dist/server/index.js`: queue-only tool discovery, D1 call ledger, /bridge poll/result actions, status and cancel handlers.
- `dist/.openai/drizzle/0002_gateway_calls.sql`: additive D1 tables for gateway calls and bridge heartbeat.
- `windows_provider_bridge.py`: outbound RPC polling and dispatch through the existing Gateway V8 job_payload, outside `state_lock`, with a DPAPI pending-receipt cache and local emergency switch.
- `verify.mjs`, `verify_gateway_bridge.py`, and existing bridge tests: boundary, idempotency, dispatch, and regression coverage.
- `README.md`: explain the additive tools and preserve current connection instructions.

## Acceptance
- Existing anonymous synthetic endpoint still exposes exactly seven task tools.
- Existing per-task URL still exposes exactly seven task tools.
- Existing queue URL remains byte-for-byte the same and exposes get_next_task, the seven task tools, 77 Gateway tools, and one cancellation helper (86 tools total).
- Gemini tool calls can invoke representative read-only, terminal, file, code, and CUA operations through the local V8 dispatcher.
- No public endpoint receives Gateway credentials; no Gateway V8 or Gemini auth changes.
- All offline tests pass; a live smoke test uses read-only operations first and then relies on the existing Gateway V8 CUA/terminal policy. No new local approval bypass is added.

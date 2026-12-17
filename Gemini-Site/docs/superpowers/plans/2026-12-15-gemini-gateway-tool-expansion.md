# Gemini MCP Gateway Tool Expansion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add the existing Gateway V8 tool catalog to Gemini's already-connected queue MCP endpoint without changing its URL, credentials, task tools, or Gateway V8 deployment.

**Architecture:** The hosted Gemini Worker advertises 77 of the existing 78 Gateway tool schemas only when the permanent queue capability authenticates; the self-approval upload operation is withheld. It writes queue-hash-scoped calls to an additive D1 ledger. The existing Windows provider bridge polls /bridge outbound, invokes the existing V8 `job_payload` dispatcher outside the state lock, persists exact DPAPI receipts, reconciles owner-side status, and stores bounded results. Gemini uses `gateway_job_status` to poll; `gateway_call_cancel` cancels only not-yet-leased calls.

**Tech Stack:** Cloudflare-style Worker JavaScript, D1 SQLite, Python Windows bridge, existing Gateway V8 dispatcher, Node test harness, unittest.

**Spec:** `docs/superpowers/specs/2026-12-15-gemini-gateway-tool-expansion-design.md`

## Global Constraints
- Preserve the existing Gemini queue URL, capability, BRIDGE_KEY, D1 database, and current seven task tools.
- Do not modify the Gateway V8 Site or its credentials.
- Do not expose the Gateway BRIDGE_KEY or local Windows credentials to the hosted Worker.
- Keep the anonymous synthetic endpoint and per-task capability endpoint unchanged.
- Use the existing local Gateway V8 dispatcher and current owner policy unchanged.
- Do not add a new approval bypass or alter the current terminal/CUA privilege behavior.
- Keep every result at or below 48 KiB; never replay uncertain mutations with a new job identity.

## Review Focus
- A public synthetic or per-task endpoint accidentally advertises Gateway tools â test each endpoint independently.
- request_id reused with different operation/arguments â reject without creating another call.
- A bridge lease expires after a mutation â mark unknown, do not re-lease, and reconcile only the exact DPAPI-cached receipt after owner-side status confirms the same lease.
- CUA or terminal execution â verify the bridge does not bypass or modify the current Gateway V8 owner policy.
- Worker result is oversized, malformed, or from a stale lease â reject safely.
- Queue flood or bearer URL leakage â cap pending calls at 32, retain no new credentials, and provide the local `--gateway-tools-off` switch.

### Task 1: Reuse the Gateway V8 tool registry and extend hosted MCP/D1

**Files:**
- Create: `dist/server/gateway-tools.mjs`
- Modify: `dist/server/index.js`
- Create: `dist/.openai/drizzle/0002_gateway_calls.sql`
- Modify: `dist/.openai/drizzle/meta/_journal.json`
- Test: `verify.mjs`

**Interfaces:**
- Registry exports `tools`, `opTools`, and `operationArgs` based on the exact current Gateway V8 worker definitions.
- The queue-only Worker route creates durable calls with `call_id`, `request_id`, `operation`, `args_json`, `status`, lease and result receipt.
- `gateway_job_status(job_id)` returns the call receipt; `gateway_call_cancel(job_id)` only cancels queued calls.

- [x] Add failing assertions that the anonymous and per-task endpoints still expose exactly seven tools, while the configured queue endpoint exposes 77 Gateway tools and helper tools.
- [x] Add failing tests for operation validation, request_id exact retry, conflicting request_id, queued cancellation, and status.
- [x] Run the new Gateway tool test first and confirm it fails before implementation because the queue tools/ledger are absent.
- [x] Extract the schema/validation registry from the existing Gateway V8 Worker into `gateway-tools.mjs` without changing its schemas.
- [x] Add the D1 migration and journal entry with queue_hash scope and mutating classification.
- [x] Add queue-only tool listing, submission, durable status, cancellation, and authenticated /bridge poll/status/result actions.
- [x] Run `node verify.mjs` and the new queue-boundary tests; preserve all pre-existing assertions.

### Task 2: Extend the existing Windows bridge with local V8 dispatch

**Files:**
- Modify: `windows_provider_bridge.py`
- Test: `verify_gateway_bridge.py`
- Modify: `verify_queue.py` only if needed for task-workflow regression.

**Interfaces:**
- `gateway_tick(config, transport=call, dispatcher=None, pending_store=None)` polls the owner-authenticated /bridge channel, calls `remote_probe_agent_v8_gemini_candidate.job_payload`, and posts the bounded result receipt.
- The local dispatcher receives the stable Gateway call UUID and the exact operation arguments. It must not create a second Gateway connection or bypass Gateway authorization.

- [x] Add failing unit tests using a synthetic dispatcher fixture for a read operation, a successful mutation receipt, a dispatch exception, and an exact retry.
- [x] Run `python -m unittest verify_gateway_bridge -v` and confirm the new behavior is absent before implementation.
- [x] Implement outbound polling and dispatch through the existing V8 `job_payload`.
- [x] Persist exact pending receipts under DPAPI, reconcile `gateway_status` before resending, never re-lease uncertain mutations, and keep long dispatch outside `state_lock`.
- [x] Run the new unit tests and existing `python -m unittest verify_queue -v`.

### Task 3: Integration, documentation, and final verification

**Files:**
- Modify: `windows_provider_bridge.py`
- Modify: `verify.mjs`
- Modify: `README.md`
- Test: `verify.mjs`, `verify_gateway_bridge.py`, `verify_queue.py`

- [x] Add tests for bridge-offline, expired lease, stale result lease, oversized result, unknown call, and task-tool regression.
- [x] Run `node verify.mjs`, `node verify_gateway_tools.mjs`, and `python -m unittest verify_gateway_bridge verify_queue -v`.
- [x] Run Python compilation for the bridge, the V8 dispatcher import path, and the test modules.
- [x] Update README with the exact behavior: same existing queue URL, new tools only on queue capability, polling status, current owner policy, and no Gateway credentials sent to the hosted Worker.
- [ ] Verify the existing Site identity, D1 binding, URL and queue capability, then publish only through the supported Sites MCP workflow. The Sites MCP skill/backend is not available in this session, so deployment remains blocked; do not substitute another hosting platform.
- [ ] Perform live read-only smoke tests through the existing queue connection before attempting any CUA/terminal test. Do not send a Gemini message or change its connection settings as part of deployment.

## Branch
`feature/gemini-gateway-tool-expansion`

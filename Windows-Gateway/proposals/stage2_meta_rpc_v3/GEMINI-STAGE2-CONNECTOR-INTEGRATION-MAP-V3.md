# Personal AI Gateway — Stage 2 Connector Meta-RPC Integration Map (v3)

**Date:** 2026-12-16  
**Location:** `C:\Users\YOSIF\Documents\AI-Workspace\Logs\GeminiCollaboration\stage2-meta-rpc-v3\` (isolated v3 candidate; sealed v2 untouched).

---

## 1. Summary of All 6 v3 Fixes

| # | Issue Fixed in v3 | Exact Implementation |
|---|---|---|
| **1** | **Separate Stage-2 `idempotency_key` from Gateway `request_id`** | Stage-2 `idempotency_key` enforces principal-scoped `^[A-Za-z0-9._:-]{1,128}$`. Gateway `gateway_calls.request_id` remains `^[A-Za-z0-9_-]{1,64}$`. Never passed directly as each other: broker ops route via `BrokerPort` with the Stage-2 key; async Gateway ops deterministically derive `gw_<40-hex>` via domain-separated SHA-256 of `(principal_id, tool_name, idempotency_key)` (`deriveGatewayRequestId` / `deriveWorkerGatewayRequestId`). |
| **2** | **Pre-mutation validation in `bridgeReportResult`** | Validates `outcome` (`completed \| failed \| unknown`), `artifacts`, and the `48,000`-byte result budget **before** clearing `job.lease` or mutating `job.status`. Invalid/unrecognized outcomes throw `MetaRpcError` with zero state mutation. |
| **3** | **Trusted-only `bytes_verified_by_trusted_source`** | Caller-supplied `bytes_verified_by_trusted_source` is rejected (`IDENTITY_SPOOF_REJECTED`) on both reference and Worker inputs. Only trusted byte hashing (`hashAndVerifyArtifactBytes`, protected by an unforgeable internal `Symbol`) may set `true`; unverified references record `false`. |
| **4** | **Full nested per-tool JSON Schema enforcement** | Both `GEMINI-STAGE2-connector-rpc-v3-reference.mjs` (`validateAgainstSchema`) and `connector-meta-rpc-v3.mjs` (`validateWorkerSchema`) recursively validate nested objects, arrays, `anyOf`/`oneOf`, enums, patterns, numeric bounds, and `additionalProperties: false` before forwarding to `bridgePort`. |
| **5** | **`gateway_device_status` special routing fix** | `SPECIAL_NO_REQUEST_ID_TOOLS` (`gateway_device_status`, `gateway_remote_ping`, `gateway_job_status`) route synchronously with exact validated arguments (empty `{}` for `gateway_device_status`) and **never** inject `request_id`. |
| **6** | **Corrected `0000`–`0002` D1 migration audit** | Verified and hashed `dist/.openai/drizzle/0000_provider.sql`, `0001_owner_queue.sql`, `0002_gateway_calls.sql`, and `meta/_journal.json` in `GEMINI-STAGE2-CONNECTOR-SOURCE-AUDIT-V3.md`. |

---

## 2. Preservation & Safety Guarantees

- **Proposal-Only:** Zero edits to `gemini-connector/`, production Gateway, live D1, Drizzle journal, credentials, or the live Gemini MCP connection.
- **Sealed v2 Intact:** Task `f3a1c9e7b5d24f608a1c3e7b9d5f2046` and all v2 outputs remain untouched.
- **86 + 5 = 91 Additive Coexistence:** `connector-meta-rpc-v3.mjs` preserves all 86 existing Connector tools in exact order on `/gemini/q/<64-hex>/mcp`, keeps `/gemini/mcp` and `/gemini/c/*` strictly at 7 task tools, derives opaque `prin_<32-hex>` principal IDs (never exposing raw `queue_hash`), and keeps raw `gne_*` tools blocked pending Hydrogen A P0 guard fixes.

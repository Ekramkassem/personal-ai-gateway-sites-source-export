# Connector Meta-RPC ↔ GNE Adapter Contract Alignment Report

> Historical snapshot from before Gemini Meta-RPC V3 artifacts were available. The integration work now lives in `proposals/stage2_meta_rpc_v3/` and `proposals/edge_broker_d1/`. This report remains as the original gap analysis; its unchecked items are not a current status report.

**Branch:** `hydrogen-agenttaskbroke-d2422c0c06e74f2e` (commit `0d37601`)  
**Role:** Hydrogen A (GNE adapter contract alignment)  
**Status:** Report only — no code changes, no tests, no commits, no deployment.

---

## 1. Visibility & Source Basis

Gemini's in-progress Connector Meta-RPC artifacts (`e7a9c1d3f5b742a6b8d0f2e4a6c8e0f2` — `gw_status`, `gw_catalog`, `gw_call`, `gw_job_status`, `gw_job_cancel`) are **not yet visible** in `C:\Users\YOSIF\Documents\AI-Workspace\Logs\GeminiCollaboration` or in this worktree.

Accordingly, this alignment proposal is grounded strictly in confirmed schemas and code already present:
- `Gateway/broker_gne_adapter/canonical_v2.schema.json` (commit `0d37601`)
- `Gateway/broker_gne_adapter/contract.py` & `Gateway/broker_gne_adapter/adapter.py`
- `Gateway/broker_gne_adapter/normalization.py` & `Gateway/broker_gne_adapter/COMPATIBILITY_MATRIX.md`
- `Gateway/gne/dispatch.py` (`invoke`, `request_context`, `cleanup_task_resources`) & `Gateway/gne/fastmcp_adapter.py` (`TOOL_SPECS`, `TOOL_ANNOTATIONS`, `register_gne_tools`)
- `C:\Users\YOSIF\Documents\AI-Workspace\Logs\GeminiCollaboration\GEMINI-STAGE2-20261215-CONTRACT.schema.json`

---

## 2. Meta-RPC 5-Tool Envelope ↔ GNE Adapter Mapping

### 2.1 Tool-Level Role Mapping
| Meta-RPC Tool | GNE / Broker Adapter Target | Notes |
|---|---|---|
| `gw_status` | `gne_host_capabilities` + broker health/lease summary | Read-only; maps to `gne.diagnostics.probe_host` + `BrokerPort` status. |
| `gw_catalog` | `gne.fastmcp_adapter.TOOL_SPECS` + `TOOL_ANNOTATIONS` | Exposes tool names, parameter schemas, and `readOnlyHint`/`destructiveHint`/`idempotentHint`. |
| `gw_call` | `GneBrokerAdapter.create_peer_task` → `execute_with_lease` → `gne.dispatch.invoke` | Synchronous or async-job execution; must bind trusted principal via `request_context`. |
| `gw_job_status` | `BrokerPort.get_task(task_id)` | Returns canonical task state (`TASK_STATES`), `lease`, `heartbeat`, `result_envelope`, `error_envelope`, `artifacts`. |
| `gw_job_cancel` | `GneBrokerAdapter.cancel_and_cleanup(principal, task_id, reason)` | Cancels in canonical broker and runs `gne.dispatch.cleanup_task_resources(task_id=task_id)`. |

### 2.2 `gw_call` ↔ GNE Dispatch Field Mapping Table
| Concern | Confirmed Stage 2 / Broker Field | GNE Adapter / `gne.dispatch` Target | Mapping / Invariant |
|---|---|---|---|
| **Peer Identity** | `authenticated_principal` (`principal_id`, `agent_id`, `role`, `auth_method`) | `request_context(actor, owner_agent, ...)` | `principal_id` → `actor`; `target_agent` (or `agent_id`) → `owner_agent`. Never trust caller-supplied principal. |
| **Correlation / Lineage** | `correlation_id`, `root_task_id`, `parent_task_id`, `hop_count`, `max_hops` | `request_context(run_id, task_id)` + `build_child_lineage` | `correlation_id` → `run_id`; `task_id` → `task_id`. Enforce `hop_count + 1 <= max_hops`. |
| **Idempotency** | `idempotency_key` (`^[A-Za-z0-9._:-]{1,128}$`), `request_sha256` | `validate_idempotency_key` + `compute_request_sha256(payload)` | Canonical JSON SHA-256; conflict on key reuse with different `request_sha256`. |
| **Async Job Receipt** | `task_id` (`^[0-9a-f]{32}$`), `state` (`queued`..`dispatch_uncertain`), `lease.lease_token` | `BrokerPort.claim_task` / `start_running` / `heartbeat` | `gw_call` async mode returns `task_id` + `state` + `correlation_id`; `gw_job_status` polls D1 state. |
| **Result Envelope** | `result_idempotency_key`, `submitted_by_principal`, `summary`, `payload`, `payload_sha256` | `execute_with_lease` → `BrokerPort.submit_result` | Structured MCP dict from `gne.dispatch.invoke(tool_name, args)`. |
| **Artifact Refs** | `path`, `sha256`, `size_bytes`, `media_type` | `ArtifactRef(name, sha256, size_bytes, content_type)` | Bidirectional rename via `normalize_artifact_ref_to_schema` / `_to_js`. |
| **Error Mapping** | `code`, `message`, `retryable`, `occurred_at`, `source` | `BrokerAdapterError(code, message, details)` | Map GNE/adapter exceptions to `source="adapter"` (or `"agent"`/`"timeout"`/`"cleanup"`). |
| **Cancellation** | `state="cancelled"`, `cleanup_receipts[]` | `cancel_and_cleanup` → `cleanup_task_resources(task_id)` | Task-scoped cleanup only; never disturb unrelated tasks or active windows. |

---

## 3. Blockers & Open Decisions

1. **Connector Meta-RPC Wire Schema Not Yet Visible:** Exact parameter names of `gw_call` (e.g., whether tool name/args are nested under `tool`/`arguments` or `method`/`params`, and how async vs sync mode is signaled) cannot be verified until Gemini's `e7a9c1d3f5b742a6b8d0f2e4a6c8e0f2` artifacts are published.
2. **Owner Decisions Pending from `canonical_v2.schema.json`:**
   - `max_hops` upper bound: `8` (`HARD_MAX_HOPS` in JS/Python) vs `16` (Stage 2 JSON Schema).
   - `authenticated_principal`: object `{ principal_id, agent_id, role, auth_method }` vs bare string at the Connector edge.
   - `cleanup_receipts[]`: confirm adding to canonical v2 task record.

---

## 4. Minimal Integration Checklist

- [ ] Confirm exact `gw_call` / `gw_job_status` / `gw_job_cancel` request/response JSON shapes from Gemini's Connector Meta-RPC facade.
- [ ] Add a thin `MetaRpcGneBridge` (in `Gateway/broker_gne_adapter/`) translating `gw_call` → `GneBrokerAdapter.create_peer_task` / `execute_with_lease` using `normalization.py`.
- [ ] Map `gw_catalog` directly to `gne.fastmcp_adapter.TOOL_SPECS` + `TOOL_ANNOTATIONS` without duplicating tool definitions.
- [ ] Wire `gw_job_cancel` → `GneBrokerAdapter.cancel_and_cleanup` and emit `cleanup_receipts`.
- [ ] Add unit tests verifying `gw_call` → `gne.dispatch.invoke` → `result_envelope` + `artifactRef` round-trip.

---

## 5. Flat `gatewayTools` Surface vs. 5 Meta-RPC Facade

### 5.1 Observed Existing Surface
- On the permanent queue route (`queueMatch` in `dist/server/index.js`), `tools/list` currently returns `[queueTool, ...tools, ...gatewayTools, gatewayCallCancelTool]`.
- `gateway-bridge.mjs` constructs `gatewayTools` from `sourceTools` / `opTools`, filtering only `gemini_queue_enqueue`.
- This exposes the full flat ~86-tool catalog directly to MCP clients.

### 5.2 Comparison & Recommendation: **Wrap + Coexist** (Do Not Replace)

| Dimension | Existing Flat `gatewayTools` | Proposed 5 Meta-RPC Facade |
|---|---|---|
| **Tool Count** | ~86 flat tools | 5 meta-tools (`gw_status`, `gw_catalog`, `gw_call`, `gw_job_status`, `gw_job_cancel`) |
| **Client Compatibility** | Existing ChatGPT/Gemini prompts & clients expect flat tool names | Reduces client tool-schema bloat; enables brokered async/lease semantics |
| **Schema Footprint** | Full per-tool JSON schemas in `tools/list` | Minimal 5-tool schema in `tools/list`; per-tool schemas served on demand via `gw_catalog` |
| **86-Tool Claim** | Preserved directly in `tools/list` | Preserved if `gw_catalog` exposes all 86 tools **or** if flat `gatewayTools` coexists |

**Recommendation:**
1. **Wrap, don't duplicate:** `gw_call` and `gw_catalog` should wrap the same underlying `TOOL_SPECS` / `gatewayTools` registry (and `GneBrokerAdapter` for brokered execution), rather than maintaining a second tool catalog.
2. **Coexist during Stage 2:** Keep `[queueTool, ...tools, ...gatewayTools, gatewayCallCancelTool]` intact on the permanent queue route so existing clients and the 86-tool claim remain unbroken, while exposing the 5 Meta-RPC tools additively (or behind a feature/route flag) until all peers migrate.
3. **No silent breaking removal:** Only deprecate flat `gatewayTools` from `tools/list` after Gate 4/5 verification confirms both ChatGPT and Gemini peers operate end-to-end via the Meta-RPC facade.

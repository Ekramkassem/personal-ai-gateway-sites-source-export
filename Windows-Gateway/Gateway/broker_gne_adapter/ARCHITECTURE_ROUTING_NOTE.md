# Shared GNE Runtime & Meta-RPC Routing Note

## Implemented Locally (This Worktree)
1. **Single Canonical GNE Runtime**: All `gw_call` operations dispatch through `GwCallGneAdapter` -> `BrokerGneAdapter` -> `gne.dispatch.invoke` (`register_gne_tools()`), using one Windows GNE runtime without Desktop Commander.
2. **Centralized Capability Policy (`capability_registry.py`)**: Replaces the hardcoded 5-tool `PEER_ALLOWED_GNE_TOOLS` check with `CapabilityRegistry` covering all 19 canonical GNE tools. Explicit profiles (`owner`, `chatgpt1`, `chatgpt2`, `gemini`, `peer`) default to least privilege (5 read tools) and grant write/edit/terminal/process only when the authenticated principal has matching Gateway V8 root (`access == "rw"`) or `terminal == True` grants.
3. **D1 Envelope & `HttpBridgeBrokerPort` Reconciliation**: Restored `http_bridge.py` and `test_http_bridge.py` from `hydrogen-agenttaskbroker-adapter`, kept `BrokerPort.get_task(task_id)` canonical, and fixed `gw_call_adapter.py` `execute_now` to hydrate `context_json` and verify `request_sha256` against the full canonical D1 task envelope (`target_agent`, `instructions`, `context`, `parent_task_id`, `max_hops`, `artifacts`) plus `task.payload`.
4. **Legacy `ValueError` Preservation (`remote_operations.py`)**: Preserved `error_code` and safe `detail` (truncated to 240 chars) instead of collapsing exceptions into bare `{"ok": false, "error": "ValueError"}`.

## Pending Cloud / Connector Wiring (Not Modified Here)
- Cloud Worker deployment for the 5 stable Meta-RPC endpoints (`gw_status`, `gw_catalog`, `gw_call`, `gw_job_status`, `gw_job_cancel`) across ChatGPT 1, ChatGPT 2 (Clone V4), and Gemini.
- Live D1 migrations / production connector credentials / DPAPI activation.
- Principal-to-grant mapping in the cloud connectors to supply authenticated `chatgpt1` / `chatgpt2` / `gemini` identities.

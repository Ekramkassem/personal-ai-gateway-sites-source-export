# GNE Adapter Integration Boundary Package

**Branch:** `hydrogen-agenttaskbroker-adapter` (from `7223e50`)  
**Status:** Proposal + isolated tests only — no production Gateway or shared GNE edits.

---

## 1. Inspected Source Revisions & Signatures
- `Gateway/gne/fastmcp_adapter.py` (`484bd0a79fd8984ff2f4c8d680fa818f8cf0c82f`):
  - `register_gne_tools(mcp: Any, request_context_provider: Callable[[], dict[str, str | None]] | None = None) -> list[str]`
- `Gateway/gne/dispatch.py` (`484bd0a79fd8984ff2f4c8d680fa818f8cf0c82f`):
  - `invoke(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]`
  - `request_context(*, actor=None, owner_agent=None, run_id=None, task_id=None) -> Iterator[None]`
- `C:\Users\YOSIF\Documents\AI-Workspace\Gateway\remote_host_access_v8_candidate.py`:
  - `rel(v, empty=False)`, `validate(op, a)`, `Host.grant(key)`

---

## 2. `PEER_ALLOWED_GNE_TOOLS` Mapping Matrix

| Peer Tool | `DISPATCH` Target | `TOOL_SPECS` Path / Flag Args | V8 Root Grant & Guard Check |
|---|---|---|---|
| `gne_host_capabilities` | `("diagnostics", "probe_host")` | None | `trusted_root_id` present; `role != "broker_system"` |
| `gne_fs_stat` | `("fs", "get_file_info")` | `path` | `rel(path)` + symlink/reparse walk; rewritten to abs path under `root_path` |
| `gne_fs_read` | `("fs", "read_file")` | `path` | `rel(path)` + `DENIED`/`DENY_SUFFIX` + `only` check; rewritten to abs path |
| `gne_fs_read_multi` | `("fs", "read_multiple_files")` | `paths` (`list`/`tuple` of `str`/`PathLike`/`{"path": ...}`) | Rejects `dict`/generator/`set`/`str` (`INVALID_PATHS_TYPE`); rewrites every element to abs path under `root_path` |
| `gne_fs_list` | `("fs", "list_directory")` | `path`, `follow_symlinks`, `include_hidden` | `peer` blocked if `follow_symlinks=True` or `include_hidden=True` (`FS_FLAG_FORBIDDEN`) |

**Owner-Only Separation:** `gne_fs_write`, `gne_fs_edit_block`, `gne_fs_undo`, `gne_fs_move`, `gne_search_*`, `gne_term_*`, `gne_process_*` are excluded from `PEER_ALLOWED_GNE_TOOLS` and remain owner-only.

---

## 3. Smallest Safe Wiring Proposal & Ordering

1. **Step 1 — Apply `run_id` strip patch to `Gateway/gne/dispatch.py`:**
   - Patch: `Gateway/broker_gne_adapter/gne_dispatch_run_id.patch` (SHA-256: `80f2161b5aa7702f0b32ad82786a66c8e8f271d0a12c2aba0d4084c7298c1686`)
   - Apply: `git apply Gateway/broker_gne_adapter/gne_dispatch_run_id.patch`
   - Revert: `git apply -R Gateway/broker_gne_adapter/gne_dispatch_run_id.patch`
2. **Step 2 — Route peer `gw_call` exclusively through `GwCallGneAdapter`:**
   - Do **not** call `gne.fastmcp_adapter.register_gne_tools` on peer-facing FastMCP instances (`register_broker_gne_tools` fails closed with `RAW_FASTMCP_UNSUPPORTED`).
   - Instantiate `GwCallGneAdapter(broker, policy_guard=DefaultGnePolicyGuard(allowed_roots), spill_port=...)` and pass `trusted_root_id` from authenticated server config, never from caller envelope.
   - Core `GneBrokerAdapter.execute_with_lease` also enforces `PEER_ALLOWED_GNE_TOOLS` and `policy_guard` directly, preventing core-level bypass.
3. **Step 3 — Keep owner-only local tools separate:**
   - Existing owner-only `gatewayTools` / `register_gne_tools` remain on owner-authenticated routes only.

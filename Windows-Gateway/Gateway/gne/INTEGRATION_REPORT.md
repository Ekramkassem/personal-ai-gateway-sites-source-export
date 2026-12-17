# GNE Integration Report

Branch: `gne-integration`  
Base (`gne-neon-core-impl`): `f86a91f81948630d254fa4ae998142474a78cfbf`  
Merged (`gne-hydrogen-modules-impl`): `8f0d725697538cce5b8d80e096b007c22b8e491a`  
Main checkout baseline (untouched): `6c171cc` (`Release v0.13 operations dashboard`)

## Integrated Components

- **Neon Core (`f86a91f`)**: `Gateway/gne/runtime.py`, `Gateway/gne/job_object.py`, `Gateway/gne/conpty.py`, `Gateway/gne/terminal.py`, `Gateway/gne/proc.py` (+ 5 test modules)
- **Hydrogen Modules (`8f0d725`)**: `Gateway/gne/fs.py`, `Gateway/gne/edit.py`, `Gateway/gne/search.py`, `Gateway/gne/ledger.py` (+ 4 test modules)
- **Adapter & Diagnostics**: `Gateway/gne/diagnostics.py`, `Gateway/gne/diagnostics_test.py`, `Gateway/gne/dispatch.py`, `Gateway/gne/fastmcp_adapter.py`, `Gateway/gne/README.md`, `Gateway/gne_mcp.py`, `Gateway/gne_mcp_smoke_test.py`, `Gateway/gne_fastmcp_adapter_smoke_test.py`

### Integration Fixes Applied

1. **`Gateway/gne/fastmcp_adapter.py` & `Gateway/gne_mcp.py`**:
   - Exposed missing `gne_search_start` options (`case_sensitive`, `regex`, `hidden`, `no_ignore`, `timeout_seconds=60.0`, `rg_path`, `expected_rg_sha256`).
   - Exposed missing `gne_fs_list` options (`recursive`, `max_depth`, `max_entries`, `include_hidden`, `follow_symlinks`, `pattern`).
   - Aligned `gne_fs_undo`, `gne_fs_move`, `gne_search_read`, `gne_term_start`, `gne_term_interact`, `gne_term_terminate`, `gne_process_list`, and `gne_process_kill` optional parameters with the underlying GNE modules.
   - Made `register_gne_tools(mcp)` compatible with both `fastmcp 4.2.9` (`run_in_thread=True`) and `mcp.server.fastmcp.FastMCP` (async `asyncio.to_thread` wrapper when `run_in_thread` is absent), preserving lazy module imports and reusing the caller's existing `FastMCP` instance.
   - Defaulted `gne_process_list(..., include_cmdline=False)` in `fastmcp_adapter.py` to avoid ~7s Windows `psutil` PEB command-line walks unless explicitly requested.
2. **`Gateway/gne/proc.py`**:
   - Applied `name_filter` check before `_snapshot_process()` in `psutil` mode so filtered process queries skip reading command lines and memory info for unrelated PIDs.
3. **Tests**:
   - Added `Gateway` `sys.path` guard to `Gateway/gne/diagnostics_test.py`.
   - Expanded `Gateway/gne_fastmcp_adapter_smoke_test.py` to verify all 19 tool schemas and end-to-end tool calls (host capabilities, fs write/read/read_multi/edit/undo/list/stat/move, search start/read/stop, terminal start/interact/read/list/terminate, process list/kill).
   - Expanded `Gateway/gne_mcp_smoke_test.py` with schema assertions for `gne_fs_list` / `gne_search_start` and clean subprocess stream closing.

## 19-Tool Catalog

1. `gne_host_capabilities` (`diagnostics.probe_host`)
2. `gne_fs_read` (`fs.read_file`)
3. `gne_fs_read_multi` (`fs.read_multiple_files`)
4. `gne_fs_write` (`fs.write_file`)
5. `gne_fs_edit_block` (`edit.edit_block`)
6. `gne_fs_undo` (`edit.undo_edit`)
7. `gne_fs_list` (`fs.list_directory`)
8. `gne_fs_stat` (`fs.get_file_info`)
9. `gne_fs_move` (`fs.move_file`)
10. `gne_search_start` (`search.search_start`)
11. `gne_search_read` (`search.search_read`)
12. `gne_search_stop` (`search.search_stop`)
13. `gne_term_start` (`terminal.start_process`)
14. `gne_term_interact` (`terminal.interact_with_process`)
15. `gne_term_read` (`terminal.read_process_output`)
16. `gne_term_list` (`terminal.list_sessions`)
17. `gne_term_terminate` (`terminal.terminate_session`)
18. `gne_process_list` (`proc.list_processes`)
19. `gne_process_kill` (`proc.kill_process`)

## Verification & Observed Runtime Versions

### Runtime 1: Toolkit Python `3.12.16`
Packages: `mcp 1.29.0`, `psutil 7.2.2`, `pywin32 312`, `anyio 4.16.0`
- `python -m unittest discover -s Gateway/gne -p "*test*.py" -v`: **67/67 passed** (15.657s)
- `python Gateway/gne_mcp_smoke_test.py -v`: **1/1 passed** (6.951s; cold `initialize` + `tools/list` 1.504s)
- `python Gateway/gne_fastmcp_adapter_smoke_test.py -v`: **1/1 passed** (0.820s, via `mcp.server.fastmcp.FastMCP`)

### Runtime 2: MotherDuck Python `3.14.10`
Packages: `fastmcp 4.2.9`, `mcp 2.3.0`, `anyio 4.16.0` (`psutil` and `pywin32` absent)
- `python -m unittest discover -s Gateway/gne -p "*test*.py" -v`: **67/67 passed** (10.370s)
- `python Gateway/gne_fastmcp_adapter_smoke_test.py -v`: **1/1 passed** (1.914s, via `fastmcp 4.2.9` `FastMCP`)
- `gne_mcp_smoke_test.py`: **Not compatible with `mcp 2.3.0`** — `gne_mcp.py` targets `mcp 1.29.0` (`@server.list_tools()` / `@server.call_tool()`, which changed in `mcp 2.x`).

## Known Gaps

1. **`gne_mcp.py` vs `mcp 2.x`**: `Gateway/gne_mcp.py` uses the `mcp 1.x` `Server` decorator API and should be run under Toolkit Python `3.12.16` (`mcp 1.29.0`); embedded Gateway servers on MotherDuck Python `3.14.10` should use `gne/fastmcp_adapter.py` (`fastmcp 4.2.9`).
2. **Timeout semantics**: `gne_search_start` `timeout_seconds` (default `60.0`) enforces wall-clock max duration, whereas `gne_term_start` `timeout_seconds` (default `None`) enforces inactivity/idle timeout.
3. **Python `3.14.10` (`win32_ctypes` fallback)**: Without `psutil`, `gne_process_list` reports `username: null` and `cmdline: null`.
4. **Ripgrep binary location**: Currently resolves `C:\Users\YOSIF\AppData\Local\OpenAI\Codex\bin\87160d8136e32433\rg.exe` (`ripgrep 15.2.0`, SHA-256 `d14167535b18f1ef2458b7fbb77c1070c5d9794791e7a47e3c64f0395831944a`); copying it into `%LOCALAPPDATA%\BRAIN-MCP\toolkit\bin\rg.exe` and pinning `GNE_RG_SHA256` removes dependency on Codex's cache.
5. **Gateway entrypoint & security gate**: `Gateway/gateway_v13.py`, `Config/workspace.json`, and `Gateway/security_check.py` remain untouched pending explicit cutover review.

## Rollback Notes

- `main` (`6c171cc`) and the live Gateway configuration (`Config/workspace.json` -> `Gateway/gateway_v13.py`) were not modified.
- Desktop Commander and all existing `gateway_v*` entrypoints remain intact.
- To discard this integration worktree without affecting `main`:
  ```powershell
  git worktree remove C:\Users\YOSIF\Documents\AI-Workspace\.worktrees\gne-integration
  git branch -D gne-integration
  ```

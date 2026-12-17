# Gateway Native Execution (GNE)

GNE is a local execution engine being developed to replace the local filesystem,
terminal, search and process capabilities currently obtained through the
Desktop Commander MCP runtime.

## Current integration boundary

- `gne_mcp.py` is a standalone low-level MCP stdio server for shadow testing.
- `gne/fastmcp_adapter.py` exposes `register_gne_tools(existing_mcp)` so the
  current Gateway FastMCP instance can register the same GNE tool set without
  starting a second server or importing the legacy Gateway version chain.
- The standalone surface uses `mcp.server.Server` for lighter startup than
  FastMCP; both surfaces share the lazy dispatch table in `gne/dispatch.py`.
- Tool handlers import `gne.*` implementation modules only when called.
- It does not import `gateway_v*`, alter the canonical Gateway entrypoint,
  change Gemini/CUA/Remote Probe, or launch a background daemon.
- The intended runtime interpreter is
  `%LOCALAPPDATA%\BRAIN-MCP\toolkit\python\Scripts\python.exe`.

## Public MCP surface

The current 19-tool catalog is defined in `../gne_mcp.py`:

- Host: `gne_host_capabilities`
- Filesystem: `gne_fs_read`, `gne_fs_read_multi`, `gne_fs_write`,
  `gne_fs_edit_block`, `gne_fs_undo`, `gne_fs_list`, `gne_fs_stat`,
  `gne_fs_move`
- Search: `gne_search_start`, `gne_search_read`, `gne_search_stop`
- Terminal: `gne_term_start`, `gne_term_interact`, `gne_term_read`,
  `gne_term_list`, `gne_term_terminate`
- Process metadata: `gne_process_list`, `gne_process_kill`

All tool schemas are declared in the MCP surface. Implementations are loaded
through a lazy dispatch table so filesystem, process and terminal modules do
not affect MCP startup unless used.

## Development checks

Run the focused diagnostics tests:

```powershell
$py = "$env:LOCALAPPDATA\BRAIN-MCP\toolkit\python\Scripts\python.exe"
Push-Location .\gne
& $py -m unittest diagnostics_test -v
Pop-Location
```

Run the MCP stdio handshake and tool-list smoke test from the Gateway folder:

```powershell
$py = "$env:LOCALAPPDATA\BRAIN-MCP\toolkit\python\Scripts\python.exe"
& $py .\gne_mcp_smoke_test.py -v
```

Run the embedded FastMCP adapter smoke test with the Gateway/MotherDuck runtime:

```powershell
$py = "$env:APPDATA\uv\tools\mcp-server-motherduck\Scripts\python.exe"
& $py .\gne_fastmcp_adapter_smoke_test.py -v
```

## Integration rule

Do not switch the canonical Gateway MCP configuration to GNE until the
filesystem, exact-edit/undo, ripgrep, pipe/PTY terminal, process cleanup and
existing Gemini/CUA/Remote Probe regression checks pass. Keep the existing
Desktop Commander path available during the shadow comparison and rollback
window. The local execution engine and any cloud remote relay are separate
components and must be cut over independently.

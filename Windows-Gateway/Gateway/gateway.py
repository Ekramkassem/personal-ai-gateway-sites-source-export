"""BRAIN local gateway v0.1. Read-only capability discovery; no arbitrary shell, SQL, or file access."""
import asyncio
import os
import json
import shutil
import subprocess
import sys
from pathlib import Path
from datetime import datetime, timezone
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parent
TOOLKIT = Path(os.environ["LOCALAPPDATA"]) / "BRAIN-MCP" / "toolkit"
ENDPOINTS = {"serena": "http://127.0.0.1:9121/mcp", "playwright": "http://127.0.0.1:8931/mcp"}
mcp = FastMCP("BRAIN local gateway")
LOG = WORKSPACE / "Logs" / "gateway-audit.jsonl"

def audit(operation, ok):
    # Record metadata only, never query text, secrets, or tool output.
    if LOG.exists() and LOG.stat().st_size >= 1_000_000:
        return
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"utc": datetime.now(timezone.utc).isoformat(), "operation": operation, "ok": ok}) + "\n")

@mcp.tool
def inventory() -> dict:
    """Show installed local toolkit components and fixed MCP endpoints."""
    return {"version": "0.1", "endpoints": ENDPOINTS,
            "installed": {key: path.is_file() for key, path in {
                "ast_grep": TOOLKIT / "node/node_modules/.bin/ast-grep.cmd",
                "fast_check": TOOLKIT / "node/node_modules/fast-check/package.json",
                "python": TOOLKIT / "python/Scripts/python.exe",
                "dotnet_counters": TOOLKIT / "dotnet/dotnet-counters.exe",
                "dotnet_trace": TOOLKIT / "dotnet/dotnet-trace.exe",
                "dotnet_gcdump": TOOLKIT / "dotnet/dotnet-gcdump.exe",
            }.items()}, "free_gib": round(shutil.disk_usage(ROOT).free / 2**30, 2)}

@mcp.tool
async def discover(server: str) -> dict:
    """List MCP tools from a fixed local endpoint. Does not execute those tools."""
    if server not in ENDPOINTS:
        raise ValueError("Only serena and playwright are allowed.")
    try:
        async with Client(ENDPOINTS[server], timeout=12) as client:
            names = [t.name for t in await client.list_tools()]
        audit("discover:" + server, True)
        return {"server": server, "tools": names, "count": len(names)}
    except Exception:
        audit("discover:" + server, False)
        raise

@mcp.tool
async def duckdb_smoke() -> dict:
    """Run one fixed synthetic SQL test in memory; no external data access."""
    exe = Path(sys.executable).with_name("mcp-server-motherduck.exe")
    args = ["--db-path", ":memory:", "--read-write", "--max-rows", "10",
            "--query-timeout", "15", "--init-sql",
            "SET memory_limit='256MB'; SET threads=2; SET enable_external_access=false;"]
    try:
        async with Client(StdioTransport(command=str(exe), args=args), timeout=25) as client:
            r = await client.call_tool("execute_query", {"sql": "SELECT count(*) AS n, sum(i) AS total FROM range(1,101) AS t(i)"})
            result = json.loads(r.content[0].text)
        assert result["rows"] == [[100, 5050]]
        audit("duckdb_smoke", True)
        return {"rows": result["rows"], "passed": True}
    except Exception:
        audit("duckdb_smoke", False)
        raise

PROJECT = Path(r"C:\Users\YOSIF\Documents\ChatGPT\NT8 scalping brain\Brain-Studio-Recovery")

@mcp.tool
async def serena_symbols(relative_path: str) -> dict:
    """Read symbol names from a source file inside the BRAIN workspace."""
    p = Path(relative_path)
    if p.is_absolute() or p.drive or not p.parts or any(part in ("..", ".") or part.startswith(".") for part in p.parts):
        raise ValueError("Expected a non-hidden workspace-relative source path")
    target = (PROJECT / p).resolve(strict=True)
    if not target.is_relative_to(PROJECT.resolve()) or not target.is_file():
        raise ValueError("Path must be a source file within the project")
    if target.suffix.lower() not in {".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx", ".cs"}:
        raise ValueError("Source file type not allowed")
    try:
        async with Client(ENDPOINTS["serena"], timeout=20) as client:
            r = await client.call_tool("get_symbols_overview", {
                "relative_path": target.relative_to(PROJECT.resolve()).as_posix(),
                "depth": 1, "max_answer_chars": 4000})
        value = "".join(getattr(c, "text", "") for c in r.content)
        audit("serena_symbols", True)
        return {"overview": value[:5000]}
    except Exception:
        audit("serena_symbols", False)
        raise

async def self_test():
    # Exercise this gateway through its own MCP client and verify its allowlist.
    async with Client(mcp, timeout=40) as client:
        names = {t.name for t in await client.list_tools()}
        assert names == {"inventory", "discover", "duckdb_smoke", "serena_symbols"}, names
        for name, args in [("discover", {"server": "https://example.com"}),
                           ("serena_symbols", {"relative_path": "../outside.js"}),
                           ("serena_symbols", {"relative_path": ".git/config"})]:
            try:
                await client.call_tool(name, args)
            except Exception:
                print("Allowlist rejection: PASS", flush=True)
            else:
                raise AssertionError("Disallowed input accepted")
        for name, args in [("inventory", {}), ("discover", {"server": "serena"}),
                           ("discover", {"server": "playwright"}), ("duckdb_smoke", {}),
                           ("serena_symbols", {"relative_path": "nq-deep-effort-cvd.cjs"})]:
            r = await client.call_tool(name, args)
            if name == "serena_symbols":
                assert "DeepEffortCvd" in r.content[0].text
            print(name, r.content[0].text, flush=True)
        print("Gateway self-test: PASS", flush=True)

if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        asyncio.run(self_test())
    elif not sys.argv[1:]:
        mcp.run(transport="stdio")
    else:
        raise SystemExit("Usage: gateway.py [--self-test]")

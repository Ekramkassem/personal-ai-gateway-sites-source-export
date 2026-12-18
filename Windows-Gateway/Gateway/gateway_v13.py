"""Candidate v0.13: bounded, read-only operations dashboard."""
import sys
from gateway_v12 import mcp
import dashboard
@mcp.tool
def dashboard_snapshot()->dict:
    """Return a read-only aggregate operations snapshot and partial reported token usage.
    Never includes raw receipts, secrets, prompts, reservation tokens, or estimated cost."""
    return dashboard.snapshot()
from code_collaboration_mcp import register
register(mcp)
from native_code_jobs_mcp import register as register_code_jobs
register_code_jobs(mcp)
from native_code_worker_control_mcp import register as register_code_worker
register_code_worker(mcp)
from parallel_managed_mcp import register as register_parallel_managed
register_parallel_managed(mcp)
from advanced_workspace_mcp import register as register_advanced_workspace
register_advanced_workspace(mcp)
if __name__=="__main__":
    if sys.argv[1:]:raise SystemExit(2)
    mcp.run(transport="stdio")

from universal_coding_engine_mcp import register as register_universal_coding
register_universal_coding(mcp)

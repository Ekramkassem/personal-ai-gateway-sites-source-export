"""v0.11 candidate: v0.10 plus one fixed status-only notification tool."""
from typing import Literal
import sys
from gateway_v10 import mcp
import completion_notify as n

@mcp.tool
def notify_completion(project:Literal["BRAIN","GATEWAY"],run_id:str,status:Literal["completed","failed","stopped"])->dict:
    """Only after current user message ends in the exact unquoted line NOTIFY BRAIN or NOTIFY GATEWAY and all work has stopped. No other actions. Use the same UUID4 hex ID for the same run. Fixed recipient, subject and fields. Returns queued or failure, not final response confirmation."""
    return n.notify(project,run_id,status)

if __name__=="__main__":
    if not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v11.py")

"""v0.12 candidate: durable cooperative reservation lifecycle and v0.11 notification."""
import sys
from typing import Literal
from gateway_v11 import mcp
import reservation_lifecycle as r
import coordination as coord
coord.FORCE_LIFECYCLE=True

@mcp.tool
def reservation_begin(run_id:str,owner:str,resources:list[str],task_id:str|None=None,claim_token:str|None=None)->dict:
    """Create or retry an external run. Waiting is durable; no worker is launched. Retain the reservation ID when acquired; duplicates never permit work."""
    r.recover_pure_conflicts(resources)
    return r.begin(run_id,owner,resources,task_id=task_id,claim_token=claim_token)
@mcp.tool
def reservation_heartbeat(run_id:str,reservation_id:str)->dict:
    """Renew exact external run. External callers must renew while active; local managed work has 30s heartbeats."""
    return r.heartbeat(run_id,reservation_id)
@mcp.tool
def reservation_complete(run_id:str,reservation_id:str,outcome:Literal["completed","failed","stopped"],work_stopped:bool)->dict:
    """Caller-confirmed all work stopped. All registered workers must have terminal receipts. Exact owned run only; never infer from age."""
    return r.complete(run_id,reservation_id,outcome,work_stopped=work_stopped)
@mcp.tool
def reservation_status(run_id:str)->dict:
    """Read one durable run, without its reservation ID."""
    return r.status(run_id)
@mcp.tool
def reservation_runs(limit:int=30)->dict:
    """List recent lifecycle runs, active and waiting first; no reservation IDs."""
    return {"runs":r.list_runs(limit)}
@mcp.tool
def reservation_worker_begin(run_id:str,reservation_id:str,worker_id:str,provider:Literal["caller","t3"]="caller",thread_id:str|None=None,provider_run_id:str|None=None)->dict:
    """Register a unique external worker before launch; repeated registration is reconciliation only."""
    return r.worker_begin(run_id,reservation_id,worker_id,provider=provider,thread_id=thread_id,provider_run_id=provider_run_id)
@mcp.tool
def reservation_worker_complete(run_id:str,reservation_id:str,worker_id:str,outcome:Literal["completed","failed","stopped"],work_stopped:bool,evidence:dict|None=None)->dict:
    """Record independently checked worker completion from authorized connector caller. Unknown worker remains active."""
    return r.worker_complete(run_id,reservation_id,worker_id,outcome,work_stopped=work_stopped,evidence=evidence)
@mcp.tool
def reservation_recover_local(run_id:str)->dict:
    """Reclaim only a trusted in-process-only scope after OS proves exact process exited; no age-based or external recovery."""
    return r.recover_local(run_id)
if __name__=="__main__":
    if not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v12.py")

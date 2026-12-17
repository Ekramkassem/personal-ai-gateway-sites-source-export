"""Personal AI Gateway v0.4: bounded plan composition and persistent receipts."""
import asyncio,json,sys
from fastmcp import Client
from gateway_v3 import mcp
import plan_engine as plans
@mcp.tool
def plan_preview(steps:list[str])->dict:
    """Preview a bounded plan made only of approved read-only local actions."""
    return plans.preview(steps)
@mcp.tool
def plan_create(steps:list[str],digest:str)->dict:
    """Persist a previewed plan. Digest confirms exact step list, not user identity."""
    return plans.create(steps,digest)
@mcp.tool
def plan_status(plan_id:str)->dict:
    """Read plan checkpoint and receipts."""
    return plans.status(plan_id)
@mcp.tool
def plan_list(limit:int=10)->dict:
    """List recent plan checkpoints."""
    return {"plans":plans.list_plans(limit)}
@mcp.tool
async def plan_run(plan_id:str,budget:int=3)->dict:
    """Execute or resume an explicitly submitted read-only plan within a step budget."""
    return await asyncio.to_thread(plans.run,plan_id,budget)
@mcp.tool
def plan_retry(plan_id:str)->dict:
    """Requeue an explicitly reviewed failed plan."""
    return plans.retry(plan_id)
@mcp.tool
def plan_cancel(plan_id:str)->dict:
    """Cancel a plan between steps."""
    return plans.cancel(plan_id)
async def check():
    from fastmcp.client.transports import StdioTransport
    from pathlib import Path
    def client():return Client(StdioTransport(command=sys.executable,args=[str(Path(__file__).resolve())]),timeout=30)
    async def call(c,n,a):return json.loads((await c.call_tool(n,a)).content[0].text)
    async with client() as c:
        names={t.name for t in await c.list_tools()}
        assert len(names)==31,names
        steps=["resources","gateway_sources","maintenance_status"]
        v=await call(c,"plan_preview",{"steps":steps})
        p=await call(c,"plan_create",{"steps":steps,"digest":v["digest"]})
        i=p["id"]
        p=await call(c,"plan_run",{"plan_id":i,"budget":1})
        assert p["state"]=="queued" and p["next_step"]==1
    async with client() as c:
        p=await call(c,"plan_run",{"plan_id":i,"budget":2})
        assert p["state"]=="completed" and len(p["results"])==3
        print(json.dumps({"passed":True,"tools":31,"plan_id":i,"cross_session_steps":3}),flush=True)
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:asyncio.run(check())
    elif not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v4.py [--self-test]")

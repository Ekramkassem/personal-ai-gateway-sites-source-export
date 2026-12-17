"""Candidate v0.6 — explicit scheduling of bounded read-only plans."""
import asyncio,json,sys
from pathlib import Path
from fastmcp import Client
from gateway_v5 import mcp
import plan_engine as p
import plan_scheduler as s

@mcp.tool
def plan_schedule(plan_id:str,digest:str)->dict:
    """Opt a previously created read-only plan into local scheduled execution."""
    return s.schedule(plan_id,digest)
@mcp.tool
def plan_unschedule(plan_id:str)->dict:
    """Remove automatic execution permission, leaving plan receipts intact."""
    return s.unschedule(plan_id)
async def check():
    from fastmcp.client.transports import StdioTransport
    async with Client(StdioTransport(command=sys.executable,args=[str(Path(__file__).resolve())]),timeout=30) as c:
        names={t.name for t in await c.list_tools()}
        assert len(names)==35,names
        assert {"plan_schedule","plan_unschedule"}<=names
        async def call(n,a):return json.loads((await c.call_tool(n,a)).content[0].text)
        preview=await call("plan_preview",{"steps":["resources","gateway_sources"]})
        plan=await call("plan_create",{"steps":preview["steps"],"digest":preview["digest"]})
        i=plan["id"]
        try:
            scheduled=await call("plan_schedule",{"plan_id":i,"digest":plan["digest"]})
            assert scheduled["scheduled"] is True
            removed=await call("plan_unschedule",{"plan_id":i})
            assert removed["scheduled"] is False
        finally:
            await call("plan_unschedule",{"plan_id":i})
            await call("plan_cancel",{"plan_id":i})
        print(json.dumps({"passed":True,"tools":len(names),"schedule_unschedule":True}),flush=True)
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:asyncio.run(check())
    elif not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v6.py [--self-test]")

"""Candidate v0.9: bounded inspection cycles with durable replay-safe checkpoints."""
import asyncio,json,sys,uuid
from pathlib import Path
from fastmcp import Client
from gateway_v8 import mcp
import agent_loop as loop

@mcp.tool
def agent_loop_preview(goal:str)->dict:
    """Preview an allowlisted inspection cycle and its exact approval digest."""
    return loop.preview(goal)
@mcp.tool
def agent_loop_start(goal:str,digest:str,request_id:str,schedule:bool=False)->dict:
    """Create or retrieve an approved cycle by stable 32-hex request ID. Scheduling is explicit."""
    return loop.start(goal,digest,request_id,schedule)
@mcp.tool
def agent_loop_status(plan_id:str)->dict:
    """Inspect committed cycle checkpoints and final deterministic review."""
    return loop.state(plan_id)
@mcp.tool
async def agent_loop_tick(plan_id:str,budget:int=3)->dict:
    """Advance up to four safe inspection steps. No shell, model dispatch or automatic repair."""
    return await asyncio.to_thread(loop.tick,plan_id,budget)

async def check():
    from fastmcp.client.transports import StdioTransport
    async with Client(StdioTransport(command=sys.executable,args=[str(Path(__file__).resolve())]),timeout=30) as client:
        names={t.name for t in await client.list_tools()}
        assert len(names)==50,names
        async def call(n,a):return json.loads((await client.call_tool(n,a)).content[0].text)
        spec=await call("agent_loop_preview",{"goal":"runtime_health"})
        args={"goal":"runtime_health","digest":spec["digest"],"request_id":uuid.uuid4().hex}
        first=await call("agent_loop_start",args)
        i=first["plan_id"]
        one=await call("agent_loop_tick",{"plan_id":i,"budget":1})
        same=await call("agent_loop_start",args)
        assert same["plan_id"]==i and same["next_step"]==one["next_step"]==1
        done=await call("agent_loop_tick",{"plan_id":i,"budget":3})
        assert done["state"]=="completed" and done["next_step"]==3 and done["review"]["outcome"] in ("passed","needs_review"),done
        assert await call("agent_loop_status",{"plan_id":i})==done
        assert await call("agent_loop_tick",{"plan_id":i})==done
        return {"passed":True,"tools":len(names),"agent_cycle_verified":True,"idempotent_start":True,"terminal_replay_unchanged":True,"plan_id":i,"review":done["review"]}
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:print(json.dumps(asyncio.run(check())),flush=True)
    elif not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v9.py [--self-test]")

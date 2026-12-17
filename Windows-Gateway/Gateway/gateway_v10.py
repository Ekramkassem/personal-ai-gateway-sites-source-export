"""Candidate v0.10: connector-dispatch journal; no direct network/model client."""
import asyncio,json,sys,uuid
from pathlib import Path
from fastmcp import Client
from gateway_v9 import mcp
import dispatch_journal as j

@mcp.tool
def dispatch_preview(profile:str,request_id:str)->dict:
    """Preview the fixed synthetic audit, exact digest and admission requirements."""
    return j.preview(profile,request_id)
@mcp.tool
def dispatch_prepare(profile:str,request_id:str,digest:str)->dict:
    """Create or retrieve a journal entry, without launching a model."""
    return j.prepare(profile,request_id,digest)
@mcp.tool
def dispatch_begin(request_id:str,digest:str,reservation_id:str,catalog_confirmed:bool=False)->dict:
    """Record sending before the authorized connector caller makes one request. Requires own heavy-work reservation and live catalog check. Not a model client."""
    return j.begin(request_id,digest,reservation_id,catalog_confirmed)
@mcp.tool
def dispatch_record(request_id:str,digest:str,report:dict)->dict:
    """Record a connector caller's exact accepted/terminal receipt; not independent authentication. Never launches or retries."""
    return j.record(request_id,digest,report)
@mcp.tool
def dispatch_status(request_id:str)->dict:
    """Inspect durable dispatch status. An uncertain sending state requires connector reconciliation."""
    return j.status(request_id)
@mcp.tool
def dispatch_cancel_prepared(request_id:str,digest:str)->dict:
    """Cancel only an undispatched prepared entry; active/uncertain calls require connector reconciliation."""
    return j.cancel_prepared(request_id,digest)

async def check():
    from fastmcp.client.transports import StdioTransport
    async with Client(StdioTransport(command=sys.executable,args=[str(Path(__file__).resolve())]),timeout=30) as client:
        names={t.name for t in await client.list_tools()}
        assert len(names)==56,names
        async def call(n,a):return json.loads((await client.call_tool(n,a)).content[0].text)
        i=uuid.uuid4().hex;args={"profile":j.PROFILE,"request_id":i}
        p=await call("dispatch_preview",args)
        assert not p["local_network_dispatch"] and not p["automatic_retry"]
        args["digest"]=p["digest"]
        first=await call("dispatch_prepare",args)
        assert first==await call("dispatch_prepare",args) and first["state"]=="prepared"
        cancel=await call("dispatch_cancel_prepared",{"request_id":i,"digest":p["digest"]})
        assert cancel["state"]=="cancelled" and cancel==await call("dispatch_status",{"request_id":i})
        denied=await call("dispatch_begin",{"request_id":i,"digest":p["digest"],"reservation_id":"0"*32,"catalog_confirmed":True})
        assert not denied["launch_allowed"] and denied["reconcile_only"] and "connector_launch" not in denied
        return {"passed":True,"tools":len(names),"dispatch_journal_verified":True,"idempotent_prepare":True,"cancelled_launch_denied":True,"external_calls":False}
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:print(json.dumps(asyncio.run(check())),flush=True)
    elif not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v10.py [--self-test]")

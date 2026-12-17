"""Candidate v0.8: cooperative resource admission, no new privileges."""
import asyncio,json,sys
from pathlib import Path
from fastmcp import Client
from gateway_v7 import mcp, desktop_sequence
import coordination as c
import plan_scheduler as scheduler
from browser_gateway import run_browser
import model_router as router
import workflow as workflow

@mcp.tool
def model_route_plan(kind:str,complexity:str="simple",allow_external:bool=False)->dict:
    """Choose a bounded local route or T3 model recommendation from current resource snapshots.
    Never launches a model; external recommendation requires explicit opt-in and live catalog check."""
    return router.route(kind,complexity,allow_external,workflow.resources(),c.status())

@mcp.tool
async def browser_fixture_run(pages:dict[str,str],start:str,steps:list[dict])->dict:
    """Run a disposable offline Chrome session on supplied HTML fixtures, max 5 pages/12 steps.
    No real site access, credentials, user profile, remote debugging or arbitrary JavaScript."""
    return await run_browser({"pages":pages,"start":start,"steps":steps})

@mcp.tool
async def desktop_run_windows(batches:list[dict])->dict:
    """Execute 2-3 exact desktop_find identities sequentially, max 12 actions total.
    Each real window batch requires local consent; stop on first failure; never retry automatically.
    Pass exe,title,hwnd,pid,created,steps per batch. Returns completed batch receipts."""
    return await desktop_sequence(batches)

@mcp.tool
def plan_queue_status()->dict:
    """List up to 30 approved pending plans, their next steps and current reservation conflicts."""
    return scheduler.queue_status()

@mcp.tool
def coordination_status()->dict:
    """Read cooperative reservations. Stale reservations require review, never automatic theft."""
    return {"reservations":c.status()}

@mcp.tool
def coordination_claim(owner:str,resources:list[str])->dict:
    """Atomically reserve named resources for external work; release after it actually finishes.
    Gateway desktop/semantic tools reserve their own resources; do not preclaim for those calls."""
    return c.claim(owner,resources)

@mcp.tool
def coordination_renew(reservation_id:str)->dict:
    """Renew your own cooperative reservation."""
    return c.finish(reservation_id,renew=True)

@mcp.tool
def coordination_release(reservation_id:str)->dict:
    """Release your own reservation after external work has stopped."""
    return c.finish(reservation_id)

async def check():
    from fastmcp.client.transports import StdioTransport
    async with Client(StdioTransport(command=sys.executable,args=[str(Path(__file__).resolve())]),timeout=90) as client:
        names={t.name for t in await client.list_tools()}
        assert len(names)==46,names
        assert "model_route_plan" in names
        assert "browser_fixture_run" in names
        assert "desktop_run_windows" in names
        assert "plan_queue_status" in names
        assert {"coordination_status","coordination_claim","coordination_renew","coordination_release"}<=names
        async def call(n,a):return json.loads((await client.call_tool(n,a)).content[0].text)
        route=await call("model_route_plan",{"kind":"coding"})
        assert route["route"]=="current_chat" and not route["automatic_dispatch"]
        route=await call("model_route_plan",{"kind":"audit","allow_external":True})
        assert route["model"]=="gpt-6-luna" and not route["external_calls"]
        queue=await call("plan_queue_status",{})
        assert queue["snapshot"] and isinstance(queue["entries"],list)
        first=await call("coordination_claim",{"owner":"v8-integration-test","resources":["desktop"]})
        if not first["acquired"]:
            raise RuntimeError("Desktop reserved; retry integration after release")
        token=first["reservation_id"]
        try:
            state=await call("coordination_status",{})
            assert any(r["owner"]=="v8-integration-test" and r["resource"]=="desktop" for r in state["reservations"])
            assert token not in json.dumps(state)
            blocked=await call("coordination_claim",{"owner":"v8-conflict-test","resources":["desktop"]})
            assert not blocked["acquired"]
            denied=await call("desktop_run",{"exe":"notepad.exe","title":"nonexistent-v8-fixture","hwnd":1,"steps":[]})
            assert denied["error"]=="resource_busy"
            fixture={"exe":"notepad.exe","title":"nonexistent-v8-fixture","hwnd":1,"pid":1,"created":1.0,"steps":[{"action":"observe"}]}
            denied=await call("desktop_run_windows",{"batches":[fixture,{**fixture,"hwnd":2}]})
            assert denied["error"]=="resource_busy" and denied["completed"]==[]
            assert await call("coordination_renew",{"reservation_id":token})=={"renewed":True,"resources":["desktop"]}
        finally:
            released=await call("coordination_release",{"reservation_id":token})
            assert released["released"]
        assert not any(r["owner"]=="v8-integration-test" for r in (await call("coordination_status",{}))["reservations"])
        browser=await call("browser_fixture_run",{"pages":{"/one":'<h1 data-testid="heading">First</h1><a data-testid="next" href="/two">Next</a><input data-testid="field">',"/two":'<h1 data-testid="heading">Second</h1><a data-testid="outside" href="https://example.com">Outside</a>'},"start":"/one","steps":[{"action":"read","id":"heading"},{"action":"fill","id":"field","text":"fixture"},{"action":"click","id":"next"},{"action":"read","id":"heading"},{"action":"click","id":"outside"}]})
        deferred=browser.get("error") in ("resource_busy","resource_floor")
        if not deferred:
            assert browser.get("ok") is False and browser.get("failed_step")==4 and browser.get("error")=="Only same-fixture links",browser
            assert browser["process_guard"]["remaining_processes"]==0
            assert len(browser["completed"])==4 and browser["completed"][0]["text"]=="First" and browser["completed"][1]["verified"] and browser["completed"][3]["text"]=="Second",browser
        return {"passed":True,"tools":len(names),"conflict_rejected":True,"desktop_dispatch_blocked":True,"renew_release_verified":True,"queue_status_verified":True,"window_sequence_conflict_rejected":True,"model_route_verified":True,"browser_live_verified":not deferred,"browser_deferred":browser.get("error") if deferred else None}
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:print(json.dumps(asyncio.run(check())),flush=True)
    elif not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v8.py [--self-test]")

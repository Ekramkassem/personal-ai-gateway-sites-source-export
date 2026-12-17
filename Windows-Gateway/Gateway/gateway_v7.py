"""Window-scoped desktop tools; only the interactive limited-user session."""
import asyncio,json,os,sys,subprocess,re
from pathlib import Path
from fastmcp import Client
from gateway_v6 import mcp
import workflow as w
import local_tasks as jobs
import coordination as coord
from contextlib import nullcontext
ROOT=Path(__file__).resolve().parent
class DesktopResourceFloor(RuntimeError):
    def __init__(self,resources):
        self.resources={k:resources.get(k) for k in ("ram_available_gib","disk_free_gib")}
        super().__init__("Desktop resource floor")

def dispatch_desktop(payload=None,smoke=False):
    python=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/python/Scripts/python.exe"
    args=[str(python),str(ROOT/"desktop_actions.py")]
    if smoke:args.append("--self-test")
    raw="" if smoke else json.dumps(payload,ensure_ascii=True)
    if len(raw)>32768:raise ValueError("Action batch too large")
    resources=w.resources()
    if not resources["test_resources_ok"]:
        exc=DesktopResourceFloor(resources)
        return {"ok":False,"error":"resource_floor","resources":exc.resources,"minimum_ram_gib":0,"minimum_disk_gib":2}
    proc=subprocess.run(args,input=raw,stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding="utf-8",env=w.env(),timeout=150,shell=False,creationflags=subprocess.CREATE_NO_WINDOW)
    try:r=json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError,IndexError):raise RuntimeError("Desktop helper returned no valid receipt")
    if proc.returncode:return {"ok":False,"error":r.get("error","Desktop helper failed"),"message":r.get("message","")}
    return r

async def desktop_helper(payload=None,smoke=False):
    def run_locked():
        # Claim inside the worker thread: cancelled awaiters cannot release an active job.
        admission=coord.reserved(["desktop","heavy-work"],"desktop") if smoke or payload.get("operation")=="execute" else nullcontext()
        with admission, jobs.worker_lock():
            return dispatch_desktop(payload,smoke)
    try:
        return await asyncio.to_thread(run_locked)
    except coord.ResourceBusy as exc:
        return {"ok":False,"error":"resource_busy","conflicts":exc.conflicts}

async def desktop_sequence(batches):
    import window_sequence as seq
    from threading import Event
    plan=seq.validate(batches)
    cancelled=Event()
    def run_locked():
        # Keep one reservation for the sequence; each real batch separately asks consent.
        with coord.reserved(["desktop","heavy-work"],"desktop-sequence"), jobs.worker_lock():
            return seq.execute(plan,dispatch_desktop,cancelled.is_set)
    try:
        return await asyncio.to_thread(run_locked)
    except asyncio.CancelledError:
        cancelled.set()
        raise
    except coord.ResourceBusy as exc:
        return {"ok":False,"error":"resource_busy","conflicts":exc.conflicts,"completed":[]}
@mcp.tool
async def desktop_find(exe:str,title:str)->dict:
    """Find an exact visible window for the named executable and title. No broad enumeration."""
    return await desktop_helper({"operation":"find","exe":exe,"title":title})
@mcp.tool
async def desktop_run(exe:str,title:str,hwnd:int,steps:list[dict])->dict:
    """Run up to 12 scoped window actions after visible local consent. Observe/capture (optional preview_region), invoke/focus/set_text, insert_text (fast Unicode), type/key/click/move/drag/scroll. No password entry or unrestricted desktop capture."""
    return await desktop_helper({"operation":"execute","exe":exe,"title":title,"hwnd":hwnd,"steps":steps})
@mcp.tool
async def desktop_actions_smoke()->dict:
    """Exercise real keyboard/mouse/UIA and a screenshot in an owned disposable fixture."""
    return await desktop_helper(smoke=True)
async def check():
    from fastmcp.client.transports import StdioTransport
    async with Client(StdioTransport(command=sys.executable,args=[str(Path(__file__).resolve())]),timeout=180) as c:
        names={t.name for t in await c.list_tools()}
        assert len(names)==38,names
        assert {"desktop_find","desktop_run","desktop_actions_smoke"}<=names
        r=await c.call_tool("desktop_find",{"exe":"notepad.exe","title":"AI Workspace nonexistent fixture 17dd0239"})
        found=json.loads(r.content[0].text)
        if found!={"targets":[]}:
            raise RuntimeError("desktop_find failed: "+json.dumps({k:found.get(k) for k in ("error","resources","conflicts","message")}))
        r=await c.call_tool("desktop_actions_smoke",{})
        d=json.loads(r.content[0].text)
        if not d.get("passed"):
            raise RuntimeError("desktop fixture failed: "+json.dumps({k:d.get(k) for k in ("error","resources","conflicts","message")}))
        assert all(d.get(k) for k in ("keyboard","click","drag","scroll","uia_text_invoke","outside_rejected"))
        assert d.get("sequence",{}).get("passed") and d["sequence"]["windows"]==2 and d["sequence"]["independent_fields"],d
        a=await c.call_tool("artifact_read_chunk",{"name":d["capture"]["name"],"offset":0,"length":32768})
        a=json.loads(a.content[0].text)
        import base64
        assert a["eof"] and base64.b64decode(a["base64"]).startswith(b"\x89PNG\r\n\x1a\n")
        print(json.dumps({"passed":True,"tools":len(names),"desktop":d,"artifact_bridge_verified":True}),flush=True)
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:asyncio.run(check())
    elif not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v7.py [--self-test]")

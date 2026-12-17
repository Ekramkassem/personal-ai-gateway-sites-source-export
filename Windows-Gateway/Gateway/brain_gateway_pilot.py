"""Fixed on-demand BRAIN preflight via local MCP, no edits to BRAIN or model calls."""
import asyncio,ctypes,hashlib,json,os,re,subprocess,sys
from ctypes import wintypes
from datetime import datetime,timezone
from pathlib import Path
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

ROOT=Path(__file__).resolve().parent.parent
COMMAND=ROOT/"Logs"/"brain-gateway-pilot-command.json"
RECEIPT=ROOT/"Logs"/"brain-gateway-pilot-receipt.json"
def require_user():
    sid=wintypes.DWORD()
    if os.environ.get("USERNAME","").casefold()!="yosif" or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0 or ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError("Limited interactive owner required")
    return sid.value
def read_command():
    if COMMAND.stat().st_size>512:raise ValueError("Command size limit")
    d=json.loads(COMMAND.read_text(encoding="utf-8-sig"))
    if not isinstance(d,dict) or set(d)!={"request_id"} or not isinstance(d["request_id"],str) or not re.fullmatch("[0-9a-f]{32}",d["request_id"]):
        raise ValueError("Only a stable 32-hex request ID is accepted")
    return d["request_id"]
async def run(i,*,candidate=False,candidate_v13=False):
    # Use only reviewed entrypoints, never a command supplied by the caller.
    cfg=json.loads((ROOT/"Config"/"workspace.json").read_text(encoding="utf-8-sig"))
    if candidate and candidate_v13:raise ValueError("Choose one candidate")
    canonical="Gateway/gateway_v13.py" if candidate_v13 else ("Gateway/gateway_v12.py" if candidate else cfg.get("canonical"))
    if canonical not in ("Gateway/gateway_v9.py","Gateway/gateway_v10.py","Gateway/gateway_v11.py","Gateway/gateway_v12.py","Gateway/gateway_v13.py"):
        raise RuntimeError("Unsupported canonical gateway")
    async with Client(StdioTransport(command=str(Path(sys.executable).with_name("python.exe")),args=[str(ROOT/canonical)]),timeout=30) as client:
        async def call(n,a):return json.loads((await client.call_tool(n,a)).content[0].text)
        names={t.name for t in await client.list_tools()}
        expected={"Gateway/gateway_v9.py":50,"Gateway/gateway_v10.py":56,"Gateway/gateway_v11.py":57,"Gateway/gateway_v12.py":65,"Gateway/gateway_v13.py":66}[canonical]
        if len(names)!=expected:raise RuntimeError("Unexpected tool inventory")
        spec=await call("agent_loop_preview",{"goal":"project_health"})
        plan=await call("agent_loop_start",{"goal":"project_health","digest":spec["digest"],"request_id":i})
        result=await call("agent_loop_tick",{"plan_id":plan["plan_id"],"budget":4})
        route=await call("model_route_plan",{"kind":"audit","complexity":"simple","allow_external":True})
        reservations=await call("coordination_status",{})
        lifecycle=await call("reservation_runs",{"limit":10}) if canonical.endswith(("v12.py","v13.py")) else None
        return {"canonical":canonical,"tools":len(names),"inspection":result,"model_recommendation":route,"reservations":reservations,"reservation_lifecycle":lifecycle,"model_launched":False,"brain_files_changed":False,"scope":"read-only preflight; snapshots do not establish trading readiness"}
def main():
    r={"session":require_user(),"admin":False,"ok":False}
    try:
        i=read_command();r["request_id"]=i
        r["result"]=asyncio.run(run(i));r["ok"]=True
    except Exception as e:
        r["error"]=type(e).__name__;r["message"]=str(e)[:300]
    finally:
        r["utc"]=datetime.now(timezone.utc).isoformat()
        t=RECEIPT.with_suffix(".tmp")
        t.write_text(json.dumps(r,ensure_ascii=True),encoding="utf-8");t.replace(RECEIPT)
    return 0 if r["ok"] else 1
if __name__=="__main__":
    require_user()
    if sys.argv[1:]==["--worker"]:raise SystemExit(main())
    if sys.argv[1:]:raise SystemExit(2)
    p=subprocess.run([str(Path(sys.executable).with_name("python.exe")),str(Path(__file__).resolve()),"--worker"],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=100)
    (ROOT/"Logs"/"brain-gateway-pilot-worker.log").write_text(p.stderr.decode("utf-8",errors="replace")[-4000:],encoding="utf-8")
    raise SystemExit(p.returncode)

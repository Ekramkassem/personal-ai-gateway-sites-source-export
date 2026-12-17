"""Limited-user, fixed lifecycle MCP bridge for authorized cooperating chats.

Each unique command file is claimed once. A lost result stays unresolved; no
automatic reissue, no arbitrary commands, no external dispatch or email.
"""
import asyncio,ctypes,json,os,re,subprocess,sys
from pathlib import Path
from datetime import datetime,timezone
ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"Logs"/"ReservationBridge"
PY=Path(sys.executable).with_name("python.exe")
TOOLS={
 "reservation_begin":({"run_id","owner","resources"},{"task_id","claim_token"}),
 "reservation_heartbeat":({"run_id","reservation_id"},set()),
 "reservation_complete":({"run_id","reservation_id","outcome","work_stopped"},set()),
 "reservation_status":({"run_id"},set()),
 "reservation_runs":(set(),{"limit"}),
 "reservation_worker_begin":({"run_id","reservation_id","worker_id"},{"provider","thread_id","provider_run_id"}),
 "reservation_worker_complete":({"run_id","reservation_id","worker_id","outcome","work_stopped"},{"evidence"}),
 "reservation_recover_local":({"run_id"},set())
}
def require_user():
    from ctypes import wintypes
    sid=wintypes.DWORD()
    if os.environ.get("USERNAME","").casefold()!="yosif" or ctypes.windll.shell32.IsUserAnAdmin() or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0:
        raise RuntimeError("Limited interactive owner required")
def read_request(p):
    if p.is_symlink() or p.stat().st_size>8192:raise ValueError("Invalid request file")
    data=json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data,dict) or set(data)!={"command_id","tool","args"} or data["command_id"]!=p.stem or data["tool"] not in TOOLS or not isinstance(data["args"],dict):
        raise ValueError("Exact lifecycle command required")
    req,opt=TOOLS[data["tool"]]
    if not req<=set(data["args"])<=req|opt:raise ValueError("Unexpected command fields")
    return data
async def run():
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    inbox=BASE/"inbox";processing=BASE/"processing";out=BASE/"receipts"
    for d in (BASE,inbox,processing,out):
        d.mkdir(exist_ok=True)
        if d.is_symlink() or d.resolve()!=d.absolute():raise RuntimeError("Bridge directory identity changed")
    pending=[p for p in sorted(inbox.glob("*.json")) if re.fullmatch("[0-9a-f]{32}",p.stem)][:8]
    if not pending:return
    async with Client(StdioTransport(command=str(PY),args=[str(ROOT/"Gateway/gateway_v12.py")]),timeout=30) as cli:
        if not set(TOOLS)<={t.name for t in await cli.list_tools()}:raise RuntimeError("Lifecycle tool inventory missing")
        for p in pending:
            claimed=processing/p.name;dest=out/p.name
            if claimed.exists() or dest.exists():continue
            try:p.rename(claimed)
            except OSError:continue
            result={"command_id":p.stem,"utc":datetime.now(timezone.utc).isoformat(),"ok":False}
            try:
                d=read_request(claimed)
                answer=await cli.call_tool(d["tool"],d["args"])
                result.update(tool=d["tool"],ok=True,result=json.loads(answer.content[0].text))
            except Exception as exc:
                result.update(error=type(exc).__name__,reconcile_before_retry=True)
            tmp=dest.with_suffix(".tmp")
            with tmp.open("x",encoding="utf-8") as f:json.dump(result,f,ensure_ascii=True)
            tmp.rename(dest)
if __name__=="__main__":
    require_user()
    if sys.argv[1:]==["--worker"]:asyncio.run(run());raise SystemExit(0)
    if sys.argv[1:]:raise SystemExit(2)
    p=subprocess.run([str(PY),str(Path(__file__).resolve()),"--worker"],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW,timeout=100)
    raise SystemExit(p.returncode)

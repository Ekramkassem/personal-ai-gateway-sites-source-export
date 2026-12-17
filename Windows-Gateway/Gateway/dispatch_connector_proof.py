"""One-time, limited-user, fixed synthetic T3 proof via the actual local MCP.

No connector credentials, direct networking, arbitrary command, file or model selection.
The authorized connector caller provides the live catalog confirmation and actual receipt.
"""
import asyncio,ctypes,hashlib,json,os,subprocess,sys
from ctypes import wintypes
from pathlib import Path
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
import coordination as coord
import dispatch_journal as journal

ROOT=Path(__file__).resolve().parent.parent
REQUEST="b405f6555bd24e77a912c3ef1212d010"
OWNER="dispatch-"+REQUEST
COMMAND=ROOT/"Logs"/"dispatch-proof-command.json"
RECEIPT=ROOT/"Logs"/"dispatch-proof-local-receipt.json"

def input_command():
    if COMMAND.stat().st_size>8192:raise ValueError("Oversize proof command")
    raw=json.loads(COMMAND.read_text(encoding="utf-8-sig"))
    if not isinstance(raw,dict):raise ValueError("Expected fixed proof command")
    if raw.get("phase")=="begin" and set(raw)=={"phase","catalog_confirmed"} and raw["catalog_confirmed"] is True:return raw
    if raw.get("phase")=="record" and set(raw)=={"phase","report"}:
        journal.normalize(REQUEST,raw["report"])
        return raw
    if raw=={"phase":"status"}:return raw
    raise ValueError("Invalid proof command")

def owned_token():
    with coord.transaction(coord.DB) as c:
        r=c.execute("SELECT owner,token FROM reservations WHERE resource='heavy-work'").fetchone()
        return r["token"] if r is not None and r["owner"]==OWNER else None

async def run(command):
    # pythonw has no default standard streams when launched by Task Scheduler.
    # A console-free outer task starts the console Python child with redirected pipes.
    transport=StdioTransport(command=str(Path(sys.executable).with_name("python.exe")),args=[str(ROOT/"Gateway"/"gateway_v10.py")])
    async with Client(transport,timeout=30) as client:
        async def call(name,args):
            return json.loads((await client.call_tool(name,args)).content[0].text)
        p=await call("dispatch_preview",{"profile":journal.PROFILE,"request_id":REQUEST})
        args={"request_id":REQUEST,"digest":p["digest"]}
        phase=command["phase"]
        if phase=="status":return await call("dispatch_status",{"request_id":REQUEST})
        if phase=="begin":
            row=await call("dispatch_prepare",{**args,"profile":journal.PROFILE})
            if row["state"]!="prepared":return {**row,"launch_allowed":False,"reconcile_only":True}
            if owned_token() is not None:raise RuntimeError("Existing proof reservation requires reconciliation")
            reserve=await call("coordination_claim",{"owner":OWNER,"resources":["heavy-work"]})
            if not reserve["acquired"]:return {**row,"launch_allowed":False,"deferred":"resource_busy","conflicts":reserve["conflicts"]}
            token=reserve["reservation_id"]
            try:
                result=await call("dispatch_begin",{**args,"reservation_id":token,"catalog_confirmed":True})
            except Exception:
                # Preserve the reservation on ambiguous failure; never retry the launch.
                raise
            if result["state"]=="prepared" and not result["launch_allowed"]:
                await call("coordination_release",{"reservation_id":token})
            return result
        report=command["report"]
        prior=await call("dispatch_status",{"request_id":REQUEST})
        token=owned_token()
        if prior["state"] in ("sending","accepted") and token is None:raise RuntimeError("Proof lost its reservation; review required")
        result=await call("dispatch_record",{**args,"report":report})
        if result["state"] in journal.TERMINAL and token is not None:
            await call("coordination_release",{"reservation_id":token})
        return result

def main():
    sid=wintypes.DWORD()
    if os.environ.get("USERNAME","").casefold()!="yosif" or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0 or ctypes.windll.shell32.IsUserAnAdmin():
        raise RuntimeError("Limited interactive owner required")
    result={"request_id":REQUEST,"session":sid.value,"admin":False,"ok":False}
    try:
        cmd=input_command()
        result["phase"]=cmd["phase"]
        result["command_digest"]=hashlib.sha256(journal.encode(cmd).encode()).hexdigest()
        result["journal"]=asyncio.run(run(cmd))
        result["ok"]=True
    except Exception as exc:
        result["error"]=type(exc).__name__
        result["message"]=str(exc)[:300]
    finally:
        from datetime import datetime,timezone
        result["utc"]=datetime.now(timezone.utc).isoformat()
        temp=RECEIPT.with_suffix(".tmp")
        temp.write_text(json.dumps(result,ensure_ascii=True),encoding="utf-8")
        temp.replace(RECEIPT)
    return 0 if result["ok"] else 1
if __name__=="__main__":
    if sys.argv[1:]==["--worker"]:
        raise SystemExit(main())
    if len(sys.argv)!=1:raise SystemExit(2)
    sid=wintypes.DWORD()
    if os.environ.get("USERNAME","").casefold()!="yosif" or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0 or ctypes.windll.shell32.IsUserAnAdmin():raise SystemExit(2)
    p=subprocess.run([str(Path(sys.executable).with_name("python.exe")),str(Path(__file__).resolve()),"--worker"],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=100)
    (ROOT/"Logs"/"dispatch-proof-worker.log").write_text(p.stderr.decode("utf-8",errors="replace")[-4000:],encoding="utf-8")
    raise SystemExit(p.returncode)

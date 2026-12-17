"""Fixed limited-user dashboard candidate verification; no model, mail, or GUI."""
import asyncio,ctypes,hashlib,json,os,subprocess,sys
from ctypes import wintypes
from datetime import datetime,timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
HERE=ROOT/"Gateway"
PY=Path(sys.executable).with_name("python.exe")
RECEIPT=ROOT/"Logs"/"dashboard-verify.json"
FILES=("dashboard.py","dashboard_test.py","gateway_v13.py","dashboard_verify.py","security_check.py","local_tasks.py")
def guard():
    sid=wintypes.DWORD()
    if os.environ.get("USERNAME","").casefold()!="yosif" or ctypes.windll.shell32.IsUserAnAdmin() or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(sid)) or sid.value==0:raise RuntimeError("Limited interactive user required")
    return sid.value
def run_file(name,timeout):
    p=subprocess.run([str(PY),str(HERE/name)],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=timeout)
    return {"exit":p.returncode,"stdout":p.stdout.decode("utf-8",errors="replace")[-4000:],"stderr":p.stderr.decode("utf-8",errors="replace")[-4000:]}
async def check():
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    async with Client(StdioTransport(command=str(PY),args=[str(HERE/"gateway_v13.py")]),timeout=30) as c:
        tools=await c.list_tools()
        assert len(tools)==66,len(tools)
        names={t.name for t in tools}
        assert {"dashboard_snapshot","notify_completion","reservation_begin","reservation_complete"}<=names
        schema=next(t.inputSchema for t in tools if t.name=="notify_completion")
        assert set(schema["properties"])=={"project","run_id","status"} and schema["additionalProperties"] is False
        result=json.loads((await c.call_tool("dashboard_snapshot",{})).content[0].text)
        assert result["schema"]=="gateway-dashboard-v1" and result["snapshot_only"] and not result["network_access"] and not result["contains_raw_payloads"]
        assert result["usage"]["cost"] is None
        assert result["states"]["dispatch"]["status"]=="ok"
        return {"passed":True,"tools":len(tools),"notification_schema_preserved":True,"snapshot":result}
def main():
    r={"ok":False,"session":guard(),"admin":False,"external_calls":False,"mail_sent":False,"utc":datetime.now(timezone.utc).isoformat()}
    try:
        r["hashes"]={f:hashlib.sha256((HERE/f).read_bytes()).hexdigest() for f in FILES}
        r["tests"]=run_file("dashboard_test.py",30)
        assert r["tests"]["exit"]==0,r["tests"]["stderr"]
        r["mcp"]=asyncio.run(check())
        r["security"]=run_file("security_check.py",70)
        assert r["security"]["exit"]==0,r["security"]["stderr"]
        import dashboard
        r["published"]=dashboard.publish(r["mcp"]["snapshot"])
        assert r["hashes"]=={f:hashlib.sha256((HERE/f).read_bytes()).hexdigest() for f in FILES}
        r["hashes_unchanged"]=True;r["ok"]=True
    except Exception as e:r["error"]=type(e).__name__+":"+str(e)[:2000]
    finally:
        r["finished_utc"]=datetime.now(timezone.utc).isoformat()
        tmp=RECEIPT.with_suffix(".tmp");tmp.write_text(json.dumps(r,ensure_ascii=True,indent=2),encoding="utf-8");tmp.replace(RECEIPT)
    return 0 if r["ok"] else 1
if __name__=="__main__":
    guard()
    if sys.argv[1:]==["--worker"]:raise SystemExit(main())
    if sys.argv[1:]:raise SystemExit(2)
    p=subprocess.run([str(PY),str(Path(__file__).resolve()),"--worker"],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=180)
    (ROOT/"Logs"/"dashboard-verify-worker.log").write_text(p.stderr.decode("utf-8",errors="replace")[-3000:],encoding="utf-8")
    raise SystemExit(p.returncode)

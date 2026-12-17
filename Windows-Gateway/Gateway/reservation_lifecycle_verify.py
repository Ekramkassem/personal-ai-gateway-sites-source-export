"""Limited-user lifecycle verification, no real email or external model calls."""
import asyncio,ctypes,hashlib,json,os,subprocess,sys,uuid
from datetime import datetime,timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
HERE=Path(__file__).resolve().parent
RECEIPT=ROOT/"Logs"/"reservation-lifecycle-verify.json"
PY=Path(sys.executable).with_name("python.exe")
def guard():
    from ctypes import wintypes
    session=wintypes.DWORD()
    if os.environ.get("USERNAME","").casefold()!="yosif" or ctypes.windll.shell32.IsUserAnAdmin() or not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(),ctypes.byref(session)) or session.value==0:
        raise RuntimeError("Limited interactive owner required")
    return session.value
def command(args,timeout=60):
    p=subprocess.run([str(PY),*map(str,args)],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=timeout,env={**os.environ,'GATEWAY_LIFECYCLE_VERIFY':'1'})
    return {"exit":p.returncode,"stdout":p.stdout.decode("utf-8",errors="replace")[-5000:],"stderr":p.stderr.decode("utf-8",errors="replace")[-6000:]}
async def actual_mcp():
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    def client():return Client(StdioTransport(command=str(PY),args=[str(HERE/"gateway_v12.py")]),timeout=30)
    async def call(c,n,a):return json.loads((await c.call_tool(n,a)).content[0].text)
    async def denied(c,n,a):
        try:await call(c,n,a)
        except Exception:return
        raise AssertionError("Expected denial: "+n)
    i,j,w=(uuid.uuid4().hex for _ in range(3))
    first={"run_id":i,"owner":"lifecycle-mcp-fixture-a","resources":["desktop"]}
    second={"run_id":j,"owner":"lifecycle-mcp-fixture-b","resources":["desktop"]}
    async with client() as a,client() as b:
        tools=await a.list_tools()
        assert len(tools)==65,len(tools)
        schema=next(t.inputSchema for t in tools if t.name=="notify_completion")
        assert set(schema["properties"])=={"project","run_id","status"} and schema["additionalProperties"] is False
        x=await call(a,"reservation_begin",first)
        if not x["acquired"]:raise RuntimeError("Fixture resource unavailable; no work launched")
        t=x["reservation_id"];u=None;worker_started=False
        base={"run_id":i,"reservation_id":t}
        try:
            dup=await call(b,"reservation_begin",first)
            assert dup["duplicate"] and not dup["acquired"] and t not in json.dumps(dup)
            blocked=await call(b,"reservation_begin",second)
            assert not blocked["acquired"] and blocked["state"]=="waiting"
            assert (await call(b,"reservation_status",{"run_id":j}))["state"]=="waiting"
            assert (await call(a,"reservation_heartbeat",base))["renewed"]
            await denied(b,"coordination_release",{"reservation_id":t})
            worker={**base,"worker_id":w}
            assert (await call(a,"reservation_worker_begin",worker))["launch_allowed"]
            worker_started=True
            assert not (await call(b,"reservation_worker_begin",worker))["launch_allowed"]
            await denied(a,"reservation_complete",{**base,"outcome":"completed","work_stopped":True})
            assert not (await call(b,"reservation_recover_local",{"run_id":i}))["recovered"]
            await call(a,"reservation_worker_complete",{**worker,"outcome":"completed","work_stopped":True})
            worker_started=False
            done=await call(a,"reservation_complete",{**base,"outcome":"completed","work_stopped":True})
            assert done["released"] and done["state"]=="completed"
            y=await call(b,"reservation_begin",second)
            assert y["acquired"];u=y["reservation_id"]
            assert (await call(a,"reservation_complete",{**base,"outcome":"completed","work_stopped":True}))["duplicate"]
            assert (await call(b,"reservation_status",{"run_id":j}))["state"]=="active"
            assert (await call(b,"reservation_complete",{"run_id":j,"reservation_id":u,"outcome":"failed","work_stopped":True}))["state"]=="failed"
        finally:
            # Both are exclusively synthetic reservations; no physical or external worker is launched.
            if worker_started:
                try:await call(a,"reservation_worker_complete",{**base,"worker_id":w,"outcome":"stopped","work_stopped":True})
                except Exception:pass
            for ident,token,cli in ((i,t,a),(j,u,b)):
                if token:
                    try:
                        state=await call(cli,"reservation_status",{"run_id":ident})
                        if state["state"]=="active":await call(cli,"reservation_complete",{"run_id":ident,"reservation_id":token,"outcome":"stopped","work_stopped":True})
                    except Exception:pass
        assert not any(v["owner"] in (first["owner"],second["owner"]) for v in (await call(a,"coordination_status",{}))["reservations"])
        return {"passed":True,"tools":len(tools),"two_clients":True,"waiting_resume":True,"worker_completion_gate":True,"legacy_release_denied":True,"notification_schema_preserved":True,"run_ids":[i,j]}
def main():
    receipt={"session":guard(),"admin":False,"utc":datetime.now(timezone.utc).isoformat(),"ok":False,"external_calls":False,"mail_sent":False}
    try:
        files=("coordination.py","plan_engine.py","local_tasks.py","dispatch_journal.py","security_check.py","brain_gateway_pilot.py","reservation_lifecycle.py","reservation_lifecycle_test.py","gateway_v12.py","reservation_lifecycle_verify.py","gateway_v11.py","completion_notify.py","completion_notify_test.py","notify_credential.py","completion_notify_verify.py","completion_notify_real_test.py","reservation_bridge.py")
        receipt["source_hashes"]={f:hashlib.sha256((HERE/f).read_bytes()).hexdigest() for f in files}
        receipt["tests"]={}
        for f in ("reservation_lifecycle_test.py","completion_notify_test.py","workflow_test.py","local_tasks_test.py","maintenance_test.py","plan_engine_test.py","plan_scheduler_test.py","semantic_memory_test.py","dispatch_journal_test.py","agent_loop_test.py","model_router_test.py","window_sequence_test.py"):
            receipt["tests"][f]=command([HERE/f],60)
        receipt["mcp"]=asyncio.run(actual_mcp())
        import brain_gateway_pilot
        pilot_id=uuid.uuid4().hex
        pilot=asyncio.run(brain_gateway_pilot.run(pilot_id,candidate=True))
        receipt["pilot"]={"request_id":pilot_id,"tools":pilot["tools"],"inspection_state":pilot["inspection"]["state"],"next_step":pilot["inspection"]["next_step"],"deferred":pilot["inspection"].get("deferred"),"brain_files_changed":pilot["brain_files_changed"],"model_launched":pilot["model_launched"],"lifecycle_visible":pilot["reservation_lifecycle"] is not None}
        assert pilot["tools"]==65 and pilot["inspection"]["state"]=="completed" and pilot["inspection"]["next_step"]==4 and pilot["reservation_lifecycle"] is not None,"Candidate BRAIN pilot not verified"
        assert all(x["exit"]==0 for x in receipt["tests"].values()),"One or more regressions failed"
        receipt["scheduler"]=command([HERE/"gateway_v6.py","--self-test"],45)
        assert receipt["scheduler"]["exit"]==0,"Scheduler integration failed"
        receipt["security"]=command([HERE/"security_check.py"],60)
        assert receipt["security"]["exit"]==0,"Security scan failed"
        receipt["coordination"]=command([HERE/"coordination_test.py"],120)
        assert receipt["coordination"]["exit"]==0,"Coordination regression failed"
        report=json.loads((ROOT/"Logs"/"coordination-test.json").read_text(encoding="utf-8-sig"))
        receipt["browser_live_verified"]=report["integration"].get("browser_live_verified",False)
        receipt["browser_deferred"]=report["integration"].get("browser_deferred")
        receipt["process_guard"]=report.get("process_guard")
        receipt["regression_gates_complete"]=False
        if receipt["browser_live_verified"]:
            receipt["desktop"]=command([HERE/"gateway_v7.py","--self-test"],100)
            receipt["regression_gates_complete"]=receipt["desktop"]["exit"]==0
        assert receipt["source_hashes"]=={f:hashlib.sha256((HERE/f).read_bytes()).hexdigest() for f in files}
        receipt["ok"]=True
    except BaseException as e:receipt["error"]=type(e).__name__+": "+str(e)
    finally:
        receipt["finished_utc"]=datetime.now(timezone.utc).isoformat()
        tmp=RECEIPT.with_suffix(".tmp");tmp.write_text(json.dumps(receipt,ensure_ascii=True,indent=2),encoding="utf-8");tmp.replace(RECEIPT)
    return 0 if receipt["ok"] else 1
if __name__=="__main__":
    guard()
    if sys.argv[1:]==["--worker"]:raise SystemExit(main())
    if sys.argv[1:]:raise SystemExit(2)
    p=subprocess.run([str(PY),str(Path(__file__).resolve()),"--worker"],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW,timeout=420)
    (ROOT/"Logs"/"reservation-lifecycle-worker.log").write_text(p.stderr.decode("utf-8",errors="replace")[-3000:],encoding="utf-8")
    raise SystemExit(p.returncode)

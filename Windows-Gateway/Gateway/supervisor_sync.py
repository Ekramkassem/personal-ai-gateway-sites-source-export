"""Automatic, versioned supervisor context refresh. No model turns; never merge divergent histories."""
import hashlib,json,os,re,sqlite3,time,uuid
from pathlib import Path
from datetime import datetime,timezone
import codex_usage as u
import thread_dashboard as td
ROOT=u.ROOT
ORIGINAL=td.SOURCE
INITIAL=td.FORK
SOURCE_LOG=u.HOME/"sessions/2026/12/12/rollout-2026-12-12T07-22-51-01a268b4-39a2-78b2-aa3d-faabb627ad05.jsonl"
INITIAL_SHA="8beb3886e2b5da837e7b917ff8c2d47084cab3a22753d77e8b201e25ee91b52f"
MAX_LOG=48*1024*1024
def utc():return datetime.now(timezone.utc).isoformat()
def sha(path):
    with path.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
def read_json(path,limit=65536):
    if not path.exists():return None
    if not u.regular(path) or path.stat().st_size>limit:raise RuntimeError("Untrusted context state")
    d=json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(d,dict):raise RuntimeError("Invalid context state")
    return d
def write_json(path,data,exclusive=False):
    if not u.regular(path.parent):raise RuntimeError("Context folder identity changed")
    target=path if exclusive else path.with_name(path.name+"-"+uuid.uuid4().hex+".tmp")
    with target.open("x",encoding="utf-8") as f:
        json.dump(data,f,indent=2);f.flush();os.fsync(f.fileno())
    if not exclusive:target.replace(path)
def pointer(root=ROOT):
    p=read_json(root/"Logs"/"SupervisorSync"/"current.json")
    if p is None:return {"thread_id":INITIAL,"source_sha256":INITIAL_SHA,"source_thread_id":ORIGINAL,"generation":0}
    if p.get("verified") is not True or p.get("source_thread_id")!=ORIGINAL or not td.ident(p.get("thread_id")) or p["thread_id"]==ORIGINAL or not re.fullmatch(r"[0-9a-f]{64}",str(p.get("source_sha256"))) or type(p.get("generation")) is not int or p["generation"]<1:
        raise RuntimeError("Invalid supervisor pointer")
    return p
def native_has_work(root,thread):
    # Any local request, including ambiguous admission, is enough to stop auto-rotation.
    db=root/"Logs"/"NativeConsole"/"journal.sqlite3"
    if not db.exists():return False
    if not u.regular(db):raise RuntimeError("Journal identity changed")
    with sqlite3.connect(db.as_uri()+"?mode=ro",uri=True,timeout=2) as c:
        return bool(c.execute("SELECT 1 FROM requests WHERE thread=? OR state IN ('queued','admitted','sending','running','stopping','uncertain') LIMIT 1",(thread,)).fetchone())
def source_snapshot(path=SOURCE_LOG):
    if not u.regular(path) or path.stat().st_size>MAX_LOG:raise RuntimeError("Source identity or size changed")
    before=path.stat();h=sha(path);after=path.stat()
    if before.st_size!=after.st_size or before.st_mtime_ns!=after.st_mtime_ns:raise RuntimeError("Source changed while reading")
    return {"sha256":h,"bytes":after.st_size,"mtime_ns":after.st_mtime_ns}
def source_stable(path,mark):
    return source_snapshot(path)==mark
def summary(thread):
    messages=[];counts={};turns=thread.get("turns")
    if not isinstance(turns,list) or not turns:raise RuntimeError("Missing native history")
    for turn in turns:
        if turn.get("status") not in ("completed","failed","interrupted"):raise RuntimeError("Nonterminal turn in history")
        for item in turn.get("items",[]):
            k=item.get("type","unknown");counts[k]=counts.get(k,0)+1
            if k=="userMessage":v=item.get("content",[])
            elif k=="agentMessage":v=item.get("text","")
            else:continue
            messages.append([k,hashlib.sha256(json.dumps(v,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()])
    return {"turns":len(turns),"messages":len(messages),"counts":counts,"message_sha256":hashlib.sha256(json.dumps(messages,separators=(",",":")).encode()).hexdigest()}
def check_thread(t,ident):
    if t.get("id")!=ident or Path(t.get("cwd","")).resolve()!=td.BRAIN.resolve() or t.get("status",{}).get("type") not in ("idle","notLoaded"):raise RuntimeError("Thread identity or idle state unverified")
def check_goal(rpc,thread):
    goal=rpc.request("thread/goal/get",{"threadId":thread})
    if "goal" not in goal or goal["goal"] is not None:raise RuntimeError("Active or unknown goal")
def own_activity(thread,home=u.HOME):
    paths,_=u.list_files(home)
    matches=[]
    for _,size,p in paths:
        if thread in p.name:matches.append((size,p))
    if len(matches)!=1:raise RuntimeError("Expected one native fork rollout")
    size,p=matches[0]
    if size>MAX_LOG or not u.regular(p):raise RuntimeError("Fork log identity/size")
    m=td.read_meta(p,[("BRAIN",td.BRAIN)])
    if not m or m["id"]!=thread or m["parent"]!=ORIGINAL or not m["cutoff"]:raise RuntimeError("Fork lineage unverified")
    with p.open("rb") as f:
        for line in f:
            if len(line)>td.LINE_CAP or not line.endswith(b"\n"):raise RuntimeError("Fork log incomplete")
            d=td.decode(line)
            if not d:raise RuntimeError("Fork log invalid")
            q=d["payload"]
            k=d.get("type")
            # The fork operation itself writes a developer settings message; it is not an independent conversation.
            if k=="response_item" and q.get("type")=="message" and q.get("role")=="developer":continue
            if k=="event_msg" and q.get("type") in ("thread_settings_applied","turn_aborted"):continue
            if k=="session_meta":continue
            # Any other record is conservative evidence of activity.
            return True
    return False
def sync_with_rpc(rpc,root=ROOT,path=SOURCE_LOG,home=u.HOME):
    folder=root/"Logs"/"SupervisorSync";folder.mkdir(exist_ok=True)
    if not u.regular(folder):raise RuntimeError("Context folder identity changed")
    old=pointer(root);mark=source_snapshot(path)
    if mark["sha256"]==old["source_sha256"]:return {"status":"up_to_date","thread_id":old["thread_id"],"source_sha256":mark["sha256"]}
    if native_has_work(root,old["thread_id"]) or own_activity(old["thread_id"],home):return {"status":"diverged_review_required","thread_id":old["thread_id"]}
    # Any unresolved previous fork is reconciled manually; never issue a blind second fork.
    for p in folder.glob("admission-*.json"):
        prior=read_json(p)
        if prior.get("state") not in ("verified","superseded"):return {"status":"fork_reconciliation_required","thread_id":old["thread_id"]}
    source=rpc.request("thread/read",{"threadId":ORIGINAL,"includeTurns":True},seconds=30)["thread"]
    check_thread(source,ORIGINAL);check_goal(rpc,ORIGINAL);original=summary(source)
    previous=rpc.request("thread/read",{"threadId":old["thread_id"],"includeTurns":True},seconds=30)["thread"]
    check_thread(previous,old["thread_id"]);check_goal(rpc,old["thread_id"])
    if not source_stable(path,mark) or native_has_work(root,old["thread_id"]) or own_activity(old["thread_id"],home):return {"status":"source_or_fork_changed","thread_id":old["thread_id"]}
    if summary(previous)["turns"]>original["turns"]:return {"status":"diverged_review_required","thread_id":old["thread_id"]}
    admission=folder/("admission-"+mark["sha256"]+".json")
    if admission.exists():return {"status":"fork_reconciliation_required","thread_id":old["thread_id"]}
    rec={"state":"sending","source_thread_id":ORIGINAL,"source_sha256":mark["sha256"],"previous_thread_id":old["thread_id"],"utc":utc(),"model_requests":0}
    write_json(admission,rec,exclusive=True)
    answer=rpc.request("thread/fork",{"threadId":ORIGINAL,"model":"gpt-6.3-astra","cwd":str(td.BRAIN),"sandbox":"read-only","approvalPolicy":"never","ephemeral":False},seconds=30)
    child=answer.get("thread",{});tid=td.ident(child.get("id"))
    if not tid or tid in (ORIGINAL,old["thread_id"]):raise RuntimeError("Invalid child identity")
    rec.update(state="fork_created",thread_id=tid);write_json(admission,rec)
    actual=rpc.request("thread/read",{"threadId":tid,"includeTurns":True},seconds=30)["thread"]
    check_thread(actual,tid);check_goal(rpc,tid)
    sandbox=answer.get("sandbox",{})
    if (actual.get("forkedFromId") or child.get("forkedFromId"))!=ORIGINAL or summary(actual)!=original or answer.get("model")!="gpt-6.3-astra" or answer.get("approvalPolicy")!="never" or not isinstance(sandbox,dict) or sandbox.get("type")!="readOnly" or sandbox.get("networkAccess") is not False:raise RuntimeError("Fork history or permissions mismatch")
    if not source_stable(path,mark) or native_has_work(root,old["thread_id"]) or own_activity(old["thread_id"],home):
        rec.update(state="superseded",utc=utc());write_json(admission,rec)
        return {"status":"source_or_fork_changed","thread_id":old["thread_id"]}
    new={"verified":True,"generation":old["generation"]+1,"thread_id":tid,"source_thread_id":ORIGINAL,"source_sha256":mark["sha256"],"source_bytes":mark["bytes"],"previous_thread_id":old["thread_id"],"history":original,"utc":utc(),"model_requests":0}
    rec.update(state="verified",history=original,utc=utc());write_json(admission,rec)
    write_json(folder/"current.json",new)
    return {"status":"updated","thread_id":tid,"source_sha256":mark["sha256"],"history":original}
def refresh(root=ROOT):
    # Called only by the admitted thread sync worker; no provider inference or automatic approval.
    import native_turn as nt
    rpc=None;result={"status":"unavailable"}
    try:
        p=pointer(root);mark=source_snapshot()
        if p["source_sha256"]==mark["sha256"]:return {"status":"up_to_date","thread_id":p["thread_id"]}
        if native_has_work(root,p["thread_id"]) or own_activity(p["thread_id"]):return {"status":"diverged_review_required","thread_id":p["thread_id"]}
        rpc=nt.Transport()
        rpc.request("initialize",{"clientInfo":{"name":"gateway-context-sync","title":"Gateway context sync","version":"0.15"}})
        rpc.send("initialized",notify=True)
        result=sync_with_rpc(rpc,root)
    except nt.CleanupUncertain:raise
    except Exception as e:result={"status":"review_required","error_type":type(e).__name__}
    finally:
        if rpc:
            try:clean=rpc.close()
            except Exception:clean=False
            if not clean:raise RuntimeError("Context transport cleanup unverified; preserve reservation")
    return result

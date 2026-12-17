"""Durable, bounded desktop jobs using the authenticated window helper."""
import hashlib,json,math,re,sqlite3,sys
from pathlib import Path
from contextlib import contextmanager
import code_collaboration as c
import execution_queue as queue
import owner_policy as policy
from reliable_execution import canonical,exclusive,utc
ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"Logs/RemoteDesktopJobs"
KINDS={"observe","capture","invoke","focus","set_text","insert_text","type","key","click","move","drag","scroll"}
# Only existing scoped window helper; no desktop shell or background capture.
FIELDS={
 "desktop_job_submit":("job_id","operation","args"),
 "desktop_job_status":("job_id",),
 "desktop_job_cancel":("job_id",),
 "desktop_job_kick":("job_id",),
 "desktop_capture_read":("job_id","name","offset"),
}
READ={"desktop_job_status","desktop_capture_read"}
TASK="AI Workspace Gateway Remote Desktop Worker Owner v1"
PY=Path(r"C:\Users\YOSIF\AppData\Roaming\uv\tools\mcp-server-motherduck\Scripts\pythonw.exe")
SCRIPT=Path(__file__).resolve()
def validate_request(op,a):
    if op not in ("find","execute") or not isinstance(a,dict):raise ValueError("Desktop operation")
    fields={"exe","title"} if op=="find" else {"exe","title","hwnd","expected_pid","expected_created","steps"}
    if set(a)!=fields or len(canonical(a))>30000:raise ValueError("Desktop schema")
    if not isinstance(a["exe"],str) or not re.fullmatch(r"[\w .()-]{1,100}\.exe",a["exe"],re.I) or not isinstance(a["title"],str) or not 1<=len(a["title"])<=200:raise ValueError("Exact window")
    if op=="execute":
        if any(type(a[k]) is not int or not 0<a[k]<2**64 for k in ("hwnd","expected_pid")):raise ValueError("Window identity")
        if type(a["expected_created"]) not in (int,float) or not math.isfinite(a["expected_created"]) or a["expected_created"]<=0:raise ValueError("Creation identity")
        if not isinstance(a["steps"],list) or not 1<=len(a["steps"])<=12 or any(not isinstance(x,dict) or x.get("action") not in KINDS for x in a["steps"]):raise ValueError("Actions")
    return hashlib.sha256(canonical({"operation":op,"args":a})).hexdigest()
class Ledger:
    def __init__(self,base=BASE):
        self.base=c.safe(base);self.base.mkdir(exist_ok=True)
        self.db=c.safe(self.base/"jobs.sqlite3")
        with self.connect() as d:
            d.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,digest TEXT NOT NULL,operation TEXT NOT NULL,args TEXT NOT NULL,state TEXT NOT NULL,result TEXT,updated TEXT NOT NULL)")
        with self.connect() as db:queue.initialize(db)
    @contextmanager
    def connect(self):
        c.safe(self.db)
        if self.db.exists():c.safe(self.db,True,True)
        d=sqlite3.connect(self.db,timeout=10);d.row_factory=sqlite3.Row
        try:
            d.execute("PRAGMA synchronous=FULL")
            with d:yield d
        finally:d.close()
    def status(self,i):
        c.ident(i)
        with self.connect() as d:
            row=d.execute("SELECT id,operation,digest,state,result,updated FROM jobs WHERE id=?",(i,)).fetchone()
        if not row:return {"state":"not_found"}
        v=dict(row);v["result"]=json.loads(v["result"]) if v["result"] else None
        return v
    def submit(self,i,op,a):
        c.ident(i);h=validate_request(op,a)
        return queue.submit(self,i,h,"INSERT INTO jobs VALUES(?,?,?,?,'accepted',NULL,?)",(i,h,op,canonical(a).decode()))
    ttl=60
    lock="worker.lock"
    def wake(self,i):return kick(i,self)
    def cancel(self,i):
        c.ident(i)
        with self.connect() as d:d.execute("UPDATE jobs SET state='cancelled',updated=? WHERE id=? AND state='accepted'",(utc(),i))
        return self.status(i)
    def claim(self):
        with self.connect() as d:
            d.execute("BEGIN IMMEDIATE")
            queue.expire(d,self.ttl)
            row=d.execute("SELECT * FROM jobs WHERE state='accepted' ORDER BY updated,id LIMIT 1").fetchone()
            if row is None:return None
            if d.execute("UPDATE jobs SET state='running',result=?,updated=? WHERE id=? AND state='accepted'",(json.dumps({"checkpoints":["claimed"]}),utc(),row["id"])).rowcount!=1:raise RuntimeError("Claim")
            return dict(row)
    def recover(self):
        with self.connect() as db:
            rows=db.execute("SELECT id,result FROM jobs WHERE state='running'").fetchall()
        for row in rows:
            try:
                events=json.loads(row["result"])["checkpoints"]
                if events != STAGES[:len(events)]: events=[]
            except (ValueError,KeyError,TypeError):
                events=[]
            self.finish(row["id"],"unknown",{"error":"UnknownOutcomeDoNotReplay","checkpoints":events+["unknown"]})

    def record(self,i,events):
        with self.connect() as db:
            if db.execute("UPDATE jobs SET result=?,updated=? WHERE id=? AND state='running'",
                          (json.dumps({"checkpoints":events}),utc(),i)).rowcount!=1:
                raise RuntimeError("Checkpoint")
    def finish(self,i,state,result):
        if state not in ("completed","denied","unknown","failed_pre_input"):raise ValueError("State")
        raw=canonical(result)
        if len(raw)>40000:
            raw=canonical({"error":"ResultBudgetExceededInspectLocally"});state="unknown"
        with self.connect() as d:
            if d.execute("UPDATE jobs SET state=?,result=?,updated=? WHERE id=? AND state='running'",(state,raw.decode(),utc(),i)).rowcount!=1:raise RuntimeError("Finish")
    def run_one(self,helper):
        return queue.drain(self,helper,1)
    def process(self,v,helper):
        events=["claimed"]
        trace=[]
        diag={}
        def checkpoint(stage):
            if STAGES[len(events)] != stage:
                raise ValueError("Checkpoint order")
            events.append(stage)
            self.record(v["id"],events)
        started=False
        try:
            a=json.loads(v["args"]);op=v["operation"]
            if validate_request(op,a)!=v["digest"]:raise ValueError("Digest")
            payload={"operation":op,**a,"ticket":queue.context(self,v["id"])}
            if helper is dispatch:
                result=dispatch(payload,checkpoint,diag,trace)
            else:
                started=True
                result=helper(payload)
            if not isinstance(result,dict):raise ValueError("Result")
            state="unknown" if "error" in result or result.get("ok") is False else "completed"
            if result.get("denied") and "input_dispatched" not in events:state="denied"
        except Exception as exc:
            tb=exc.__traceback__
            while tb:
                if tb.tb_frame.f_code.co_filename==__file__:
                    trace.append([SCRIPT.name,tb.tb_lineno])
                tb=tb.tb_next
            uncertain=started or diag.get("launched") and not diag.get("reported")
            state="unknown" if uncertain or "input_dispatched" in events else "failed_pre_input"
            if not diag.get("launched"):
                diag["category"]="permission_policy" if isinstance(exc,PermissionError) else "invocation"
                diag["exception"]=type(exc).__name__ if type(exc) in (PermissionError,FileNotFoundError,
                    RuntimeError,ValueError,TimeoutError,OSError,ImportError,ModuleNotFoundError) else "Other"
            diag.setdefault("category","unclassified")
            result={"error":"DesktopHelperFailure"}
        result=dict(result,checkpoints=events+[state])
        if diag:result["diagnostic"]=diag
        if len(canonical(result))>40000:
            state="unknown"
            result=dict(error="ResultBudgetExceededInspectLocally",diagnostic=diag,checkpoints=events+[state])
        if helper is dispatch:
            try:
                log_event(v["id"],state,diag,trace)
            except Exception:
                result["log_unavailable"]=True
        self.finish(v["id"],state,result)

    def capture_read(self,i,name,offset):
        import base64
        v=self.status(i)
        if v.get("state")!="completed" or v.get("operation")!="execute" or not isinstance(v.get("result"),dict):raise ValueError("No completed desktop receipt")
        names={x.get("name") for x in v["result"].get("results",[]) if isinstance(x,dict) and x.get("action")=="capture"}
        if name not in names or not re.fullmatch(r"ui-[0-9a-f]{32}\.png",name):raise ValueError("Capture not owned by job")
        p=c.safe(ROOT/"Checkpoints"/name,True,True);size=p.stat().st_size
        if type(offset)!=int or not 0<=offset<=size<=4*1024*1024:raise ValueError("Capture bounds")
        with p.open("rb") as f:f.seek(offset);b=f.read(24576)
        return {"name":name,"offset":offset,"size":size,"next_offset":offset+len(b),"eof":offset+len(b)==size,"chunk_sha256":hashlib.sha256(b).hexdigest(),"data":base64.b64encode(b).decode()}
def validate(op,a):
    if op not in FIELDS or not isinstance(a,dict) or set(a)!=set(FIELDS[op]):raise ValueError("Desktop tool fields")
    c.ident(a["job_id"])
    if op=="desktop_job_submit":validate_request(a["operation"],a["args"])
    if op=="desktop_capture_read":
        if not isinstance(a["name"],str) or not re.fullmatch(r"ui-[0-9a-f]{32}\.png",a["name"]) or type(a["offset"])!=int or not 0<=a["offset"]<=4*1024*1024:raise ValueError("Capture")
PIN=ROOT/"Logs/desktop-owner-v1.json"
def checked_task():
    return queue.checked_task(TASK,PY,ROOT,SCRIPT,PIN)
def kick(i,d):
    return queue.signal(d,i,checked_task)
def execute(op,a):
    validate(op,a)
    from reservation_bridge import require_user
    require_user();d=Ledger();i=a["job_id"]
    if op=="desktop_job_submit":return d.submit(i,a["operation"],a["args"])
    if op=="desktop_job_status":return d.status(i)
    if op=="desktop_job_cancel":return d.cancel(i)
    if op=="desktop_job_kick":return kick(i,d)
    if op=="desktop_capture_read":return d.capture_read(i,a["name"],a["offset"])
    raise ValueError("Operation")
STAGES=["claimed","helper_started","pre_input_validated","input_dispatched","post_input_verified"]


def log_event(job,state,diag,trace):
    # OwnerPolicy applies a protected Windows DACL (owner and SYSTEM only).
    path=policy.private_dir().with_name("desktop-"+hashlib.sha256(job.encode()).hexdigest()+".json")
    with path.open("xb") as stream:
        stream.write(canonical(dict(time=utc(),state=state,diagnostic=diag,frames=trace[:16])))


# Only one-to-one reason codes from approved_desktop.report. "identity"
# covers several different exceptions, so it cannot provide an exact message.
SAFE_MESSAGES={
    "foreground":"Target lost foreground",
    "unavailable":"Target unavailable",
    "invalid_hwnd":"Invalid window handle",
    "hidden":"Target hidden",
    "minimized":"Target minimized",
    "restore_changed":"Restore state changed",
    "obstructed":"Point obstructed or belongs to another window",
    "coordinates":"Point outside window",
    "screen":"Point outside primary screen",
    "excluded":"Approval UI excluded",
    "policy_changed":"Policy changed during batch",
    "interactive":"Interactive user session required",
    "elevated":"Elevated desktop execution is prohibited",
}

def decode_error(data,diag,trace):
    try:
        lines=[line[7:] for line in data.splitlines() if line.startswith(b"@error ")]
        if len(lines)!=1:return
        category,reason,kind,frames=json.loads(lines[0])
        if category not in ("helper","validation","uia","permission_policy","dependency"):return
        if reason not in (None,"identity") and reason not in SAFE_MESSAGES:return
        if kind not in ("RuntimeError","CuaDriverError","ValueError","PermissionError","ImportError","ModuleNotFoundError",
                        "COMError","ElementNotFoundError","TimeoutError","OSError","AttributeError",
                        "TypeError","KeyError","AccessDenied","NoSuchProcess","FailSafeException"):
            kind="Other"
        if not isinstance(frames,list) or not 1<=len(frames)<=8:return
        for file,line in frames:
            if file not in ("approved_desktop.py","desktop_actions.py","owner_policy.py","cua_desktop_adapter.py") or type(line)!=int or not 0<line<100000:return
        trace.extend(frames)
        diag.update(category=category,reason=reason,stderr=kind,reported=True)
        if reason in SAFE_MESSAGES:
            diag["message"]=SAFE_MESSAGES[reason]
    except (TypeError,ValueError,RecursionError):
        return


def run_helper(command,payload,env,checkpoint,diag,trace,timeout=150):
    import subprocess,threading
    raw=canonical(payload)+b"\n"
    diag.update(exit_code=None,launched=False)
    proc=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                          env=env,creationflags=subprocess.CREATE_NO_WINDOW)
    diag["launched"]=True
    stderr=bytearray()
    def drain():
        while chunk:=proc.stderr.read1(4096):
            stderr.extend(chunk[:8193-len(stderr)])
    reader=threading.Thread(target=drain,daemon=True)
    def expire():
        diag["timeout"]=True
        proc.kill()
    timer=threading.Timer(timeout,expire)
    count=0
    seen=[]
    with proc:
        reader.start()
        timer.start()
        try:
            while True:
                line=proc.stdout.readline(65537-count)
                count+=len(line)
                if count>65536:
                    diag["stdout_truncated"]=True
                    raise ValueError("Output budget")
                if not line.startswith(b"@"):break
                stage=line.strip()[1:].decode("ascii")
                if stage!=STAGES[len(seen)+1]:raise ValueError("Protocol")
                checkpoint(stage)
                seen.append(stage)
                proc.stdin.write(b"ok\n"+(raw if stage=="helper_started" else b""))
                proc.stdin.flush()
            if proc.stdout.read(1):raise ValueError("Extra output")
            proc.wait()
        finally:
            if proc.poll() is None:proc.kill()
            diag.update(exit_code=proc.wait(),stdout_bytes=count)
            timer.cancel()
            reader.join(2)
            diag.update(stderr_bytes=min(len(stderr),8192),stderr_truncated=len(stderr)>8192)
            if proc.returncode and not reader.is_alive() and not diag.get("timeout") and len(stderr)<=8192:
                decode_error(stderr,diag,trace)
    if proc.returncode or diag.get("timeout") or not seen:
        raise RuntimeError("Helper exit")
    value=json.loads(line)
    if not isinstance(value,dict):raise ValueError("Receipt")
    if value=={"denied":True,"executed":False} and len(seen)==1:return value
    def valid_target(t):
        fields={"exe","title","hwnd","pid","created"}
        if payload["operation"]=="find":
            fields.add("minimized")
            if not isinstance(t,dict) or type(t.get("minimized")) is not bool:return False
        return (isinstance(t,dict) and set(t)==fields
                and t["exe"].casefold()==payload["exe"].casefold() and t["title"]==payload["title"]
                and type(t["pid"]) is int and type(t["hwnd"]) is int
                and type(t["created"]) in (int,float) and math.isfinite(t["created"]))
    if payload["operation"]=="find":
        if (set(value)!={"targets"} or not isinstance(value["targets"],list) or len(seen)!=1
                or len(value["targets"])>10 or not all(map(valid_target,value["targets"]))):
            raise ValueError("Discovery receipt")
    else:
        steps=payload["steps"]
        restored=value.get("restored") is True
        writes=restored or any(s["action"] not in ("observe","capture") for s in steps)
        fields={"target","results","restored"} if restored else {"target","results"}
        if (len(seen)!=(4 if writes else 1) or set(value)!=fields
                or not valid_target(value["target"]) or not isinstance(value["results"],list)
                or tuple(value["target"][k] for k in ("hwnd","pid","created")) !=
                   tuple(payload[k] for k in ("hwnd","expected_pid","expected_created"))
                or len(value["results"])!=len(steps)):
            raise ValueError("Execution receipt")
        for step,item in zip(steps,value["results"]):
            if item["action"]!=step["action"] or (step["action"] not in ("observe","capture")
                    and (set(item)!={"action","ok"} or item.get("ok") is not True)):
                raise ValueError("Step receipt")
    return value


def dispatch(payload,checkpoint,diag,trace):
    import coordination,local_tasks,workflow
    python=Path.home()/"AppData/Local/BRAIN-MCP/toolkit/python/Scripts/python.exe"
    with coordination.reserved(["desktop","heavy-work"],"desktop"),local_tasks.worker_lock():
        if not workflow.resources()["test_resources_ok"]:raise RuntimeError("Resource floor")
        checked_task()
        return run_helper([str(python),str(SCRIPT.with_name("approved_desktop.py"))],
                          payload,workflow.env(),checkpoint,diag,trace)


def worker():
    checked_task()
    queue.drain(Ledger(),dispatch)
if __name__=="__main__":
    if sys.argv[1:]:raise SystemExit(2)
    worker()

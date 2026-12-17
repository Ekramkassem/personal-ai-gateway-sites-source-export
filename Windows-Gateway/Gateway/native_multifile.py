"""Durable multi-file coding proposals on isolated Git worktrees.

Uses verified read-only Codex provider policy. No model shell, uncontrolled
code execution, writes outside the lane, or automatic production deployment.
"""
import hashlib,json,sqlite3,uuid,time
from pathlib import Path
from contextlib import contextmanager
import parallel_workspace as w
import code_collaboration as c
import native_console as n
import native_turn as nt
import native_code_proposal as cp
import reliable_execution as r
ROOT=c.ROOT
BASE=ROOT/"Logs/NativeMultifile"
MAX_INPUT=128*1024
MAX_OUTPUT=180000
def sha(b):return hashlib.sha256(b).hexdigest()
def unique(pairs):
    out={}
    for k,v in pairs:
        if k in out:raise ValueError("Duplicate JSON key")
        out[k]=v
    return out
def prompt(i,task,base,sources):
    c.ident(i);w.oid(base)
    if not isinstance(task,str) or not task.strip() or len(task)>6000 or "\0" in task:raise ValueError("Task budget")
    if not isinstance(sources,dict) or not 1<=len(sources)<=w.MAX_FILES:raise ValueError("File count")
    for name,v in sources.items():
        w.allowed(name)
        if not isinstance(v,dict) or set(v)!={"base_sha256","source"} or not isinstance(v["source"],str) or "\0" in v["source"] or sha(v["source"].encode("utf-8"))!=c.digest(v["base_sha256"]):raise ValueError("Source identity")
    data=json.dumps(sources,ensure_ascii=False,separators=(",",":"))
    if len(data.encode("utf-8"))>MAX_INPUT:raise ValueError("Source budget")
    return ("Gateway isolated multi-file code proposal. Request identity: "+i+"\nBase commit: "+base+
            "\nUse only the supplied source. Do not call tools, commands, network or other files. Return exactly one JSON object with keys base and replacements. base must equal the base commit. replacements maps each changed existing relative path to an object with base_sha256 and source (complete replacement text). Include all relevant code and test file changes. Do not add files, delete files, execute or deploy. No markdown.\nTask: "+task+"\nFiles JSON:\n"+data)
def decode(answer,base,files):
    if not isinstance(answer,str) or len(answer)>MAX_OUTPUT:raise ValueError("Answer budget")
    d=json.loads(answer,object_pairs_hook=unique)
    if not isinstance(d,dict) or set(d)!={"base","replacements"} or d["base"]!=base or not isinstance(d["replacements"],dict) or not 1<=len(d["replacements"])<=len(files):raise ValueError("Proposal identity")
    out={};total=0
    for name,v in d["replacements"].items():
        if name not in files or not isinstance(v,dict) or set(v)!={"base_sha256","source"} or v["base_sha256"]!=files[name] or not isinstance(v["source"],str) or "\0" in v["source"]:raise ValueError("Replacement identity")
        w.allowed(name);raw=v["source"].encode("utf-8");total+=len(raw)
        if len(raw)>w.MAX_FILE or total>w.MAX_TOTAL:raise ValueError("Replacement budget")
        if name.lower().endswith(".py"):compile(raw,name,"exec",dont_inherit=True)
        out[name]=(files[name],raw)
    return out
class Jobs:
    def __init__(self,base=BASE,ws=None):
        self.base=c.safe(base);self.base.mkdir(exist_ok=True);self.db=c.safe(self.base/"jobs.sqlite3")
        self.ws=ws if ws is not None else w.Workspaces()
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,project TEXT,lane TEXT,base TEXT,task TEXT,model TEXT,effort TEXT,files TEXT,prompt TEXT,digest TEXT,state TEXT,thread TEXT,turn TEXT,replacements TEXT,error TEXT,updated TEXT)""")
    @contextmanager
    def connect(self):
        c.safe(self.db);db=sqlite3.connect(self.db,timeout=2);db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:yield db
        finally:db.close()
    def get(self,i):
        c.ident(i)
        with self.connect() as db:v=db.execute("SELECT * FROM jobs WHERE id=?",(i,)).fetchone()
        return dict(v) if v else None
    def status(self,i):
        v=self.get(i)
        if not v:return None
        return {k:v[k] for k in ("id","project","lane","base","model","effort","state","thread","turn","error","updated")}|{"replacements":json.loads(v["replacements"]) if v["replacements"] else None}
    def prepare(self,i,project,lane,base,task,model="gpt-6.3-astra",effort="medium"):
        c.ident(i);c.ident(project);c.ident(lane);w.oid(base)
        if model not in n.MODELS or effort not in n.MODELS[model]:raise ValueError("Unverified model")
        def same(v):return all(v[k]==value for k,value in (("project",project),("lane",lane),("base",base),("task",task),("model",model),("effort",effort)))
        v=self.get(i)
        if v:
            if not same(v):raise ValueError("Job identity conflict")
            return {**self.status(i),"duplicate":True}
        cwd=self.ws.lane(project,lane)
        with self.ws.lane_lock(project,lane):
            self.ws.clean(cwd)
            if self.ws.head(cwd)!=base:raise ValueError("Stale commit")
            files=self.ws.files(cwd);sources={}
            for name,h in files.items():
                raw=c.safe(cwd/w.allowed(name),True,True).read_bytes()
                if sha(raw)!=h:raise ValueError("Source changed")
                sources[name]={"base_sha256":h,"source":raw.decode("utf-8")}
            p=prompt(i,task,base,sources)
            self.ws.clean(cwd)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE");old=db.execute("SELECT * FROM jobs WHERE id=?",(i,)).fetchone()
            if old:
                if not same(old):raise ValueError("Job identity conflict")
                duplicate=True
            else:
                db.execute("INSERT INTO jobs(id,project,lane,base,task,model,effort,files,prompt,digest,state,updated) VALUES(?,?,?,?,?,?,?,?,?,?,'prepared',?)",(i,project,lane,base,task,model,effort,json.dumps(files,sort_keys=True),p,sha(p.encode("utf-8")),r.utc()));duplicate=False
        return {**self.status(i),"duplicate":duplicate}
    def move(self,i,old,new,**fields):
        if set(fields)-{"thread","turn","error","replacements"}:raise ValueError("Internal field")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE");d={"state":new,"updated":r.utc(),**fields}
            return db.execute("UPDATE jobs SET "+",".join(k+"=?" for k in d)+" WHERE id=? AND state=?",(*d.values(),i,old)).rowcount==1
    def record(self,i,t):
        v=self.get(i)
        if not v or v["state"] not in ("sending","uncertain") or sha(v["prompt"].encode())!=v["digest"]:return False
        e=cp.recover_exact(t,v["thread"],self.ws.lane(v["project"],v["lane"]),v["prompt"],v["turn"])
        if not e:return False
        if e["state"]!="completed":return self.move(i,v["state"],e["state"],turn=e["turn"],error="Provider terminal without complete proposal")
        try:changes=decode(e["answer"],v["base"],json.loads(v["files"]))
        except (ValueError,SyntaxError,UnicodeError):return self.move(i,v["state"],"rejected",turn=e["turn"],error="Proposal validation failed")
        out={}
        for name,(base,raw) in changes.items():
            h=sha(raw)
            for at in range(0,len(raw),c.CHUNK):self.ws.store.put(h,at,raw[at:at+c.CHUNK])
            self.ws.store.seal(h,len(raw));out[name]={"base_sha256":base,"new_sha256":h}
        return self.move(i,v["state"],"ready",turn=e["turn"],replacements=json.dumps(out,sort_keys=True),error=None)
    def apply(self,i,expected_replacements):
        v=self.get(i)
        if not v or v["state"]!="ready" or json.loads(v["replacements"])!=expected_replacements:raise ValueError("No matching reviewed proposal")
        # Claim before mutation. A crash here must not lead to a blind second apply.
        if not self.move(i,"ready","applying"):raise ValueError("Apply already claimed")
        try:out=self.ws.apply(v["project"],v["lane"],v["base"],expected_replacements)
        except Exception:
            self.move(i,"applying","apply_unknown",error="Inspect lane; never replay");raise
        self.move(i,"applying","applied" if out["state"] in ("committed","unchanged") else "conflict")
        return out
    def run(self,i):
        from reservation_bridge import require_user
        import codex_usage as local,workflow,reservation_lifecycle as life
        require_user();local.guard()
        if not n.live_gate():raise RuntimeError("Native live gate unavailable")
        v=self.get(i)
        if not v or v["state"]!="prepared":return self.status(i)
        cwd=self.ws.lane(v["project"],v["lane"])
        with self.ws.lane_lock(v["project"],v["lane"]):
            self.ws.clean(cwd)
            if self.ws.head(cwd)!=v["base"] or self.ws.files(cwd)!=json.loads(v["files"]):
                self.move(i,"prepared","conflict",error="Base changed");return self.status(i)
        res=life.begin(uuid.uuid4().hex,"native-multifile-"+i[:12],["heavy-work"],mode="local",persist_waiting=False)
        if not res.get("acquired"):return {**self.status(i),"deferred":"resource"}
        rpc=None;clean=True
        try:
            cmd={"id":i,"thread":"new","model":v["model"],"effort":v["effort"]}
            rpc=nt.advisory_transport(cmd);tid=cp.open_isolated(rpc,cmd,cwd)
            if not self.move(i,"prepared","sending",thread=tid):return self.status(i)
            terminal=False
            def observe(d):
                nonlocal terminal
                p=d.get("params",{})
                if d.get("method")=="turn/completed" and isinstance(p,dict) and p.get("threadId")==tid:terminal=True
            ack=rpc.request("turn/start",{"threadId":tid,"input":[{"type":"text","text":v["prompt"],"textElements":[]}],"model":v["model"],"effort":v["effort"],"approvalPolicy":"never","serviceTier":None,"sandboxPolicy":{"type":"readOnly","networkAccess":False}},seconds=30,events=observe)
            turn=ack.get("turn",{}).get("id")
            if n.uuid_id(turn) and not self.move(i,"sending","sending",turn=turn):raise RuntimeError("Turn binding lost")
            end=time.monotonic()+600
            while not terminal and time.monotonic()<end:observe(rpc.event(end))
            if not terminal:raise RuntimeError("Provider terminal unverified")
            if not self.record(i,rpc.request("thread/read",{"threadId":tid,"includeTurns":True},seconds=25).get("thread",{})):raise RuntimeError("Exact provider evidence unavailable")
        except Exception as e:
            if isinstance(e,nt.CleanupUncertain):clean=False
            self.move(i,"sending","uncertain",error="Provider outcome unknown; never replay")
        finally:
            if rpc:
                try:nt.close_checked(rpc)
                except nt.CleanupUncertain:clean=False
            if clean:life.complete(res["run_id"],res["reservation_id"],"completed" if (self.get(i) or {}).get("state")=="ready" else "failed",work_stopped=True)
        return {**self.status(i),"owned_job_clean":clean}
    def reconcile(self,i):
        from reservation_bridge import require_user
        import codex_usage as local,workflow,reservation_lifecycle as life
        require_user();local.guard()
        v=self.get(i)
        if not v or v["state"] not in ("sending","uncertain"):return self.status(i)
        if not n.live_gate():return {**self.status(i),"deferred":"unavailable"}
        res=life.begin(uuid.uuid4().hex,"multifile-reconcile-"+i[:12],["heavy-work"],mode="local",persist_waiting=False)
        if not res.get("acquired"):return {**self.status(i),"deferred":"resource"}
        rpc=None;clean=True;done=False
        try:
            rpc=nt.Transport();rpc.request("initialize",{"clientInfo":{"name":"gateway-multifile-reconcile","version":"1"}});rpc.send("initialized",notify=True)
            done=self.record(i,rpc.request("thread/read",{"threadId":v["thread"],"includeTurns":True},seconds=25).get("thread",{}))
        except Exception as e:
            if isinstance(e,nt.CleanupUncertain):clean=False
        finally:
            if rpc:
                try:nt.close_checked(rpc)
                except nt.CleanupUncertain:clean=False
            if clean:life.complete(res["run_id"],res["reservation_id"],"completed" if done else "failed",work_stopped=True)
        return {**self.status(i),"owned_job_clean":clean}

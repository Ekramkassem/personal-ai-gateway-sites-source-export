"""Durable, isolated native code proposal jobs. No automatic execution or merge.

Only explicit prepared jobs may be run. A lost acknowledgement is never replayed.
Provider terminal evidence must uniquely match the exact recorded prompt.
Results are sealed artifacts; application is an explicit staged CAS operation.
"""
import sqlite3,hashlib,uuid,json,time,threading
from pathlib import Path
from contextlib import contextmanager
import code_collaboration as coll
import native_code_proposal as cp
import native_console as n
import native_turn as nt
import reliable_execution as r
ROOT=coll.ROOT
BASE=ROOT/"Logs/NativeCodeJobs"
TERMINAL={"ready","rejected","failed","interrupted","applied","conflict"}
MAX_INLINE_RESULT_BYTES=46000
class Jobs:
    def __init__(self,base=BASE,store=None):
        self.base=coll.safe(base);self.base.mkdir(exist_ok=True)
        self.store=store or coll.Collaboration()
        self.db=coll.safe(self.base/"jobs.sqlite3")
        with self.connect() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS jobs(
              id TEXT PRIMARY KEY, workspace TEXT NOT NULL, path TEXT NOT NULL,
              base_sha TEXT NOT NULL, task TEXT NOT NULL, model TEXT NOT NULL,
              effort TEXT NOT NULL, prompt TEXT NOT NULL, prompt_sha TEXT NOT NULL,
              state TEXT NOT NULL, thread TEXT, turn TEXT, artifact TEXT,
              error TEXT, updated TEXT NOT NULL)""")
    @contextmanager
    def connect(self):
        coll.safe(self.db)
        c=sqlite3.connect(self.db,timeout=2);c.row_factory=sqlite3.Row
        try:
            c.execute("PRAGMA synchronous=FULL")
            with c:yield c
        finally:c.close()
    def get(self,i):
        coll.ident(i)
        with self.connect() as c:
            v=c.execute("SELECT * FROM jobs WHERE id=?",(i,)).fetchone()
            return dict(v) if v else None
    def status(self,i):
        v=self.get(i)
        if not v:return None
        out={k:v[k] for k in ("id","workspace","path","base_sha","model","effort","state","thread","turn","artifact","error","updated")}
        out["result_available"]=bool(v["state"] in ("ready","applied") and v["artifact"])
        return out
    def collect(self,i):
        """Return a verified sealed proposal with bounded inline delivery."""
        v=self.get(i)
        if not v:return None
        out={k:v[k] for k in ("id","workspace","path","base_sha","model","effort","state","thread","turn","artifact","error","updated")}
        if v["state"] not in ("ready","applied") or not v["artifact"]:
            return {**out,"result_available":False,"artifact_verified":False}
        artifact=v["artifact"]
        p=self.store.blob(artifact)
        size=p.stat().st_size
        if size>cp.MAX_SOURCE:raise ValueError("Sealed proposal exceeds source budget")
        raw=p.read_bytes()
        if len(raw)!=size or hashlib.sha256(raw).hexdigest()!=artifact:
            raise ValueError("Sealed proposal integrity mismatch")
        try:source=raw.decode("utf-8")
        except UnicodeDecodeError as exc:raise ValueError("Sealed proposal is not UTF-8") from exc
        result={**out,"result_available":True,"artifact_bytes":size,"artifact_sha256":artifact,"artifact_verified":True}
        candidate={**result,"artifact_source":source,"artifact_source_included":True}
        # Match the remote Gateway's 48 KB response budget, including its envelope.
        if len(r.canonical({"ok":True,"data":candidate}))<=MAX_INLINE_RESULT_BYTES:
            return candidate
        return {**result,"artifact_source_included":False,"artifact_read_required":True}
    def prepare(self,i,workspace,path,base_sha,task,model="gpt-6.3-astra",effort="medium"):
        coll.ident(i);coll.ident(workspace);coll.rel(path);coll.digest(base_sha)
        if model not in n.MODELS or effort not in n.MODELS[model]:raise ValueError("Unverified model/effort")
        if not isinstance(task,str) or not task.strip() or len(task)>3000:raise ValueError("Task budget")
        def same(v):return all(v[k]==value for k,value in (("workspace",workspace),("path",path),("base_sha",base_sha),("task",task),("model",model),("effort",effort)))
        old=self.get(i)
        if old:
            if not same(old):raise ValueError("Conflicting job identity")
            return {**self.status(i),"duplicate":True}
        snap=self.store.snapshot(workspace,path)
        if snap["sha256"]!=base_sha or snap["size"]>cp.MAX_SOURCE:raise ValueError("Source changed or exceeds proposal budget")
        raw=self.store.blob(base_sha).read_bytes()
        p=cp.prompt(i,task,path,base_sha,raw.decode("utf-8"))
        h=hashlib.sha256(p.encode("utf-8")).hexdigest()
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT * FROM jobs WHERE id=?",(i,)).fetchone()
            if old:
                if not same(old):raise ValueError("Conflicting job identity")
                duplicate=True
            else:
                c.execute("INSERT INTO jobs(id,workspace,path,base_sha,task,model,effort,prompt,prompt_sha,state,updated) VALUES(?,?,?,?,?,?,?,?,?,'prepared',?)",(i,workspace,path,base_sha,task,model,effort,p,h,r.utc()))
                duplicate=False
        return {**self.status(i),"duplicate":duplicate}
    def _move(self,i,expected,state,**fields):
        if set(fields)-{"thread","turn","artifact","error"}:raise ValueError("Internal transition fields")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            columns={"state":state,"updated":r.utc(),**fields}
            sql="UPDATE jobs SET "+",".join(k+"=?" for k in columns)+" WHERE id=? AND state=?"
            return c.execute(sql,(*columns.values(),i,expected)).rowcount==1
    def _claim(self,i,thread):
        if not n.uuid_id(thread) or thread in (n.ORIGINAL,n.FORK):raise ValueError("Invalid thread")
        return self._move(i,"prepared","sending",thread=thread)
    def _record(self,i,provider_thread):
        v=self.get(i)
        if not v or v["state"] not in ("sending","uncertain"):return False
        if hashlib.sha256(v["prompt"].encode("utf-8")).hexdigest()!=v["prompt_sha"]:return False
        cwd=self.store.work/v["workspace"]/"files"
        e=cp.recover_exact(provider_thread,v["thread"],cwd,v["prompt"],v["turn"])
        if not e:return False
        if e["state"]!="completed":
            return self._move(i,v["state"],e["state"],turn=e["turn"],error="Provider terminal without completed proposal")
        try:raw=cp.decode_proposal(e["answer"],v["path"],v["base_sha"])
        except (ValueError,SyntaxError,UnicodeError):
            return self._move(i,v["state"],"rejected",turn=e["turn"],error="Proposal validation failed")
        h=hashlib.sha256(raw).hexdigest()
        for at in range(0,len(raw),coll.CHUNK):self.store.put(h,at,raw[at:at+coll.CHUNK])
        self.store.seal(h,len(raw))
        return self._move(i,v["state"],"ready",turn=e["turn"],artifact=h,error=None)
    def apply(self,i,artifact):
        coll.digest(artifact);v=self.get(i)
        if not v or v["artifact"]!=artifact or v["state"] not in ("ready","applied","conflict"):raise ValueError("No verified proposal")
        if v["state"]=="applied":
            current=self.store.snapshot(v["workspace"],v["path"])["sha256"]
            return {"state":"already_present" if current==artifact else "conflict","sha256":current,"job":i}
        out=self.store.apply(v["workspace"],v["path"],v["base_sha"],artifact)
        state="conflict" if out["state"]=="conflict" else "applied"
        if v["state"] in ("ready","conflict"):
            self._move(i,v["state"],state)
        return {**out,"job":i}
    def run(self,i,seconds=600):
        """Explicit one-shot provider execution under limited user; never auto-replay."""
        from reservation_bridge import require_user
        import codex_usage as local,workflow,reservation_lifecycle as life
        require_user();local.guard()
        if not n.live_gate():raise RuntimeError("Native advisory proof unavailable")
        v=self.get(i)
        if not v or v["state"]!="prepared":return self.status(i)
        if self.store.snapshot(v["workspace"],v["path"])["sha256"]!=v["base_sha"]:
            self._move(i,"prepared","conflict",error="Base changed before provider dispatch");return self.status(i)
        res=life.begin(uuid.uuid4().hex,"native-code-job-"+i[:12],["heavy-work"],mode="local",persist_waiting=False)
        if not res.get("acquired"):return {**self.status(i),"deferred":"resource"}
        rpc=None;clean=True
        try:
            cmd={"id":i,"thread":"new","model":v["model"],"effort":v["effort"]}
            rpc=nt.advisory_transport(cmd);tid=cp.open_isolated(rpc,cmd,self.store.work/v["workspace"]/"files")
            if not self._claim(i,tid):return self.status(i)
            # Before turn/start, exact prompt and thread are already durable.
            terminal=False
            def observe(d):
                nonlocal terminal
                p=d.get("params",{})
                if d.get("method")=="turn/completed" and isinstance(p,dict) and p.get("threadId")==tid:terminal=True
            ack=rpc.request("turn/start",{"threadId":tid,"input":[{"type":"text","text":v["prompt"],"textElements":[]}],"model":v["model"],"effort":v["effort"],"approvalPolicy":"never","serviceTier":None,"sandboxPolicy":{"type":"readOnly","networkAccess":False}},seconds=30,events=observe)
            turn=ack.get("turn",{}).get("id")
            if n.uuid_id(turn):
                if not self._move(i,"sending","sending",turn=turn):raise RuntimeError("Lost job ownership")
            end=time.monotonic()+min(max(1,seconds),600)
            while not terminal and time.monotonic()<end:observe(rpc.event(end))
            if not terminal:raise RuntimeError("Provider terminal not observed")
            t=rpc.request("thread/read",{"threadId":tid,"includeTurns":True},seconds=25).get("thread",{})
            if not self._record(i,t):raise RuntimeError("Exact provider evidence not verified")
        except Exception as e:
            if isinstance(e,nt.CleanupUncertain):clean=False
            self._move(i,"sending","uncertain",error="Provider outcome unverified; never replay")
        finally:
            if rpc:
                try:nt.close_checked(rpc)
                except nt.CleanupUncertain:clean=False
            if clean:life.complete(res["run_id"],res["reservation_id"],"completed" if (self.get(i) or {}).get("state")=="ready" else "failed",work_stopped=True)
        return {**self.status(i),"owned_job_clean":clean}
    def reconcile(self,i):
        """Read only, never sends a turn. Only the same exact persisted input may resolve it."""
        from reservation_bridge import require_user
        import codex_usage as local,workflow,reservation_lifecycle as life
        require_user();local.guard()
        v=self.get(i)
        if not v or v["state"] not in ("sending","uncertain"):return self.status(i)
        if not n.live_gate():return {**self.status(i),"deferred":"unavailable"}
        res=life.begin(uuid.uuid4().hex,"native-code-reconcile-"+i[:12],["heavy-work"],mode="local",persist_waiting=False)
        if not res.get("acquired"):return {**self.status(i),"deferred":"resource"}
        rpc=None;clean=True;done=False
        try:
            rpc=nt.Transport()
            rpc.request("initialize",{"clientInfo":{"name":"gateway-code-reconcile","version":"1"}});rpc.send("initialized",notify=True)
            t=rpc.request("thread/read",{"threadId":v["thread"],"includeTurns":True},seconds=25).get("thread",{})
            done=self._record(i,t)
        except Exception as e:
            if isinstance(e,nt.CleanupUncertain):clean=False
        finally:
            if rpc:
                try:nt.close_checked(rpc)
                except nt.CleanupUncertain:clean=False
            if clean:life.complete(res["run_id"],res["reservation_id"],"completed" if done else "failed",work_stopped=True)
        return {**self.status(i),"owned_job_clean":clean}

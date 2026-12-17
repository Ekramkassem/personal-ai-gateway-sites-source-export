"""Bounded simultaneous read-only native turns over one owned app-server.

Explicit two-job batch, durable claims, exact provider reconciliation; no automatic
retry, no shell, no writes outside reviewed isolated proposal application.
"""
import time,uuid,hashlib,json,sqlite3
from contextlib import contextmanager
import native_multifile as m
import native_turn as nt
import native_console as n
import native_code_proposal as cp
import code_collaboration as c
import reliable_execution as r
ROOT=c.ROOT
BASE=ROOT/"Logs/NativeParallelBatch"
class Batch:
    def __init__(self,base=BASE,jobs=None):
        self.base=c.safe(base);self.base.mkdir(exist_ok=True);self.db=c.safe(self.base/"batch.sqlite3")
        self.jobs=jobs if jobs is not None else m.Jobs()
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, jobs TEXT NOT NULL, state TEXT NOT NULL, starts INTEGER NOT NULL DEFAULT 0, result TEXT, updated TEXT NOT NULL)")
    @contextmanager
    def connect(self):
        c.safe(self.db);db=sqlite3.connect(self.db,timeout=2);db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:yield db
        finally:db.close()
    def status(self,i):
        c.ident(i)
        with self.connect() as db:v=db.execute("SELECT * FROM batches WHERE id=?",(i,)).fetchone()
        if not v:return None
        d=dict(v);d["jobs"]=json.loads(d["jobs"]);d["result"]=json.loads(d["result"]) if d["result"] else None
        return d
    def submit(self,i,jobs):
        c.ident(i)
        if not isinstance(jobs,list) or len(jobs)!=2 or len(set(jobs))!=2:raise ValueError("Exactly two distinct jobs required")
        for j in jobs:c.ident(j)
        encoded=json.dumps(jobs,separators=(",",":"))
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old=db.execute("SELECT * FROM batches WHERE id=?",(i,)).fetchone()
            if old:
                if old["jobs"]!=encoded:raise ValueError("Batch ID conflict")
                duplicate=True
            else:
                rows=[self.jobs.get(j) for j in jobs]
                if any(not v or v["state"]!="prepared" for v in rows):raise ValueError("Jobs must be prepared")
                if len({(v["project"],v["lane"]) for v in rows})!=2:raise ValueError("Distinct lanes required")
                if db.execute("SELECT 1 FROM batches WHERE state IN ('accepted','running')").fetchone():raise ValueError("One active batch")
                db.execute("INSERT INTO batches VALUES(?,?,'accepted',0,NULL,?)",(i,encoded,r.utc()));duplicate=False
        return {**self.status(i),"duplicate":duplicate}
    def finish(self,i,state,result):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("UPDATE batches SET state=?,result=?,updated=? WHERE id=? AND state='running'",(state,r.canonical(result).decode(),r.utc(),i)).rowcount!=1:raise RuntimeError("Batch receipt lost")
        return self.status(i)
    def cancel(self,i):
        c.ident(i)
        with self.connect() as db:db.execute("UPDATE batches SET state='cancelled',updated=? WHERE id=? AND state='accepted' AND starts=0",(r.utc(),i))
        return self.status(i)
    def once(self):
        from reservation_bridge import require_user
        import codex_usage as local,workflow,reservation_lifecycle as life
        require_user();local.guard()
        with r.exclusive(self.base/"worker.lock",self.base):
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE batches SET state='unknown',result=?,updated=? WHERE state='running'",(json.dumps({"error":"Prior worker stopped; reconcile each existing turn, never replay"}),r.utc()))
                old=db.execute("SELECT id FROM batches WHERE state='accepted' ORDER BY updated LIMIT 1").fetchone()
                if not old:return {"state":"idle"}
                i=old["id"]
                if db.execute("UPDATE batches SET state='running',starts=1,updated=? WHERE id=? AND state='accepted'",(r.utc(),i)).rowcount!=1:raise RuntimeError("Batch claim lost")
            v=self.status(i);rows=[self.jobs.get(j) for j in v["jobs"]]
            if not n.live_gate():return self.finish(i,"deferred",{"reason":"gate"})
            if any(not x or x["state"]!="prepared" for x in rows):return self.finish(i,"failed",{"reason":"job_not_prepared"})
            res=life.begin(uuid.uuid4().hex,"native-parallel-"+i[:12],["heavy-work"],mode="local",persist_waiting=False)
            if not res.get("acquired"):return self.finish(i,"deferred",{"reason":"resource"})
            rpc=None;clean=True;sent={};started=set();terminal={};acks={};state="unknown";result={"overlap":False,"provider_starts":0}
            try:
                for row in rows:
                    cwd=self.jobs.ws.lane(row["project"],row["lane"])
                    with self.jobs.ws.lane_lock(row["project"],row["lane"]):
                        self.jobs.ws.clean(cwd)
                        if self.jobs.ws.head(cwd)!=row["base"] or self.jobs.ws.files(cwd)!=json.loads(row["files"]):raise ValueError("Stale lane")
                cmds=[{"id":row["id"],"thread":"new","model":row["model"],"effort":row["effort"]} for row in rows]
                rpc=nt.advisory_transport(cmds[0]);catalog=nt.catalog(rpc.request("model/list",{"limit":100,"includeHidden":False}))
                if any(cmd["effort"] not in catalog.get(cmd["model"],set()) for cmd in cmds):raise ValueError("Model unavailable")
                threads=[cp.open_isolated(rpc,cmd,self.jobs.ws.lane(row["project"],row["lane"])) for cmd,row in zip(cmds,rows)]
                if len(set(threads))!=2:raise ValueError("Thread collision")
                for row,tid in zip(rows,threads):
                    if not self.jobs.move(row["id"],"prepared","sending",thread=tid):raise RuntimeError("Job claim lost")
                # Send both requests before consuming responses. Stable prompt and
                # thread identities are durable before either provider admission.
                deadline=time.monotonic()+30
                for row,tid in zip(rows,threads):
                    rid=rpc.send("turn/start",{"threadId":tid,"input":[{"type":"text","text":row["prompt"],"textElements":[]}],"model":row["model"],"effort":row["effort"],"approvalPolicy":"never","serviceTier":None,"sandboxPolicy":{"type":"readOnly","networkAccess":False}},deadline=deadline)
                    sent[rid]=(row,tid);result["provider_starts"]+=1
                end=time.monotonic()+180
                while time.monotonic()<end and (len(terminal)<2 or len(acks)<2):
                    d=rpc.event(end);rid=d.get("id")
                    if rid in sent:
                        if "error" in d:raise nt.refusal("turn/start",d["error"])
                        row,tid=sent[rid];turn=d.get("result",{}).get("turn",{}).get("id")
                        if not n.uuid_id(turn) or not self.jobs.move(row["id"],"sending","sending",turn=turn):raise RuntimeError("Invalid acknowledgment")
                        acks[tid]=turn
                    if len(acks)<2 and time.monotonic()>deadline:raise RuntimeError("Acknowledgment deadline")
                    p=d.get("params",{})
                    if not isinstance(p,dict) or p.get("threadId") not in threads:continue
                    tid=p["threadId"];method=d.get("method");turn=p.get("turn",{})
                    if method=="turn/started" and isinstance(turn,dict) and n.uuid_id(turn.get("id")):
                        if tid not in terminal:started.add(tid)
                        if len(started-terminal.keys())==2:result["overlap"]=True
                    if method=="turn/completed" and isinstance(turn,dict) and n.uuid_id(turn.get("id")) and turn.get("status") in ("completed","failed","interrupted"):terminal[tid]=turn["id"]
                    if len(acks)<2 and time.monotonic()>deadline:raise RuntimeError("Acknowledgment deadline")
                if len(terminal)!=2 or len(acks)!=2 or terminal!=acks:raise RuntimeError("Terminal identity unverified")
                for row,tid in zip(rows,threads):
                    if not self.jobs.record(row["id"],rpc.request("thread/read",{"threadId":tid,"includeTurns":True},seconds=25).get("thread",{})):raise RuntimeError("Provider result unverified")
                state="completed" if all(self.jobs.status(row["id"])["state"]=="ready" for row in rows) else "failed"
            except Exception as e:
                if isinstance(e,nt.CleanupUncertain):clean=False
                result["error_type"]=type(e).__name__
                for row in rows:self.jobs.move(row["id"],"sending","uncertain",error="Batch outcome unknown; reconcile, never replay")
            finally:
                if rpc:
                    try:nt.close_checked(rpc)
                    except nt.CleanupUncertain:clean=False
                if clean:life.complete(res["run_id"],res["reservation_id"],"completed" if state=="completed" else "failed",work_stopped=True)
            result.update(owned_job_clean=clean,job_states={j:self.jobs.status(j)["state"] for j in v["jobs"]})
            return self.finish(i,state if clean else "unknown",result)
if __name__=="__main__":
    import sys
    if len(sys.argv)!=1:raise SystemExit(2)
    Batch().once()

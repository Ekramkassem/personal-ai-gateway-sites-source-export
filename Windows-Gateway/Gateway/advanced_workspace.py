"""Durable managed execution for scoped tests and reviewed Git promotion.

Short admission/status calls; bounded fixed limited-user worker processes.
Unknown outcomes are never replayed. Direct MCP tools remain available.
"""
import os,sys,sqlite3,json,hashlib,uuid,time,subprocess
from pathlib import Path
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import reliable_execution as r
import code_collaboration as c
import parallel_workspace as w
ROOT=c.ROOT
BASE=ROOT/"Logs/AdvancedWorkspace"
MAX_REQUEST=98304
MAX_RESULT=65536
OPS={
 "test_run":("test","run",("project_id","lane_id","base","profile","cases")),
 "review_inspect":("review","inspect",("paths",)),
 "review_promote":("review","promote",("promotion_id","base","source_project","source_head","replacements","review_digest","test_job_id")),
}

def canonical(v,limit):
    raw=r.canonical(v)
    if len(raw)>limit:raise ValueError("Payload budget")
    return raw
def validate(operation,args):
    if operation not in OPS or not isinstance(args,dict) or set(args)!=set(OPS[operation][2]):raise ValueError("Operation schema mismatch")
    return hashlib.sha256(canonical({"operation":operation,"args":args},MAX_REQUEST)).hexdigest()
class Ledger:
    def __init__(self,base=BASE):
        self.base=c.safe(base);self.base.mkdir(exist_ok=True)
        self.receipts=c.safe(self.base/"receipts");self.receipts.mkdir(exist_ok=True)
        self.db=c.safe(self.base/"ledger.sqlite3")
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY,operation TEXT NOT NULL,args TEXT NOT NULL,digest TEXT NOT NULL,
                state TEXT NOT NULL,starts INTEGER NOT NULL DEFAULT 0,result TEXT,
                accepted TEXT NOT NULL,updated TEXT NOT NULL)""")
    @contextmanager
    def connect(self):
        c.safe(self.db)
        db=sqlite3.connect(self.db,timeout=2);db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:yield db
        finally:db.close()
    def row(self,i):
        c.ident(i)
        with self.connect() as db:
            row=db.execute("SELECT * FROM jobs WHERE id=?",(i,)).fetchone()
        return dict(row) if row else None
    def status(self,i):
        v=self.row(i)
        if not v:return None
        return {k:v[k] for k in ("id","operation","digest","state","starts","accepted","updated")}|{"result":json.loads(v["result"]) if v["result"] else None,"automatic_replay":False}
    def submit(self,i,operation,args):
        c.ident(i);digest=validate(operation,args)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old=db.execute("SELECT digest FROM jobs WHERE id=?",(i,)).fetchone()
            if old:
                if old["digest"]!=digest:raise ValueError("Conflicting request identity")
                dup=True
            else:
                if db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('accepted','running')").fetchone()[0]>=32:raise ValueError("Queue full")
                now=r.utc()
                db.execute("INSERT INTO jobs(id,operation,args,digest,state,accepted,updated) VALUES(?,?,?,?,'accepted',?,?)",(i,operation,canonical(args,MAX_REQUEST).decode(),digest,now,now));dup=False
        return {**self.status(i),"duplicate":dup}
    def cancel(self,i):
        c.ident(i)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE jobs SET state='cancelled',updated=? WHERE id=? AND state='accepted' AND starts=0",(r.utc(),i))
        return self.status(i)
    def claim(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            v=db.execute("SELECT id FROM jobs WHERE state='accepted' ORDER BY accepted,id LIMIT 1").fetchone()
            if not v:return None
            i=v["id"]
            if db.execute("UPDATE jobs SET state='running',starts=1,updated=? WHERE id=? AND state='accepted' AND starts=0",(r.utc(),i)).rowcount!=1:raise RuntimeError("Claim lost")
        return self.row(i)
    def receipt(self,row):
        p=c.safe(self.receipts/(row["id"]+".json"))
        if not p.exists():return None
        with c.safe(p,True,True).open("rb") as f:raw=f.read(MAX_RESULT+1)
        if len(raw)>MAX_RESULT:raise ValueError("Receipt budget")
        v=json.loads(raw)
        if not isinstance(v,dict) or set(v)!={"id","digest","state","result"} or v["id"]!=row["id"] or v["digest"]!=row["digest"] or v["state"] not in ("completed","unknown"):raise ValueError("Receipt identity")
        return v
    def publish(self,row,state,result):
        if state not in ("completed","unknown"):raise ValueError("Receipt state")
        path=c.safe(self.receipts/(row["id"]+".json"))
        if path.exists():raise ValueError("Receipt exists")
        raw=canonical({"id":row["id"],"digest":row["digest"],"state":state,"result":result},MAX_RESULT)
        tmp=path.with_name(path.name+"-"+uuid.uuid4().hex+".tmp")
        try:
            with tmp.open("xb") as f:f.write(raw);c.sync(f)
            os.replace(tmp,path)
        finally:
            if tmp.exists():tmp.unlink()
    def finish(self,row,receipt=None):
        result=receipt["result"] if receipt else {"error":"Worker outcome unknown; inspect existing state, never replay"}
        state=receipt["state"] if receipt else "unknown"
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("UPDATE jobs SET state=?,result=?,updated=? WHERE id=? AND digest=? AND state='running'",(state,canonical(result,MAX_RESULT).decode(),r.utc(),row["id"],row["digest"])).rowcount!=1:raise RuntimeError("Receipt commit lost")
        return self.status(row["id"])
    def recover(self):
        # Only invoked with the worker lock, after prior worker exit.
        with self.connect() as db:rows=[dict(v) for v in db.execute("SELECT * FROM jobs WHERE state='running'")]
        for row in rows:
            try:receipt=self.receipt(row)
            except (ValueError,OSError):receipt=None
            self.finish(row,receipt)
        return len(rows)
def execute(operation,args):
    validate(operation,args)
    if operation=="test_run":
        from scoped_test_profiles import Tests
        return Tests().run(args["project_id"],args["lane_id"],args["base"],args["profile"],args["cases"])
    from reviewed_git_promotion import Promotion
    p=Promotion()
    if operation=="review_inspect":return p.inspect(args["paths"])
    if operation=="review_promote":
        # Require a successful exact commit-bound test receipt before promotion.
        d=Ledger();v=d.status(args["test_job_id"])
        t=v.get("result") if v and v["state"]=="completed" and v["operation"]=="test_run" else None
        if not isinstance(t,dict) or t.get("ok") is not True or t.get("lane") is not None or t.get("project")!=args["source_project"] or t.get("head")!=args["source_head"]:raise ValueError("Matching successful reviewed test required")
        changes=args["replacements"]
        if not isinstance(changes,dict) or any(t.get("files",{}).get(path)!=v.get("new_sha256") for path,v in changes.items() if isinstance(v,dict)):raise ValueError("Tested artifact mismatch")
        return p.promote(args["promotion_id"],args["base"],args["source_project"],args["source_head"],changes,args["review_digest"])
    raise ValueError("Unknown operation")

def child(i):
    from reservation_bridge import require_user
    require_user()
    # No operation before parent has assigned this child to the kill-on-close job.
    if sys.stdin.buffer.read(1)!=b"G":return 2
    d=Ledger();row=d.row(i)
    if not row or row["state"]!="running" or row["starts"]!=1:return 2
    args=json.loads(row["args"])
    if validate(row["operation"],args)!=row["digest"]:return 2
    try:
        result=execute(row["operation"],args)
        d.publish(row,"completed",result)
    except Exception as e:
        # May be after a mutation. Never infer failure is safe to retry.
        d.publish(row,"unknown",{"error_type":type(e).__name__})
    return 0
def guarded_process(argv,seconds):
    """Internal fixed-command watchdog; never expose argv through MCP."""
    import win32job,win32api,win32con
    job=win32job.CreateJobObject(None,"Local\\AIWorkspace-managed-"+uuid.uuid4().hex)
    p=None;assigned=False;clean=False;timed_out=False;deadline=time.monotonic()+seconds
    try:
        info=win32job.QueryInformationJobObject(job,win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"]=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE|win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS|win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
        info["BasicLimitInformation"]["ActiveProcessLimit"]=8;info["JobMemoryLimit"]=512*1024*1024
        win32job.SetInformationJobObject(job,win32job.JobObjectExtendedLimitInformation,info)
        p=subprocess.Popen(argv,cwd=ROOT,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
        h=win32api.OpenProcess(win32con.PROCESS_SET_QUOTA|win32con.PROCESS_TERMINATE,False,p.pid)
        try:win32job.AssignProcessToJobObject(job,h);assigned=True
        finally:win32api.CloseHandle(h)
        p.stdin.write(b"G");p.stdin.flush();p.stdin.close()
        p.wait(timeout=max(.1,deadline-time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out=True
    except Exception:
        pass
    finally:
        try:
            if assigned:
                win32job.TerminateJobObject(job,1)
                end=time.monotonic()+5
                while time.monotonic()<end:
                    active=win32job.QueryInformationJobObject(job,win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]
                    if active==0:break
                    time.sleep(.1)
                clean=active==0
            elif p is not None:
                p.kill();p.wait(timeout=5);clean=p.poll() is not None
            else:clean=True
            if p is not None:p.wait(timeout=3)
        except Exception:clean=False
        finally:win32api.CloseHandle(job)
    return {"clean":clean,"timed_out":timed_out,"exit":p.poll() if p is not None else None}
def bounded_child(row,seconds=75):
    py=Path(sys.executable).with_name("python.exe")
    return guarded_process([str(py),str(Path(__file__).resolve()),"--child",row["id"]],seconds)
def worker():
    from reservation_bridge import require_user
    require_user();d=Ledger()
    with r.exclusive(d.base/"worker.lock",d.base):
        d.recover()
        rows=[v for _ in range(2) if (v:=d.claim())]
        def run(row):
            result=bounded_child(row)
            # Retain an unknown outcome if owned-process cleanup is unverified.
            if not result["clean"]:return d.finish(row)
            try:v=d.receipt(row)
            except (ValueError,OSError):v=None
            return d.finish(row,v)
        with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(run,rows))
if __name__=="__main__":
    from reservation_bridge import require_user
    require_user()
    if len(sys.argv)==1:worker()
    elif len(sys.argv)==3 and sys.argv[1]=="--child":raise SystemExit(child(sys.argv[2]))
    else:raise SystemExit(2)

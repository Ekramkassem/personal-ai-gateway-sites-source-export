"""Bounded, explicit one-shot native code job dispatcher.

Admission and observation are cheap; the fixed limited-user worker performs
inference independently. A claimed dispatch is never replayed after a crash.
A deferred attempt can be explicitly resubmitted with a new dispatch ID only.
"""
import sqlite3,hashlib,json,uuid
from pathlib import Path
from contextlib import contextmanager
import code_collaboration as c
import native_code_jobs as jobs
import reliable_execution as r
ROOT=c.ROOT
BASE=ROOT/"Logs/NativeCodeDispatch"
TERMINAL={"completed","failed","deferred","unknown","cancelled"}
class Dispatch:
    def __init__(self,base=BASE,job_store=None):
        self.base=c.safe(base);self.base.mkdir(exist_ok=True)
        self.db=c.safe(self.base/"dispatch.sqlite3")
        self.jobs=job_store if job_store is not None else jobs.Jobs()
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS dispatch(
                id TEXT PRIMARY KEY, job TEXT NOT NULL, operation TEXT NOT NULL,
                digest TEXT NOT NULL,state TEXT NOT NULL,starts INTEGER NOT NULL DEFAULT 0,
                accepted TEXT NOT NULL,updated TEXT NOT NULL,result TEXT)""")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_open_job ON dispatch(job) WHERE state IN ('accepted','running')")
    @contextmanager
    def connect(self):
        c.safe(self.db);db=sqlite3.connect(self.db,timeout=2);db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:yield db
        finally:db.close()
    def status(self,i):
        c.ident(i)
        with self.connect() as db:
            row=db.execute("SELECT * FROM dispatch WHERE id=?",(i,)).fetchone()
        if row is None:return None
        if row["state"] in ("running","unknown"):
            # A read/status request may reconcile a dead worker, but never starts
            # or replays inference. If the worker still owns the lock, leave it alone.
            try:
                with r.exclusive(self.base/"worker.lock",self.base):
                    self.recover()
            except OSError:
                pass
            with self.connect() as db:
                row=db.execute("SELECT * FROM dispatch WHERE id=?",(i,)).fetchone()
            if row is None:return None
        d=dict(row);d["result"]=json.loads(d["result"]) if d["result"] else None
        if d["state"] in ("completed","unknown","running","failed"):
            try:
                collected=self.jobs.collect(d["job"])
                if collected and collected.get("result_available"):
                    d["job_result"]=collected
            except (OSError,ValueError,UnicodeError):
                d["job_result_error"]="artifact_integrity_or_read_failure"
        d["replay_allowed"]=False
        return d
    def submit(self,i,job,operation):
        c.ident(i);c.ident(job)
        if operation not in ("run","reconcile"):raise ValueError("Unsupported operation")
        digest=hashlib.sha256(r.canonical({"job":job,"operation":operation})).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old=db.execute("SELECT digest FROM dispatch WHERE id=?",(i,)).fetchone()
            if old:
                if old["digest"]!=digest:raise ValueError("Conflicting dispatch ID")
                duplicate=True
            else:
                v=self.jobs.status(job)
                if not v or (operation=="run" and v["state"]!="prepared") or (operation=="reconcile" and v["state"] not in ("sending","uncertain")):raise ValueError("Job not eligible")
                if db.execute("SELECT 1 FROM dispatch WHERE job=? AND state IN ('accepted','running')",(job,)).fetchone():raise ValueError("Job already has an active dispatch")
                if db.execute("SELECT 1 FROM dispatch WHERE job=? AND state='unknown' AND operation='run'",(job,)).fetchone() and operation=="run":raise ValueError("Prior dispatch unknown; explicit review required")
                if db.execute("SELECT COUNT(*) FROM dispatch WHERE state='accepted'").fetchone()[0]>=16:raise ValueError("Queue full")
                stamp=r.utc()
                db.execute("INSERT INTO dispatch(id,job,operation,digest,state,accepted,updated) VALUES(?,?,?,?,'accepted',?,?)",(i,job,operation,digest,stamp,stamp));duplicate=False
        return {**self.status(i),"duplicate":duplicate}
    def cancel(self,i):
        c.ident(i)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE dispatch SET state='cancelled',updated=?,result=? WHERE id=? AND state='accepted' AND starts=0",(r.utc(),json.dumps({"cancelled_before_start":True}),i))
        v=self.status(i)
        if v is None:raise ValueError("Unknown dispatch")
        return v
    def recover(self):
        # Caller holds the one-worker OS lock. Never convert a claimed dispatch
        # back to accepted. A sealed, hash-verified job result can safely recover
        # a lost dispatch acknowledgement without replaying the provider turn.
        with self.connect() as db:
            rows=db.execute("SELECT id,job,state,result FROM dispatch WHERE state IN ('running','unknown')").fetchall()
        changed=0
        for row in rows:
            job=self.jobs.status(row["job"])
            target=None
            receipt=None
            if job and job["state"] in ("ready","applied"):
                try:collected=self.jobs.collect(row["job"])
                except (OSError,ValueError,UnicodeError):collected=None
                if collected and collected.get("artifact_verified") is True:
                    previous=json.loads(row["result"]) if row["result"] else {}
                    # Preserve a known cleanup failure; the result remains readable
                    # through status, but the dispatch must not claim clean shutdown.
                    if previous.get("owned_job_clean") is not False:
                        clean=previous.get("owned_job_clean")
                        target="completed"
                        receipt={"id":row["job"],"state":job["state"],"artifact":job.get("artifact"),
                                 "thread":job.get("thread"),"turn":job.get("turn"),
                                 "owned_job_clean":clean,"recovered_from_sealed_result":True,
                                 "cleanup_status":"confirmed" if clean is True else "unknown"}
            elif job and job["state"] in ("failed","rejected","interrupted","conflict"):
                target="failed"
                receipt={"id":row["job"],"state":job["state"],"error":job.get("error")}
            elif row["state"]=="running":
                target="unknown"
                receipt={"error":"Worker outcome unknown; never replay"}
            if target is None:continue
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                changed+=db.execute(
                    "UPDATE dispatch SET state=?,updated=?,result=? WHERE id=? AND state=?",
                    (target,r.utc(),r.canonical(receipt).decode(),row["id"],row["state"])
                ).rowcount
        return changed
    def once(self):
        # A single attempt per invocation keeps the worker bounded and avoids
        # processing a second job during resource pressure.
        with r.exclusive(self.base/"worker.lock",self.base):
            self.recover()
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row=db.execute("SELECT * FROM dispatch WHERE state='accepted' ORDER BY accepted,id LIMIT 1").fetchone()
                if row is None:return {"state":"idle"}
                i=row["id"]
                if db.execute("UPDATE dispatch SET state='running',starts=1,updated=? WHERE id=? AND state='accepted' AND starts=0",(r.utc(),i)).rowcount!=1:raise RuntimeError("Claim failed")
            try:
                result=getattr(self.jobs,row["operation"])(row["job"])
                if not isinstance(result,dict):raise RuntimeError("Invalid worker result")
                # No raw prompts, source text, or replies in dispatch receipts.
                result={k:result[k] for k in ("id","state","artifact","thread","turn","error","deferred","owned_job_clean") if k in result}
                state="unknown" if result.get("owned_job_clean") is False or result.get("state") in ("sending","uncertain") else "deferred" if result.get("deferred") and result.get("state")=="prepared" else "completed" if result.get("state") in ("ready","applied") else "failed" if result.get("state") in ("failed","rejected","interrupted","conflict","prepared") else "unknown"
                if len(r.canonical(result))>4096:raise RuntimeError("Receipt budget")
            except Exception as e:
                # A failure after claim might be after the provider accepted.
                state="unknown";result={"error_type":type(e).__name__}
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("UPDATE dispatch SET state=?,result=?,updated=? WHERE id=? AND state='running'",(state,r.canonical(result).decode(),r.utc(),i)).rowcount!=1:raise RuntimeError("Terminal receipt lost")
            return self.status(i)
def main():
    from reservation_bridge import require_user
    require_user()
    d=Dispatch();d.once()
if __name__=="__main__":
    import sys
    if len(sys.argv)!=1:raise SystemExit(2)
    main()

"""Explicit opt-in scheduling for bounded read-only plans; no model dispatch."""
import msvcrt
from contextlib import contextmanager
from pathlib import Path
import plan_engine as p
import coordination as coord
MAX_CANDIDATES=30

LOCK=Path(__file__).resolve().parent.parent/"Memory"/"plan-scheduler.lock"

@contextmanager
def locked():
    with LOCK.open("a+b") as f:
        if f.tell()==0:f.write(b"0");f.flush()
        f.seek(0)
        try:msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:raise RuntimeError("Plan scheduler busy")
        try:yield
        finally:
            f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)

def table(c):
    c.execute("CREATE TABLE IF NOT EXISTS scheduled_plans(plan_id TEXT PRIMARY KEY, approved_digest TEXT NOT NULL, created TEXT NOT NULL)")

def schedule(plan_id,digest):
    with locked():
        plan=p.status(plan_id)
        if plan["state"] not in ("queued","running"):raise ValueError("Only pending plans can be scheduled")
        if plan["digest"]!=digest:raise ValueError("Exact approved plan digest required")
        with p.db() as c:
            table(c)
            c.execute("INSERT OR IGNORE INTO scheduled_plans VALUES(?,?,?)",(plan_id,digest,p.now()))
            r=c.execute("SELECT approved_digest FROM scheduled_plans WHERE plan_id=?",(plan_id,)).fetchone()
            if r[0]!=digest:raise RuntimeError("Existing approval differs")
        return {"plan_id":plan_id,"scheduled":True,"digest":digest}

def unschedule(plan_id):
    with locked():
        p.status(plan_id)
        with p.db() as c:
            table(c);c.execute("DELETE FROM scheduled_plans WHERE plan_id=?",(plan_id,))
        return {"plan_id":plan_id,"scheduled":False}

def candidates(limit=MAX_CANDIDATES):
    with p.db() as c:
        table(c)
        return [tuple(r) for r in c.execute("SELECT s.plan_id,s.approved_digest FROM scheduled_plans s JOIN plans p ON p.id=s.plan_id WHERE p.state IN ('queued','running') ORDER BY s.created,s.plan_id LIMIT ?",(limit,))]

def queue_status():
    """Bounded snapshot, not a reservation or guarantee of future execution."""
    held={r["resource"]:r for r in coord.status(db=coord.DB)}
    entries=[]
    for i,digest in candidates():
        plan=p.status(i)
        index=plan["next_step"]
        if not 0<=index<len(plan["steps"]):raise RuntimeError("Invalid checkpoint")
        step=plan["steps"][index]
        requirements=p.required_resources(step)
        entries.append({"plan_id":i,"state":plan["state"],"next_step":index,"action":step,
                        "approval_matches":plan["digest"]==digest,"required_resources":requirements,
                        "conflicts":[held[r] for r in requirements if r in held]})
    return {"entries":entries,"limit":MAX_CANDIDATES,"snapshot":True}

def run_next():
    """At most one approved step; skip resource-conflicted plans without failing them."""
    with locked():
        blocked=[]
        for i,digest in candidates():
            plan=p.status(i)
            if plan["digest"]!=digest:raise RuntimeError("Scheduled digest no longer matches")
            try:result=p.run(i,1)
            except coord.ResourceBusy as exc:
                blocked.append({"plan_id":i,"conflicts":exc.conflicts})
                continue
            except RuntimeError:
                state=p.status(i)["state"]
                if state!="failed":return {"plan_id":i,"state":"deferred","reason":"worker_busy_or_unavailable"}
                return {"plan_id":i,"state":"failed"}
            except Exception:
                if p.status(i)["state"]=="failed":return {"plan_id":i,"state":"failed"}
                raise
            return {"plan_id":i,"state":result["state"],"next_step":result["next_step"],"skipped":len(blocked)}
        if blocked:return {"state":"deferred","reason":"resource_busy","blocked":blocked}
        return {"state":"idle"}

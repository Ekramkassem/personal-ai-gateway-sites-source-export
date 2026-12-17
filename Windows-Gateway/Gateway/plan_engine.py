"""Composable durable, bounded local workflows. No shell strings or model dispatch."""
import json, re, sqlite3, uuid, hashlib, math
from datetime import datetime, timezone
from pathlib import Path
from contextlib import contextmanager, nullcontext
import coordination as coord
import local_tasks as jobs
import workflow as w

ROOT=Path(__file__).resolve().parent.parent
DB=ROOT/"Memory"/"plans.sqlite3"
# Each action is local, read-only and safe to replay after interruption.
ACTIONS=("resources","gateway_sources","project_snapshot","maintenance_status","review_receipts")
MAX_STEPS=8
# Source snapshots must not race cooperating project writers.
STEP_RESOURCES={"gateway_sources":["gateway-write"],"project_snapshot":["brain-write"]}
def required_resources(action):
    return list(STEP_RESOURCES.get(action,[]))
def now():return datetime.now(timezone.utc).isoformat()
def encode(o):return json.dumps(o,ensure_ascii=False,sort_keys=True)
@contextmanager
def db():
    c=sqlite3.connect(DB,timeout=5)
    c.row_factory=sqlite3.Row
    try:
        with c:
            c.execute("CREATE TABLE IF NOT EXISTS plans(id TEXT PRIMARY KEY,created TEXT,steps TEXT,digest TEXT,state TEXT,next_step INTEGER,results TEXT,error TEXT)")
            yield c
    finally:c.close()
def preview(steps):
    if not isinstance(steps,list) or not 1<=len(steps)<=MAX_STEPS or any(not isinstance(s,str) or s not in ACTIONS for s in steps):
        raise ValueError("Only approved read-only actions are allowed")
    if "review_receipts" in steps and (len(steps)<2 or steps[-1]!="review_receipts" or len(set(steps))!=len(steps)):
        raise ValueError("Review must be final, following unique inspection steps")
    digest=hashlib.sha256(encode(steps).encode()).hexdigest()
    return {"steps":steps,"digest":digest,"max_steps":MAX_STEPS,"side_effects":["local plan receipts"],"model_calls":False}
def create(steps,digest,request_id=None):
    p=preview(steps)
    if digest!=p["digest"]:raise ValueError("Preview digest mismatch")
    if request_id is not None and (not isinstance(request_id,str) or not re.fullmatch("[0-9a-f]{32}",request_id)):
        raise ValueError("Request ID must be 32 lowercase hex characters")
    i=uuid.uuid4().hex if request_id is None else hashlib.sha256(("agent-loop-v1:"+request_id).encode()).hexdigest()[:32]
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        existing=c.execute("SELECT digest,steps FROM plans WHERE id=?",(i,)).fetchone()
        if existing:
            if request_id is None or existing["digest"]!=digest or json.loads(existing["steps"])!=steps:
                raise ValueError("Request ID already used for a different plan")
        else:c.execute("INSERT INTO plans VALUES(?,?,?,?,?,?,?,?)",(i,now(),encode(steps),digest,"queued",0,"[]",None))
    return status(i)
def status(i):
    if not isinstance(i,str) or not re.fullmatch("[0-9a-f]{32}",i):raise ValueError("Invalid ID")
    with db() as c:r=c.execute("SELECT * FROM plans WHERE id=?",(i,)).fetchone()
    if not r:raise ValueError("Unknown plan")
    d=dict(r);d["steps"]=json.loads(d["steps"]);d["results"]=json.loads(d["results"])
    if preview(d["steps"])["digest"]!=d["digest"]:raise RuntimeError("Plan changed")
    index=d["next_step"];state=d["state"];receipts=d["results"];length=len(d["steps"])
    if type(index) is not int or not 0<=index<=length or state not in ("queued","running","failed","completed","cancelled"):
        raise RuntimeError("Invalid checkpoint")
    if (state=="completed" and index!=length) or (state in ("queued","running","failed") and index==length):
        raise RuntimeError("Checkpoint state inconsistent")
    if not isinstance(receipts,list) or len(receipts)!=index or any(not isinstance(r,dict) or set(r)!={"step","value"} or r["step"]!=d["steps"][j] for j,r in enumerate(receipts)):
        raise RuntimeError("Receipt sequence changed")
    return d
def list_plans(limit=10):
    if not 1<=limit<=30:raise ValueError("Invalid limit")
    with db() as c:ids=[r[0] for r in c.execute("SELECT id FROM plans ORDER BY created DESC LIMIT ?",(limit,))]
    return [status(i) for i in ids]
def maintenance_status():
    p=ROOT/"Logs"/"maintenance.json"
    if not p.is_file():return {"present":False}
    if p.stat().st_size>65536:raise RuntimeError("Oversize status")
    d=json.loads(p.read_text(encoding="utf-8-sig"))
    return {k:d.get(k) for k in ("date","status","daily_state","daily_verified","reason")}
def review_receipts(receipts):
    """Review existing inspection receipts, never perform additional work."""
    checks=[]
    for r in receipts:
        action=r["step"];value=r["value"]
        v=value if isinstance(value,dict) else {}
        ok=False
        reason="missing_or_invalid_receipt"
        if action=="resources":
            numbers=(v.get("ram_available_gib"),v.get("disk_free_gib"))
            ok=all(type(n) in (int,float) and math.isfinite(n) for n in numbers) and numbers[0]>=0 and numbers[1]>=2 and v.get("test_resources_ok") is True
            reason="disk_floor_or_invalid_snapshot"
        elif action=="maintenance_status":
            ok=v.get("date")==datetime.now().date().isoformat() and v.get("status")=="ok" and v.get("daily_state")=="completed" and v.get("daily_verified") is True
            reason="maintenance_missing_stale_or_unverified"
        elif action=="gateway_sources":
            ok=set(v)==set(jobs.SOURCES) and all(isinstance(h,str) and re.fullmatch("[0-9a-f]{64}",h) for h in v.values())
            reason="source_hashes_incomplete_or_invalid"
        elif action=="project_snapshot":
            ok=isinstance(v.get("head"),str) and bool(re.fullmatch("[0-9a-f]{40,64}",v["head"])) and v.get("tracked_clean") is True and type(v.get("tracked_changes")) is int and v["tracked_changes"]==0 and type(v.get("untracked_count")) is int and v["untracked_count"]==0
            reason="project_dirty_or_invalid_snapshot"
        checks.append({"step":action,"passed":bool(ok),"reason":None if ok else reason})
    passed=bool(checks) and all(c["passed"] for c in checks)
    return {"outcome":"passed" if passed else "needs_review","checks":checks,"scope":"snapshot evidence only; not comprehensive health or security certification","automatic_repair":False}
def execute(action):
    return {"resources":w.resources,"gateway_sources":jobs.hashes,"project_snapshot":w.snapshot,"maintenance_status":maintenance_status}[action]()
def run(i,budget=3):
    if not 1<=budget<=MAX_STEPS:raise ValueError("Invalid budget")
    # Shared lock prevents overlapping mutations with existing maintenance job engine.
    with jobs.worker_lock():
        for _ in range(budget):
            p=status(i)
            if p["state"] in ("completed","cancelled"):return p
            if p["state"]=="failed":raise RuntimeError("Failed plan requires review")
            index=p["next_step"]
            if not 0<=index<len(p["steps"]):raise RuntimeError("Invalid checkpoint")
            step=p["steps"][index]
            resources=required_resources(step)
            admission=coord.reserved(resources,"plan-snapshot",db=coord.DB,task_id=i,pure=step=="gateway_sources") if resources else nullcontext()
            # Reservation conflict occurs before marking running: leave checkpoint intact.
            with admission:
                with db() as c:c.execute("UPDATE plans SET state='running' WHERE id=?",(i,))
                try:
                    value=review_receipts(p["results"]) if step=="review_receipts" else execute(step)
                    receipts=p["results"]+[{"step":step,"value":value}]
                    if len(encode(receipts))>262144:raise RuntimeError("Receipt size limit")
                    state="completed" if index+1==len(p["steps"]) else "queued"
                    with db() as c:c.execute("UPDATE plans SET next_step=?,state=?,results=?,error=NULL WHERE id=?",(index+1,state,encode(receipts),i))
                except Exception as e:
                    with db() as c:c.execute("UPDATE plans SET state='failed',error=? WHERE id=?",(type(e).__name__,i))
                    raise
        return status(i)
def cancel(i):
    with jobs.worker_lock():
        p=status(i)
        if p["state"] not in ("completed","cancelled"):
            with db() as c:c.execute("UPDATE plans SET state='cancelled' WHERE id=?",(i,))
    return status(i)
def retry(i):
    with jobs.worker_lock():
        p=status(i)
        if p["state"]!="failed":raise ValueError("Only failed plan may be retried")
        with db() as c:c.execute("UPDATE plans SET state='queued',error=NULL WHERE id=?",(i,))
    return status(i)

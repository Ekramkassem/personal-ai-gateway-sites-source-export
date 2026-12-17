"""Bounded local maintenance worker; no model, browser, UI or trading execution."""
import argparse, hashlib, json, msvcrt, time, uuid, zipfile
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager
import local_tasks as jobs
import plan_scheduler as scheduler
import workflow as workflow

ROOT=Path(__file__).resolve().parent.parent
TICK_LOCK=ROOT/"Memory"/"maintenance.lock"
REPORT=ROOT/"Logs"/"maintenance.json"
MAX_BACKUPS=90
MAX_JOBS=3
MAX_SECONDS=90

@contextmanager
def tick_lock():
    with TICK_LOCK.open("a+b") as f:
        if f.tell()==0: f.write(b"0");f.flush()
        f.seek(0)
        try: msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError: raise RuntimeError("Maintenance already active")
        try: yield
        finally:
            f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)

def day_id(day):
    return hashlib.sha256(("ai-workspace-daily-backup-v1:"+day).encode()).hexdigest()[:32]

def ensure_daily(day):
    i=day_id(day)
    with jobs.db() as c:
        row=c.execute("SELECT kind FROM tasks WHERE id=?",(i,)).fetchone()
        if row:
            if row["kind"]!="checkpoint": raise RuntimeError("Daily ID collision")
            return i,False
        if len(list((ROOT/"Backups").glob("checkpoint-*.zip")))>=MAX_BACKUPS:
            raise RuntimeError("Backup count limit; review old archives manually")
        c.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?)",(i,"checkpoint",jobs.now(),"queued",0,"[]",None))
    return i,True

def queue():
    with jobs.db() as c:
        return [r["id"] for r in c.execute("SELECT id FROM tasks WHERE state IN ('queued','running') AND kind IN ('health','checkpoint') ORDER BY created,id LIMIT ?",(MAX_JOBS,))]

def verify_daily(task):
    if task["state"]!="completed": return False
    record=task["results"][-1]["result"]
    name="checkpoint-"+task["id"]+".zip"
    if record["file"]!=name: raise RuntimeError("Backup receipt mismatch")
    p=ROOT/"Backups"/name
    if not p.is_file() or p.is_symlink() or p.stat().st_size>32*1024*1024:
        raise RuntimeError("Backup missing or outside size limit")
    if hashlib.sha256(p.read_bytes()).hexdigest()!=record["sha256"]:
        raise RuntimeError("Backup digest mismatch")
    with zipfile.ZipFile(p) as z:
        if z.testzip() is not None: raise RuntimeError("Backup CRC failure")
    return True

def tick(day=None):
    day=day or datetime.now().date().isoformat()
    started=time.monotonic()
    with tick_lock():
        # Do not run scheduled work while resources are scarce.
        resources=workflow.resources()
        if not resources["test_resources_ok"]:
            return {"date":day,"status":"deferred","reason":"resource_floor","jobs":[]}
        daily,created=ensure_daily(day)
        results=[]
        ids=[daily]+[i for i in queue() if i!=daily]
        for i in ids[:MAX_JOBS]:
            if time.monotonic()-started>=MAX_SECONDS:break
            before=jobs.status(i)
            if before["state"] not in ("queued","running"):continue
            try:
                after=jobs.run(i,1)
                results.append({"id":i,"state":after["state"],"next_step":after["next_step"]})
            except RuntimeError:
                after=jobs.status(i)
                # Busy worker is not a job failure; retry on next invocation.
                results.append({"id":i,"state":after["state"],"error":"worker_busy_or_step_failed"})
                if after["state"]!="failed":break
            except Exception as e:
                results.append({"id":i,"state":jobs.status(i)["state"],"error":type(e).__name__})
        final=jobs.status(daily)
        verified=verify_daily(final)
        scheduled={"state":"deferred","reason":"dispatch_budget"}
        if len(results)<MAX_JOBS and time.monotonic()-started<MAX_SECONDS and workflow.resources()["test_resources_ok"]:
            try:scheduled=scheduler.run_next()
            except Exception as e:scheduled={"state":"attention","error":type(e).__name__}
        return {"date":day,"status":"attention" if final["state"] in ("failed","cancelled") or any(r["state"]=="failed" for r in results) or scheduled["state"] in ("failed","attention") else "ok",
                "daily_id":daily,"daily_created":created,"daily_state":final["state"],"daily_verified":verified,"jobs":results,"scheduled_plan":scheduled}

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--dry-run",action="store_true")
    parser.add_argument("--tick",action="store_true")
    args=parser.parse_args()
    if args.dry_run==args.tick:parser.error("select exactly one mode")
    if args.dry_run:
        print(json.dumps({"mode":"dry_run","plans":["health","checkpoint"],"max_jobs":MAX_JOBS,"max_seconds_soft":MAX_SECONDS,"backup_limit":MAX_BACKUPS,"deletion":False,"model_calls":False,"date":datetime.now().date().isoformat()}))
        return 0
    try: result=tick()
    except Exception as e: result={"status":"attention","error":type(e).__name__}
    # Atomic latest status, no unbounded log or source contents.
    tmp=REPORT.with_name("maintenance-"+uuid.uuid4().hex+".tmp")
    tmp.write_text(json.dumps(result,indent=2),encoding="utf-8")
    tmp.replace(REPORT)
    print(json.dumps(result))
    return 1 if result["status"]=="attention" else 0

if __name__=="__main__":raise SystemExit(main())

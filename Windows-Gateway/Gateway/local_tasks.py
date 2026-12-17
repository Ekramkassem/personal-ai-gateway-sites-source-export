"""Durable local jobs; only explicit fixed operations, no arbitrary shell or AI dispatch."""
import concurrent.futures, hashlib, json, os, re, sqlite3, tempfile, uuid, zipfile, msvcrt
from contextlib import contextmanager, nullcontext
from pathlib import Path
from datetime import datetime, timezone
import workflow as w
import coordination as coord

ROOT=Path(__file__).resolve().parent.parent
DB=ROOT/"Memory"/"tasks.sqlite3"
LOCK=ROOT/"Memory"/"task-worker.lock"
PLANS={"health":["health","source_hashes"],"checkpoint":["health","source_hashes","backup"]}
SOURCES=("gateway.py","gateway_v2.py","workflow.py","workflow_test.py","security_check.py","local_tasks.py","computer_use.py","gateway_v3.py","local_tasks_test.py","computer_fixture.ps1","process_guard.py","maintenance.py","maintenance_test.py","user_bridge.ps1","semantic_smoke.py","plan_engine.py","plan_engine_test.py","gateway_v4.py","semantic_memory.py","semantic_memory_test.py","gateway_v5.py","plan_scheduler.py","plan_scheduler_test.py","gateway_v6.py","desktop_actions.py","desktop_fixture.ps1","gateway_v7.py","quiet_launcher.py","coordination.py","coordination_test.py","gateway_v8.py","window_sequence.py","window_sequence_test.py","browser_gateway.py","browser_session.cjs","browser_session_test.cjs","model_router.py","model_router_test.py","browser_process_guard.py","agent_loop.py","agent_loop_test.py","gateway_v9.py","dispatch_journal.py","dispatch_journal_test.py","gateway_v10.py","dispatch_connector_proof.py","brain_gateway_pilot.py","completion_notify.py","completion_notify_test.py","completion_notify_verify.py","completion_notify_real_test.py","notify_credential.py","gateway_v11.py","reservation_lifecycle.py","reservation_lifecycle_test.py","gateway_v12.py","reservation_lifecycle_verify.py","reservation_bridge.py","dashboard.py","dashboard_test.py","gateway_v13.py","dashboard_verify.py","codex_usage.py","codex_usage_test.py","gateway_v14.py","codex_usage_verify.py","codex_account_usage.py","thread_dashboard.py","thread_dashboard_test.py","thread_dashboard_verify.py","native_console.py","native_turn.py","native_console_web.py","native_console_test.py","native_console_verify.py","thread_sync.py","thread_sync_test.py","ui_theme.py","ui_theme_test.py","desktop_build_verify.py","desktop_ui_verify.py","supervisor_sync.py","supervisor_sync_test.py","t3_catalog.py","t3_catalog_test.py","native_turn_test.py","desktop_language_verify.py","desktop_native_release_verify.py","desktop_time_review_verify.py","desktop_astra_review_verify.py","desktop_final_candidate_verify.py","native_console_client_test.cjs","DesktopApp/App.xaml","DesktopApp/App.xaml.cs","DesktopApp/MainWindow.xaml","DesktopApp/MainWindow.xaml.cs","DesktopApp/Localization.cs","DesktopApp/GatewayDesktop.csproj","DesktopApp/NuGet.Config","DesktopApp/SystemHealthWindow.cs","desktop_startup_health_verify.py","desktop_commander_verify.py","commander_remote.py","reliable_execution.py","reliable_execution_test.py","reliable_execution_verify.py")
def now(): return datetime.now(timezone.utc).isoformat()
def dump(x): return json.dumps(x,ensure_ascii=False)
@contextmanager
def db():
    c=sqlite3.connect(DB,timeout=5)
    try:
        c.row_factory=sqlite3.Row
        with c:
            c.execute("CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,kind TEXT,created TEXT,state TEXT,next_step INTEGER,results TEXT,error TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS notes(id TEXT PRIMARY KEY,created TEXT,project TEXT,body TEXT)")
            c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(id UNINDEXED,project,body)")
            yield c
    finally: c.close()
@contextmanager
def worker_lock():
    with LOCK.open("a+b") as f:
        if f.tell()==0: f.write(b"0"); f.flush()
        f.seek(0)
        try: msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        except OSError: raise RuntimeError("Another local worker is active")
        try: yield
        finally:
            f.seek(0); msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
def submit(kind):
    if kind not in PLANS: raise ValueError("Unknown plan")
    i=uuid.uuid4().hex
    with db() as c: c.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?)",(i,kind,now(),"queued",0,"[]",None))
    return status(i)
def status(i):
    if not re.fullmatch("[0-9a-f]{32}",i): raise ValueError("Invalid task ID")
    with db() as c: row=c.execute("SELECT * FROM tasks WHERE id=?",(i,)).fetchone()
    if not row: raise ValueError("Unknown task")
    r=dict(row); r["results"]=json.loads(r["results"]); r["total_steps"]=len(PLANS[r["kind"]])
    return r
def recent(limit=10):
    if not 1<=limit<=30: raise ValueError("Invalid limit")
    with db() as c: ids=[r[0] for r in c.execute("SELECT id FROM tasks ORDER BY created DESC LIMIT ?",(limit,))]
    return [status(i) for i in ids]
def hashes():
    result={}
    for n in SOURCES:
        p=ROOT/"Gateway"/n
        if p.is_file(): result[n]=hashlib.sha256(p.read_bytes()).hexdigest()
    return result
def health():
    return {"resources":w.resources(),"project":w.snapshot()}
def make_backup(i):
    dest=ROOT/"Backups"/("checkpoint-"+i+".zip")
    if dest.exists():
        with zipfile.ZipFile(dest) as z:
            if z.testzip() is not None: raise RuntimeError("Existing backup corrupt")
        return {"file":dest.name,"sha256":hashlib.sha256(dest.read_bytes()).hexdigest(),"verified":True}
    if w.resources()["disk_free_gib"]<2: raise RuntimeError("Disk floor")
    with tempfile.TemporaryDirectory(dir=ROOT/"Backups") as td:
        tmp=Path(td)
        for name in ("workflow.sqlite3","tasks.sqlite3","plans.sqlite3","coordination.sqlite3"):
            source=ROOT/"Memory"/name
            if source.exists():
                a=sqlite3.connect(source); b=sqlite3.connect(tmp/name)
                try:
                    a.backup(b)
                    if b.execute("PRAGMA integrity_check").fetchone()[0]!="ok": raise RuntimeError("DB integrity failure")
                finally: a.close();b.close()
        arch=tmp/"backup.zip"
        with zipfile.ZipFile(arch,"w",zipfile.ZIP_DEFLATED) as z:
            for name in SOURCES:
                p=ROOT/"Gateway"/name
                if p.is_file(): z.write(p,"Gateway/"+name)
            for name in ("README.md",".gitignore","Config/workspace.json"):
                p=ROOT/name
                if p.is_file(): z.write(p,name)
            for p in tmp.glob("*.sqlite3"): z.write(p,"Memory/"+p.name)
        with zipfile.ZipFile(arch) as z:
            if z.testzip() is not None: raise RuntimeError("Archive corrupt")
        os.replace(arch,dest)
    return {"file":dest.name,"sha256":hashlib.sha256(dest.read_bytes()).hexdigest(),"verified":True}
def run(i,max_steps=1):
    if not 1<=max_steps<=3: raise ValueError("Invalid step budget")
    with worker_lock():
        for _ in range(max_steps):
            t=status(i)
            if t["state"] in ("completed","cancelled"): return t
            if t["state"]=="failed": raise RuntimeError("Failed job requires explicit retry")
            # A stale running row is safe to resume only for these idempotent operations.
            idx=t["next_step"]; step=PLANS[t["kind"]][idx]
            resources=["brain-write"] if step=="health" else ["gateway-write"]
            with (coord.reserved(resources,"local-task",db=ROOT/"Memory"/"coordination.sqlite3",task_id=i,pure=step=="source_hashes") if coord.lifecycle_enabled() else nullcontext()):
                with db() as c: c.execute("UPDATE tasks SET state='running',error=NULL WHERE id=?",(i,))
                try:
                    result={"health":health,"source_hashes":hashes,"backup":lambda:make_backup(i)}[step]()
                    vals=t["results"]+[{"step":step,"result":result}]
                    next_state="completed" if idx+1==len(PLANS[t["kind"]]) else "queued"
                    with db() as c: c.execute("UPDATE tasks SET state=?,next_step=?,results=? WHERE id=?",(next_state,idx+1,dump(vals),i))
                except Exception as e:
                    with db() as c: c.execute("UPDATE tasks SET state='failed',error=? WHERE id=?",(type(e).__name__,i))
                    raise
        return status(i)
def retry(i):
    with worker_lock():
        t=status(i)
        if t["state"]!="failed": raise ValueError("Only failed tasks can be retried")
        with db() as c: c.execute("UPDATE tasks SET state='queued',error=NULL WHERE id=?",(i,))
    return status(i)
def cancel(i):
    with worker_lock():
        t=status(i)
        if t["state"] in ("completed","cancelled"): return t
        with db() as c: c.execute("UPDATE tasks SET state='cancelled' WHERE id=?",(i,))
    return status(i)
def parallel_probe():
    # Independent read-only operations; never parallelize project tests or desktop actions.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        a=pool.submit(health); b=pool.submit(hashes)
        return {"health":a.result(),"source_hashes":b.result(),"workers":2}
def note(project,body):
    if not re.fullmatch(r"[\w .-]{1,80}",project) or not 1<=len(body)<=4000: raise ValueError("Invalid note")
    i=uuid.uuid4().hex
    with db() as c:
        c.execute("INSERT INTO notes VALUES(?,?,?,?)",(i,now(),project,body))
        c.execute("INSERT INTO notes_fts VALUES(?,?,?)",(i,project,body))
    return i
def search(query,limit=5):
    terms=re.findall(r"\w+",query)[:10]
    if not terms or not 1<=limit<=20: raise ValueError("Invalid query")
    with db() as c:
        rows=c.execute("SELECT n.id,n.project,n.body,n.created FROM notes_fts f JOIN notes n ON f.id=n.id WHERE notes_fts MATCH ? ORDER BY rank LIMIT ?",(" AND ".join('"'+x+'"' for x in terms),limit))
        return [dict(r) for r in rows]

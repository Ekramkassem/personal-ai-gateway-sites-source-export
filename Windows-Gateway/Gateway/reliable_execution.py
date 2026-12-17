"""Reliable Tool Execution: bounded, durable local jobs. No arbitrary commands or inference."""
import os,sys,json,hashlib,sqlite3,uuid,time,re,stat,itertools
from contextlib import closing,contextmanager
from pathlib import Path
from datetime import datetime,timezone
ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"Logs/ReliableExecution"
MAX_REQUEST=2048
MAX_RECEIPT=8192
OPS={"probe","workspace_status","release_integrity","transport_observation"}
STATES={"accepted","running","completed","failed","unknown"}
RELEASE_FILES=set("""thread_sync.py thread_sync_test.py desktop_final_candidate_verify.py ui_theme.py ui_theme_test.py thread_dashboard.py thread_dashboard_test.py dashboard.py dashboard_test.py codex_usage.py codex_usage_test.py native_console_web.py native_console_test.py native_turn_test.py native_console_client_test.cjs native_console.py native_turn.py supervisor_sync.py supervisor_sync_test.py t3_catalog.py t3_catalog_test.py codex_account_usage.py local_tasks.py local_tasks_test.py security_check.py DesktopApp/App.xaml DesktopApp/App.xaml.cs DesktopApp/MainWindow.xaml DesktopApp/MainWindow.xaml.cs DesktopApp/Localization.cs DesktopApp/GatewayDesktop.csproj DesktopApp/NuGet.Config""".split())
def utc():return datetime.now(timezone.utc).isoformat()
def ident(v):return isinstance(v,str) and re.fullmatch(r"[0-9a-f]{32}",v) is not None
def canonical(v):return json.dumps(v,sort_keys=True,separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()
def check_path(p,root):
    p=Path(p).absolute();root=Path(root).absolute()
    if not p.is_relative_to(root):raise ValueError("Path outside job scope")
    for x in (root,*[root.joinpath(*p.relative_to(root).parts[:i]) for i in range(1,len(p.relative_to(root).parts)+1)]):
        if x.exists() or x.is_symlink():
            s=x.lstat()
            if stat.S_ISLNK(s.st_mode) or getattr(s,"st_file_attributes",0)&0x400:raise ValueError("Reparse point")
    return p
def read_json(p,root,limit):
    p=check_path(p,root)
    if not p.is_file():raise ValueError("File unavailable")
    with p.open("rb") as f:b=f.read(limit+1)
    if len(b)>limit:raise ValueError("Size budget")
    return json.loads(b.decode("utf-8-sig"))
def atomic(p,v,root):
    p=check_path(p,root);b=canonical(v)
    if len(b)>MAX_RECEIPT:raise ValueError("Receipt budget")
    tmp=p.with_name(p.name+"-"+uuid.uuid4().hex+".tmp")
    try:
        with tmp.open("xb") as f:f.write(b);f.flush();os.fsync(f.fileno())
        os.replace(tmp,p)
    finally:
        if tmp.exists():tmp.unlink()
def validate(v,i):
    if not isinstance(v,dict) or not ident(i) or v.get("id")!=i or v.get("operation") not in OPS:raise ValueError("Invalid job")
    fields={"id","operation"}
    if v["operation"]=="transport_observation":
        fields|={"channel","outcome"}
        if v.get("channel") not in ("sentinelx","desktop_commander") or v.get("outcome") not in ("success","stall"):raise ValueError("Invalid observation")
    if set(v)!=fields:raise ValueError("Unexpected fields")
    return hashlib.sha256(canonical(v)).hexdigest()
@contextmanager
def exclusive(p,root):
    p=check_path(p,root)
    with p.open("a+b") as f:
        f.seek(0,2)
        if f.tell()==0:f.write(b"0");f.flush()
        f.seek(0)
        if os.name=="nt":
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            try:yield
            finally:f.seek(0);msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            try:yield
            finally:fcntl.flock(f,fcntl.LOCK_UN)
class Budget:
    def __init__(self,seconds=12):self.end=time.monotonic()+seconds
    def check(self):
        if time.monotonic()>=self.end:raise TimeoutError("Local time budget")
def status(root,b):
    out={}
    for label,rel in (("desktop","Logs/gateway-desktop-live-chats-parallel-v2.json"),("ui_reconnect","Logs/gateway-ui-reconnect-acceptance.json"),("sync","Logs/ThreadSync/state.json"),("account","Logs/CodexUsage/account.json")):
        b.check()
        try:
            v=read_json(root/rel,root,65536)
            def short(x):return x[:80] if isinstance(x,str) else None
            out[label]={"ok":v.get("ok") if type(v.get("ok")) is bool else None,"status":short(v.get("status")),"observed_utc":short(v.get("finished_utc") or v.get("checked_utc") or v.get("observed_utc"))}
        except (OSError,ValueError,TypeError,AttributeError):out[label]={"status":"unavailable"}
    return out
CURRENT_INVENTORY="Logs/gateway-current-release-inventory-v8-20261213.json"
CURRENT_INVENTORY_SHA="c9d706ce5654a4ce676ea9d2ed3f4628cf30ef6b89639472c92c619b17ab790d"
def release_integrity(root,b):
    # This exact reviewed inventory is immutable. The verifier itself has changed
    # to consume it; its installed digest is independently verified at adoption.
    # Never rebaseline an unexpected changed file automatically.
    p=check_path(root/CURRENT_INVENTORY,root)
    with p.open("rb") as f:raw=f.read(65537)
    if len(raw)>65536 or hashlib.sha256(raw).hexdigest()!=CURRENT_INVENTORY_SHA:raise ValueError("Current release inventory identity mismatch")
    v=json.loads(raw.decode("utf-8-sig"))
    manifest=v.get("expected")
    if v.get("ok") is not True or not isinstance(manifest,dict) or len(manifest)!=86 or "Gateway/reliable_execution.py" not in manifest:raise ValueError("Current release inventory invalid")
    self_entry="Gateway/reliable_execution.py"
    total=0;matched=0;drift=[]
    for rel,h in manifest.items():
        if rel==self_entry:continue
        b.check()
        p=check_path(root/rel,root)
        if not isinstance(h,str) or not re.fullmatch("[0-9a-f]{64}",h):raise ValueError("Invalid release entry")
        if not p.is_file():drift.append(rel);continue
        before=p.stat();size=before.st_size;total+=size
        if size>16*1024*1024 or total>64*1024*1024:raise ValueError("Hash budget")
        sha=hashlib.sha256();read=0
        with p.open("rb") as f:
            while chunk:=f.read(65536):
                b.check();read+=len(chunk)
                if read>size:raise ValueError("File changed")
                sha.update(chunk)
        after=p.stat()
        if read==size and before.st_mtime_ns==after.st_mtime_ns and before.st_size==after.st_size and before.st_ino==after.st_ino and sha.hexdigest()==h:matched+=1
        else:drift.append(rel)
    return {"matched":matched,"files":len(manifest)-1,"all_match":matched==len(manifest)-1,"bytes":total,"drift":drift[:20],"drift_count":len(drift),"verifier_excluded":self_entry,"inventory_sha256":CURRENT_INVENTORY_SHA}

class Ledger:
    def __init__(self,base=BASE,root=ROOT):
        self.base=Path(base).absolute();self.root=Path(root).absolute()
        for p in (self.base,self.base/"inbox",self.base/"receipts",self.base/"conflicts"):
            check_path(p,self.root);p.mkdir(exist_ok=True);check_path(p,self.root)
        self.db=check_path(self.base/"jobs.sqlite3",self.root)
        with closing(self.connect()) as c,c:
            c.executescript("""CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,digest TEXT NOT NULL,operation TEXT NOT NULL,state TEXT NOT NULL,starts INTEGER NOT NULL DEFAULT 0,accepted_utc TEXT NOT NULL,started_utc TEXT,finished_utc TEXT,result TEXT);
CREATE TABLE IF NOT EXISTS channels(channel TEXT PRIMARY KEY,stalls INTEGER NOT NULL,open_until REAL NOT NULL,updated_utc TEXT NOT NULL);
""")
    def connect(self):
        check_path(self.db,self.root)
        c=sqlite3.connect(self.db,timeout=2);c.row_factory=sqlite3.Row;c.execute("PRAGMA synchronous=FULL")
        return c
    def receipt(self,i):
        with closing(self.connect()) as c:r=c.execute("SELECT * FROM jobs WHERE id=?",(i,)).fetchone()
        if r is None:return None
        x=dict(r);x["result"]=json.loads(x["result"]) if x["result"] else None
        x["receipt_utc"]=utc();x["replay_allowed"]=False
        return x
    def publish(self,i):
        r=self.receipt(i)
        if r:atomic(self.base/"receipts"/(i+".json"),r,self.root)
        return r
    def recover(self):
        # Caller holds the exclusive OS lock: any previous local worker has exited.
        with closing(self.connect()) as c,c:
            rows=c.execute("SELECT id FROM jobs WHERE state IN ('accepted','running') LIMIT 16").fetchall()
            for r in rows:c.execute("UPDATE jobs SET state='unknown',finished_utc=?,result=? WHERE id=?",(utc(),json.dumps({"reason":"Previous worker exited without terminal receipt; never replay"}),r["id"]))
        for r in rows:self.publish(r["id"])
    def route(self,channel,now=None):
        if channel not in ("sentinelx","desktop_commander"):raise ValueError("Unknown channel")
        now=time.time() if now is None else now
        with closing(self.connect()) as c:r=c.execute("SELECT * FROM channels WHERE channel=?",(channel,)).fetchone()
        if r is None:return {"channel":channel,"state":"closed","consecutive_stalls":0}
        return {"channel":channel,"state":("open" if now<r["open_until"] else "probe_only") if r["stalls"]>=2 else "closed","consecutive_stalls":r["stalls"],"probe_after_epoch":r["open_until"]}
    def observe(self,c,v,now):
        row=c.execute("SELECT * FROM channels WHERE channel=?",(v["channel"],)).fetchone()
        stalls=row["stalls"] if row else 0;until=row["open_until"] if row else 0
        if v["outcome"]=="stall":
            stalls=min(stalls+1,100000)
            if stalls>=2:until=now+120
        elif stalls<2 or now>=until:stalls=0;until=0
        c.execute("INSERT INTO channels VALUES(?,?,?,?) ON CONFLICT(channel) DO UPDATE SET stalls=excluded.stalls,open_until=excluded.open_until,updated_utc=excluded.updated_utc",(v["channel"],stalls,until,utc()))
        return {"channel":v["channel"],"consecutive_stalls":stalls,"state":"open" if stalls>=2 and now<until else "probe_only" if stalls>=2 else "closed","probe_after_epoch":until,"caller_reported":True}
    def execute(self,v,handler=None):
        i=v.get("id") if isinstance(v,dict) else None;digest=validate(v,i)
        with closing(self.connect()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            old=c.execute("SELECT digest FROM jobs WHERE id=?",(i,)).fetchone()
            if old is None:c.execute("INSERT INTO jobs(id,digest,operation,state,accepted_utc) VALUES(?,?,?,'accepted',?)",(i,digest,v["operation"],utc()))
        if old is not None:
            if old["digest"]!=digest:
                atomic(self.base/"conflicts"/(i+".json"),{"id":i,"status":"conflicting_input_refused","utc":utc()},self.root)
                return {"id":i,"status":"conflicting_input_refused"}
            return self.publish(i)
        # Durable admission acknowledgement before executing the fixed handler.
        self.publish(i)
        with closing(self.connect()) as c,c:
            if c.execute("UPDATE jobs SET state='running',starts=1,started_utc=? WHERE id=? AND state='accepted' AND starts=0",(utc(),i)).rowcount!=1:raise RuntimeError("Admission lost")
        self.publish(i)
        try:
            if v["operation"]=="transport_observation":
                # Observation and terminal status commit together.
                with closing(self.connect()) as c,c:
                    result=self.observe(c,v,time.time())
                    c.execute("UPDATE jobs SET state='completed',finished_utc=?,result=? WHERE id=? AND state='running'",(utc(),canonical(result).decode(),i))
            else:
                b=Budget()
                if handler:result=handler(v,b)
                elif v["operation"]=="probe":result={"host_ready":True,"model_requests":0}
                elif v["operation"]=="workspace_status":result=status(self.root,b)
                elif v["operation"]=="release_integrity":result=release_integrity(self.root,b)
                else:raise ValueError("Unknown handler")
                b.check()
                if len(canonical(result))>4096:raise ValueError("Result budget")
                with closing(self.connect()) as c,c:c.execute("UPDATE jobs SET state='completed',finished_utc=?,result=? WHERE id=? AND state='running'",(utc(),canonical(result).decode(),i))
        except Exception as e:
            with closing(self.connect()) as c,c:c.execute("UPDATE jobs SET state='failed',finished_utc=?,result=? WHERE id=? AND state='running'",(utc(),json.dumps({"error_type":type(e).__name__}),i))
        return self.publish(i)
    def drain(self):
        start=time.monotonic()
        with exclusive(self.base/"worker.lock",self.root):
            self.recover()
            with os.scandir(self.base/"inbox") as entries:
                pending=[Path(e.path) for e in itertools.islice(entries,64) if e.name.endswith(".json") and ident(Path(e.name).stem)][:8]
            for p in pending:
                if time.monotonic()-start>=25:break
                try:
                    v=read_json(p,self.root,MAX_REQUEST);validate(v,p.stem)
                except (OSError,ValueError,TypeError):continue # partial uploads never execute
                self.execute(v)
                # Only delete our exact command file after durable receipt/conflict.
                if read_json(p,self.root,MAX_REQUEST)==v:p.unlink()
            for ch in ("sentinelx","desktop_commander"):atomic(self.base/(ch+".json"),self.route(ch),self.root)
def main():
    from reservation_bridge import require_user
    require_user()
    if sys.argv[1:]:return 2
    Ledger().drain();return 0
if __name__=="__main__":raise SystemExit(main())

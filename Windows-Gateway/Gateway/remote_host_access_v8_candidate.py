"""V8 staged direct project files and authenticated owner terminal jobs.

Terminal jobs are admitted by the authenticated Gateway and run only in the
configured owner's interactive session. The durable job ledger and process,
time, memory and output limits remain enforced; uncertain jobs are never replayed.
"""
import base64,ctypes,hashlib,json,os,re,shutil,sqlite3,stat,subprocess,sys,tempfile,time,uuid,unicodedata
from contextlib import contextmanager
from pathlib import Path
import code_collaboration as c
import execution_queue as queue
import owner_policy as policy
from reliable_execution import canonical,exclusive,utc

ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"Logs/RemoteHostAccessV8"
CONFIG=ROOT/"Logs/remote-host-access-v8-roots.json"
TASK="AI Workspace Gateway Remote Host Terminal Worker Owner v1"
SCRIPT=Path(__file__).resolve()
PY=Path(r"C:\Users\YOSIF\AppData\Roaming\uv\tools\mcp-server-motherduck\Scripts\pythonw.exe")
PIN=ROOT/"Logs/terminal-owner-v1.json"
FIELDS={
 "host_roots":(),
 "host_file_list":("root_id","path"),
 "host_file_info":("root_id","path"),
 "host_file_read":("root_id","path","offset","expected_sha256","encoding"),
 "host_file_snapshot":("root_id","path"),
 "host_file_apply":("root_id","path","base_sha256","new_sha256"),
 "host_terminal_submit":("job_id","root_id","cwd","executable","argv","timeout_seconds"),
 "host_terminal_status":("job_id",),
 "host_terminal_cancel":("job_id",),
 "host_terminal_kick":("job_id",),
}
MUTATIONS={"host_file_snapshot","host_file_apply","host_terminal_submit","host_terminal_cancel","host_terminal_kick"}
CHUNK=24576
ROOT_ID=re.compile(r"[a-z][a-z0-9_-]{0,31}")
DENIED={"credentials","credential","secrets","secret","auth","password","passwords","tokens","token","node_modules","__pycache__"}
DENY_SUFFIX={".dpapi",".pem",".pfx",".p12",".key",".kdbx",".ppk"}
def root_id(v):
    if not isinstance(v,str) or not ROOT_ID.fullmatch(v):raise ValueError("Root identity")
    return v
def rel(v,empty=False):
    if v=="" and empty:return Path()
    if not isinstance(v,str) or not 1<=len(v)<=512 or "\\" in v or ":" in v:raise ValueError("Relative path")
    parts=v.split("/")
    if len(parts)>24:raise ValueError("Path depth")
    for x in parts:
        low=x.casefold()
        if not x or x in (".","..") or x.endswith((" ",".")) or len(x)>150 or any(unicodedata.category(ch).startswith("C") or ch in '<>"|?*' for ch in x):raise ValueError("Path component")
        if x.split(".")[0].upper() in c.DENY or (x.startswith(".") and low not in (".gitignore",".gitattributes")) or low in DENIED or low.startswith(("credential","secret","password","token","auth.")) or Path(x).suffix.casefold() in DENY_SUFFIX:raise ValueError("Protected path")
    return Path(*parts)
def absolute(v):
    if not isinstance(v,str) or not re.fullmatch(r"[A-Za-z]:[\\/].{1,500}",v) or any(ord(ch)<32 for ch in v) or ":" in v[2:]:raise ValueError("Local absolute path required")
    p=Path(v)
    if not p.is_absolute() or ".." in p.parts:raise ValueError("Absolute path")
    return c.safe(p,True)
def terminal_args(a):
    c.ident(a["job_id"]);root_id(a["root_id"]);rel(a["cwd"],True)
    exe=a["executable"]
    if not isinstance(exe,str) or not re.fullmatch(r"[A-Za-z]:[\\/].{1,500}\.exe",exe,re.I) or any(unicodedata.category(x).startswith("C") for x in exe) or ":" in exe[2:]:raise ValueError("Executable")
    argv=a["argv"]
    if not isinstance(argv,list) or len(argv)>32 or any(not isinstance(x,str) or len(x)>1200 or any(unicodedata.category(ch).startswith("C") for ch in x) for x in argv):raise ValueError("Arguments")
    if len(subprocess.list2cmdline([exe,*argv]))>2000:raise ValueError("Command display limit")
    if type(a["timeout_seconds"]) is not int or not 1<=a["timeout_seconds"]<=180:raise ValueError("Timeout")
def validate(op,a):
    if op not in FIELDS or not isinstance(a,dict) or set(a)!=set(FIELDS[op]) or len(canonical(a))>40000:raise ValueError("Host operation schema")
    if "root_id" in a:root_id(a["root_id"])
    if "path" in a:rel(a["path"],op=="host_file_list")
    if "job_id" in a:c.ident(a["job_id"])
    if op=="host_file_read":
        c.digest(a["expected_sha256"])
        if type(a["offset"]) is not int or not 0<=a["offset"]<=c.MAX_BYTES or a["encoding"] not in ("utf8","base64"):raise ValueError("Read arguments")
    if op=="host_file_apply":
        if a["base_sha256"] is not None:c.digest(a["base_sha256"])
        c.digest(a["new_sha256"])
    if op=="host_terminal_submit":terminal_args(a)
def load_roots(path=CONFIG):
    p=c.safe(path,True,True)
    if p.stat().st_size>16384:raise ValueError("Root config size")
    data=json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data,dict) or not 1<=len(data)<=24:raise ValueError("Root config")
    out={}
    for key,v in data.items():
        root_id(key)
        if not isinstance(v,dict) or set(v)!={"path","access","terminal","only"} or v["access"] not in ("r","rw") or type(v["terminal"]) is not bool or not isinstance(v["only"],list) or len(v["only"])>32:raise ValueError("Root grant")
        path=absolute(v["path"])
        if not path.is_dir():raise ValueError("Root is not a directory")
        only=[rel(x).as_posix() for x in v["only"]]
        if only and (v["terminal"] or v["access"]!="r"):raise ValueError("Exact-file grant is read-only")
        out[key]={"path":str(path),"access":v["access"],"terminal":v["terminal"],"only":only}
    return out
class Host:
    def __init__(self,roots=None,base=BASE,store=None):
        self.roots=load_roots() if roots is None else roots
        self.base=c.safe(base);self.base.mkdir(parents=True,exist_ok=True)
        self.store=store
    def grant(self,key):
        root_id(key)
        if key not in self.roots:raise ValueError("Root not locally granted")
        return self.roots[key]
    def path(self,key,name,empty=False,write=False,terminal=False):
        grant=self.grant(key);rp=rel(name,empty);root=c.safe(Path(grant["path"]),True)
        if write and grant["access"]!="rw":raise ValueError("Read-only root")
        if terminal and not grant["terminal"]:raise ValueError("Terminal not granted")
        if grant["only"] and name not in grant["only"]:raise ValueError("Exact-file grant")
        target=c.safe(root/rp)
        if write:
            protected=(ROOT/"Gateway",ROOT/"Logs",policy.HOME.parent,PY.parent.parent,
                       Path.home()/"AppData/Local/BRAIN-MCP/toolkit/python")
            if any(target.resolve().is_relative_to(folder.resolve()) for folder in protected):
                raise PermissionError("Protected execution infrastructure")
        return target
    def artifacts(self):
        return self.store if self.store is not None else c.Collaboration(ROOT/"RemoteCollaboration/store")
    def info(self,p):
        p=c.safe(p,True,True);before=c.signature(p);h=c.sha_file(p)
        if c.signature(p)!=before:raise ValueError("File changed")
        return {"size":before[0],"sha256":h,"mtime_ns":str(before[1])}
    def file_list(self,key,name):
        g=self.grant(key)
        if g["only"]:
            if name!="":raise ValueError("Exact-file grant")
            return {"entries":[{"path":p,"type":"file"} for p in g["only"]],"truncated":False}
        p=self.path(key,name,True);rows=[];seen=0
        with os.scandir(c.safe(p,True)) as it:
            for e in it:
                seen+=1
                if seen>500 or len(rows)>=100:break
                try:
                    n=(Path(name)/e.name).as_posix()
                    q=self.path(key,n);s=q.stat()
                    if stat.S_ISDIR(s.st_mode):rows.append({"path":n,"type":"directory"})
                    elif stat.S_ISREG(s.st_mode) and s.st_nlink==1:rows.append({"path":n,"type":"file","size":s.st_size})
                except (ValueError,OSError):continue
        return {"entries":sorted(rows,key=lambda x:x["path"].casefold()),"truncated":seen>500 or len(rows)>=100}
    def read(self,a):
        p=self.path(a["root_id"],a["path"]);before=c.signature(c.safe(p,True,True))
        if self.info(p)["sha256"]!=a["expected_sha256"]:raise ValueError("File digest mismatch")
        offset=a["offset"];size=before[0]
        if offset>size:raise ValueError("Offset")
        count=6000 if a["encoding"]=="utf8" else CHUNK
        with p.open("rb") as f:
            s=os.fstat(f.fileno())
            if (s.st_dev,s.st_ino)!=(before[2],before[3]) or s.st_nlink!=1:raise ValueError("File changed")
            f.seek(offset);raw=f.read(count)
        if c.signature(p)!=before:raise ValueError("File changed")
        if a["encoding"]=="utf8":
            while True:
                try:payload={"text":raw.decode("utf-8")};break
                except UnicodeDecodeError as e:
                    if e.reason!="unexpected end of data" or not raw or offset+len(raw)>=size:raise ValueError("Not UTF-8")
                    raw=raw[:-1]
        else:payload={"data_base64":base64.b64encode(raw).decode("ascii")}
        return {"sha256":a["expected_sha256"],"size":size,"offset":offset,"next_offset":offset+len(raw),"eof":offset+len(raw)==size,"chunk_sha256":hashlib.sha256(raw).hexdigest(),**payload}
    def snapshot(self,a):
        p=self.path(a["root_id"],a["path"]);before=c.signature(c.safe(p,True,True));info=self.info(p);h=info["sha256"];s=self.artifacts()
        if info["size"]>4*1024*1024:raise ValueError("Snapshot exceeds 4 MiB; use chunked read")
        if not s.offset(h)["sealed"]:
            with p.open("rb") as f:
                at=0
                while data:=f.read(CHUNK):
                    if at+len(data)>info["size"]:raise ValueError("File changed")
                    s.put(h,at,data);at+=len(data)
            if at!=info["size"] or c.signature(p)!=before or c.sha_file(p)!=h:raise ValueError("File changed")
            s.seal(h,info["size"])
        if c.signature(p)!=before or c.sha_file(p)!=h:raise ValueError("File changed")
        return info
    def apply(self,a):
        p=self.path(a["root_id"],a["path"],write=True);c.safe(p.parent,True)
        src=self.artifacts().blob(a["new_sha256"])
        if c.sha_file(src)!=a["new_sha256"]:raise ValueError("Artifact digest mismatch")
        if src.stat().st_size>4*1024*1024:raise ValueError("Direct write exceeds 4 MiB")
        with exclusive(self.base/"files.lock",self.base):
            current=c.sha_file(p) if p.exists() else None
            if current==a["new_sha256"]:return {"state":"already_present","sha256":current}
            if current!=a["base_sha256"]:return {"state":"conflict","current_sha256":current}
            if shutil.disk_usage(p.parent).free < 256*1024*1024+src.stat().st_size+(p.stat().st_size if p.exists() else 0):raise ValueError("Disk budget")
            backup_id=None
            if current is not None:
                backups=c.safe(self.base/"backups");backups.mkdir(exist_ok=True)
                if p.stat().st_size>4*1024*1024:raise ValueError("Existing file exceeds direct write limit")
                inventory=list(backups.iterdir())
                if len(inventory)>=128 or sum(c.safe(q,True,True).stat().st_size for q in inventory)+p.stat().st_size>256*1024*1024:raise ValueError("Backup quota; inspect local backups")
                backup_id=uuid.uuid4().hex
                backup=c.safe(backups/backup_id)
                with p.open("rb") as f,backup.open("xb") as out:shutil.copyfileobj(f,out,CHUNK);c.sync(out)
                if c.sha_file(backup)!=current:raise ValueError("Backup integrity")
            tmp=c.safe(p.with_name(".gateway-v8-"+uuid.uuid4().hex+".tmp"))
            try:
                with src.open("rb") as f,tmp.open("xb") as out:shutil.copyfileobj(f,out,CHUNK);c.sync(out)
                if c.sha_file(tmp)!=a["new_sha256"]:raise ValueError("Copy integrity")
                self.path(a["root_id"],a["path"],write=True)
                if (c.sha_file(p) if p.exists() else None)!=a["base_sha256"]:return {"state":"conflict","backup_id":backup_id}
                if current is None:
                    if os.name!="nt":raise ValueError("Windows no-overwrite create required")
                    os.rename(tmp,p)
                else:os.replace(tmp,p)
                if c.sha_file(p)!=a["new_sha256"]:raise RuntimeError("Post-write verification")
                return {"state":"applied","sha256":a["new_sha256"],"backup_id":backup_id}
            finally:
                if tmp.exists():tmp.unlink()
    def command(self,a):
        terminal_args(a)
        cwd=self.path(a["root_id"],a["cwd"],True,terminal=True)
        if not cwd.is_dir():raise ValueError("Working directory")
        exe=absolute(a["executable"])
        if not exe.is_file() or exe.suffix.casefold()!=".exe":raise ValueError("Executable")
        return exe,cwd,subprocess.list2cmdline([str(exe),*a["argv"]])
    def execute(self,op,a):
        validate(op,a)
        if op=="host_roots":return {"roots":[{"id":k,**v} for k,v in sorted(self.roots.items())],"locally_configured":True,**policy.MODE}
        if op=="host_file_list":return self.file_list(a["root_id"],a["path"])
        if op=="host_file_info":return self.info(self.path(a["root_id"],a["path"]))
        if op=="host_file_read":return self.read(a)
        if op=="host_file_snapshot":return self.snapshot(a)
        if op=="host_file_apply":return self.apply(a)
        d=TerminalLedger(self.base)
        if op=="host_terminal_submit":
            self.command(a);return d.submit(a)
        if op=="host_terminal_status":return d.status(a["job_id"])
        if op=="host_terminal_cancel":return d.cancel(a["job_id"])
        if op=="host_terminal_kick":return kick(d,a["job_id"])
        raise ValueError("Operation")
class TerminalLedger:
    def __init__(self,base=BASE):
        self.base=c.safe(base);self.base.mkdir(parents=True,exist_ok=True)
        self.db=c.safe(self.base/"terminal.sqlite3")
        with self.connect() as db:db.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,digest TEXT NOT NULL,args TEXT NOT NULL,state TEXT NOT NULL,result TEXT,updated TEXT NOT NULL)")
        with self.connect() as db:queue.initialize(db)
    @contextmanager
    def connect(self):
        c.safe(self.db)
        if self.db.exists():c.safe(self.db,True,True)
        d=sqlite3.connect(self.db,timeout=10);d.row_factory=sqlite3.Row
        try:
            d.execute("PRAGMA synchronous=FULL")
            with d:yield d
        finally:d.close()
    def status(self,i):
        c.ident(i)
        with self.connect() as d:r=d.execute("SELECT id,digest,state,result,updated FROM jobs WHERE id=?",(i,)).fetchone()
        if r is None:return {"state":"not_found"}
        v=dict(r);v["result"]=json.loads(v["result"]) if v["result"] else None
        return v
    def submit(self,a):
        terminal_args(a);i=a["job_id"];raw=canonical(a);h=hashlib.sha256(raw).hexdigest()
        return queue.submit(self,i,h,"INSERT INTO jobs VALUES(?,?,?,'accepted',NULL,?)",(i,h,raw.decode()))
    ttl=600
    lock="terminal-worker.lock"
    def wake(self,i):return kick(self,i)
    def recover(self):
        with self.connect() as d:
            d.execute("UPDATE jobs SET state='unknown',result=?,updated=? WHERE state='running'",(json.dumps({"error":"UnknownOutcomeDoNotReplay"}),utc()))
    def cancel(self,i):
        c.ident(i)
        with self.connect() as d:d.execute("UPDATE jobs SET state='cancelled',updated=? WHERE id=? AND state='accepted'",(utc(),i))
        return self.status(i)
    def claim(self):
        with self.connect() as d:
            d.execute("BEGIN IMMEDIATE")
            queue.expire(d,self.ttl)
            row=d.execute("SELECT * FROM jobs WHERE state='accepted' ORDER BY updated,id LIMIT 1").fetchone()
            if row is None:return None
            if d.execute("UPDATE jobs SET state='running',updated=? WHERE id=? AND state='accepted'",(utc(),row["id"])).rowcount!=1:raise RuntimeError("Claim")
            return dict(row)
    def finish(self,i,state,result):
        if state not in ("completed","denied","unknown"):raise ValueError("State")
        raw=canonical(result)
        if len(raw)>40000:state="unknown";raw=canonical({"error":"ResultBudgetExceededInspectLocally"})
        with self.connect() as d:
            if d.execute("UPDATE jobs SET state=?,result=?,updated=? WHERE id=? AND state='running'",(state,raw.decode(),utc(),i)).rowcount!=1:raise RuntimeError("Finish")
    def run_one(self,handler):
        return queue.drain(self,handler,1)
    def process(self,row,handler):
        try:
            a=json.loads(row["args"]);terminal_args(a)
            if a["job_id"]!=row["id"] or hashlib.sha256(canonical(a)).hexdigest()!=row["digest"]:raise ValueError("Request digest")
            state,result=handler(a)
            self.finish(row["id"],state,result)
        except Exception as e:self.finish(row["id"],"unknown",{"error":type(e).__name__,"automatic_replay":False})

def approved(a,host,ledger):
    def resolve():
        exe,cwd,cmd=host.command(a)
        return dict(kind="terminal",exe=str(exe),cwd=str(cwd),argv=a["argv"],command=cmd,
                    timeout_seconds=a["timeout_seconds"],root_id=a["root_id"],sha256=c.sha_file(exe))
    checked_task()
    scope=resolve()
    ticket=queue.context(ledger,a["job_id"])
    if not policy.authorize(ticket,resolve):
        return "denied",{"executed":False}
    checked_task()
    if ticket!=policy.ticket() or resolve()!=scope:
        return "denied",{"executed":False}
    return "completed",run_process(Path(scope["exe"]),Path(scope["cwd"]),a["argv"],a["timeout_seconds"])
def run_process(exe,cwd,argv,seconds):
    """Limited interactive-owner Windows job object. Process-tree/time/output bounds, NOT a filesystem sandbox."""
    policy.require_owner()
    import win32api,win32con,win32event,win32file,win32job,win32process,win32security
    flags=win32con.CREATE_SUSPENDED|win32con.CREATE_NO_WINDOW
    job=win32job.CreateJobObject(None,"Local\\GatewayTerminalV8-"+uuid.uuid4().hex)
    proc=thread=None;handles=[];started=time.monotonic()
    try:
        limits=win32job.QueryInformationJobObject(job,win32job.JobObjectExtendedLimitInformation)
        b=limits["BasicLimitInformation"]
        b["LimitFlags"]=win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE|win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS|win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
        b["ActiveProcessLimit"]=32;limits["JobMemoryLimit"]=2*1024*1024*1024
        win32job.SetInformationJobObject(job,win32job.JobObjectExtendedLimitInformation,limits)
        with tempfile.TemporaryDirectory(prefix="gateway-terminal-v8-") as td:
            out=Path(td)/"stdout";err=Path(td)/"stderr"
            sa=win32security.SECURITY_ATTRIBUTES();sa.bInheritHandle=True
            share=win32con.FILE_SHARE_READ|win32con.FILE_SHARE_WRITE
            for p in (out,err):
                handles.append(win32file.CreateFile(str(p),win32con.GENERIC_WRITE,share,sa,win32con.CREATE_NEW,win32con.FILE_ATTRIBUTE_NORMAL,None))
            handles.append(win32file.CreateFile("NUL",win32con.GENERIC_READ,share,sa,win32con.OPEN_EXISTING,win32con.FILE_ATTRIBUTE_NORMAL,None))
            startup=win32process.STARTUPINFO();startup.dwFlags|=win32con.STARTF_USESTDHANDLES
            startup.hStdOutput,startup.hStdError,startup.hStdInput=handles
            env_names={"SYSTEMROOT","WINDIR","TEMP","TMP","USERPROFILE","LOCALAPPDATA","APPDATA","PATH","PATHEXT","COMSPEC","HOMEDRIVE","HOMEPATH","NUMBER_OF_PROCESSORS","PROCESSOR_ARCHITECTURE","PROGRAMFILES","PROGRAMFILES(X86)","PROGRAMDATA","USERNAME"}
            env={k:v for k,v in os.environ.items() if k.upper() in env_names}
            proc,thread,pid,_=win32process.CreateProcess(str(exe),subprocess.list2cmdline([str(exe),*argv]),None,None,True,flags,env,str(cwd),startup)
            for h in handles:win32api.CloseHandle(h)
            handles.clear()
            try:win32job.AssignProcessToJobObject(job,proc)
            except Exception:
                win32process.TerminateProcess(proc,1);raise
            win32process.ResumeThread(thread)
            outcome="exited"
            while win32event.WaitForSingleObject(proc,100)!=win32event.WAIT_OBJECT_0:
                if time.monotonic()-started>=seconds:outcome="timeout";break
                if out.stat().st_size+err.stat().st_size>1024*1024:outcome="output_limit";break
            if out.stat().st_size+err.stat().st_size>1024*1024:outcome="output_limit"
            win32job.TerminateJobObject(job,1 if outcome!="exited" else 0)
            if win32event.WaitForSingleObject(proc,5000)!=win32event.WAIT_OBJECT_0:raise RuntimeError("Process termination unconfirmed")
            for _ in range(50):
                if win32job.QueryInformationJobObject(job,win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]==0:break
                time.sleep(.1)
            else:raise RuntimeError("Child process termination unconfirmed")
            def tail(p):
                size=p.stat().st_size
                with p.open("rb") as f:f.seek(max(0,size-3000));raw=f.read(3000)
                return {"text":raw.decode("utf-8",errors="replace"),"bytes":size,"truncated":size>len(raw)}
            return {"outcome":outcome,"exit_code":win32process.GetExitCodeProcess(proc),"stdout":tail(out),"stderr":tail(err),"elapsed_ms":round((time.monotonic()-started)*1000),"process_tree_stopped":True}
    finally:
        for h in handles:win32api.CloseHandle(h)
        win32api.CloseHandle(job)
        if thread:win32api.CloseHandle(thread)
        if proc:win32api.CloseHandle(proc)
def checked_task():
    return queue.checked_task(TASK,PY,ROOT,SCRIPT,PIN)
def kick(ledger,i):
    return queue.signal(ledger,i,checked_task)
def execute(op,a):
    from reservation_bridge import require_user
    require_user()
    return Host().execute(op,a)
def worker():
    checked_task()
    ledger=TerminalLedger()
    queue.drain(ledger,lambda a:approved(a,Host(),ledger))
if __name__=="__main__":
    if sys.argv[1:]:raise SystemExit(2)
    worker()

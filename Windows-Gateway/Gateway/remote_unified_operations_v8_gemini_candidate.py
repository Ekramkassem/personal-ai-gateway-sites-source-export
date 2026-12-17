"""V3 staged remote collaboration, isolated from existing Gateway artifacts.

Only explicit staging operations. Durable job identity prevents replay after a
crash. A running record without a receipt remains unknown, never retried.
"""
import base64,hashlib,json,sqlite3,uuid,os,stat,time
from pathlib import Path
from contextlib import contextmanager
import code_collaboration as c
import remote_gateway_catalog_candidate as catalog
import remote_desktop_jobs_candidate as desktop
import remote_host_access_v8_candidate as host
import remote_gemini_queue_candidate as gemini
from reliable_execution import canonical,exclusive,utc
ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"RemoteCollaboration"
CHUNK=24576
MAX_JOBS=10000
FIELDS={
 "artifact_offset":("sha256",),
 "artifact_put":("sha256","offset","data_base64"),
 "artifact_seal":("sha256","size"),
 "artifact_read":("sha256","offset"),
 "workspace_allocate":("workspace_id",),
 "workspace_snapshot":("workspace_id","path"),
 "workspace_apply":("workspace_id","path","base_sha256","new_sha256"),
 "workspace_mkdir":("workspace_id","path"),
 "workspace_list":("workspace_id","directory"),
 "workspace_search":("workspace_id","query","limit"),
 "workspace_move":("workspace_id","path","destination","expected_sha256"),
 "workspace_quarantine":("workspace_id","path","expected_sha256","trash_id"),
 "workspace_restore":("workspace_id","path","expected_sha256","trash_id"),
}
MUTATIONS={"artifact_put","artifact_seal","workspace_allocate","workspace_snapshot","workspace_apply","workspace_mkdir","workspace_move","workspace_quarantine","workspace_restore"}
FIELDS.update(catalog.FIELDS)
FIELDS.update(desktop.FIELDS)
FIELDS.update(host.FIELDS)
FIELDS.update(gemini.FIELDS)
MUTATIONS.update(catalog.MUTATIONS)
MUTATIONS.update(set(desktop.FIELDS)-desktop.READ)
MUTATIONS.update(host.MUTATIONS)
MUTATIONS.update(gemini.MUTATIONS)
def validate(op,args):
    if op in gemini.FIELDS:
        gemini.validate(op,args)
        if len(canonical(args))>40000:raise ValueError("Request budget")
        return hashlib.sha256(canonical({"operation":op,"args":args})).hexdigest()
    if op in host.FIELDS:
        host.validate(op,args)
        return hashlib.sha256(canonical({"operation":op,"args":args})).hexdigest()
    if op in catalog.FIELDS:
        catalog.validate(op,args)
        return hashlib.sha256(canonical({"operation":op,"args":args})).hexdigest()
    if op in desktop.FIELDS:
        desktop.validate(op,args)
        if len(canonical(args))>40000:raise ValueError("Request budget")
        return hashlib.sha256(canonical({"operation":op,"args":args})).hexdigest()
    if op not in FIELDS or not isinstance(args,dict) or set(args)!=set(FIELDS[op]):raise ValueError("Operation schema")
    if len(canonical(args))>40000:raise ValueError("Request budget")
    for k in ("sha256","new_sha256","base_sha256","expected_sha256"):
        if k in args and (k!="base_sha256" or args[k] is not None):c.digest(args[k])
    if "workspace_id" in args:c.ident(args["workspace_id"])
    if "offset" in args and (type(args["offset"])!=int or not 0<=args["offset"]<=c.MAX_BYTES):raise ValueError("Offset")
    if "size" in args and (type(args["size"])!=int or not 0<=args["size"]<=c.MAX_BYTES):raise ValueError("Size")
    if op=="artifact_put":
        v=args["data_base64"]
        if not isinstance(v,str) or not 1<=len(v)<=32768:raise ValueError("Chunk budget")
        raw=base64.b64decode(v,validate=True)
        if not 0<len(raw)<=CHUNK:raise ValueError("Chunk budget")
    if "path" in args:
        if op=="workspace_mkdir":
            # Reuse the existing code-path policy for directory components.
            c.rel(args["path"]+"/placeholder.txt")
        else:c.rel(args["path"])
    if "destination" in args:c.rel(args["destination"])
    if "trash_id" in args:c.ident(args["trash_id"])
    if "directory" in args and args["directory"]!="":c.rel(args["directory"]+"/placeholder.txt")
    if op=="workspace_search":
        q=args["query"]
        if not isinstance(q,str) or not 1<=len(q)<=128 or any(ord(ch)<32 for ch in q):raise ValueError("Query")
        if type(args["limit"])!=int or not 1<=args["limit"]<=30:raise ValueError("Limit")
    return hashlib.sha256(canonical({"operation":op,"args":args})).hexdigest()
def browse(s,op,a):
    i=a["workspace_id"]
    with s.workspace_lock(i):
        root=c.safe(s.work/i/"files",True)
        if op=="workspace_list":
            rel=a["directory"]
            d=c.safe(root/c.rel(rel+"/placeholder.txt").parent,True) if rel else root
            rows=[];seen=0
            with os.scandir(d) as entries:
                for e in entries:
                    seen+=1
                    if seen>100:break
                    try:
                        q=c.safe(Path(e.path),True)
                        info=q.stat()
                        name=q.relative_to(root).as_posix()
                        if stat.S_ISDIR(info.st_mode):
                            c.rel(name+"/placeholder.txt")
                            rows.append({"path":name,"type":"directory"})
                        elif stat.S_ISREG(info.st_mode) and info.st_nlink==1:
                            c.rel(name)
                            rows.append({"path":name,"type":"file","size":info.st_size})
                    except (ValueError,OSError):continue
            return {"entries":rows,"truncated":seen>100}
        # Literal, case-insensitive search with independent time, bytes,
        # directory-entry, file, and result budgets. Never follows reparse points.
        stack=[root];hits=[];seen=files=used=0;skipped=0;cut=False
        end=time.monotonic()+4
        needle=a["query"].casefold()
        while stack and not cut:
            d=stack.pop()
            with os.scandir(c.safe(d,True)) as entries:
                for e in entries:
                    seen+=1
                    if seen>1000 or time.monotonic()>=end:cut=True;break
                    try:
                        q=c.safe(Path(e.path),True)
                        name=q.relative_to(root).as_posix()
                        info=q.stat()
                        if stat.S_ISDIR(info.st_mode):
                            c.rel(name+"/placeholder.txt");stack.append(q);continue
                        c.rel(name);c.safe(q,True,True)
                        if info.st_size>1048576:skipped+=1;continue
                        if files>=100 or used+info.st_size>4194304:cut=True;break
                        files+=1
                        with q.open("rb") as f:
                            opened=os.fstat(f.fileno())
                            if (opened.st_dev,opened.st_ino)!=(info.st_dev,info.st_ino) or opened.st_nlink!=1:raise ValueError("Changed")
                            raw=f.read(info.st_size+1)
                        used+=len(raw)
                        if len(raw)!=info.st_size:skipped+=1;continue
                        txt=raw.decode("utf-8")
                        for line_no,line in enumerate(txt.splitlines(),1):
                            if time.monotonic()>=end:cut=True;break
                            if needle in line.casefold():
                                # Return locations, not unrelated source content.
                                hits.append({"path":name,"line":line_no})
                                if len(hits)>=a["limit"]:cut=True;break
                        if cut:break
                    except (ValueError,OSError):skipped+=1
        return {"matches":hits,"files_scanned":files,"bytes_scanned":used,"skipped":skipped,"truncated":cut}
def relocate(s,op,a):
    i=a["workspace_id"];expected=a["expected_sha256"]
    with s.workspace_lock(i):
        path=s.target(i,a["path"])
        if op=="workspace_move":
            src=path;dst=s.target(i,a["destination"])
            if str(src).casefold()==str(dst).casefold():raise ValueError("Same path")
        else:
            trash=c.safe(s.work/i/"quarantine")
            trash.mkdir(exist_ok=True)
            c.safe(trash,True)
            q=c.safe(trash/c.ident(a["trash_id"]))
            src,dst=(path,q) if op=="workspace_quarantine" else (q,path)
        c.safe(dst.parent,True)
        if dst.exists():return {"state":"conflict","reason":"destination_exists"}
        if not src.exists():return {"state":"conflict","reason":"source_missing"}
        if c.sha_file(src)!=expected:return {"state":"conflict","reason":"digest_mismatch"}
        # Windows rename refuses an existing destination. No permanent deletion.
        if os.name!="nt":raise ValueError("Windows required")
        os.rename(src,dst)
        if c.sha_file(dst)!=expected or src.exists():raise RuntimeError("Move verification")
        out={"state":{"workspace_move":"moved","workspace_quarantine":"quarantined","workspace_restore":"restored"}[op],"sha256":expected,"path":a["path"]}
        if "destination" in a:out["destination"]=a["destination"]
        if "trash_id" in a:out["trash_id"]=a["trash_id"]
        return out
EXECUTION_MUTATIONS = {"host_terminal_submit","desktop_job_submit","host_terminal_cancel",
                       "desktop_job_cancel","host_terminal_kick","desktop_job_kick"}

@contextmanager
def mutation_lock(base, op):
    from contextlib import ExitStack
    with ExitStack() as stack:
        deadline=time.monotonic()+10
        while True:
            try:
                stack.enter_context(exclusive(base/"mutation.lock",base))
                break
            except OSError:
                if op not in EXECUTION_MUTATIONS or time.monotonic()>=deadline:raise
                time.sleep(.025)
        yield

class Remote:
    def __init__(self,base=BASE):
        self.base=c.safe(base)
        self.base.mkdir(exist_ok=True)
        self.store=c.Collaboration(self.base/"store")
        self.db=c.safe(self.base/"ledger.sqlite3")
        with self.connect() as d:
            d.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,digest TEXT NOT NULL,state TEXT NOT NULL,result TEXT,updated TEXT NOT NULL)")
            d.execute("CREATE TABLE IF NOT EXISTS execution_receipts(id TEXT PRIMARY KEY)")
    @contextmanager
    def connect(self):
        c.safe(self.db)
        if self.db.exists():c.safe(self.db,True,True)
        d=sqlite3.connect(self.db,timeout=2)
        try:
            d.execute("PRAGMA synchronous=FULL")
            with d:yield d
        finally:d.close()
    def execute(self,op,a):
        if op in gemini.FIELDS:return gemini.execute(op,a,self.store)
        if op in host.FIELDS:return host.execute(op,a)
        if op in catalog.FIELDS:return catalog.execute(op,a)
        if op in desktop.FIELDS:return desktop.execute(op,a)
        s=self.store
        if op=="artifact_offset":return s.offset(a["sha256"])
        if op=="artifact_put":return s.put_b64(a["sha256"],a["offset"],a["data_base64"])
        if op=="artifact_seal":return s.seal(a["sha256"],a["size"])
        if op=="artifact_read":
            h=a["sha256"];p=s.blob(h);size=p.stat().st_size;offset=a["offset"]
            if offset>size or size>c.MAX_BYTES:raise ValueError("Offset")
            with p.open("rb") as f:f.seek(offset);data=f.read(CHUNK)
            return {"sha256":h,"size":size,"offset":offset,"next_offset":offset+len(data),"data":base64.b64encode(data).decode("ascii"),"chunk_sha256":hashlib.sha256(data).hexdigest(),"eof":offset+len(data)==size}
        if op=="workspace_allocate":return s.allocate(a["workspace_id"])
        if op=="workspace_snapshot":return s.snapshot(a["workspace_id"],a["path"])
        if op=="workspace_apply":return s.apply(a["workspace_id"],a["path"],a["base_sha256"],a["new_sha256"])
        if op=="workspace_mkdir":
            i=a["workspace_id"];rel=c.rel(a["path"]+"/placeholder.txt").parent
            with s.workspace_lock(i):
                root=c.safe(s.work/i/"files",True)
                dest=c.safe(root/rel)
                c.safe(dest.parent,True)
                dest.mkdir(exist_ok=True)
                c.safe(dest,True)
                if not dest.is_dir():raise ValueError("Not a directory")
                return {"path":a["path"],"created_or_present":True}
        if op in ("workspace_list","workspace_search"):
            return browse(s,op,a)
        if op in ("workspace_move","workspace_quarantine","workspace_restore"):
            return relocate(s,op,a)
        raise ValueError("Unsupported operation")
    def run(self,jid,op,args):
        if not isinstance(jid,str) or str(uuid.UUID(jid))!=jid:raise ValueError("Job identity")
        digest=validate(op,args)
        if op not in MUTATIONS:return {"ok":True,"data":self.execute(op,args)}
        # One writer at a time, including duplicate detection and receipt.
        with mutation_lock(self.base,op):
            with self.connect() as d:
                d.execute("BEGIN IMMEDIATE")
                row=d.execute("SELECT digest,state,result FROM jobs WHERE id=?",(jid,)).fetchone()
                if row:
                    if row[0]!=digest:return {"ok":False,"error":"ConflictingJobIdentity"}
                    if row[1]=="completed":return json.loads(row[2])
                    return {"ok":False,"error":"UnknownOutcomeDoNotReplay"}
                if op in EXECUTION_MUTATIONS:
                    d.execute("INSERT INTO execution_receipts VALUES(?)",(jid,))
                elif d.execute("SELECT COUNT(*) FROM jobs LEFT JOIN execution_receipts USING(id) WHERE execution_receipts.id IS NULL").fetchone()[0]>=MAX_JOBS:raise ValueError("Ledger quota")
                d.execute("INSERT INTO jobs VALUES(?,?,'running',NULL,?)",(jid,digest,utc()))
            try:
                v={"ok":True,"data":self.execute(op,args)}
                raw=canonical(v)
                if len(raw)>48000:raise ValueError("Result budget")
            except Exception:
                # Cannot assume an exception happened before the write.
                return {"ok":False,"error":"UnknownOutcomeDoNotReplay"}
            with self.connect() as d:
                if d.execute("UPDATE jobs SET state='completed',result=?,updated=? WHERE id=? AND state='running' AND digest=?",(raw.decode(),utc(),jid,digest)).rowcount!=1:raise RuntimeError("Receipt commit")
            return v
def result(jid,op,args,base=BASE):
    try:
        validate(op,args)
        v=Remote(base).run(jid,op,args)
        if len(canonical(v))>48000:raise ValueError("Result budget")
        return v
    except Exception as e:
        # Keep the persistent poller alive for unexpected read/validation failures.
        # Mutation exceptions are already converted to UnknownOutcomeDoNotReplay by Remote.run.
        return {"ok":False,"error":type(e).__name__}

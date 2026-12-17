"""Optional, bounded code collaboration primitives, limited-user only.

Artifacts are content-addressed, with resumable exact-offset transfer and digest
verification. Workspace writes are confined to explicitly allocated staging
directories. CAS + atomic replace protects cooperating writers, not arbitrary
external editors. No provider, shell, network, or production-file changes.
"""
import base64, binascii, hashlib, os, re, shutil, stat, uuid
from pathlib import Path
from contextlib import contextmanager
from reliable_execution import exclusive
ROOT=Path(__file__).resolve().parent.parent
BASE=ROOT/"Logs/CodeCollaboration"
CHUNK=65536
MAX_BYTES=64*1024*1024
MAX_STORE=256*1024*1024
MAX_FILES=256
HEX=re.compile(r"[0-9a-f]{64}")
ID=re.compile(r"[0-9a-f]{32}")
PART=re.compile(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,95}")
CODE={".py",".cs",".js",".cjs",".ts",".tsx",".jsx",".html",".css",".md",".txt",".json",".xaml",".csproj",".xml",".c",".cpp",".h",".hpp",".rs",".go",".java",".sql",".toml",".yaml",".yml"}
DENY={"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))}
def digest(v):
    if not isinstance(v,str) or not HEX.fullmatch(v):raise ValueError("Invalid SHA-256")
    return v
def ident(v):
    if not isinstance(v,str) or not ID.fullmatch(v):raise ValueError("Invalid workspace ID")
    return v
def safe(p,exists=False,file=False):
    p=Path(p).absolute()
    for q in (p,*p.parents):
        try:s=q.lstat()
        except FileNotFoundError:
            if q==p and exists:raise
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s,"st_file_attributes",0)&0x400:raise ValueError("Reparse point")
    if file:
        s=p.stat()
        if not stat.S_ISREG(s.st_mode):raise ValueError("Not a regular file")
    return p
def rel(v):
    if not isinstance(v,str) or len(v)>384 or "\\" in v or ":" in v:raise ValueError("Invalid relative path")
    parts=v.split("/")
    if not parts or len(parts)>12 or any(not PART.fullmatch(x) or x.endswith((".", " ")) or x.split(".")[0].upper() in DENY or x.lower() in {"credentials","secrets","auth","config","node_modules"} for x in parts):
        raise ValueError("Denied path")
    if Path(parts[-1]).suffix.lower() not in CODE or any(x.lower().startswith(("secret","credential","token","auth","password")) for x in parts):raise ValueError("Denied file")
    return Path(*parts)
def sha_file(p):
    safe(p,True,True)
    before=signature(p)
    if before[0]>MAX_BYTES:raise ValueError("File budget")
    h=hashlib.sha256();size=0
    with p.open("rb") as f:
        while chunk:=f.read(CHUNK):
            size+=len(chunk)
            if size>before[0]:raise ValueError("File changed")
            h.update(chunk)
    if size!=before[0] or signature(p)!=before:raise ValueError("File changed")
    return h.hexdigest()
def signature(p):
    s=p.stat()
    return s.st_size,s.st_mtime_ns,s.st_dev,s.st_ino
def sync(f):
    f.flush();os.fsync(f.fileno())
class Collaboration:
    def __init__(self,base=BASE):
        self.base=safe(base)
        self.base.mkdir(exist_ok=True)
        self.blobs=self.base/"artifacts";self.parts=self.base/"incoming";self.work=self.base/"workspaces"
        for d in (self.blobs,self.parts,self.work):safe(d).mkdir(exist_ok=True)
    @contextmanager
    def lock(self,p):
        safe(p)
        with exclusive(p,self.base):yield
    def blob(self,h,required=True):
        p=safe(self.blobs/digest(h),required,required)
        return p
    def quota(self,addition=0,new=False):
        total=0;count=0
        for d in (self.blobs,self.parts):
            for p in d.iterdir():
                safe(p,True,True)
                count+=1;total+=p.stat().st_size
                if count>MAX_FILES or total+addition>MAX_STORE:raise ValueError("Artifact store quota")
        if count+int(new)>MAX_FILES or total+addition>MAX_STORE:raise ValueError("Artifact store quota")
    def offset(self,h):
        h=digest(h);b=self.blob(h,False);p=safe(self.parts/h)
        with self.lock(self.base/"artifact.lock"):
            if b.exists():return {"sha256":h,"offset":safe(b,True,True).stat().st_size,"sealed":True}
            return {"sha256":h,"offset":safe(p,True,True).stat().st_size if p.exists() else 0,"sealed":False}
    def put(self,h,offset,data):
        h=digest(h)
        if type(offset) is not int or not 0<=offset<=MAX_BYTES or not isinstance(data,bytes) or not 0<len(data)<=CHUNK or offset+len(data)>MAX_BYTES:raise ValueError("Invalid chunk")
        with self.lock(self.base/"artifact.lock"):
            b=self.blob(h,False);p=safe(self.parts/h)
            if b.exists():
                with safe(b,True,True).open("rb") as f:f.seek(offset);old=f.read(len(data))
                if old!=data:raise ValueError("Sealed artifact differs")
                return {"sha256":h,"offset":b.stat().st_size,"sealed":True,"duplicate":True}
            size=safe(p,True,True).stat().st_size if p.exists() else 0
            if offset<size:
                with p.open("rb") as f:f.seek(offset);old=f.read(len(data))
                if old!=data:raise ValueError("Conflicting retry")
                return {"sha256":h,"offset":size,"sealed":False,"duplicate":True}
            if offset!=size:raise ValueError("Noncontiguous chunk")
            self.quota(len(data),new=not p.exists())
            with p.open("ab" if p.exists() else "xb") as f:f.write(data);sync(f)
            return {"sha256":h,"offset":size+len(data),"sealed":False,"duplicate":False}
    def seal(self,h,size):
        h=digest(h)
        if type(size) is not int or not 0<=size<=MAX_BYTES:raise ValueError("Invalid size")
        with self.lock(self.base/"artifact.lock"):
            b=self.blob(h,False);p=safe(self.parts/h)
            if b.exists():
                if b.stat().st_size!=size or sha_file(b)!=h:raise ValueError("Sealed artifact integrity mismatch")
                return {"sha256":h,"size":size,"sealed":True,"duplicate":True}
            if size==0 and not p.exists():
                if h!=hashlib.sha256(b"").hexdigest():raise ValueError("Artifact digest mismatch")
                self.quota(new=True)
                with p.open("xb") as f:sync(f)
            safe(p,True,True)
            if p.stat().st_size!=size or sha_file(p)!=h:raise ValueError("Artifact digest or length mismatch")
            os.replace(p,b)
            return {"sha256":h,"size":size,"sealed":True,"duplicate":False}
    def chunk(self,h,offset=0):
        h=digest(h)
        if type(offset) is not int or offset<0:raise ValueError("Invalid offset")
        b=self.blob(h);size=b.stat().st_size
        if offset>size or size>MAX_BYTES:raise ValueError("Offset or size")
        # Receivers must verify aggregate SHA-256 after collecting chunks.
        with b.open("rb") as f:f.seek(offset);v=f.read(CHUNK)
        return {"sha256":h,"size":size,"offset":offset,"next_offset":offset+len(v),"chunk_sha256":hashlib.sha256(v).hexdigest(),"data":base64.b64encode(v).decode("ascii"),"eof":offset+len(v)==size}
    def put_b64(self,h,offset,data):
        if not isinstance(data,str) or len(data)>((CHUNK+2)//3)*4:raise ValueError("Invalid base64 size")
        try:raw=base64.b64decode(data,validate=True)
        except (ValueError,binascii.Error):raise ValueError("Invalid base64")
        return self.put(h,offset,raw)
    def allocate(self,i):
        d=safe(self.work/ident(i))
        with self.lock(self.base/"workspace.lock"):
            if d.exists():raise FileExistsError("Workspace ID already allocated")
            d.mkdir();(d/"files").mkdir()
        return {"workspace":i,"allocated":True}
    def target(self,i,name):
        d=safe(self.work/ident(i)/"files",True)
        return safe(d/rel(name))
    def workspace_lock(self,i):
        return self.lock(safe(self.work/ident(i),True)/"write.lock")
    def snapshot(self,i,name):
        with self.workspace_lock(i):
            p=self.target(i,name);safe(p,True,True)
            before=signature(p);size=before[0]
            if size>MAX_BYTES:raise ValueError("File budget")
            h=sha_file(p);offset=self.offset(h)
            if not offset["sealed"]:
                with p.open("rb") as f:
                    at=0
                    while data:=f.read(CHUNK):
                        if at+len(data)>size:raise ValueError("Source changed")
                        # Exact retry verifies an already uploaded prefix.
                        self.put(h,at,data);at+=len(data)
                    if at!=size:raise ValueError("Source changed")
                if signature(p)!=before or sha_file(p)!=h:raise ValueError("Source changed")
                self.seal(h,size)
            if signature(p)!=before or sha_file(p)!=h:raise ValueError("Source changed")
            return {"workspace":i,"path":name,"sha256":h,"size":size}
    def apply(self,i,name,base_sha,new_sha):
        new_sha=digest(new_sha)
        if base_sha is not None:base_sha=digest(base_sha)
        with self.workspace_lock(i):
            p=self.target(i,name);b=self.blob(new_sha);size=b.stat().st_size
            if size>MAX_BYTES or sha_file(b)!=new_sha:raise ValueError("Artifact integrity mismatch")
            current=sha_file(p) if p.exists() else None
            if current==new_sha:return {"state":"already_present","sha256":new_sha,"path":name}
            if current!=base_sha:return {"state":"conflict","current_sha256":current,"path":name}
            safe(p.parent,True)
            tmp=safe(p.with_name(".gateway-"+uuid.uuid4().hex+".tmp"))
            try:
                with b.open("rb") as src,tmp.open("xb") as dst:
                    shutil.copyfileobj(src,dst,CHUNK);sync(dst)
                if sha_file(tmp)!=new_sha:raise ValueError("Copy digest mismatch")
                # Check again immediately before replace; cooperative locks do not
                # protect against a program ignoring this protocol.
                if (sha_file(p) if p.exists() else None)!=base_sha:return {"state":"conflict","path":name}
                os.replace(tmp,p)
                if sha_file(p)!=new_sha:raise RuntimeError("Post-replace verification failed")
                return {"state":"applied","sha256":new_sha,"path":name}
            finally:
                if tmp.exists():tmp.unlink()

"""Isolated Git collaboration repositories and multi-file proposals.

Never points Git at the production repository. No arbitrary Git arguments,
network, hooks, shell, model code execution or automatic production deployment.
All writes are limited to explicitly provisioned isolated repositories.
"""
import os, subprocess, hashlib, json, re, uuid
from pathlib import Path
from contextlib import contextmanager
import code_collaboration as coll
import reliable_execution as r
ROOT=coll.ROOT
BASE=ROOT/"Logs/ParallelWorkspace"
GIT=Path(r"C:\Users\YOSIF\AppData\Local\MinGit\cmd\git.exe")
OID=re.compile("[0-9a-f]{40}")
MAX_FILES=32
MAX_TOTAL=4*1024*1024
MAX_FILE=256*1024

def oid(v):
    if not isinstance(v,str) or not OID.fullmatch(v):raise ValueError("Invalid commit")
    return v
def sha(b):return hashlib.sha256(b).hexdigest()
def allowed(name):
    p=coll.rel(name)
    if len(p.parts)>6 or any(x.lower() in {".git","git","hooks"} for x in p.parts):raise ValueError("Path denied")
    return p
def git_env():
    e={k:v for k,v in os.environ.items() if k.upper() in {"SYSTEMROOT","WINDIR","SYSTEMDRIVE","PATH","PATHEXT","TEMP","TMP","USERPROFILE","LOCALAPPDATA","APPDATA","HOMEDRIVE","HOMEPATH","COMSPEC","USERNAME","USERDOMAIN","PROGRAMDATA","PROGRAMFILES","PROGRAMFILES(X86)"}}
    e.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,GIT_TERMINAL_PROMPT="0",GIT_OPTIONAL_LOCKS="0",GIT_ALLOW_PROTOCOL="",GIT_AUTHOR_NAME="Gateway",GIT_AUTHOR_EMAIL="gateway@local.invalid",GIT_COMMITTER_NAME="Gateway",GIT_COMMITTER_EMAIL="gateway@local.invalid")
    return e
class Workspaces:
    def __init__(self,base=BASE,store=None):
        self.base=coll.safe(base);self.base.mkdir(exist_ok=True)
        self.store=store if store is not None else coll.Collaboration()
    def project(self,i):
        return coll.safe(self.base/coll.ident(i))
    def lane(self,i,j):
        return coll.safe(self.project(i)/"lanes"/coll.ident(j),True)
    def main(self,i):
        return coll.safe(self.project(i)/"main",True)
    def lock(self,i):
        return r.exclusive(self.project(i)/"repo.lock",self.base)
    def lane_lock(self,i,j):
        return r.exclusive(self.project(i)/("lane-"+coll.ident(j)+".lock"),self.base)
    def git(self,cwd,*args,ok=(0,)):
        cwd=coll.safe(cwd,True)
        if not cwd.is_relative_to(self.base):raise ValueError("Outside isolated repo")
        if not GIT.is_file() or sha(GIT.read_bytes())!="177bc8a9af84fa3a400c694c975fda731d048279c074e1a93947ce8b067ebb48":raise RuntimeError("Pinned Git unavailable or changed")
        p=subprocess.run([str(GIT),"-c","core.hooksPath=NUL","-c","core.autocrlf=false","-c","core.fsmonitor=false","-c","protocol.allow=never",*args],cwd=cwd,env=git_env(),stdin=subprocess.DEVNULL,capture_output=True,timeout=12,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if p.returncode not in ok:raise RuntimeError("Git operation failed: "+args[0]+" ("+str(p.returncode)+")")
        if len(p.stdout)>MAX_TOTAL:raise ValueError("Git output budget")
        return p.returncode,p.stdout
    def head(self,cwd):return oid(self.git(cwd,"rev-parse","HEAD")[1].decode().strip())
    def clean(self,cwd):
        if self.git(cwd,"status","--porcelain=v1","--untracked-files=all")[1]:raise ValueError("Workspace has uncommitted changes")
    def files(self,cwd):
        names=self.git(cwd,"ls-files","-z")[1].decode("utf-8").split("\0")
        out={}
        for name in filter(None,names):
            p=coll.safe(cwd/allowed(name),True,True)
            if p.stat().st_size>MAX_FILE:raise ValueError("File budget")
            out[name]=sha(p.read_bytes())
        if not out or len(out)>MAX_FILES or sum((cwd/allowed(n)).stat().st_size for n in out)>MAX_TOTAL:raise ValueError("Workspace budget")
        return out
    def create(self,i,entries):
        coll.ident(i)
        if not isinstance(entries,dict) or not 1<=len(entries)<=MAX_FILES:raise ValueError("File count")
        paths={};total=0
        for name,h in entries.items():
            p=allowed(name)
            if str(p).casefold() in paths:raise ValueError("Case conflict")
            b=self.store.blob(coll.digest(h));raw=b.read_bytes()
            if len(raw)>MAX_FILE or sha(raw)!=h:raise ValueError("Artifact invalid")
            total+=len(raw)
            if total>MAX_TOTAL:raise ValueError("Project budget")
            paths[str(p).casefold()]=(p,raw)
        q=self.project(i);q.mkdir(exist_ok=False);main=q/"main";main.mkdir();(q/"lanes").mkdir()
        with self.lock(i):
            self.git(main,"init","-b","main")
            for p,raw in paths.values():
                dst=coll.safe(main/p);dst.parent.mkdir(parents=True,exist_ok=True)
                with dst.open("xb") as f:f.write(raw)
            self.git(main,"add","--",*[p.as_posix() for p,_ in paths.values()])
            self.git(main,"commit","--no-verify","-m","Gateway isolated base")
            self.clean(main)
            return {"project":i,"head":self.head(main),"files":self.files(main)}
    def fork(self,i,j,base):
        oid(base);coll.ident(j);main=self.main(i)
        with self.lock(i):
            self.clean(main)
            if self.head(main)!=base:raise ValueError("Main changed")
            dest=coll.safe(self.project(i)/"lanes"/j)
            if dest.exists():raise FileExistsError("Lane exists")
            self.git(main,"worktree","add","-b","lane-"+j,str(dest),base)
            self.clean(dest)
            return {"project":i,"lane":j,"head":self.head(dest),"files":self.files(dest)}
    def apply(self,i,j,base,replacements):
        """Apply all replacements to one lane and commit. Refuses stale bases.
        Failed writes restore only owned tracked files; never merge production."""
        oid(base);cwd=self.lane(i,j)
        if not isinstance(replacements,dict) or not 1<=len(replacements)<=MAX_FILES:raise ValueError("Replacement count")
        with self.lane_lock(i,j):
            self.clean(cwd)
            if self.head(cwd)!=base:return {"state":"conflict","head":self.head(cwd)}
            current=self.files(cwd);staged=[]
            for name,v in replacements.items():
                if name not in current or not isinstance(v,dict) or set(v)!={"base_sha256","new_sha256"} or current[name]!=v["base_sha256"]:raise ValueError("Base mismatch")
                h=coll.digest(v["new_sha256"]);raw=self.store.blob(h).read_bytes()
                if len(raw)>MAX_FILE or sha(raw)!=h:raise ValueError("Invalid replacement")
                if name.lower().endswith(".py"):compile(raw,name,"exec",dont_inherit=True)
                p=coll.safe(cwd/allowed(name),True,True)
                staged.append((p,name,raw))
            updated_sizes={name:len(raw) for _,name,raw in staged}
            if sum(updated_sizes.get(name,(cwd/allowed(name)).stat().st_size) for name in current)>MAX_TOTAL:raise ValueError("Replacement budget")
            try:
                for p,name,raw in staged:
                    tmp=coll.safe(p.with_name(".gateway-"+uuid.uuid4().hex+".tmp"))
                    try:
                        with tmp.open("xb") as f:f.write(raw);coll.sync(f)
                        if sha(p.read_bytes())!=current[name]:raise ValueError("External edit")
                        os.replace(tmp,p)
                    finally:
                        if tmp.exists():tmp.unlink()
                self.git(cwd,"add","--",*[name for _,name,_ in staged])
                if not self.git(cwd,"diff","--cached","--name-only")[1]:return {"state":"unchanged","head":base}
                self.git(cwd,"commit","--no-verify","-m","Gateway reviewed lane proposal")
            except Exception:
                # Do not discard arbitrary external edits. An interrupted lane is
                # quarantined for review; main is untouched.
                raise
            self.clean(cwd)
            return {"state":"committed","head":self.head(cwd),"files":self.files(cwd)}
    def merge(self,i,j,main_base,lane_head):
        """Merge reviewed commit only into isolated main; conflict abort.
        No production repo writes, no force, no automatic conflict resolution."""
        oid(main_base);oid(lane_head);main=self.main(i);lane=self.lane(i,j)
        with self.lock(i),self.lane_lock(i,j):
            self.clean(main);self.clean(lane)
            if self.head(main)!=main_base or self.head(lane)!=lane_head:return {"state":"stale","head":self.head(main)}
            before=self.files(main);other=self.files(lane)
            if set(before)!=set(other):raise ValueError("Unexpected file set")
            code,_=self.git(main,"merge","--no-ff","--no-commit",lane_head,ok=(0,1))
            if code:
                self.git(main,"merge","--abort")
                self.clean(main)
                if self.head(main)!=main_base or self.files(main)!=before:raise RuntimeError("Merge rollback unverified")
                return {"state":"conflict","head":main_base}
            try:
                merged=self.files(main)
                for name in merged:
                    if name.lower().endswith(".py"):compile((main/allowed(name)).read_bytes(),name,"exec",dont_inherit=True)
                if (main/".git/MERGE_HEAD").exists():self.git(main,"commit","--no-verify","-m","Gateway reviewed isolated merge")
            except Exception:
                if (main/".git/MERGE_HEAD").exists():self.git(main,"merge","--abort")
                raise
            self.clean(main)
            return {"state":"merged","head":self.head(main),"files":self.files(main)}

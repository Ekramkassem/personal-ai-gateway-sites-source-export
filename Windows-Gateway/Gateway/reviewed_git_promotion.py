"""Review branch promotion using a private Git index and exact object identities.

Never updates the checked-out branch, index, working tree, remote, or existing
review branch. Deployment remains a separate reviewed release operation.
"""
import os,subprocess,uuid,hashlib,json
from pathlib import Path
import code_collaboration as c
import parallel_workspace as w
import reliable_execution as r
ROOT=c.ROOT
BASE=ROOT/"Logs/ReviewedGitPromotion"
ZERO="0"*40

class Promotion:
    def __init__(self,repo=ROOT,base=BASE,store=None):
        self.repo=c.safe(repo,True);self.base=c.safe(base);self.base.mkdir(exist_ok=True)
        self.store=store if store is not None else c.Collaboration()
        if self.repo!=ROOT and not self.repo.is_relative_to(self.base):raise ValueError("Repository not approved")
        c.safe(self.repo/".git",True)
    def git(self,*args,index=None,stdin=None,ok=(0,)):
        if w.sha(w.GIT.read_bytes())!="177bc8a9af84fa3a400c694c975fda731d048279c074e1a93947ce8b067ebb48":raise RuntimeError("Git changed")
        e=w.git_env()
        if index is not None:e["GIT_INDEX_FILE"]=str(c.safe(index))
        v=subprocess.run([str(w.GIT),"-c","core.hooksPath=NUL","-c","core.autocrlf=false","-c","core.fsmonitor=false","-c","commit.gpgsign=false","-c","protocol.allow=never",*args],cwd=self.repo,env=e,input=stdin,capture_output=True,timeout=15,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        if v.returncode not in ok:raise RuntimeError("Git "+args[0]+" failed ("+str(v.returncode)+")")
        if len(v.stdout)>4*1024*1024:raise ValueError("Output budget")
        return v.returncode,v.stdout
    def head(self):return w.oid(self.git("rev-parse","HEAD")[1].decode().strip())
    def entry(self,commit,path):
        w.oid(commit);w.allowed(path)
        raw=self.git("ls-tree","-z",commit,"--",path)[1]
        if not raw:return None
        if raw.count(b"\0")!=1:raise ValueError("Ambiguous tree path")
        meta,name=raw[:-1].split(b"\t",1);mode,kind,oid=meta.decode().split()
        if name.decode("utf-8")!=path or kind!="blob" or mode not in ("100644","100755"):raise ValueError("Unsupported tree entry")
        raw=self.git("cat-file","blob",w.oid(oid))[1]
        if len(raw)>w.MAX_FILE:raise ValueError("Base file budget")
        return {"mode":mode,"sha256":w.sha(raw)}
    def inspect(self,paths):
        if not isinstance(paths,list) or not 1<=len(paths)<=w.MAX_FILES or len(set(paths))!=len(paths):raise ValueError("Path count")
        head=self.head();entries={}
        for path in paths:
            self.path(path);entries[path]=self.entry(head,path)
        return {"head":head,"entries":entries}
    def path(self,path):
        p=w.allowed(path)
        if len(p.parts)<2 or p.parts[0]!="Gateway" or p.suffix.lower() not in (".py",".md",".json",".cs",".xaml",".csproj",".cjs",".js"):raise ValueError("Only Gateway source paths")
        if any(x.casefold() in {".git","credentials","secrets","auth","config","logs","memory"} for x in p.parts):raise ValueError("Protected path")
        return p
    def promote(self,i,base,source_project,source_head,replacements,review_digest):
        c.ident(i);w.oid(base);c.ident(source_project);w.oid(source_head);c.digest(review_digest)
        if not isinstance(replacements,dict) or not 1<=len(replacements)<=w.MAX_FILES:raise ValueError("Replacement count")
        # Review digest binds exact source project, source commit, target base, and artifacts.
        expected=hashlib.sha256(r.canonical({"project":source_project,"head":source_head,"base":base,"replacements":replacements})).hexdigest()
        if expected!=review_digest:raise ValueError("Review identity mismatch")
        ws=w.Workspaces(store=self.store);source=ws.main(source_project)
        with ws.lock(source_project):
            ws.clean(source)
            if ws.head(source)!=source_head:raise ValueError("Reviewed source changed")
            actual=ws.files(source)
            if set(replacements)-set(actual):raise ValueError("Source paths unavailable")
            prepared=[];total=0
            for path,v in replacements.items():
                self.path(path)
                if not isinstance(v,dict) or set(v)!={"base_sha256","new_sha256"}:raise ValueError("Invalid replacement")
                if v["base_sha256"] is not None:c.digest(v["base_sha256"])
                h=c.digest(v["new_sha256"])
                if actual[path]!=h:raise ValueError("Reviewed source digest mismatch")
                raw=c.safe(source/w.allowed(path),True,True).read_bytes()
                if w.sha(raw)!=h or len(raw)>w.MAX_FILE:raise ValueError("Source changed")
                if path.endswith(".py"):compile(raw,path,"exec",dont_inherit=True)
                total+=len(raw);prepared.append((path,v,raw))
            if total>w.MAX_TOTAL:raise ValueError("Source budget")
        ref="refs/heads/gateway-review/"+i
        folder=c.safe(self.base/i);folder.mkdir(exist_ok=True)
        with r.exclusive(folder/"promotion.lock",self.base):
            request=folder/"request.json";receipt=folder/"receipt.json"
            if request.exists():
                old=r.read_json(request,self.base,65536)
                if old.get("digest")!=expected:raise ValueError("Promotion identity conflict")
                if receipt.exists():
                    v=r.read_json(receipt,self.base,65536)
                    actual=self.git("rev-parse","--verify",ref,ok=(0,128))
                    if actual[0]!=0 or actual[1].decode().strip()!=v["commit"]:raise RuntimeError("Review branch changed")
                    return {**v,"duplicate":True}
                return {"state":"unknown","id":i,"ref":ref,"replay_allowed":False}
            if self.head()!=base:return {"state":"stale","head":self.head()}
            if self.git("rev-parse","--verify",ref,ok=(0,128))[0]==0:raise ValueError("Review ref exists")
            for path,v,_ in prepared:
                old=self.entry(base,path)
                if (old["sha256"] if old else None)!=v["base_sha256"]:raise ValueError("Production base mismatch")
            r.atomic(request,{"id":i,"digest":expected,"base":base,"ref":ref},self.base)
            index=c.safe(folder/"private.index")
            self.git("read-tree",base,index=index)
            for path,v,raw in prepared:
                old=self.entry(base,path);mode=old["mode"] if old else "100644"
                blob=w.oid(self.git("hash-object","-w","--stdin",stdin=raw)[1].decode().strip())
                self.git("update-index","--add","--cacheinfo",mode,blob,path,index=index)
            tree=w.oid(self.git("write-tree",index=index)[1].decode().strip())
            commit=w.oid(self.git("commit-tree",tree,"-p",base,stdin=b"Gateway reviewed isolated promotion\n")[1].decode().strip())
            for path,v,_ in prepared:
                if self.entry(commit,path)["sha256"]!=v["new_sha256"]:raise RuntimeError("Commit verification failed")
            names=self.git("diff-tree","--no-commit-id","--name-only","-r","-z",base,commit)[1].decode().split("\0")
            if set(filter(None,names))!={path for path,v,_ in prepared if v["base_sha256"]!=v["new_sha256"]}:raise RuntimeError("Unexpected commit changes")
            if self.head()!=base:raise RuntimeError("Production HEAD advanced; review required")
            self.git("update-ref",ref,commit,ZERO)
            result={"state":"review_branch_created","id":i,"base":base,"commit":commit,"ref":ref,"review_digest":expected,"working_tree_unchanged":True,"production_deployed":False}
            r.atomic(receipt,result,self.base)
            return {**result,"duplicate":False}

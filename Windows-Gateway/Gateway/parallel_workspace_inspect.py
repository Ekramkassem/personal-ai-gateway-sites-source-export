"""Inspection and artifact snapshot for the isolated worktree service."""
import parallel_workspace as w
import code_collaboration as c
class Inspection:
    def __init__(self):self.ws=w.Workspaces()
    def inspect(self,project,lane):
        c.ident(project)
        if lane is not None:c.ident(lane)
        cwd=self.ws.main(project) if lane is None else self.ws.lane(project,lane)
        lock=self.ws.lock(project) if lane is None else self.ws.lane_lock(project,lane)
        with lock:
            dirty=bool(self.ws.git(cwd,"status","--porcelain=v1","--untracked-files=all")[1])
            return {"project":project,"lane":lane,"head":self.ws.head(cwd),"dirty":dirty,"files":self.ws.files(cwd)}
    def snapshot(self,project,lane,base,path):
        w.oid(base);w.allowed(path);c.ident(project)
        if lane is not None:c.ident(lane)
        cwd=self.ws.main(project) if lane is None else self.ws.lane(project,lane)
        lock=self.ws.lock(project) if lane is None else self.ws.lane_lock(project,lane)
        with lock:
            self.ws.clean(cwd)
            if self.ws.head(cwd)!=base:raise ValueError("Stale commit")
            files=self.ws.files(cwd)
            if path not in files:raise ValueError("Untracked file")
            raw=c.safe(cwd/w.allowed(path),True,True).read_bytes()
            h=w.sha(raw)
            if h!=files[path]:raise ValueError("Source changed")
            for at in range(0,len(raw),c.CHUNK):self.ws.store.put(h,at,raw[at:at+c.CHUNK])
            self.ws.store.seal(h,len(raw))
            self.ws.clean(cwd)
            return {"project":project,"lane":lane,"head":base,"path":path,"sha256":h,"size":len(raw)}

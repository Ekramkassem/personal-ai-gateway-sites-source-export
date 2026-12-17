"""Short, durable collaboration tools and fixed local worker control."""
import asyncio,hashlib
from pathlib import Path
from managed_workspace import Ledger,OPS
from native_multifile import Jobs
from native_multifile_worker import dispatch
from reservation_bridge import require_user
ROOT=Path(__file__).resolve().parent.parent
PY=Path(r"C:\Users\YOSIF\AppData\Roaming\uv\tools\mcp-server-motherduck\Scripts\pythonw.exe")
WORKERS={
 "managed":("AI Workspace Gateway Managed Workspace Worker","managed_workspace.py","e93afe9aaeb3ca674fe096d499adbdf3419cd63dc0b13450a131d752cd2ea581"),
 "multifile":("AI Workspace Gateway Native Multifile Worker","native_multifile_worker.py","9a142e9a46369df5951965dd4f6df6ea4261b17e9da7d0e018777ec13a3c41e6")}
def norm(v):return str(v).replace("/","\\").rstrip("\\").casefold()
def checked_task(kind):
    import win32com.client
    name,file,sha=WORKERS[kind];script=ROOT/"Gateway"/file
    s=win32com.client.Dispatch("Schedule.Service");s.Connect();t=s.GetFolder("\\").GetTask(name)
    d=t.Definition;p=d.Principal;a=d.Actions
    if str(p.UserId).split("\\")[-1].casefold()!="yosif" or p.LogonType!=3 or p.RunLevel!=0 or a.Count!=1 or a.Item(1).Type!=0 or d.Triggers.Count!=0 or d.Settings.MultipleInstances!=2:raise ValueError("Unexpected task configuration")
    x=a.Item(1)
    if norm(x.Path)!=norm(PY) or x.Arguments!='"'+str(script).replace("/","\\")+'"' or norm(x.WorkingDirectory)!=norm(ROOT):raise ValueError("Unexpected task action")
    if not t.Enabled or t.State not in (3,4) or hashlib.sha256(script.read_bytes()).hexdigest()!=sha:raise ValueError("Worker unavailable or changed")
    return t
def kick(kind,i):
    require_user()
    store=Ledger() if kind=="managed" else dispatch()
    row=store.status(i)
    if not row:raise ValueError("Unknown admission")
    if row["state"]!="accepted":return {"id":i,"state":row["state"],"start_requested":False}
    import pythoncom
    pythoncom.CoInitialize()
    try:
        t=checked_task(kind)
        if t.State==4:return {"id":i,"state":"accepted","start_requested":False,"worker":"running"}
        row=store.status(i)
        if row["state"]!="accepted":return {"id":i,"state":row["state"],"start_requested":False}
        try:t.Run("")
        except Exception:return {"id":i,"state":"accepted","start_requested":None}
        return {"id":i,"state":"accepted","start_requested":True}
    finally:pythoncom.CoUninitialize()
def register(mcp):
    async def call(factory,name,*args):
        def work():
            require_user()
            return getattr(factory(),name)(*args)
        return await asyncio.to_thread(work)
    @mcp.tool
    async def managed_job_submit(job_id:str,operation:str,args:dict)->dict:
        """Durably admit a fixed local operation, returning before execution. Operations: git_create/fork/apply/merge/inspect/snapshot, artifact_offset/put/seal, workspace_allocate/snapshot/apply, multi_prepare/multi_apply. Use identical ID and args for lost acknowledgment. No arbitrary command."""
        return await call(Ledger,"submit",job_id,operation,args)
    @mcp.tool
    async def managed_job_status(job_id:str)->dict:
        """Read durable receipt. Unknown outcomes must be inspected, never replayed."""
        return await call(Ledger,"status",job_id) or {"state":"not_found"}
    @mcp.tool
    async def managed_job_cancel(job_id:str)->dict:
        """Cancel only an admitted operation that has not started."""
        return await call(Ledger,"cancel",job_id) or {"state":"not_found"}
    @mcp.tool
    async def managed_job_kick(job_id:str)->dict:
        """Request the fixed worker; returns immediately. Worker processes at most two admitted operations per kick."""
        return await asyncio.to_thread(kick,"managed",job_id)
    @mcp.tool
    async def multi_job_status(job_id:str)->dict:
        """Read multi-file job state and reviewed replacement artifact hashes. Prepare/apply via managed_job_submit."""
        return await call(Jobs,"status",job_id) or {"state":"not_found"}
    @mcp.tool
    async def multi_dispatch_submit(dispatch_id:str,job_id:str,operation:str="run")->dict:
        """Admit a multi-file coding run or read-only reconciliation. No model invocation until explicit worker kick."""
        return await call(dispatch,"submit",dispatch_id,job_id,operation)
    @mcp.tool
    async def multi_dispatch_status(dispatch_id:str)->dict:
        """Read multi-file dispatch state without restarting inference."""
        return await call(dispatch,"status",dispatch_id) or {"state":"not_found"}
    @mcp.tool
    async def multi_dispatch_cancel(dispatch_id:str)->dict:
        """Cancel before start only; never interrupts or replays active inference."""
        return await call(dispatch,"cancel",dispatch_id)
    @mcp.tool
    async def multi_dispatch_kick(dispatch_id:str)->dict:
        """Start the fixed one-shot multi-file worker; returns before inference."""
        return await asyncio.to_thread(kick,"multifile",dispatch_id)

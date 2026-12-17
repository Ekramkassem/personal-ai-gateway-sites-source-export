"""Explicit short calls for advanced tests, review branches and parallel native batches."""
import asyncio,hashlib
from pathlib import Path
from advanced_workspace import Ledger
from native_parallel_batch import Batch
from reservation_bridge import require_user
ROOT=Path(__file__).resolve().parent.parent
PY=Path(r"C:\Users\YOSIF\AppData\Roaming\uv\tools\mcp-server-motherduck\Scripts\pythonw.exe")
WORKERS={
 "advanced":("AI Workspace Gateway Advanced Workspace Worker","advanced_workspace.py","5edad9f6339a4eb0ccbb8dd9e7089bf33e44420fe6656622ccfee94bab33bcad"),
 "batch":("AI Workspace Gateway Native Parallel Batch Worker","native_parallel_batch.py","a71b5c0f6e1ee520373b25388405585a52e9e45760f00f11542efa8fa8bdfed8")}
def norm(v):return str(v).replace("/","\\").rstrip("\\").casefold()
def checked_task(kind):
    import win32com.client
    name,file,sha=WORKERS[kind];script=ROOT/"Gateway"/file
    s=win32com.client.Dispatch("Schedule.Service");s.Connect();t=s.GetFolder("\\").GetTask(name)
    d=t.Definition;p=d.Principal;a=d.Actions
    if str(p.UserId).split("\\")[-1].casefold()!="yosif" or p.LogonType!=3 or p.RunLevel!=0 or a.Count!=1 or a.Item(1).Type!=0 or d.Triggers.Count!=0 or d.Settings.MultipleInstances!=2:raise ValueError("Unexpected task configuration")
    x=a.Item(1)
    if norm(x.Path)!=norm(PY) or x.Arguments!='"'+str(script).replace("/","\\")+'"' or norm(x.WorkingDirectory)!=norm(ROOT):raise ValueError("Unexpected worker action")
    if not t.Enabled or t.State not in (3,4) or hashlib.sha256(script.read_bytes()).hexdigest()!=sha:raise ValueError("Worker unavailable or changed")
    return t
def kick(kind,i):
    require_user()
    store=Ledger() if kind=="advanced" else Batch()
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
    async def advanced_job_submit(job_id:str,operation:str,args:dict)->dict:
        """Durable fixed operations test_run, review_inspect, review_promote. Tests are Python syntax or pure integer AST only. Promotion requires matching successful test receipt and creates a review branch only. No shell or deployment."""
        return await call(Ledger,"submit",job_id,operation,args)
    @mcp.tool
    async def advanced_job_status(job_id:str)->dict:
        """Read the durable advanced operation receipt."""
        return await call(Ledger,"status",job_id) or {"state":"not_found"}
    @mcp.tool
    async def advanced_job_cancel(job_id:str)->dict:
        """Cancel accepted, not running, advanced operation."""
        return await call(Ledger,"cancel",job_id) or {"state":"not_found"}
    @mcp.tool
    async def advanced_job_kick(job_id:str)->dict:
        """Kick fixed advanced worker without waiting."""
        return await asyncio.to_thread(kick,"advanced",job_id)
    @mcp.tool
    async def native_batch_submit(batch_id:str,job_ids:list[str])->dict:
        """Admit exactly two prepared multi-file jobs with separate lanes. No inference until explicit kick."""
        return await call(Batch,"submit",batch_id,job_ids)
    @mcp.tool
    async def native_batch_status(batch_id:str)->dict:
        """Read durable batch receipt; never resubmit unknown work."""
        return await call(Batch,"status",batch_id) or {"state":"not_found"}
    @mcp.tool
    async def native_batch_cancel(batch_id:str)->dict:
        """Cancel batch before execution only."""
        return await call(Batch,"cancel",batch_id)
    @mcp.tool
    async def native_batch_kick(batch_id:str)->dict:
        """Start fixed two-thread native batch worker without waiting."""
        return await asyncio.to_thread(kick,"batch",batch_id)

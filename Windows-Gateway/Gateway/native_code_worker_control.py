"""Fixed Windows worker control. No caller-selected command, task or executable."""
import hashlib
from pathlib import Path
from native_code_dispatch import Dispatch
from reservation_bridge import require_user
ROOT=Path(__file__).resolve().parent.parent
TASK="AI Workspace Gateway Native Code Worker"
PY=Path(r"C:\Users\YOSIF\AppData\Roaming\uv\tools\mcp-server-motherduck\Scripts\pythonw.exe")
SCRIPT=ROOT/"Gateway/native_code_dispatch.py"
SHA="f4852ceff705cd39fae82044e759316055e8caf57f9a21ed5cdb9c687e9102d4"

def norm(v):return str(v).replace("/","\\").rstrip("\\").casefold()
def validate(t):
    d=t.Definition;p=d.Principal;a=d.Actions
    if str(p.UserId).split("\\")[-1].casefold()!="yosif" or p.LogonType!=3 or p.RunLevel!=0:raise ValueError("Unexpected task principal")
    if a.Count!=1 or a.Item(1).Type!=0 or d.Triggers.Count!=0 or d.Settings.MultipleInstances!=2:raise ValueError("Unexpected task configuration")
    x=a.Item(1)
    if norm(x.Path)!=norm(PY) or x.Arguments!='"'+str(SCRIPT).replace("/","\\")+'"' or norm(x.WorkingDirectory)!=norm(ROOT):raise ValueError("Unexpected worker action")
    if not t.Enabled or t.State not in (3,4):raise ValueError("Worker unavailable")
    if hashlib.sha256(SCRIPT.read_bytes()).hexdigest()!=SHA:raise ValueError("Worker source changed")
    return True
def connect():
    import win32com.client
    s=win32com.client.Dispatch("Schedule.Service");s.Connect()
    return s.GetFolder("\\").GetTask(TASK)
def kick(i,store=None,task=None):
    require_user()
    if task is not None:return _kick(i,store,task)
    import pythoncom
    pythoncom.CoInitialize()
    try:return _kick(i,store,None)
    finally:pythoncom.CoUninitialize()
def _kick(i,store,task):
    d=store if store is not None else Dispatch()
    row=d.status(i)
    if not row:raise ValueError("Unknown dispatch")
    if row["state"]!="accepted":return {"dispatch":i,"state":row["state"],"start_requested":False}
    if task is None:task=connect()
    validate(task)
    if task.State==4:return {"dispatch":i,"state":"accepted","start_requested":False,"worker":"running"}
    # Recheck after task identity validation. One-shot worker claims the oldest
    # admitted dispatch transactionally; this never promises which job it claims.
    row=d.status(i)
    if row["state"]!="accepted":return {"dispatch":i,"state":row["state"],"start_requested":False}
    try:task.Run("")
    except Exception:return {"dispatch":i,"state":"accepted","start_requested":None,"worker":"request_unconfirmed"}
    return {"dispatch":i,"state":"accepted","start_requested":True,"worker":"kick_requested"}

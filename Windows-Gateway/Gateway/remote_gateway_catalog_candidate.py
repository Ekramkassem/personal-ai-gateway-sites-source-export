"""Consolidated remote catalog. Explicit existing Gateway contracts only.
No generic tool dispatch, shell, arbitrary service control, or direct desktop automation.
"""
import re,json,hashlib
from pathlib import Path
from reliable_execution import canonical
import code_collaboration as c
ROOT=Path(__file__).resolve().parent.parent
FIELDS={
 "gateway_worker_status":(),
 "windows_service_list":("limit",),
 "managed_job_submit":("job_id","operation","args"),
 "managed_job_status":("job_id",),
 "managed_job_cancel":("job_id",),
 "managed_job_kick":("job_id",),
 "advanced_job_submit":("job_id","operation","args"),
 "advanced_job_status":("job_id",),
 "advanced_job_cancel":("job_id",),
 "advanced_job_kick":("job_id",),
 "multi_job_status":("job_id",),
 "multi_dispatch_submit":("dispatch_id","job_id","operation"),
 "multi_dispatch_status":("dispatch_id",),
 "multi_dispatch_cancel":("dispatch_id",),
 "multi_dispatch_kick":("dispatch_id",),
 "native_batch_submit":("batch_id","job_ids"),
 "native_batch_status":("batch_id",),
 "native_batch_cancel":("batch_id",),
 "native_batch_kick":("batch_id",),
 "code_job_prepare":("job_id","workspace_id","path","base_sha256","task","model","effort"),
 "code_job_status":("job_id",),
 "code_job_dispatch":("dispatch_id","job_id","operation"),
 "code_dispatch_status":("dispatch_id",),
 "code_dispatch_cancel":("dispatch_id",),
 "code_dispatch_kick":("dispatch_id",),
 "code_job_apply":("job_id","artifact_sha256"),
 "code_workspace_allocate":("workspace_id",),
 "code_workspace_snapshot":("workspace_id","path"),
 "code_workspace_apply":("workspace_id","path","base_sha256","new_sha256"),
 "code_artifact_offset":("sha256",),
 "code_artifact_put":("sha256","offset","data_base64"),
 "code_artifact_seal":("sha256","size"),
 "code_artifact_read":("sha256","offset"),
}
READ={k for k in FIELDS if k.endswith("_status") or k in ("code_artifact_offset","code_artifact_read","windows_service_list")}
MUTATIONS=set(FIELDS)-READ
def validate(op,a):
    if op not in FIELDS or not isinstance(a,dict) or set(a)!=set(FIELDS[op]):raise ValueError("Operation schema")
    if len(canonical(a))>40000:raise ValueError("Arguments budget")
    for k in ("job_id","dispatch_id","batch_id","workspace_id"):
        if k in a:c.ident(a[k])
    if op=="windows_service_list" and (type(a["limit"])!=int or not 1<=a["limit"]<=100):raise ValueError("Limit")
    if "job_ids" in a:
        if not isinstance(a["job_ids"],list) or len(a["job_ids"])!=2 or a["job_ids"][0]==a["job_ids"][1]:raise ValueError("Batch identity")
        for i in a["job_ids"]:c.ident(i)
    for k in ("sha256","base_sha256","new_sha256","artifact_sha256"):
        if k in a and not(k=="base_sha256" and a[k] is None and op=="code_workspace_apply"):c.digest(a[k])
    if "path" in a:c.rel(a["path"])
    if op=="managed_job_submit":
        import managed_workspace as m
        m.validate(a["operation"],a["args"])
        # Do not expose production promotion or any general process launch.
    if op=="advanced_job_submit":
        import advanced_workspace as m
        if a["operation"] not in ("test_run","review_inspect"):raise ValueError("Only bounded tests and read-only review")
        m.validate(a["operation"],a["args"])
    if op in ("multi_dispatch_submit","code_job_dispatch") and a["operation"] not in ("run","reconcile"):raise ValueError("Dispatch operation")
    if op=="code_job_prepare":
        if not isinstance(a["task"],str) or not 1<=len(a["task"])<=3000:raise ValueError("Task budget")
        import native_console as n
        if a["model"] not in n.MODELS or a["effort"] not in n.MODELS[a["model"]]:raise ValueError("Model")
    if op in ("code_artifact_put","code_artifact_read"):
        if type(a["offset"])!=int or not 0<=a["offset"]<=c.MAX_BYTES:raise ValueError("Offset")
    if op=="code_artifact_put":
        import base64
        v=a["data_base64"]
        if not isinstance(v,str) or len(v)>32768 or not 0<len(base64.b64decode(v,validate=True))<=24576:raise ValueError("Chunk budget")
    if op=="code_artifact_seal" and (type(a["size"])!=int or not 0<=a["size"]<=c.MAX_BYTES):raise ValueError("Size")
def worker_status():
    import pythoncom,parallel_managed_mcp as p,advanced_workspace_mcp as a,native_code_worker_control as n
    out={}
    pythoncom.CoInitialize()
    try:
        for key,f in (("managed",lambda:p.checked_task("managed")),("multifile",lambda:p.checked_task("multifile")),("advanced",lambda:a.checked_task("advanced")),("batch",lambda:a.checked_task("batch")),("code",lambda:n.connect())):
            try:
                t=f()
                if key=="code":n.validate(t)
                out[key]={"state":{3:"ready",4:"running"}.get(t.State,"unavailable"),"verified":True}
            except Exception as e:out[key]={"state":"unavailable","verified":False,"error":type(e).__name__}
        try:
            import remote_desktop_jobs_candidate as desktop
            t=desktop.checked_task()
            out["desktop"]={"state":{3:"ready",4:"running"}.get(t.State,"unavailable"),"verified":True}
        except Exception as e:
            out["desktop"]={"state":"unavailable","verified":False,"error":type(e).__name__}
    finally:pythoncom.CoUninitialize()
    return out
def execute(op,a):
    validate(op,a)
    from reservation_bridge import require_user
    require_user()
    if op=="gateway_worker_status":return worker_status()
    if op=="windows_service_list":
        import win32service as w
        h=w.OpenSCManager(None,None,w.SC_MANAGER_ENUMERATE_SERVICE)
        try:
            rows=w.EnumServicesStatus(h,w.SERVICE_WIN32,w.SERVICE_STATE_ALL)
            return {"services":[{"name":x[0],"state":int(x[2][1])} for x in rows[:a["limit"]]],"truncated":len(rows)>a["limit"]}
        finally:w.CloseServiceHandle(h)
    if op.startswith("managed_job_"):
        from managed_workspace import Ledger
        from parallel_managed_mcp import kick
        i=a["job_id"];verb=op.rsplit("_",1)[1]
        if verb=="kick":return kick("managed",i)
        d=Ledger()
        if verb=="submit":return d.submit(i,a["operation"],a["args"])
        return getattr(d,verb)(i) or {"state":"not_found"}
    if op.startswith("advanced_job_"):
        from advanced_workspace import Ledger
        from advanced_workspace_mcp import kick
        i=a["job_id"];verb=op.rsplit("_",1)[1]
        if verb=="kick":return kick("advanced",i)
        d=Ledger()
        if verb=="submit":return d.submit(i,a["operation"],a["args"])
        return getattr(d,verb)(i) or {"state":"not_found"}
    if op=="multi_job_status":
        from native_multifile import Jobs
        return Jobs().status(a["job_id"]) or {"state":"not_found"}
    if op.startswith("multi_dispatch_"):
        from native_multifile_worker import dispatch
        from parallel_managed_mcp import kick
        i=a["dispatch_id"];verb=op.rsplit("_",1)[1]
        if verb=="kick":return kick("multifile",i)
        d=dispatch()
        if verb=="submit":return d.submit(i,a["job_id"],a["operation"])
        return getattr(d,verb)(i) or {"state":"not_found"}
    if op.startswith("native_batch_"):
        from native_parallel_batch import Batch
        from advanced_workspace_mcp import kick
        i=a["batch_id"];verb=op.rsplit("_",1)[1]
        if verb=="kick":return kick("batch",i)
        d=Batch()
        if verb=="submit":return d.submit(i,a["job_ids"])
        return getattr(d,verb)(i) or {"state":"not_found"}
    if op in ("code_job_dispatch","code_dispatch_status","code_dispatch_cancel","code_dispatch_kick"):
        from native_code_dispatch import Dispatch
        from native_code_worker_control import kick
        i=a["dispatch_id"]
        if op=="code_dispatch_kick":return kick(i)
        d=Dispatch()
        if op=="code_job_dispatch":return d.submit(i,a["job_id"],a["operation"])
        return getattr(d,op.rsplit("_",1)[1])(i) or {"state":"not_found"}
    if op.startswith("code_job_"):
        from native_code_jobs import Jobs
        d=Jobs();i=a["job_id"]
        if op=="code_job_prepare":return d.prepare(i,a["workspace_id"],a["path"],a["base_sha256"],a["task"],a["model"],a["effort"])
        if op=="code_job_apply":return d.apply(i,a["artifact_sha256"])
        state=d.status(i)
        if op=="code_job_status" and state and state["state"] in ("ready","applied"):
            return d.collect(i)
        return state or {"state":"not_found"}
    s=c.Collaboration()
    if op=="code_workspace_allocate":return s.allocate(a["workspace_id"])
    if op=="code_workspace_snapshot":return s.snapshot(a["workspace_id"],a["path"])
    if op=="code_workspace_apply":return s.apply(a["workspace_id"],a["path"],a["base_sha256"],a["new_sha256"])
    if op=="code_artifact_offset":return s.offset(a["sha256"])
    if op=="code_artifact_put":return s.put_b64(a["sha256"],a["offset"],a["data_base64"])
    if op=="code_artifact_seal":return s.seal(a["sha256"],a["size"])
    if op=="code_artifact_read":
        import base64
        h=a["sha256"];p=s.blob(h);size=p.stat().st_size;off=a["offset"]
        if off>size:raise ValueError("Offset")
        with p.open("rb") as f:f.seek(off);b=f.read(24576)
        return {"sha256":h,"size":size,"offset":off,"next_offset":off+len(b),"data":base64.b64encode(b).decode(),"chunk_sha256":hashlib.sha256(b).hexdigest(),"eof":off+len(b)==size}
    raise ValueError("Unsupported operation")

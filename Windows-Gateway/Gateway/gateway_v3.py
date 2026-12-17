"""Personal AI Gateway v0.3 — local durable jobs and safe UI smoke tools."""
import asyncio,json,sys,subprocess,os
from pathlib import Path
from fastmcp import Client
from gateway_v2 import mcp,audit
import local_tasks as jobs

@mcp.tool
def task_submit(kind:str)->dict:
    """Create a durable local health or checkpoint task. No automatic execution."""
    return jobs.submit(kind)
@mcp.tool
def task_status(task_id:str)->dict:
    """Read one durable task and its completed steps."""
    return jobs.status(task_id)
@mcp.tool
def task_list(limit:int=10)->dict:
    """List recent tasks, including interrupted tasks."""
    return {"tasks":jobs.recent(limit)}
@mcp.tool
async def task_run(task_id:str,max_steps:int=1)->dict:
    """Run/resume up to three idempotent allowlisted local steps."""
    return await asyncio.to_thread(jobs.run,task_id,max_steps)
@mcp.tool
def task_retry(task_id:str)->dict:
    """Explicitly requeue a failed task at its last saved checkpoint."""
    return jobs.retry(task_id)
@mcp.tool
def task_cancel(task_id:str)->dict:
    """Cancel a nonrunning or interrupted queued task; does not kill unrelated processes."""
    return jobs.cancel(task_id)
@mcp.tool
async def parallel_health()->dict:
    """Run two independent read-only probes concurrently."""
    return await asyncio.to_thread(jobs.parallel_probe)
@mcp.tool
def remember_note(project:str,body:str)->dict:
    """Persist an explicit nonsecret project note in local SQLite. Never pass credentials."""
    return {"id":jobs.note(project,body)}
@mcp.tool
def search_notes(query:str,limit:int=5)->dict:
    """Search local project notes with full-text lexical matching."""
    return {"notes":jobs.search(query,limit)}
@mcp.tool
async def computer_smoke()->dict:
    """Interact with a disposable test window only and save a window-only screenshot."""
    python=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/python/Scripts/python.exe"
    p=await asyncio.to_thread(subprocess.run,[str(python),str(jobs.ROOT/"Gateway/computer_use.py")],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=50,shell=False)
    if p.returncode!=0:
        audit("computer_smoke",False)
        return {"passed":False,"exit_code":p.returncode}
    r=json.loads(p.stdout.strip().splitlines()[-1])
    audit("computer_smoke",r["passed"])
    return r
@mcp.tool
def artifact_manifest()->dict:
    """List generated backup/screenshot metadata; not arbitrary file read or upload."""
    import hashlib
    entries=[]
    for folder,pattern in [("Backups","checkpoint-*.zip"),("Checkpoints","ui-*.png")]:
        for p in sorted((jobs.ROOT/folder).glob(pattern),key=lambda p:p.stat().st_mtime,reverse=True)[:10]:
            if p.is_file() and not p.is_symlink():
                entries.append({"folder":folder,"name":p.name,"bytes":p.stat().st_size})
    return {"artifacts":entries}

@mcp.tool
async def process_guard_smoke()->dict:
    """Verify Windows Job Object limits and cleanup on a synthetic process tree."""
    python=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/python/Scripts/python.exe"
    p=await asyncio.to_thread(subprocess.run,[str(python),str(jobs.ROOT/"Gateway/process_guard.py")],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=25,shell=False)
    if p.returncode!=0:
        audit("process_guard_smoke",False)
        return {"passed":False,"exit_code":p.returncode}
    r=json.loads(p.stdout.strip().splitlines()[-1])
    audit("process_guard_smoke",r["passed"])
    return r

@mcp.tool
def artifact_read_chunk(name:str,offset:int=0,length:int=16384)->dict:
    """Read bounded bytes of an existing generated artifact; no arbitrary file paths."""
    import re,base64,hashlib
    if re.fullmatch(r"checkpoint-[0-9a-f]{32}\.zip",name): folder="Backups"
    elif re.fullmatch(r"ui-[0-9a-f]{32}\.png",name): folder="Checkpoints"
    else: raise ValueError("Artifact name not allowed")
    parent=(jobs.ROOT/folder).resolve()
    p=parent/name
    if p.is_symlink() or p.resolve().parent!=parent or not p.is_file(): raise ValueError("Artifact not allowed")
    size=p.stat().st_size
    if size>4*1024*1024 or not 0<=offset<=size or not 1<=length<=32768: raise ValueError("Artifact read bounds")
    with p.open("rb") as f:
        f.seek(offset); data=f.read(length)
    return {"name":name,"offset":offset,"size":size,"next_offset":offset+len(data),"eof":offset+len(data)==size,
            "chunk_sha256":hashlib.sha256(data).hexdigest(),"base64":base64.b64encode(data).decode("ascii")}

async def self_test():
    async with Client(mcp,timeout=80) as c:
        names={t.name for t in await c.list_tools()}
        assert len(names)==24,names
        for name,args in [("parallel_health",{}),("task_submit",{"kind":"checkpoint"})]:
            r=await c.call_tool(name,args); d=json.loads(r.content[0].text)
            if name=="task_submit": i=d["id"]
            else: assert d["workers"]==2
        for n in (1,2):
            r=await c.call_tool("task_run",{"task_id":i,"max_steps":n})
            d=json.loads(r.content[0].text)
            print("TASK",d["state"],d["next_step"],flush=True)
        assert d["state"]=="completed" and d["results"][-1]["result"]["verified"]
        r=await c.call_tool("artifact_manifest",{})
        print("ARTIFACTS",r.content[0].text,flush=True)
        print("GATEWAY V3 SELF TEST PASS",flush=True)
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]: asyncio.run(self_test())
    elif not sys.argv[1:]: mcp.run(transport="stdio")
    else: raise SystemExit("Usage: gateway_v3.py [--self-test]")

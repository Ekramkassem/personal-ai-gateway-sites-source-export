"""Candidate v0.5 — bounded local semantic retrieval."""
import asyncio,json,os,sys,subprocess
from pathlib import Path
from fastmcp import Client
from gateway_v4 import mcp
import workflow as w
import local_tasks as jobs
import coordination as coord

ROOT=Path(__file__).resolve().parent
async def invoke_semantic(payload=None,smoke=False):
    python=Path(os.environ["LOCALAPPDATA"])/"BRAIN-MCP/toolkit/semantic/Scripts/python.exe"
    args=[str(python),str(ROOT/"semantic_memory.py")]
    if smoke:args.append("--self-test")
    env=w.env()
    env.update({"HF_HUB_OFFLINE":"1","TRANSFORMERS_OFFLINE":"1","HF_HUB_DISABLE_TELEMETRY":"1","PYTHONIOENCODING":"utf-8"})
    def run_locked():
        with coord.reserved(["heavy-work"],"semantic"), jobs.worker_lock():
                return subprocess.run(args,input="" if smoke else json.dumps(payload,ensure_ascii=True),stdout=subprocess.PIPE,stderr=subprocess.PIPE,encoding="utf-8",env=env,timeout=120,shell=False,creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        proc=await asyncio.to_thread(run_locked)
    except coord.ResourceBusy as exc:
        return {"ok":False,"error":"resource_busy","conflicts":exc.conflicts}
    if proc.returncode!=0:raise RuntimeError("Local semantic search failed")
    return json.loads(proc.stdout)
@mcp.tool
async def semantic_search_notes(project:str,query:str,limit:int=5)->dict:
    """Rank existing explicit notes within one project using the local cached model, no external API. Maximum 64 notes and 16000 characters."""
    if not 1<=limit<=10:raise ValueError("Invalid limit")
    return await invoke_semantic({"project":project,"query":query,"limit":limit})
@mcp.tool
async def semantic_memory_smoke()->dict:
    """Test multilingual semantic retrieval in a disposable SQLite database, without modifying user notes."""
    return await invoke_semantic(smoke=True)
async def check():
    from fastmcp.client.transports import StdioTransport
    async with Client(StdioTransport(command=sys.executable,args=[str(Path(__file__).resolve())]),timeout=150) as c:
        tools=await c.list_tools()
        assert len(tools)==33
        r=await c.call_tool("semantic_memory_smoke",{})
        value=json.loads(r.content[0].text)
        assert value["passed"] and value["other_project_excluded"]
        print(json.dumps({"passed":True,"tools":len(tools),"memory":value}),flush=True)
if __name__=="__main__":
    if sys.argv[1:]==["--self-test"]:asyncio.run(check())
    elif not sys.argv[1:]:mcp.run(transport="stdio")
    else:raise SystemExit("Usage: gateway_v5.py [--self-test]")

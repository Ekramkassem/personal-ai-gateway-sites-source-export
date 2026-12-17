"""Short local admission/observation tools; the worker is a separate one-shot task."""
import asyncio
from native_code_jobs import Jobs
from native_code_dispatch import Dispatch
from reservation_bridge import require_user

def register(mcp):
    async def call(kind,name,*args):
        def work():
            require_user()
            return getattr(kind(),name)(*args)
        return await asyncio.to_thread(work)
    @mcp.tool
    async def code_job_prepare(job_id:str,workspace_id:str,path:str,base_sha256:str,task:str,model:str="gpt-6.3-astra",effort:str="medium")->dict:
        """Persist an isolated code proposal request. No inference or project changes occur at admission."""
        return await call(Jobs,"prepare",job_id,workspace_id,path,base_sha256,task,model,effort)
    @mcp.tool
    async def code_job_status(job_id:str)->dict:
        """Read job status; once ready, return the SHA-256-verified sealed proposal in the same response."""
        def work():
            require_user()
            manager=Jobs()
            state=manager.status(job_id)
            if state and state["state"] in ("ready","applied"):
                return manager.collect(job_id)
            return state or {"state":"not_found"}
        return await asyncio.to_thread(work)
    @mcp.tool
    async def code_job_dispatch(dispatch_id:str,job_id:str,operation:str="run")->dict:
        """Admit a fixed run or read-only reconcile operation. Returns immediately; invoke the separate limited-user worker to execute the admitted request. Reuse the same dispatch ID if delivery is uncertain."""
        return await call(Dispatch,"submit",dispatch_id,job_id,operation)
    @mcp.tool
    async def code_dispatch_status(dispatch_id:str)->dict:
        """Read the durable dispatch receipt without restarting or replaying any work."""
        return await call(Dispatch,"status",dispatch_id) or {"state":"not_found"}
    @mcp.tool
    async def code_job_apply(job_id:str,artifact_sha256:str)->dict:
        """Explicitly apply a completed proposal to its isolated staging workspace after review. Reject changed base; never merges production."""
        return await call(Jobs,"apply",job_id,artifact_sha256)

    @mcp.tool
    async def code_dispatch_cancel(dispatch_id:str)->dict:
        """Cancel only an admitted dispatch that has not started. Never interrupts or replays an active provider operation."""
        return await call(Dispatch,"cancel",dispatch_id)

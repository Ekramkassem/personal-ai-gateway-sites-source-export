"""Explicit fixed worker kick; never waits for inference."""
import asyncio
from native_code_worker_control import kick

def register(mcp):
    @mcp.tool
    async def code_dispatch_kick(dispatch_id:str)->dict:
        """Request the fixed limited-user code worker to process an admitted dispatch. Does not wait for inference or replay a job. Poll the dispatch status separately."""
        return await asyncio.to_thread(kick,dispatch_id)

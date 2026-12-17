"""Optional MCP surface for isolated code collaboration; no arbitrary host paths."""
import asyncio,base64,hashlib
from code_collaboration import Collaboration
from reservation_bridge import require_user

def register(mcp):
    async def call(name,*args):
        def work():
            require_user()
            return getattr(Collaboration(),name)(*args)
        return await asyncio.to_thread(work)
    @mcp.tool
    async def code_workspace_allocate(workspace_id:str)->dict:
        """Allocate an isolated local staging workspace by a unique 32-hex ID. No existing project files are modified."""
        return await call("allocate",workspace_id)
    @mcp.tool
    async def code_artifact_offset(sha256:str)->dict:
        """Check a SHA-256-addressed artifact's durable accepted byte offset and seal state."""
        return await call("offset",sha256)
    @mcp.tool
    async def code_artifact_put(sha256:str,offset:int,data_base64:str)->dict:
        """Upload at most 64 KiB of raw bytes, base64 encoded. Repeated exact chunks are idempotent; conflicting or noncontiguous chunks fail."""
        return await call("put_b64",sha256,offset,data_base64)
    @mcp.tool
    async def code_artifact_seal(sha256:str,size:int)->dict:
        """Seal an artifact only after verifying its complete size and SHA-256; max 64 MiB."""
        return await call("seal",sha256,size)
    @mcp.tool
    async def code_artifact_read(sha256:str,offset:int=0)->dict:
        """Read up to 16 KiB with a chunk SHA-256, next offset and final length. Verify the aggregate digest after retrieval."""
        result=await call("chunk",sha256,offset)
        raw=base64.b64decode(result["data"],validate=True)[:16384]
        return {**result,"data":base64.b64encode(raw).decode("ascii"),"chunk_sha256":hashlib.sha256(raw).hexdigest(),"next_offset":offset+len(raw),"eof":offset+len(raw)==result["size"]}
    @mcp.tool
    async def code_workspace_snapshot(workspace_id:str,path:str)->dict:
        """Create a stable artifact snapshot of a file in the isolated workspace. Relative source paths only, no traversal."""
        return await call("snapshot",workspace_id,path)
    @mcp.tool
    async def code_workspace_apply(workspace_id:str,path:str,base_sha256:str|None,new_sha256:str)->dict:
        """Atomically apply a sealed artifact to an isolated workspace file if its base digest matches. Null base means file must not exist. Never applies to production."""
        return await call("apply",workspace_id,path,base_sha256,new_sha256)

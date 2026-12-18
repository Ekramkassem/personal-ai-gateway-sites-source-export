"""MCP surface for the model-neutral Universal Instant Coding Engine."""
import asyncio
from pathlib import Path

from reservation_bridge import require_user
import universal_coding_engine as engine


def register(mcp):
    async def call(fn, *args, **kwargs):
        def work():
            require_user()
            return fn(*args, **kwargs)
        return await asyncio.to_thread(work)

    @mcp.tool
    async def coding_project_discover(project_root: str, max_files: int = 2500) -> dict:
        """Read-only bounded inventory of any local project root; skips dependencies and generated folders."""
        return await call(engine.discover_project, project_root, max_files=max_files)

    @mcp.tool
    async def coding_task_classify(description: str) -> dict:
        """Classify a coding request as fast, standard, or deep without calling any model."""
        return await call(engine.classify_task, description)

    @mcp.tool
    async def coding_plan_build(description: str, project_name: str) -> dict:
        """Build a deterministic, model-neutral workflow skeleton for a discovered project."""
        project = {"project_name": project_name}
        return await call(engine.build_plan, description, project)

    @mcp.tool
    async def coding_session_create(project_root: str, description: str, plan: dict) -> dict:
        """Persist a coding session and its plan in a separate SQLite database."""
        return await call(engine.create_session, project_root, description, plan)

    @mcp.tool
    async def coding_session_status(session_id: str) -> dict:
        """Read a durable coding-session checkpoint and receipts."""
        return await call(engine.get_session, session_id)

    @mcp.tool
    async def coding_session_record(session_id: str, step_id: str, state: str, receipt: dict) -> dict:
        """Record a bounded step receipt in planned dependency order; states: completed, failed, blocked."""
        return await call(engine.record_step, session_id, step_id, state, receipt)

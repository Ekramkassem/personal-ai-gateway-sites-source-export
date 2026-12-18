"""GNE entrypoints for the Universal Instant Coding Engine.

Project roots are rewritten and constrained by GwCallGneAdapter before these
functions run. Session state is kept in the engine's separate local database.
"""
from __future__ import annotations

from typing import Any

import universal_coding_engine as engine


def coding_project_discover(project_root: str, max_files: int = 2500) -> dict[str, Any]:
    return engine.discover_project(project_root, max_files=max_files)


def coding_task_classify(description: str) -> dict[str, Any]:
    return engine.classify_task(description)


def coding_plan_build(description: str, project_name: str) -> dict[str, Any]:
    return engine.build_plan(description, {"project_name": project_name})


def coding_session_create(project_root: str, description: str, plan: dict[str, Any]) -> dict[str, Any]:
    return engine.create_session(project_root, description, plan)


def coding_session_status(session_id: str) -> dict[str, Any]:
    return engine.get_session(session_id)


def coding_session_record(
    session_id: str,
    step_id: str,
    state: str,
    receipt: dict[str, Any],
) -> dict[str, Any]:
    return engine.record_step(session_id, step_id, state, receipt)

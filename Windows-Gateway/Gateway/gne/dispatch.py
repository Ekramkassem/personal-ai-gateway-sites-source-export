from __future__ import annotations

"""Shared lazy dispatch table used by the standalone and embedded MCP surfaces."""
from contextlib import contextmanager
from contextvars import ContextVar
import importlib
import re
import sys
from typing import Any, Iterator

DISPATCH: dict[str, tuple[str, str]] = {
    "gne_host_capabilities": ("diagnostics", "probe_host"),
    "gne_fs_read": ("fs", "read_file"),
    "gne_fs_read_multi": ("fs", "read_multiple_files"),
    "gne_fs_write": ("fs", "write_file"),
    "gne_fs_edit_block": ("edit", "edit_block"),
    "gne_fs_undo": ("edit", "undo_edit"),
    "gne_fs_list": ("fs", "list_directory"),
    "gne_fs_stat": ("fs", "get_file_info"),
    "gne_fs_move": ("fs", "move_file"),
    "gne_search_start": ("search", "search_start"),
    "gne_search_read": ("search", "search_read"),
    "gne_search_stop": ("search", "search_stop"),
    "gne_term_start": ("terminal", "start_process"),
    "gne_term_interact": ("terminal", "interact_with_process"),
    "gne_term_read": ("terminal", "read_process_output"),
    "gne_term_list": ("terminal", "list_sessions"),
    "gne_term_terminate": ("terminal", "terminate_session"),
    "gne_process_list": ("proc", "list_processes"),
    "gne_process_kill": ("proc", "kill_process"),
    "gne_coding_project_discover": ("coding", "coding_project_discover"),
    "gne_coding_task_classify": ("coding", "coding_task_classify"),
    "gne_coding_plan_build": ("coding", "coding_plan_build"),
    "gne_coding_session_create": ("coding", "coding_session_create"),
    "gne_coding_session_status": ("coding", "coding_session_status"),
    "gne_coding_session_record": ("coding", "coding_session_record"),
}


_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s'\"<>|]+")
_REQUEST_CONTEXT: ContextVar[dict[str, str | None]] = ContextVar("gne_request_context", default={})

_ACTOR_TOOLS = {"gne_fs_write", "gne_fs_edit_block", "gne_fs_undo", "gne_fs_move"}
_PROVENANCE_TOOLS = {"gne_search_start", "gne_term_start"}


def get_request_context() -> dict[str, str | None]:
    """Return a copy of the current trusted GNE request provenance context."""
    return dict(_REQUEST_CONTEXT.get())


def set_request_context(
    *,
    actor: str | None = None,
    owner_agent: str | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
) -> Any:
    """Set trusted principal/task provenance for the current execution context."""
    ctx = {
        "actor": actor,
        "owner_agent": owner_agent,
        "run_id": run_id,
        "task_id": task_id,
    }
    return _REQUEST_CONTEXT.set({k: v for k, v in ctx.items() if v is not None})


@contextmanager
def request_context(
    *,
    actor: str | None = None,
    owner_agent: str | None = None,
    run_id: str | None = None,
    task_id: str | None = None,
) -> Iterator[None]:
    """Context manager binding trusted principal/task provenance for nested GNE calls."""
    token = set_request_context(actor=actor, owner_agent=owner_agent, run_id=run_id, task_id=task_id)
    try:
        yield
    finally:
        _REQUEST_CONTEXT.reset(token)


def cleanup_task_resources(
    task_id: str | None = None,
    *,
    run_id: str | None = None,
    owner_agent: str | None = None,
) -> dict[str, Any]:
    """Stop searches and terminate terminal sessions belonging to the given task/run/agent."""
    search_mod = importlib.import_module(".search", package=__package__)
    term_mod = importlib.import_module(".terminal", package=__package__)
    search_res = search_mod.stop_searches_for_task(task_id=task_id, run_id=run_id, owner_agent=owner_agent)
    term_res = term_mod.terminate_sessions_for_task(task_id=task_id, run_id=run_id, owner_agent=owner_agent)
    return {
        "ok": bool(search_res.get("ok")) and bool(term_res.get("ok")),
        "searches": search_res,
        "terminals": term_res,
    }


def _sanitize_detail(exc: Exception) -> str:
    msg = f"{type(exc).__name__}: {exc}"
    msg = _PATH_RE.sub("<path>", msg)
    if len(msg) > 300:
        msg = msg[:297] + "..."
    return msg


def normalize_error(exc: Exception) -> dict[str, Any]:
    """Normalize an exception into a stable structured payload without tracebacks or local paths."""
    if type(exc).__name__ == "OfflineHydrationError":
        code, retryable = "offline_hydration", False
    elif isinstance(exc, (ValueError, TypeError)):
        code, retryable = "invalid_argument", False
    elif isinstance(exc, TimeoutError):
        code, retryable = "timeout", True
    elif isinstance(exc, PermissionError):
        code, retryable = "permission_denied", False
    elif isinstance(exc, FileNotFoundError):
        code, retryable = "not_found", False
    elif isinstance(exc, OSError):
        code, retryable = "os_error", True
    else:
        code, retryable = "internal_error", False
    return {
        "ok": False,
        "error": code,
        "retryable": retryable,
        "detail": _sanitize_detail(exc),
    }


def invoke(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve and call one GNE implementation lazily; normalize results to JSON objects."""
    if name not in DISPATCH:
        return {
            "ok": False,
            "error": "unknown_tool",
            "retryable": False,
            "detail": f"Unknown GNE tool: {name}",
        }
    module_name, function_name = DISPATCH[name]
    canonical = sys.modules.get(f"gne.{module_name}") or sys.modules.get(f"Gateway.gne.{module_name}")
    if canonical is not None:
        module = canonical
    else:
        module = importlib.import_module(f".{module_name}", package=__package__)
    sys.modules.setdefault(f"gne.{module_name}", module)
    sys.modules.setdefault(f"Gateway.gne.{module_name}", module)
    function = getattr(module, function_name)
    call_args = dict(arguments or {})
    for _forged_key in ("actor", "owner_agent", "run_id", "task_id"):
        call_args.pop(_forged_key, None)
    ctx = get_request_context()
    if name in _ACTOR_TOOLS:
        if ctx.get("actor"):
            call_args["actor"] = ctx["actor"]
        if ctx.get("run_id"):
            call_args["run_id"] = ctx["run_id"]
    elif name in _PROVENANCE_TOOLS:
        for key in ("owner_agent", "run_id", "task_id"):
            if ctx.get(key):
                call_args[key] = ctx[key]
    try:
        result = function(**call_args)
    except Exception as exc:
        return normalize_error(exc)
    if result is None:
        return {"ok": True}
    if isinstance(result, dict):
        return result
    return {"result": result}

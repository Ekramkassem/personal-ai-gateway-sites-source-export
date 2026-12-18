from __future__ import annotations

"""Lazy adapter for registering GNE tools on the existing Gateway FastMCP app.

No FastMCP import occurs here. The caller passes its existing FastMCP instance:
    from gne.fastmcp_adapter import register_gne_tools
    register_gne_tools(mcp)

GNE implementation modules are imported only when a registered tool is called.
"""
import asyncio
import inspect
from typing import Annotated, Any, Callable, Literal

try:
    from pydantic import Field as _PydanticField
except ImportError:  # pragma: no cover
    _PydanticField = None  # type: ignore[assignment]

from .dispatch import DISPATCH, invoke, request_context

P = inspect.Parameter
EMPTY = inspect.Parameter.empty
PipeMode = Literal["pipe", "pty"]
OutputStream = Literal["combined", "stdout", "stderr"]
NullableString = str | None
NullableNumber = float | None
NullableInteger = int | None
NullableBool = bool | None


def _bounded(typ: Any, **constraints: Any) -> Any:
    if _PydanticField is None:
        return typ
    return Annotated[typ, _PydanticField(**constraints)]


_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_MUTATE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
_MUTATE_IDEMPOTENT = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
_DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False}

TOOL_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "gne_host_capabilities": _READ_ONLY,
    "gne_fs_read": _READ_ONLY,
    "gne_fs_read_multi": _READ_ONLY,
    "gne_fs_write": _DESTRUCTIVE,
    "gne_fs_edit_block": _DESTRUCTIVE,
    "gne_fs_undo": _DESTRUCTIVE,
    "gne_fs_list": _READ_ONLY,
    "gne_fs_stat": _READ_ONLY,
    "gne_fs_move": _DESTRUCTIVE,
    "gne_search_start": _MUTATE,
    "gne_search_read": _READ_ONLY,
    "gne_search_stop": _MUTATE_IDEMPOTENT,
    "gne_term_start": _MUTATE,
    "gne_term_interact": _MUTATE,
    "gne_term_read": _READ_ONLY,
    "gne_term_list": _READ_ONLY,
    "gne_term_terminate": _DESTRUCTIVE,
    "gne_process_list": _READ_ONLY,
    "gne_process_kill": _DESTRUCTIVE,
    "gne_coding_project_discover": _READ_ONLY,
    "gne_coding_task_classify": _READ_ONLY,
    "gne_coding_plan_build": _READ_ONLY,
    "gne_coding_session_create": _MUTATE,
    "gne_coding_session_status": _READ_ONLY,
    "gne_coding_session_record": _MUTATE,
}

# name: (description, ordered parameters)
# Each parameter is (name, annotation, default). EMPTY means required.
TOOL_SPECS: dict[str, tuple[str, list[tuple[str, Any, Any]]]] = {
    "gne_host_capabilities": ("Read-only Windows, Python, memory and Job Object capabilities.", []),
    "gne_fs_read": ("Read a bounded file range; negative offset reads from the end.", [
        ("path", str, EMPTY), ("offset", int, 0), ("length", _bounded(int, ge=1, le=100000), 2000),
        ("max_bytes", _bounded(int, ge=1, le=10485760), 1048576), ("encoding", str, "utf-8")]),
    "gne_fs_read_multi": ("Read multiple bounded files in one request.", [
        ("paths", list[str], EMPTY), ("max_bytes_each", _bounded(int, ge=1, le=10485760), 1048576), ("encoding", str, "utf-8")]),
    "gne_fs_write": ("Atomically write a file and return hash and undo receipt.", [
        ("path", str, EMPTY), ("content", str, EMPTY), ("encoding", str, "utf-8"),
        ("expected_sha256", NullableString, None), ("run_id", NullableString, None)]),
    "gne_fs_edit_block": ("Apply exact-match-only edits; fuzzy matching is diagnostic and never mutates.", [
        ("path", str, EMPTY), ("old_string", str, EMPTY), ("new_string", str, EMPTY),
        ("expected_replacements", _bounded(int, ge=1, le=10000), 1), ("expected_sha256", NullableString, None),
        ("run_id", NullableString, None)]),
    "gne_fs_undo": ("Restore exact prior file bytes from an undo receipt.", [
        ("undo_id", str, EMPTY), ("force", bool, False), ("run_id", NullableString, None)]),
    "gne_fs_list": ("List a directory with reparse-tag awareness and symlink loop protection.", [
        ("path", str, EMPTY), ("recursive", bool, False), ("max_depth", _bounded(NullableInteger, ge=0, le=64), None),
        ("max_entries", _bounded(int, ge=1, le=10000), 1000), ("include_hidden", bool, True),
        ("follow_symlinks", bool, False), ("pattern", NullableString, None)]),
    "gne_fs_stat": ("Return file or directory metadata.", [("path", str, EMPTY)]),
    "gne_fs_move": ("Move or rename a file or directory.", [
        ("source", str, EMPTY), ("destination", str, EMPTY), ("run_id", NullableString, None),
        ("overwrite", bool, False)]),
    "gne_search_start": ("Start a cancellable background ripgrep search (wall-clock timeout).", [
        ("root", str, EMPTY), ("query", str, EMPTY), ("glob", NullableString, None),
        ("max_results", _bounded(int, ge=1, le=50000), 1000), ("context_lines", _bounded(int, ge=0, le=50), 0),
        ("case_sensitive", NullableBool, None), ("regex", bool, True),
        ("hidden", bool, False), ("no_ignore", bool, False),
        ("timeout_seconds", _bounded(NullableNumber, ge=0.0, le=3600.0), 60.0), ("rg_path", NullableString, None),
        ("expected_rg_sha256", NullableString, None)]),
    "gne_search_read": ("Read a page of results from a background search.", [
        ("search_id", str, EMPTY), ("offset", _bounded(int, ge=0), 0), ("limit", _bounded(int, ge=1, le=1000), 100),
        ("wait_seconds", _bounded(float, ge=0.0, le=300.0), 2.0), ("include_context", bool, True)]),
    "gne_search_stop": ("Cancel a background search.", [("search_id", str, EMPTY)]),
    "gne_term_start": ("Start a persistent process session; pipe default, PTY for interactive programs.", [
        ("executable", str, EMPTY), ("argv", list[str], EMPTY), ("cwd", NullableString, None),
        ("mode", PipeMode, "pipe"), ("timeout_seconds", _bounded(NullableNumber, ge=0.0, le=86400.0), None),
        ("cols", _bounded(int, ge=1, le=1000), 120), ("rows", _bounded(int, ge=1, le=500), 30),
        ("wait_initial_ms", _bounded(int, ge=0, le=60000), 250)]),
    "gne_term_interact": ("Send input to a running terminal or REPL session; returns combined, stdout and stderr deltas.", [
        ("session_id", str, EMPTY), ("input_text", str, EMPTY), ("wait_ms", _bounded(int, ge=0, le=60000), 250),
        ("max_bytes", _bounded(int, ge=1, le=4194304), 65536), ("normalize_pty_newlines", bool, True)]),
    "gne_term_read": ("Read combined, stdout or stderr output using independent UTF-8-safe cursors.", [
        ("session_id", str, EMPTY), ("cursor", _bounded(int, ge=0), 0), ("max_bytes", _bounded(int, ge=1, le=4194304), 65536),
        ("stream", OutputStream, "combined"), ("stdout_cursor", _bounded(NullableInteger, ge=0), None),
        ("stderr_cursor", _bounded(NullableInteger, ge=0), None), ("wait_ms", _bounded(int, ge=0, le=60000), 0)]),
    "gne_term_list": ("List GNE-owned terminal sessions.", []),
    "gne_term_terminate": ("Terminate one GNE-owned process tree and close its session.", [
        ("session_id", str, EMPTY), ("remove", bool, False), ("grace_seconds", _bounded(float, ge=0.0, le=60.0), 0.5)]),
    "gne_process_list": ("List process metadata, including creation time for identity checks.", [
        ("name_filter", NullableString, None), ("pid", _bounded(NullableInteger, ge=1), None),
        ("include_cmdline", bool, False), ("limit", _bounded(int, ge=1, le=10000), 256)]),
    "gne_process_kill": ("Terminate a process only when PID and creation time still identify the same process.", [
        ("pid", _bounded(int, ge=5), EMPTY), ("create_time", _bounded(float, gt=0.0), EMPTY),
        ("tree", bool, False), ("force", bool, False),
        ("grace_seconds", _bounded(float, ge=0.0, le=60.0), 0.5), ("tolerance_seconds", _bounded(float, ge=0.0, le=60.0), 0.5)]),
    "gne_coding_project_discover": ("Read-only bounded discovery of a project under the trusted Windows root.", [
        ("project_root", str, EMPTY), ("max_files", _bounded(int, ge=1, le=25000), 2500)]),
    "gne_coding_task_classify": ("Classify a coding request as fast, standard, or deep without calling another model.", [
        ("description", str, EMPTY)]),
    "gne_coding_plan_build": ("Build a deterministic model-neutral coding workflow plan.", [
        ("description", str, EMPTY), ("project_name", str, EMPTY)]),
    "gne_coding_session_create": ("Create a durable coding session checkpoint in the local Gateway state store.", [
        ("project_root", str, EMPTY), ("description", str, EMPTY), ("plan", dict[str, Any], EMPTY)]),
    "gne_coding_session_status": ("Read a coding session checkpoint and its receipts.", [
        ("session_id", str, EMPTY)]),
    "gne_coding_session_record": ("Record a coding step receipt; states: completed, failed, blocked.", [
        ("session_id", str, EMPTY), ("step_id", str, EMPTY),
        ("state", Literal["completed", "failed", "blocked"], EMPTY), ("receipt", dict[str, Any], EMPTY)]),
}


def _make_handler(
    name: str,
    description: str,
    parameters: list[tuple[str, Any, Any]],
    *,
    async_wrapper: bool = False,
    request_context_provider: Callable[[], dict[str, str | None]] | None = None,
):
    signature_parameters = [
        P(param_name, P.POSITIONAL_OR_KEYWORD, default=default, annotation=annotation)
        for param_name, annotation, default in parameters
    ]
    signature = inspect.Signature(signature_parameters, return_annotation=dict[str, Any])

    def _call_with_context(ctx: dict[str, str | None] | None, **kwargs: Any) -> dict[str, Any]:
        if ctx:
            with request_context(
                actor=ctx.get("actor"),
                owner_agent=ctx.get("owner_agent"),
                run_id=ctx.get("run_id"),
                task_id=ctx.get("task_id"),
            ):
                return invoke(name, kwargs)
        return invoke(name, kwargs)

    if async_wrapper:
        async def handler(**kwargs: Any) -> dict[str, Any]:
            ctx = request_context_provider() if request_context_provider is not None else None
            return await asyncio.to_thread(_call_with_context, ctx, **kwargs)
    else:
        def handler(**kwargs: Any) -> dict[str, Any]:
            ctx = request_context_provider() if request_context_provider is not None else None
            return _call_with_context(ctx, **kwargs)

    handler.__name__ = name
    handler.__qualname__ = name
    handler.__doc__ = description
    handler.__annotations__ = {param_name: annotation for param_name, annotation, _ in parameters}
    handler.__annotations__["return"] = dict[str, Any]
    handler.__signature__ = signature
    return handler


def register_gne_tools(
    mcp: Any,
    request_context_provider: Callable[[], dict[str, str | None]] | None = None,
) -> list[str]:
    """Register the GNE tool set on an existing FastMCP instance; idempotent.

    Gateway integration should pass `request_context_provider` returning trusted
    `actor`, `owner_agent`, `run_id`, and `task_id` from the authenticated request.
    """
    tool_sig_params = inspect.signature(mcp.tool).parameters
    supports_run_in_thread = "run_in_thread" in tool_sig_params
    supports_annotations = "annotations" in tool_sig_params
    already_registered: set[str] = getattr(mcp, "_gne_registered_tools", None)
    if already_registered is None:
        already_registered = set()
        setattr(mcp, "_gne_registered_tools", already_registered)
    registered: list[str] = []
    for name, (description, parameters) in TOOL_SPECS.items():
        if name not in DISPATCH:
            raise RuntimeError(f"GNE tool has no dispatch target: {name}")
        if name in already_registered:
            continue
        handler = _make_handler(
            name,
            description,
            parameters,
            async_wrapper=not supports_run_in_thread,
            request_context_provider=request_context_provider,
        )
        tool_kwargs: dict[str, Any] = {"name": name, "description": description}
        if supports_run_in_thread:
            tool_kwargs["run_in_thread"] = True
        if supports_annotations and name in TOOL_ANNOTATIONS:
            tool_kwargs["annotations"] = TOOL_ANNOTATIONS[name]
        mcp.tool(**tool_kwargs)(handler)
        already_registered.add(name)
        registered.append(name)
    return registered

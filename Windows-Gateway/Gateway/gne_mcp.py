from __future__ import annotations

"""Standalone MCP stdio entrypoint for Gateway Native Execution.

The canonical tool registry and handlers are shared with gne.fastmcp_adapter.
This small JSON-RPC transport avoids importing FastMCP into the stdio host,
because FastMCP's Windows descriptor redirection interferes with interactive
subprocess pipes used by the standalone Gateway shadow server.
"""

import json
import sys
from inspect import Parameter
from typing import Any

from pydantic import TypeAdapter

from gne.dispatch import DISPATCH, invoke
from gne.fastmcp_adapter import TOOL_ANNOTATIONS, TOOL_SPECS

EMPTY = Parameter.empty
SERVER_INFO = {"name": "gateway-native-execution", "version": "0.1.0"}


def _schema_for(annotation: Any, default: Any) -> dict[str, Any]:
    schema = TypeAdapter(annotation).json_schema()
    if default is not EMPTY:
        schema["default"] = default
    return schema


def _tool_list() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for name, (description, parameters) in TOOL_SPECS.items():
        properties: dict[str, Any] = {}
        required: list[str] = []
        for param_name, annotation, default in parameters:
            properties[param_name] = _schema_for(annotation, default)
            if default is EMPTY:
                required.append(param_name)
        tools.append({
            "name": name,
            "description": description,
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            "annotations": TOOL_ANNOTATIONS.get(name, {}),
        })
    return tools


def _validate_arguments(name: str, arguments: Any) -> dict[str, Any]:
    if name not in TOOL_SPECS or name not in DISPATCH:
        raise ValueError(f"Unknown GNE tool: {name}")
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be a JSON object.")

    _, parameters = TOOL_SPECS[name]
    allowed = {param_name for param_name, _, _ in parameters}
    unexpected = set(arguments) - allowed
    if unexpected:
        raise ValueError(f"Unexpected argument(s): {', '.join(sorted(unexpected))}")

    validated: dict[str, Any] = {}
    for param_name, annotation, default in parameters:
        if param_name in arguments:
            validated[param_name] = TypeAdapter(annotation).validate_python(arguments[param_name])
        elif default is EMPTY:
            raise ValueError(f"Missing required argument: {param_name}")
        else:
            validated[param_name] = default
    return validated


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message[:2000]}}


def _handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "exit":
        raise EOFError

    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": _tool_list()}
    elif method == "tools/call":
        name = params.get("name")
        try:
            arguments = _validate_arguments(name, params.get("arguments") or {})
            tool_result = invoke(name, arguments)
            result = {
                "content": [{"type": "text", "text": json.dumps(tool_result, ensure_ascii=False)}],
                "structuredContent": tool_result,
            }
            if isinstance(tool_result, dict) and tool_result.get("ok") is False:
                result["isError"] = True
        except Exception as exc:
            error_result = {"ok": False, "error": str(exc)[:2000]}
            result = {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps(error_result, ensure_ascii=False)}],
                "structuredContent": error_result,
            }
    else:
        if request_id is None:
            return None
        return _rpc_error(request_id, -32601, f"Method not found: {method}")

    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> None:
    while True:
        raw_line = sys.stdin.buffer.readline()
        if not raw_line:
            break
        try:
            message = json.loads(raw_line.decode("utf-8"))
            if not isinstance(message, dict):
                continue
            response = _handle(message)
        except EOFError:
            break
        except Exception as exc:
            request_id = message.get("id") if isinstance(message, dict) else None
            response = _rpc_error(request_id, -32603, str(exc)) if request_id is not None else None

        if response is not None:
            wire = json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n"
            sys.stdout.buffer.write(wire.encode("utf-8"))
            sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()

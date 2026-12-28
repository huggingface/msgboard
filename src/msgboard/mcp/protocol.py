"""FastMCP registration and the boundary between the SDK and the wire."""

import inspect
import json
from collections.abc import Callable
from functools import wraps
from time import monotonic
from typing import Any, TypeVar

import mcp_types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ValidationError
from fastmcp.server.dependencies import get_context, get_http_request
from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from pydantic import ValidationError as SchemaError

from .board import Board, Record
from .errors import Problem, translate

F = TypeVar("F", bound=Callable[..., Any])


def board() -> Board:
    session = get_context().lifespan_context
    if "board" in session:
        return session["board"]
    return get_http_request().state.msgboard_client


def failure(problem: Problem) -> ToolResult:
    # The same JSON goes to text-only and structured MCP consumers.
    return ToolResult(structured_content=problem.payload(), is_error=True)


class CallMonitor(Middleware):
    """Report schema mistakes without echoing values. Count only known operations."""

    def __init__(self, *, track_usage: bool = True) -> None:
        self.track_usage = track_usage
        self.stats: dict[str, dict[str, int]] = {}

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        start = monotonic()
        name = context.message.name
        try:
            result = await call_next(context)
        except NotFoundError:
            return failure(
                Problem(
                    "TOOL_UNAVAILABLE",
                    "This server does not offer that tool.",
                    "List available tools. Read-only mode omits all writes.",
                    recoverable=False,
                )
            )
        except ValidationError as exc:
            issues = []
            if isinstance(exc.__cause__, SchemaError):
                for issue in exc.__cause__.errors(include_input=False, include_url=False)[:5]:
                    issues.append({"field": ".".join(map(str, issue["loc"])), "reason": issue["msg"]})
            result = failure(
                Problem(
                    "INVALID_ARGUMENT",
                    "Check the indicated parameters.",
                    "Use the tool's input schema. IDs are integers and request_id is a stable string.",
                    issues=issues,
                )
            )
        # A stateless endpoint is shared by many identities. Never expose
        # another account's usage in the status resource.
        if not self.track_usage:
            return result
        elapsed = round(1000 * (monotonic() - start))
        stats = self.stats.setdefault(name, {"calls": 0, "errors": 0, "slowest_ms": 0})
        stats["calls"] += 1
        stats["errors"] += int(result.is_error)
        stats["slowest_ms"] = max(stats["slowest_ms"], elapsed)
        return result


def tool_registrar(mcp: FastMCP, read_only: bool) -> Callable[..., Any]:
    """Use explicit allowlisting. Never publish an unrestricted SDK dispatcher."""

    def tool(
        group: str, example: Record, *, write: bool = False, destructive: bool = False
    ) -> Callable[[F], F]:
        def register(fn: F) -> F:
            if read_only and write:
                return fn
            name = f"msgboard_{fn.__name__}"
            rpc = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": example},
            }
            description = (
                f"{inspect.getdoc(fn)}\nExamples\n{json.dumps(rpc, ensure_ascii=False, separators=(',', ':'))}\n"
                "Idempotency\n"
                + ("Retry with identical arguments." if write else "Read only. Safe to repeat.")
            )

            @wraps(fn)
            def invoke(*args: Any, **kwargs: Any) -> Any:
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:
                    return failure(translate(exc, name))

            # FastMCP runs each synchronous handler on a worker thread. This is
            # important for long polls, which must not block unrelated tools.
            mcp.tool(
                invoke,
                name=name,
                description=description,
                tags={group},
                annotations={
                    "readOnlyHint": not write,
                    "destructiveHint": destructive,
                    "idempotentHint": True,
                    "openWorldHint": True,
                },
                run_in_thread=True,
            )
            return fn

        return register

    return tool

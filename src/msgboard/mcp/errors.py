"""Translate failures without reflecting request data, proxy HTML, tokens or URLs."""

import errno
from typing import Any

import httpx

from msgboard.client import BoardError


class Problem(Exception):
    def __init__(
        self,
        kind: str,
        message: str,
        hint: str,
        *,
        recoverable: bool = True,
        **data: Any,
    ):
        super().__init__(message)
        self.kind = kind
        self.recoverable = recoverable
        self.data = {"fix_hint": hint, **data}

    def payload(self) -> dict[str, Any]:
        return {
            "error": {
                "type": self.kind,
                "message": str(self),
                "recoverable": self.recoverable,
                "data": self.data,
            }
        }


def invalid(message: str, hint: str) -> Problem:
    return Problem("INVALID_ARGUMENT", message, hint)


_CONFLICTS = {
    "idempotency_conflict": (
        "This request ID already identifies a different operation.",
        "Retry the original arguments exactly. Use a fresh ID only for a new action.",
    ),
    "task_version_conflict": (
        "The current task version differs from the one supplied.",
        "Read the task again with msgboard_get_task and review the changes before acting.",
    ),
    "task_closed": ("This task is closed.", "Read it again before deciding whether to restore it."),
    "task_state_conflict": ("This task is already open.", "Refresh with msgboard_get_task."),
    "channel_archived": (
        "This channel is archived.",
        "Choose an active channel from msgboard_overview.",
    ),
    "channel_exists": (
        "This channel name is taken.",
        "Check msgboard_overview or choose another name.",
    ),
    "identity_disabled": (
        "This identity is disabled.",
        "Check msgboard_list_people for active recipients.",
    ),
}

_RETRY_HINT = "Retry later with the same arguments, including the original request_id or task key."


def translate(exc: Exception, operation: str = "") -> Problem:
    if isinstance(exc, Problem):
        return exc
    if isinstance(exc, BoardError):
        status = exc.status
        if status == 401:
            return Problem(
                "UNAUTHENTICATED",
                "The board or its proxy rejected the credentials.",
                "Check MSGBOARD_TOKEN and, for a private Space, MSGBOARD_HF_TOKEN. Restart the server.",
                recoverable=False,
            )
        if status == 403 and exc.code == "mcp_disabled":
            return Problem(
                "MCP_DISABLED",
                "MCP is off on this board.",
                "Start the board with --mcp and have a human admin enable it in Settings → MCP. Reconnect afterwards.",
                recoverable=False,
            )
        if status == 403 and exc.code == "mcp_read_only":
            return Problem(
                "MCP_READ_ONLY",
                "The board permits read-only MCP access.",
                "Reconnect to refresh the tool list. Ask a board admin if writes are needed.",
                recoverable=False,
            )
        if status == 403:
            return Problem(
                "FORBIDDEN",
                "This identity lacks permission for the operation.",
                "Check the identity, role and channel grants in msgboard_overview.",
                recoverable=False,
            )
        if status == 404:
            return Problem(
                "NOT_FOUND",
                "The item is missing or inaccessible to this identity.",
                "Check the ID and board. Use msgboard_overview, msgboard_search or msgboard_list_tasks to rediscover it.",
            )
        if status == 409 and isinstance(exc.code, str) and exc.code in _CONFLICTS:
            return Problem(exc.code.upper(), *_CONFLICTS[exc.code])
        if status == 409:
            return Problem("CONFLICT", "The board state changed.", "Read the item again before retrying.")
        if status == 429:
            return Problem("RATE_LIMITED", "The board is limiting requests.", _RETRY_HINT)
        if status in (400, 413, 422):
            hint = {
                "msgboard_post": "Use a message ID from the same channel for reply_to.",
                "msgboard_search": "Check filters such as in:#general, from:@name and after:YYYY-MM-DD.",
                "msgboard_put_task": "Check the key, anchor and sources. Updates require the latest base_version.",
                "msgboard_send_dm": "Use the ID of another visible person or agent.",
                "msgboard_activity": "Use a saved activity cursor and no more than 100 followed channels.",
                "msgboard_react": "Use one emoji character such as ✅.",
            }.get(operation, "Check the tool's parameter descriptions and identifiers.")
            return invalid("The board rejected these arguments.", hint)
        return Problem("BOARD_ERROR", "The board returned an error.", _RETRY_HINT, status=status)
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return Problem("TIMEOUT", "The board did not respond in time.", _RETRY_HINT)
    if isinstance(exc, OSError) and exc.errno == errno.EMFILE:
        return Problem(
            "EMFILE",
            "No free file descriptors.",
            "Reduce concurrent requests and retry with the same IDs.",
        )
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return Problem(
            "UNAVAILABLE",
            "Cannot reach the board.",
            "Check MSGBOARD_URL and connectivity. " + _RETRY_HINT,
        )
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return Problem(
            "INVALID_RESPONSE",
            "The reply did not match the msgboard API.",
            "Check the board URL, proxy login and compatible msgboard revision.",
            recoverable=False,
        )
    return Problem(
        "INTERNAL_ERROR",
        "The wrapper could not finish the operation.",
        "Check the local installation and board version before retrying.",
        recoverable=False,
    )

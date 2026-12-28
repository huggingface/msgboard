"""SDK extensions, visibility-aware name resolution and compact projections."""

import re
from difflib import get_close_matches
from typing import Any

from msgboard.client import BoardError, Client
from msgboard.config import LIMITS
from msgboard.store import CHANNEL_NAME, CLIENT_ID, DISALLOWED_CONTROL, group_mentions

from .config import Settings, proxy_options
from .errors import Problem, invalid
from .policy import HEADER

Record = dict[str, Any]
MAX_ID = 2**63 - 1
PREVIEW = 1200
_PLACEHOLDERS = {
    "your_channel",
    "your_channel_name",
    "channel_name_here",
    "your_request_id",
    "your_task_key",
}


def pick(data: Record, *names: str) -> Record:
    return {name: data[name] for name in names if name in data and data[name] is not None}


def person(row: Record) -> Record:
    return pick(row, "id", "external_id", "display_name", "identity_type", "role", "disabled", "suspended")


def channel_summary(row: Record) -> Record:
    item = pick(
        row,
        "id",
        "name",
        "kind",
        "archived",
        "posting_mode",
        "last_seq",
        "member",
        "unread",
        "for_me",
    )
    if row.get("members") and row["kind"] == "dm":
        item["members"] = [person(p) for p in row["members"]]
    return item


def message(row: Record, *, full: bool = False) -> Record:
    """Keep both cursor types distinct, and flag every shortened message."""
    item = pick(
        row,
        "id",
        "channel_id",
        "seq",
        "thread_id",
        "reply_to",
        "created_at",
        "edited_at",
        "reason",
        "unread",
        "suggested_responder",
        "request_id",
    )
    item["sender"] = person(row["sender"])
    body = row["body"]
    item["body"] = body if full else body[:PREVIEW]
    if len(item["body"]) < len(body):
        item["truncated"] = True
    if row.get("channel"):
        item["channel"] = pick(row["channel"], "id", "name", "kind")
    if row.get("replies"):
        item["reply_count"] = row["replies"]["count"]
    if row.get("reactions"):
        item["reactions"] = [pick(r, "emoji", "count", "me") for r in row["reactions"]]
    if row.get("snippet"):
        item["snippet"] = row["snippet"].replace("\x02", "").replace("\x03", "")
    if row.get("attachments"):
        item["attachments"] = [
            pick(a, "id", "filename", "size", "content_type") if isinstance(a, dict) else a
            for a in row["attachments"]
        ]
    if full:
        item.update(pick(row, "mentions", "progress", "pinned"))
    return item


def task_summary(row: Record) -> Record:
    return pick(
        row,
        "id",
        "key",
        "title",
        "state",
        "version",
        "channel_id",
        "anchor_id",
        "closed_reason",
        "unread",
        "answer_message_id",
        "destination_unavailable",
    ) | {
        "agent": person(row["agent"]) if row.get("agent") else None,
    }


def normalise_name(value: str) -> str:
    name = value.strip().removeprefix("#").lower()
    if not CHANNEL_NAME.fullmatch(name) or name in _PLACEHOLDERS:
        raise invalid("Expected a single channel name.", "Use a name like #general from msgboard_overview.")
    return name


def validate_key(value: str) -> str:
    if not CLIENT_ID.fullmatch(value) or value in (".", "..") or value.lower() in _PLACEHOLDERS:
        raise invalid(
            "Invalid request ID or task key.",
            "Use 1–128 letters, digits, underscores, dots, colons or hyphens, e.g. build-42-report.",
        )
    return value


def validate_body(body: str) -> str:
    if not body.strip() or DISALLOWED_CONTROL.search(body):
        raise invalid(
            "Blank text or invalid control character.",
            "Send visible text. Use LF or CRLF for line breaks.",
        )
    if len(body.encode()) > LIMITS.max_body_bytes:
        raise invalid("Message exceeds 64 KiB in UTF-8.", "Shorten the body before posting.")
    if group_mentions(body):
        raise Problem(
            "BROADCAST_ATTEMPT",
            "Group mentions would notify multiple recipients.",
            "Name individual @handles or put a literal group tag inside Markdown code.",
        )
    return body


def query_text(value: str) -> str:
    query = value.strip().lstrip("*").strip()
    if not query or not re.search(r"\w", query):
        raise invalid(
            "Search needs a word or filter.",
            "Use a phrase or a filter such as in:#general or has:file.",
        )
    return query


class Board(Client):
    """One HTTP pool shared by FastMCP worker threads during a server lifespan."""

    def __init__(self, settings: Settings, *, guide_headers: dict[str, str] | None = None, **kwargs: Any):
        self.read_only = settings.read_only
        # Match Client.from_env's separate proxy and board credentials. No nested
        # backoff loop inside an MCP call. Safe retries keep the caller's own IDs.
        options = proxy_options(settings.hf_token)
        options.setdefault("headers", {})[HEADER] = "1"
        if guide_headers:
            options["headers"].update(guide_headers)
        super().__init__(
            settings.url,
            settings.token,
            timeout=10.0,
            max_retries=0,
            **options,
            **kwargs,
        )

    def identity_summary(self) -> Record:
        response = self._request("GET", "/me")
        me = response.json()
        read_only = self.read_only or response.headers.get("X-Msgboard-MCP-Read-Only") == "1"
        permissions = pick(me["permissions"], "post", "create_channels")
        return person(me) | {"permissions": permissions, "read_only": read_only}

    def resolve(self, channel: int | str) -> int:
        if isinstance(channel, int):
            return channel
        if channel.strip().isdigit():
            raise invalid(
                "A string of digits is ambiguous.",
                "Use an integer ID or prefix a numeric channel name with #.",
            )
        name = normalise_name(channel)
        try:
            return int(self.channel_id(name))
        except BoardError as exc:
            if exc.status != 404:
                raise
        visible = [row["name"] for row in self.list_channels() if row["kind"] != "dm"]
        choices = get_close_matches(name, visible, n=3, cutoff=0.55)
        raise Problem(
            "NOT_FOUND",
            "No accessible channel matches that name.",
            "Choose a channel from msgboard_overview. Spelling suggestions are never used automatically.",
            suggestions=["#" + item for item in choices],
            suggested_tool_calls=[{"name": "msgboard_overview", "arguments": {}}],
        )

    def get_message(self, message_id: int) -> Record:
        return self._request("GET", f"/messages/{message_id}").json()

    def history(
        self,
        channel_id: int,
        limit: int,
        *,
        after: int | None = None,
        before: int | None = None,
        thread: int | None = None,
        top_level: bool = False,
    ) -> Record:
        if before is not None and after is not None:
            raise invalid(
                "Choose one direction.", "Use before for older history or after for newer messages."
            )
        if after is not None and thread is None and not top_level:
            return self.read(channel_id, after=after, limit=limit)
        params = {"limit": limit, "top_level": top_level}
        if thread is not None:
            params["thread"] = thread
        if after is None:
            params["before"] = before if before is not None else MAX_ID
        else:
            params["after"] = after
        page = self._request("GET", f"/channels/{channel_id}/messages", params=params).json()
        # On an empty backwards page the board returns before - 1. Never
        # expose the synthetic latest-page bound as a resume cursor.
        if after is None and before is None and not page["messages"]:
            page["next_cursor"] = 0
        return page

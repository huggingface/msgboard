"""Persistent, board-wide MCP access policy and stdio discovery."""

import sqlite3
import time
from dataclasses import replace
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from msgboard import store
from msgboard.auth import Principal
from msgboard.client import BoardError, Client
from msgboard.errors import ApiError, bad_request, conflict, forbidden

from .config import Settings, proxy_options

KEY = "msgboard_mcp"
HEADER = "X-Msgboard-MCP"


class Policy(BaseModel):
    """Use a single existing settings row, updated by msgboard's serialised writer."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    enabled: bool
    read_only: bool
    revision: int = Field(ge=0)

    def check(self, *, write: bool = False) -> None:
        if not self.enabled:
            raise ApiError(403, "mcp_disabled", "MCP is off. A board admin can enable it in Settings → MCP.")
        if self.read_only and write:
            raise ApiError(403, "mcp_read_only", "MCP is read-only on this board.")


def load_policy(conn: sqlite3.Connection) -> Policy:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (KEY,)).fetchone()
    if row is None:
        return Policy(enabled=False, read_only=True, revision=0)
    try:
        return Policy.model_validate_json(row[0])
    except ValidationError:
        raise ApiError(503, "mcp_policy_error", "Cannot read the saved MCP settings.") from None


def can_manage(identity: Principal) -> bool:
    return bool(identity.is_human and identity.is_admin)


def read_policy(conn: sqlite3.Connection, token: str | None) -> tuple[Policy, bool]:
    actor = store.authenticate(conn, token, time.time())
    return load_policy(conn), can_manage(actor)


def save_policy(conn: sqlite3.Connection, token: str | None, data: Any) -> Policy:
    # Check privileges and revision inside the same transaction as the change.
    now = time.time()
    actor = store.authenticate(conn, token, now)
    if not can_manage(actor):
        raise forbidden("Only a human board admin can change MCP access.")
    try:
        update = Policy.model_validate(data)
    except ValidationError:
        raise bad_request("Supply enabled and read_only as booleans and the current revision.") from None
    current = load_policy(conn)
    if current.revision != update.revision:
        raise conflict("mcp_conflict", "MCP settings changed in another session. Reload before saving.")
    if update == current:
        return current
    saved = update.model_copy(update={"revision": current.revision + 1})
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (KEY, saved.model_dump_json()))
    store.audit(conn, actor.id, "settings.mcp", "settings", saved.model_dump(), now)
    return saved


def effective_settings(settings: Settings) -> Settings:
    """Older boards have no MCP policy route and return 404."""
    options = proxy_options(settings.hf_token)
    options.setdefault("headers", {})[HEADER] = "1"
    with Client(settings.url, settings.token, max_retries=0, **options) as client:
        try:
            data = client.mcp_settings()
        except BoardError as exc:
            if exc.status == 404:
                # An older board accepts marked SDK calls. A new board started
                # without --mcp deliberately denies them, including after restarts.
                client.me()
                return settings
            raise
    if (
        not isinstance(data, dict)
        or type(data.get("enabled")) is not bool
        or type(data.get("read_only")) is not bool
    ):
        raise ValueError("Invalid MCP policy.")
    if not data["enabled"]:
        raise BoardError(403, "mcp_disabled", "MCP is disabled.")
    return replace(settings, read_only=settings.read_only or data["read_only"])

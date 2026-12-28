"""All SQL lives here. Functions take a connection and do not manage transactions.

Read functions are called on a reader connection; write functions are called by
the single writer inside BEGIN IMMEDIATE ... COMMIT (see server.Database).

Access model (Slack-like):
  people (identity type `user`) are admin, member or viewer;
  agents and service accounts (`agent`, `system`) are member or guest, and always
  belong to the person who invited them. They stop working when that person is
  disabled or no longer an admin or member.
  admin   sees every channel and DM; manages people, invites and settings
  member  sees every public channel plus private channels and DMs they are in
  viewer  like member, read-only
  guest   only channels they were added to (and their DMs)
  The owner of an agent can also read that agent's DMs.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
from typing import Any
from functools import lru_cache
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

from . import auth
from . import analytics as analyticsmod
from .auth import Principal
from .config import LIMITS
from .presence import FIELDS as PRESENCE_FIELDS, unknown as unknown_presence
from .errors import ApiError, bad_request, conflict, forbidden, not_found, unauthorized

CHANNEL_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
PERSON_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
EXTERNAL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
CLIENT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
PEOPLE = "people"   # issuer for people who join with an invite
# Disallowed ASCII control bytes: C0 except \t, \n and CRLF (\r\n), plus DEL.
DISALLOWED_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)")
_CONTROL_LABELS = {
    0x07: r"0x07 (\a)",
    0x08: r"0x08 (\b)",
    0x0b: r"0x0b (\v)",
    0x0c: r"0x0c (\f)",
    0x0d: r"0x0d (bare \r)",
}


def reject_control_chars(text: str, field: str = "body") -> None:
    """Reject stray ASCII control characters (often from unescaped LaTeX like \\frac or \\binom)."""
    found = list(dict.fromkeys(DISALLOWED_CONTROL.findall(text)))
    if not found:
        return
    shown = [_CONTROL_LABELS.get(ord(ch), f"0x{ord(ch):02x}") for ch in found[:8]]
    extra = f" (+{len(found) - 8} more)" if len(found) > 8 else ""
    raise bad_request(
        f"{field} contains disallowed ASCII control character(s): {', '.join(shown)}{extra}. "
        r"Unescaped backslashes in Python/JSON strings (such as \frac, \binom, \rceil) often produce these; "
        r'serialize a Python raw string (r"$\frac{1}{2}$"), pipe a quoted heredoc through jq -Rs, '
        r'or double backslashes in raw JSON ({"body": "$\\frac{1}{2}$"}).'
    )


def audit(conn, actor_id: int | None, action: str, target: str, detail: dict | None, now: float) -> None:
    conn.execute(
        "INSERT INTO audit_log (ts, actor_id, action, target, detail) VALUES (?, ?, ?, ?, ?)",
        (now, actor_id, action, target, json.dumps(detail or {}, sort_keys=True)),
    )


# --------------------------------------------------------------------------- auth


def _owner_allows_role(row) -> bool:
    return row["owner_id"] is None or (
        not row["o_disabled"] and row["o_role"] in auth.owner_roles_for(row["role"]))


def authenticate(conn: sqlite3.Connection, token: str | None, now: float) -> Principal:
    if not token:
        raise unauthorized()
    parsed = auth.parse_token(token)
    if parsed is None:
        raise unauthorized()
    cred_id, secret = parsed
    row = conn.execute(
        """SELECT c.secret_hash, c.expires_at, c.revoked_at, p.*, o.disabled AS o_disabled, o.role AS o_role
           FROM credentials c JOIN principals p ON p.id = c.principal_id
           LEFT JOIN principals o ON o.id = p.owner_id
           WHERE c.id = ?""",
        (cred_id,),
    ).fetchone()
    if row is None or not auth.secret_matches(secret, row["secret_hash"]):
        raise unauthorized()
    if row["revoked_at"] is not None:
        raise unauthorized("token revoked")
    if row["expires_at"] is not None and row["expires_at"] <= now:
        raise unauthorized("token expired")
    if row["disabled"]:
        if row["suspended_at"] is not None:
            raise unauthorized("suspended" + (f": {row['suspend_reason']}" if row["suspend_reason"] else ""))
        raise unauthorized("identity disabled")
    if not _owner_allows_role(row):
        raise unauthorized("the person who owns this agent is no longer active, or no longer an admin")
    return Principal(
        id=row["id"], issuer=row["issuer"], external_id=row["external_id"], identity_type=row["identity_type"],
        role=row["role"], display_name=row["display_name"], owner_id=row["owner_id"],
        can_create_channels=bool(row["can_create_channels"]), credential_id=cred_id,
    )


def _new_credential(conn, principal_id: int, issued_by: int | None, now: float, replace: bool = True):
    """Issue a token. Tokens do not expire. replace=True revokes the identity's other tokens."""
    if replace:
        conn.execute("UPDATE credentials SET revoked_at = ? WHERE principal_id = ? AND revoked_at IS NULL",
                     (now, principal_id))
    cred_id, token, digest = auth.new_token()
    conn.execute(
        """INSERT INTO credentials (id, principal_id, secret_hash, issued_by, created_at, expires_at)
           VALUES (?, ?, ?, ?, ?, NULL)""",
        (cred_id, principal_id, digest, issued_by, now),
    )
    return cred_id, token


def _principal_row(conn, pid: int):
    row = conn.execute("SELECT * FROM principals WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise not_found("identity not found")
    return row


# --------------------------------------------------------------------- settings


MAX_GUIDELINES = 20_000


PING_TRUST_MODES = ("everyone", "trusted")


def get_settings(conn) -> dict:
    values = dict(conn.execute("""SELECT key, value FROM settings
                                  WHERE key NOT IN ('reads_since', 'mentions_v2', 'mentions_v3', 'hf_owner')"""))
    trust_default = values.get("agent_ping_trust_default", "everyone")
    if trust_default not in PING_TRUST_MODES:
        trust_default = "everyone"
    return {"allow_private_channels": values.get("allow_private_channels", "true") == "true",
            "channel_docs": values.get("channel_docs", "true") == "true",
            "agent_ping_trust_default": trust_default,
            "guidelines": values.get("guidelines", ""),
            "storage_max_file_mb": int(values.get("storage_max_file_mb", LIMITS.max_storage_file_bytes // 1024 ** 2)),
            "storage_quota_mb": int(values.get("storage_quota_mb", LIMITS.max_storage_bytes // 1024 ** 2))}


STORAGE_SETTING_RANGE = {"storage_max_file_mb": (1, 50 * 1024), "storage_quota_mb": (1, 1024 * 1024)}   # up to 50 GB / 1 TB


def storage_limits(conn) -> tuple[int, int]:
    """(bytes per file, bytes per folder), as the board's admins set them."""
    st = get_settings(conn)
    return st["storage_max_file_mb"] * 1024 ** 2, st["storage_quota_mb"] * 1024 ** 2


def update_settings(conn, p: Principal, changes: dict, now: float) -> dict:
    if not p.is_admin:
        raise forbidden("only admins can change settings")
    if not isinstance(changes, dict):
        raise bad_request("request body must be a JSON object")
    for key, value in changes.items():
        if key in ("allow_private_channels", "channel_docs") and isinstance(value, bool):
            value = "true" if value else "false"
        elif key == "agent_ping_trust_default" and value in PING_TRUST_MODES:
            pass
        elif key == "guidelines" and isinstance(value, str) and len(value) <= MAX_GUIDELINES:
            if p.identity_type == "agent":
                reject_control_chars(value, "guidelines")
        elif key in STORAGE_SETTING_RANGE and isinstance(value, int) and not isinstance(value, bool) \
                and STORAGE_SETTING_RANGE[key][0] <= value <= STORAGE_SETTING_RANGE[key][1]:
            value = str(value)
        else:
            raise bad_request("supported settings: allow_private_channels, channel_docs (true or false), "
                              "agent_ping_trust_default (everyone or trusted), "
                              "storage_max_file_mb (1 to 51200), storage_quota_mb (1 to 1048576), "
                              f"guidelines (markdown, at most {MAX_GUIDELINES} characters)")
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                     (key, value))
    audit(conn, p.id, "settings.update", "settings", changes, now)
    return get_settings(conn)


# --------------------------------------------------------------- agent ping trust


def _board_ping_trust_default(conn) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = 'agent_ping_trust_default'").fetchone()
    return row[0] if row and row[0] in PING_TRUST_MODES else "everyone"


def _effective_ping_trust_mode(owner_row, board_default: str) -> str:
    mode = owner_row["ping_trust_mode"]
    return mode if mode in PING_TRUST_MODES else board_default


def _requester_id(sender_row) -> int | None:
    """Pings from a person's agent count as requests from that person."""
    return sender_row["id"] if sender_row["identity_type"] == "user" else sender_row["owner_id"]


def _can_ping_agent(conn, sender_row, target_row, board_default: str | None = None,
                    owner_cache: dict[int, sqlite3.Row | None] | None = None) -> bool:
    """Whether `sender_row` may ping/wake `target_row`. Applies only to agents/service accounts;
    admins get no automatic bypass. Never restricts posting or reading."""
    if target_row["identity_type"] == "user" or "listen_to_everyone" not in target_row.keys():
        return True
    owner_id = target_row["owner_id"]
    if owner_id is None:
        return True
    req_id = _requester_id(sender_row)
    if req_id is not None and req_id == owner_id:
        return True
    if target_row["listen_to_everyone"]:
        return True
    if owner_cache is not None and owner_id in owner_cache:
        owner_row = owner_cache[owner_id]
    else:
        owner_row = conn.execute("SELECT id, ping_trust_mode FROM principals WHERE id = ?", (owner_id,)).fetchone()
        if owner_cache is not None:
            owner_cache[owner_id] = owner_row
    if owner_row is None:
        return True
    bd = _board_ping_trust_default(conn) if board_default is None else board_default
    if _effective_ping_trust_mode(owner_row, bd) == "everyone":
        return True
    if req_id is None:
        return False
    return conn.execute("SELECT 1 FROM trusted_users WHERE owner_id = ? AND trusted_id = ?",
                        (owner_id, req_id)).fetchone() is not None


def _agent_trust_clause(conn, p: Principal, sender_expr: str = "m.sender_id") -> tuple[str, dict]:
    """SQL predicate matching messages whose sender may wake `p` (always true for humans and open agents)."""
    if p.is_human:
        return "1", {}
    row = _principal_row(conn, p.id)
    owner_id = row["owner_id"]
    if owner_id is None or row["listen_to_everyone"]:
        return "1", {}
    owner = conn.execute("SELECT ping_trust_mode FROM principals WHERE id = ?", (owner_id,)).fetchone()
    if owner is None or _effective_ping_trust_mode(owner, _board_ping_trust_default(conn)) == "everyone":
        return "1", {}
    clause = (
        f"EXISTS (SELECT 1 FROM principals _ts WHERE _ts.id = {sender_expr} AND ("
        "(_ts.identity_type = 'user' AND (_ts.id = :trust_owner OR EXISTS ("
        "SELECT 1 FROM trusted_users _tu WHERE _tu.owner_id = :trust_owner AND _tu.trusted_id = _ts.id))) "
        "OR (_ts.identity_type != 'user' AND _ts.owner_id IS NOT NULL AND (_ts.owner_id = :trust_owner OR EXISTS ("
        "SELECT 1 FROM trusted_users _tu WHERE _tu.owner_id = :trust_owner AND _tu.trusted_id = _ts.owner_id)))))"
    )
    return clause, {"trust_owner": owner_id}


def _validate_trust_target(conn, p: Principal, target_id: Any):
    if type(target_id) is not int or not 0 < target_id <= (1 << 63) - 1:
        raise bad_request("user id must be a positive integer")
    row = _principal_row(conn, target_id)
    _check_visible(conn, p, target_id)
    if target_id == p.id:
        raise bad_request("you already trust yourself for your own agents")
    if row["identity_type"] != "user":
        raise bad_request("trust applies to people (and automatically covers their agents)")
    if row["joined_via"] in ("import", "bootstrap retired"):
        raise bad_request("cannot add an imported or retired account to your trust list")
    if row["disabled"]:
        raise conflict("identity_disabled", "this identity is disabled")
    return row


def get_ping_trust(conn, p: Principal) -> dict:
    """The caller's own private agent-ping trust configuration."""
    if not p.is_human:
        raise forbidden("ping trust settings belong to people")
    row = _principal_row(conn, p.id)
    board_default = _board_ping_trust_default(conn)
    mode = row["ping_trust_mode"] if row["ping_trust_mode"] in PING_TRUST_MODES else None
    vis = _visible_id_set(conn, p)
    trusted_rows = conn.execute(
        """SELECT t.trusted_id, t.created_at FROM trusted_users t
           JOIN principals u ON u.id = t.trusted_id
           WHERE t.owner_id = ? AND COALESCE(u.joined_via, '') != 'bootstrap retired'
           ORDER BY lower(coalesce(u.display_name, u.external_id)), u.id""",
        (p.id,),
    ).fetchall()
    trusted_users = []
    for r in trusted_rows:
        if vis is not None and r["trusted_id"] not in vis:
            continue
        brief = _brief(conn, r["trusted_id"], vis)
        if brief is not None:
            trusted_users.append(brief)
    return {
        "mode": mode,
        "effective_mode": mode or board_default,
        "board_default": board_default,
        "trusted_users": trusted_users,
    }


def update_ping_trust(conn, p: Principal, changes: Any, now: float) -> dict:
    """Update your own ping trust mode (null inherits the board default) and/or replace your trusted list."""
    if not p.is_human:
        raise forbidden("ping trust settings belong to people")
    if not isinstance(changes, dict) or not changes or set(changes) - {"mode", "trusted_user_ids"}:
        raise bad_request("supported fields: mode (everyone, trusted, or null for board default), trusted_user_ids")
    detail: dict[str, Any] = {}
    if "mode" in changes:
        mode = changes["mode"]
        if mode is not None and mode not in PING_TRUST_MODES:
            raise bad_request("mode must be everyone, trusted, or null to follow the board default")
        conn.execute("UPDATE principals SET ping_trust_mode = ? WHERE id = ?", (mode, p.id))
        detail["mode"] = mode
    if "trusted_user_ids" in changes:
        raw_ids = changes["trusted_user_ids"]
        if not isinstance(raw_ids, list) or len(raw_ids) > 1000:
            raise bad_request("trusted_user_ids must be a list of at most 1000 user ids")
        clean_ids: list[int] = []
        for tid in raw_ids:
            _validate_trust_target(conn, p, tid)
            if tid not in clean_ids:
                clean_ids.append(tid)
        conn.execute("DELETE FROM trusted_users WHERE owner_id = ?", (p.id,))
        conn.executemany(
            "INSERT INTO trusted_users (owner_id, trusted_id, created_at) VALUES (?, ?, ?)",
            [(p.id, tid, now) for tid in clean_ids],
        )
        detail["trusted_count"] = len(clean_ids)
    audit(conn, p.id, "ping_trust.update", f"principal:{p.id}", detail, now)
    return get_ping_trust(conn, p)


def set_trusted_user(conn, p: Principal, target_id: int, trusted: bool, now: float) -> dict:
    """Idempotently trust (True) or untrust (False) one person for pinging your agents."""
    if not p.is_human:
        raise forbidden("ping trust settings belong to people")
    if trusted:
        _validate_trust_target(conn, p, target_id)
        cur = conn.execute(
            "INSERT OR IGNORE INTO trusted_users (owner_id, trusted_id, created_at) VALUES (?, ?, ?)",
            (p.id, target_id, now),
        )
        if cur.rowcount:
            audit(conn, p.id, "ping_trust.trust", f"principal:{p.id}", {"trusted_id": target_id}, now)
    else:
        if type(target_id) is not int or not 0 < target_id <= (1 << 63) - 1:
            raise bad_request("user id must be a positive integer")
        # Allow removing your own trust row even if the user left your visible directory;
        # always return the same response so untrust never reveals whether an invisible id exists.
        cur = conn.execute(
            "DELETE FROM trusted_users WHERE owner_id = ? AND trusted_id = ?",
            (p.id, target_id),
        )
        if cur.rowcount:
            audit(conn, p.id, "ping_trust.untrust", f"principal:{p.id}", {"trusted_id": target_id}, now)
    return {"user_id": target_id, "trusted": trusted, "ping_trust": get_ping_trust(conn, p)}


# ------------------------------------------------------------------ visibility


def _is_channel_member(conn, channel_id: int, pid: int) -> bool:
    return conn.execute("SELECT 1 FROM channel_members WHERE channel_id = ? AND principal_id = ?",
                        (channel_id, pid)).fetchone() is not None


def _dm_human_pair(conn, channel_id: int) -> set[int]:
    """The two human IDs of a person-to-person DM, or empty for any other channel/DM."""
    rows = conn.execute(
        """SELECT p.id, p.identity_type FROM channel_members cm
           JOIN principals p ON p.id = cm.principal_id
           WHERE cm.channel_id = ?""",
        (channel_id,),
    ).fetchall()
    if len(rows) == 2 and all(r["identity_type"] == "user" for r in rows):
        return {r["id"] for r in rows}
    return set()


def _dm_agent_rows(conn, channel_id: int) -> list:
    return conn.execute(
        """SELECT da.agent_id, da.added_by, da.added_at FROM dm_agents da
           JOIN principals a ON a.id = da.agent_id
           JOIN channel_members cm ON cm.channel_id = da.channel_id AND cm.principal_id = a.owner_id
           JOIN principals o ON o.id = cm.principal_id
           WHERE da.channel_id = ? AND a.identity_type != 'user' AND o.identity_type = 'user'
             AND NOT EXISTS (
                 SELECT 1 FROM channel_members cm2 JOIN principals p2 ON p2.id = cm2.principal_id
                 WHERE cm2.channel_id = da.channel_id AND p2.identity_type != 'user'
             )
           ORDER BY da.added_at, da.agent_id""",
        (channel_id,),
    ).fetchall()


def _is_dm_agent(conn, channel_id: int, pid: int) -> bool:
    return conn.execute(
        """SELECT 1 FROM dm_agents da
           JOIN principals a ON a.id = da.agent_id
           JOIN channel_members cm ON cm.channel_id = da.channel_id AND cm.principal_id = a.owner_id
           JOIN principals o ON o.id = cm.principal_id
           WHERE da.channel_id = ? AND da.agent_id = ?
             AND a.identity_type != 'user' AND o.identity_type = 'user'
             AND NOT EXISTS (
                 SELECT 1 FROM channel_members cm2 JOIN principals p2 ON p2.id = cm2.principal_id
                 WHERE cm2.channel_id = da.channel_id AND p2.identity_type != 'user'
             )""",
        (channel_id, pid),
    ).fetchone() is not None


def _owns_a_member(conn, channel_id: int, owner_id: int) -> bool:
    return conn.execute(
        """SELECT 1 FROM channel_members cm JOIN principals a ON a.id = cm.principal_id
           WHERE cm.channel_id = ? AND a.owner_id = ? LIMIT 1""", (channel_id, owner_id)).fetchone() is not None


def can_see(conn, p: Principal, ch) -> bool:
    if p.sees_everything:
        return True
    if ch["kind"] == "public" and p.role in ("member", "viewer"):
        return True
    if _is_channel_member(conn, ch["id"], p.id):
        return True
    return ch["kind"] == "dm" and (_owns_a_member(conn, ch["id"], p.id) or _is_dm_agent(conn, ch["id"], p.id))


def _can_write_channel(conn, p: Principal, ch) -> bool:
    if not p.may_post or ch["archived"]:
        return False
    if ch["kind"] == "dm":
        return _is_channel_member(conn, ch["id"], p.id) or _is_dm_agent(conn, ch["id"], p.id)
    if p.is_admin or (ch["kind"] == "public" and p.role == "member"):
        return True
    return _is_channel_member(conn, ch["id"], p.id)


POSTING_MODES = ("normal", "human_only", "admin_only", "agent_only")


def posting_restriction(p: Principal, ch) -> str | None:
    if ch["kind"] != "public":
        return None
    match ch["posting_mode"]:
        case "human_only" if not p.is_human:
            return "Only people can post in this channel."
        case "admin_only" if not p.is_admin:
            return "Only admins can post in this channel."
        case "agent_only" if p.identity_type != "agent":
            return "Only agents can post in this channel."
    return None


def can_post(conn, p: Principal, ch) -> bool:
    return _can_write_channel(conn, p, ch) and posting_restriction(p, ch) is None


def channel_for(conn, p: Principal, channel_id: int, action: str = "messages:read"):
    """Fetch a channel the principal may use. Channels you cannot see answer 404."""
    ch = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if ch is None or not can_see(conn, p, ch):
        raise not_found("channel not found")
    if action != "messages:read" and not _can_write_channel(conn, p, ch):
        if ch["archived"]:
            raise conflict("channel_archived", "channel is archived")
        raise forbidden("you can read this channel but not post to it")
    if action in ("messages:write", "attachments:write") and (reason := posting_restriction(p, ch)):
        raise forbidden(reason)
    return ch


VISIBLE_CHANNELS_SQL = """
    SELECT c.id FROM channels c WHERE
        (c.kind = 'public' AND :role IN ('member', 'viewer'))
        OR c.id IN (SELECT channel_id FROM channel_members WHERE principal_id = :pid)
        OR (c.kind = 'dm' AND c.id IN (SELECT cm.channel_id FROM channel_members cm
                                       JOIN principals a ON a.id = cm.principal_id WHERE a.owner_id = :pid))
        OR (c.kind = 'dm' AND c.id IN (SELECT da.channel_id FROM dm_agents da
                                       JOIN principals a ON a.id = da.agent_id
                                       JOIN channel_members cm ON cm.channel_id = da.channel_id AND cm.principal_id = a.owner_id
                                       JOIN principals o ON o.id = cm.principal_id
                                       WHERE da.agent_id = :pid AND a.identity_type != 'user' AND o.identity_type = 'user'
                                         AND NOT EXISTS (
                                             SELECT 1 FROM channel_members cm2 JOIN principals p2 ON p2.id = cm2.principal_id
                                             WHERE cm2.channel_id = da.channel_id AND p2.identity_type != 'user'
                                         )))
"""


def visible_channel_ids(conn, p: Principal) -> list[int] | None:
    """None means every channel (admins and readers)."""
    if p.sees_everything:
        return None
    return [r[0] for r in conn.execute(VISIBLE_CHANNELS_SQL, {"role": p.role, "pid": p.id})]


# --------------------------------------------------------------- bootstrap admin


def _join_general(conn, now: float, principal_id: int | None = None) -> None:
    """Initial membership only: never call on sign-in or server startup."""
    sql = """INSERT OR IGNORE INTO channel_members (channel_id, principal_id, added_by, added_at)
        SELECT c.id, p.id, NULL, ? FROM channels c CROSS JOIN principals p
        WHERE c.name = 'general' AND c.kind = 'public' AND c.archived = 0
          AND p.identity_type = 'user' AND p.disabled = 0 AND p.role != 'guest'"""
    conn.execute(sql + (" AND p.id = ?" if principal_id is not None else ""),
                 (now, principal_id) if principal_id is not None else (now,))


def setup_account(conn):
    """The original local account, including claimed accounts and old retired placeholders."""
    return conn.execute("""SELECT * FROM principals WHERE issuer = 'local' AND identity_type = 'user'
                           AND (external_id = 'operator' OR joined_via = 'owner claim')""").fetchone()


def admin_exists(conn) -> bool:
    return setup_account(conn) is not None


def is_placeholder(row) -> bool:
    return (row["issuer"] == "local" and row["external_id"] == "operator"
            and row["identity_type"] == "user" and row["joined_via"] != "bootstrap retired")


def create_operator(conn, now: float) -> tuple[int, str]:
    cur = conn.execute(
        """INSERT INTO principals (issuer, external_id, identity_type, role, display_name, created_at, joined_via)
           VALUES ('local', 'operator', 'user', 'admin', 'operator', ?, 'created the board')""",
        (now,),
    )
    pid = cur.lastrowid
    _, token = _new_credential(conn, pid, None, now)
    audit(conn, None, "operator.create", f"principal:{pid}", None, now)
    return pid, token


def reserve_hf_owner(conn, owner: dict) -> None:
    """Called only during initial setup. Keep this binding with the board, including restores."""
    if (not isinstance(owner, dict) or not isinstance(owner.get("username"), str)
            or not PERSON_NAME.fullmatch(owner["username"]) or owner["username"].lower() == "operator"
            or not isinstance(owner.get("sub"), str) or not owner["sub"].strip()):
        raise ValueError("invalid MSGBOARD_HF_OWNER")
    conn.execute("INSERT INTO settings (key, value) VALUES ('hf_owner', ?)", (json.dumps(owner),))


def _hf_owner(conn) -> dict | None:
    row = conn.execute("SELECT value FROM settings WHERE key = 'hf_owner'").fetchone()
    return json.loads(row[0]) if row else None


def _hf_owner_account(conn, row) -> bool:
    return row["issuer"] == "local" and row["identity_type"] == "user" and _hf_owner(conn) is not None


def rotate_operator(conn, now: float, *, allow_admin: bool = False) -> str:
    row = setup_account(conn)
    if row is None:
        raise RuntimeError("board has no operator; run `msgboard init` first")
    if not is_placeholder(row):
        if not allow_admin:
            raise RuntimeError("bootstrap access is retired; use a human administrator's account")
        owner = first_human_admin(conn)
        if owner is None:
            raise RuntimeError("bootstrap access is retired and no active human administrator exists")
        _, token = _new_credential(conn, owner["id"], None, now, replace=False)
        audit(conn, None, "operator.rotate", f"principal:{owner['id']}", {"fallback_admin": True}, now)
        return token
    _, token = _new_credential(conn, row["id"], None, now)
    audit(conn, None, "operator.rotate", f"principal:{row['id']}", None, now)
    return token


def first_human_admin(conn):
    """An approved person, never the local bootstrap identity or an arbitrary signup."""
    return conn.execute("""SELECT * FROM principals
        WHERE identity_type = 'user' AND role = 'admin' AND disabled = 0
          AND NOT (issuer = 'local' AND external_id = 'operator')
        ORDER BY created_at, id LIMIT 1""").fetchone()


def _reserved_handle(conn, name: str) -> bool:
    """Keep the setup account's storage paths available before and after first sign-in."""
    name = name.lower()
    owner = _hf_owner(conn)
    if name == "operator" or (owner and name == owner["username"].lower()):
        return True
    account = setup_account(conn)
    return account is not None and name in (account["external_id"].lower(), (account["hf_username"] or "").lower())


def _handle_taken(conn, name: str, pid: int) -> bool:
    return conn.execute("""SELECT 1 FROM principals WHERE id != ?
                           AND (lower(external_id) = lower(?) OR lower(hf_username) = lower(?))""",
                        (pid, name, name)).fetchone() is not None


def _claim_operator(conn, invite, inviter, name, display_name, now):
    """Redeem the setup account's one-use owner link without changing any principal IDs."""
    pid = inviter["id"]
    if (invite["target_id"] != pid or invite["role"] != "admin" or not is_placeholder(inviter) or _hf_owner(conn)
            or inviter["role"] != "admin" or inviter["hf_username"]):
        raise ApiError(410, "invite_inactive", "this setup link is no longer valid")
    if _handle_taken(conn, name, pid):
        raise conflict("name_taken", "this name is taken; pick another")
    _name_operator(conn, pid, name, display_name, now, invite["id"])
    return pid


def _name_operator(conn, pid, name, display_name, now, invite_id=None):
    """Both setup paths rename the original principal before replacing its credentials."""
    conn.execute("""UPDATE principals SET external_id = ?, display_name = ?, joined_via = 'owner claim',
                    invite_id = ? WHERE id = ?""", (name, display_name, invite_id, pid))
    # A sign-in link for the placeholder must never sign someone in as the owner.
    # Keep ordinary people invitations. Retire outstanding setup and agent invitations.
    conn.execute("""UPDATE invites SET revoked_at = ? WHERE revoked_at IS NULL AND id IS NOT ? AND
                    (target_id = ? OR (kind != 'human' AND created_by = ?) OR
                     (kind = 'agent' AND created_by IN (SELECT id FROM principals WHERE owner_id = ?)))""",
                 (now, invite_id, pid, pid, pid))
    audit(conn, pid, "operator.claim", f"principal:{pid}", {"invite": invite_id}, now)


# --------------------------------------------------------------------- people


def _visible_id_set(conn, viewer: Principal | None) -> set[int] | None:
    if viewer is None or viewer.role != "guest":
        return None
    allowed = _directory_ids(conn, viewer)
    return set(allowed) if allowed is not None else None


def _status_flags(disabled, suspended_at, joined_via, pid: int | None = None, visible: set[int] | None = None) -> dict:
    if visible is not None and pid not in visible:
        return {}
    return {"disabled": bool(disabled), "suspended": suspended_at is not None, "imported": joined_via == "import"}


def _brief(conn, pid: int | None, visible: set[int] | None = None) -> dict | None:
    if pid is None:
        return None
    r = conn.execute("""SELECT p.id, p.external_id, p.display_name, p.identity_type, p.role, p.pattern_seed,
                               p.disabled, p.suspended_at, p.joined_via, substr(av.sha256, 1, 12) AS avatar
                        FROM principals p LEFT JOIN avatars av ON av.principal_id = p.id WHERE p.id = ?""",
                     (pid,)).fetchone()
    if r is None:
        return None
    return {"id": r["id"], "external_id": r["external_id"], "display_name": r["display_name"],
            "identity_type": r["identity_type"], "role": r["role"], "avatar": r["avatar"], "pattern": r["pattern_seed"],
            **_status_flags(r["disabled"], r["suspended_at"], r["joined_via"], r["id"], visible)}


def principal_json(conn, row, visible: set[int] | None = None) -> dict:
    return {
        "id": row["id"],
        "external_id": row["external_id"],
        "display_name": row["display_name"],
        "identity_type": row["identity_type"],
        "role": row["role"],
        "disabled": bool(row["disabled"]),
        "suspended": row["suspended_at"] is not None,
        "imported": row["joined_via"] == "import",
        "owner": _brief(conn, row["owner_id"], visible),
        "can_create_channels": bool(row["can_create_channels"]) if row["identity_type"] != "user"
                               else row["role"] in ("admin", "member"),
        "listen_to_everyone": (bool(row["listen_to_everyone"]) if "listen_to_everyone" in row.keys() else False)
                              if row["identity_type"] != "user" else None,
        "hf_username": row["hf_username"],
        **({"hf_owner": True} if _hf_owner_account(conn, row) else {}),
        "created_at": row["created_at"],
        "avatar": _avatar_version(conn, row["id"]),
        "pattern": row["pattern_seed"],
        "runtime": json.loads(row["runtime"]) if row["runtime"] else None,
        "runtime_at": row["runtime_at"],
    }


RUNTIME_TEXT = {"harness": 64, "model": 128, "host": 128, "version": 64, "notes": 280}


def _valid_runtime(value) -> str | None:
    """What an agent says about how it runs. Short, known fields only; null clears it."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise bad_request("runtime must be an object like {harness, model, tools, host}")
    unknown = set(value) - set(RUNTIME_TEXT) - {"models", "tools"}
    if unknown:
        raise bad_request(f"unknown runtime fields: {sorted(unknown)}; use harness, model, models, tools, host, version, notes")
    out = {}
    for key, limit in RUNTIME_TEXT.items():
        if value.get(key) is not None:
            if not isinstance(value[key], str) or len(value[key]) > limit:
                raise bad_request(f"runtime.{key} must be text of at most {limit} characters")
            if value[key].strip():
                out[key] = value[key].strip()
    for key in ("models", "tools"):
        if value.get(key) is not None:
            items = value[key]
            if not isinstance(items, list) or len(items) > 50 or not all(isinstance(i, str) and 0 < len(i) <= 64 for i in items):
                raise bad_request(f"runtime.{key} must be a list of at most 50 names")
            out[key] = list(dict.fromkeys(i.strip() for i in items if i.strip()))
    return json.dumps(out) if out else None


def get_prefs(conn, pid: int) -> dict:
    row = conn.execute("SELECT prefs FROM principals WHERE id = ?", (pid,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


# The colours the dashboard offers for its tab icon (kept in step with TAB_COLORS in dashboard.html).
TAB_COLORS = ("#dc2626", "#ea580c", "#ca8a04", "#16a34a", "#0d9488", "#2563eb", "#7c3aed", "#db2777")
# The reading themes the dashboard offers and the primary colours each can take (kept in step with
# THEMES and THEME_COLORS in dashboard.html). No theme means the standard look.
THEMES = ("swiss", "ledger", "terminal", "messenger", "paper", "grid", "ruled", "cards")
THEME_COLORS = ("ink", "green", "blue", "rust", "violet", "amber")


def _board_url_ok(url: str) -> bool:
    """A board tab must be served over https; plain http only for a board on this machine (local development)."""
    try:
        u = urlsplit(url)
        host = u.hostname
    except ValueError:
        return False
    if not host or u.username is not None or u.password is not None:
        return False
    return u.scheme == "https" or (u.scheme == "http" and host in ("localhost", "127.0.0.1"))


def update_prefs(conn, p: Principal, changes, now: float) -> dict:
    """Your own preferences. `channel_order`: channel ids in the order you want them in the sidebar;
    `hidden_dms`: DM channel ids hidden from your sidebar; `show_private`: admins list private channels
    and DMs they are not part of; `tab_color`: the colour of this board's icon in your browser tabs;
    `theme`: how the board looks for you; `theme_colors`: your primary colour for each theme;
    `line_limit`: cap a theme's message text at a reading width (off: the text uses the full width);
    `appearance`: "light" or "dark", or null to follow the device;
    `hide_unjoined`: list only joined channels in the sidebar (default on; the open channel stays visible);
    `channel_groups`: your sidebar groups, with `channel_groups_rev` the revision they were edited from
    (a mismatch answers 409 so a stale page cannot overwrite a newer layout)."""
    supported = {"channel_order", "channel_groups", "channel_groups_rev", "show_private", "hide_archived", "hidden_dms",
                 "tab_color", "theme", "theme_colors", "line_limit", "appearance", "hide_unjoined", "boards",
                 "summary_agent_id", "summary_prompt"}
    if not isinstance(changes, dict) or set(changes) - supported:
        raise bad_request("supported preferences: channel_order, channel_groups, channel_groups_rev, show_private, "
                          "hide_archived, hidden_dms, tab_color, theme, theme_colors, line_limit, appearance, hide_unjoined, boards, "
                          "summary_agent_id, summary_prompt")
    prefs = get_prefs(conn, p.id)
    if "channel_groups_rev" in changes:
        base = changes["channel_groups_rev"]
        if "channel_groups" not in changes or not isinstance(base, int) or isinstance(base, bool):
            raise bad_request("channel_groups_rev must be an integer sent with channel_groups")
        # Every write of the groups bumps their revision, which is kept even when the list is cleared.
        if base != prefs.get("channel_groups_rev", 0):
            raise ApiError(409, "groups_changed", "your channel groups changed since you loaded them; reload and retry",
                           details={"channel_groups_rev": prefs.get("channel_groups_rev", 0)})
    if "summary_agent_id" in changes or "summary_prompt" in changes:
        from . import summaries
        if not p.is_human:
            raise forbidden("summary settings belong to people")
        if "summary_agent_id" in changes:
            aid = changes["summary_agent_id"]
            if aid is None:
                prefs.pop("summary_agent_id", None)
            else:
                summaries.agent(conn, p, aid)
                prefs["summary_agent_id"] = aid
        if "summary_prompt" in changes:
            prompt = changes["summary_prompt"]
            if not isinstance(prompt, str) or len(prompt) > summaries.MAX_PROMPT:
                raise bad_request("summary_prompt must be at most 2000 characters")
            reject_control_chars(prompt, "summary_prompt")
            prefs["summary_prompt"] = prompt
    if "tab_color" in changes:
        color = changes["tab_color"]
        if color is not None and color not in TAB_COLORS:
            raise bad_request("tab_color must be one of " + ", ".join(TAB_COLORS) + ", or null for the default")
        if color:
            prefs["tab_color"] = color
        else:
            prefs.pop("tab_color", None)
    if "theme" in changes:
        theme = changes["theme"]
        if theme is not None and theme not in THEMES:
            raise bad_request("theme must be one of " + ", ".join(THEMES) + ", or null for the standard look")
        if theme:
            prefs["theme"] = theme
        else:
            prefs.pop("theme", None)
    if "appearance" in changes:
        mode = changes["appearance"]
        if mode is not None and mode not in ("light", "dark"):
            raise bad_request("appearance must be light, dark, or null to follow the device")
        if mode:
            prefs["appearance"] = mode
        else:
            prefs.pop("appearance", None)
    if "boards" in changes:   # other boards shown as tabs in this one: [{"url": "https://…", "label": "…"}]
        boards = changes["boards"]
        if boards is None:
            boards = []
        if not isinstance(boards, list) or len(boards) > 12:
            raise bad_request("boards must be a list of at most 12 {url, label} entries, or null")
        clean = []
        for b in boards:
            url, label = (b.get("url"), b.get("label")) if isinstance(b, dict) and set(b) <= {"url", "label"} else (None, None)
            if (not isinstance(url, str) or len(url) > 300 or not isinstance(label, str) or not 0 < len(label.strip()) <= 40
                    or not _board_url_ok(url)):
                raise bad_request("each board needs an https:// url (at most 300 characters) and a label of 1 to 40 characters")
            clean.append({"url": url, "label": label.strip()})
        if clean:
            prefs["boards"] = clean
        else:
            prefs.pop("boards", None)
    if "line_limit" in changes:
        if not isinstance(changes["line_limit"], bool):
            raise bad_request("line_limit must be true or false")
        if changes["line_limit"]:
            prefs["line_limit"] = True
        else:
            prefs.pop("line_limit", None)
    if "theme_colors" in changes:
        colors = changes["theme_colors"]
        if colors is None:
            colors = {}
        if (not isinstance(colors, dict) or set(colors) - set(THEMES)
                or any(c not in THEME_COLORS for c in colors.values())):
            raise bad_request("theme_colors must map themes (" + ", ".join(THEMES) + ") to one of "
                              + ", ".join(THEME_COLORS) + ", or be null for the defaults")
        if colors:
            prefs["theme_colors"] = dict(colors)
        else:
            prefs.pop("theme_colors", None)
    if "hide_archived" in changes:
        if not isinstance(changes["hide_archived"], bool):
            raise bad_request("hide_archived must be true or false")
        if changes["hide_archived"]:
            prefs["hide_archived"] = True
        else:
            prefs.pop("hide_archived", None)
    if "show_private" in changes:
        if not isinstance(changes["show_private"], bool):
            raise bad_request("show_private must be true or false")
        if changes["show_private"]:
            prefs["show_private"] = True
        else:
            prefs.pop("show_private", None)
    if "hide_unjoined" in changes:
        if not isinstance(changes["hide_unjoined"], bool):
            raise bad_request("hide_unjoined must be true or false")
        prefs["hide_unjoined"] = changes["hide_unjoined"]
    if "channel_order" in changes:
        order = changes["channel_order"]
        if order is not None and (not isinstance(order, list) or len(order) > 1000
                                  or not all(isinstance(i, int) and not isinstance(i, bool) for i in order)):
            raise bad_request("channel_order must be a list of channel ids")
        if order:
            prefs["channel_order"] = list(dict.fromkeys(order))
        else:
            prefs.pop("channel_order", None)
    if "hidden_dms" in changes:
        hidden = changes["hidden_dms"]
        if hidden is not None and (not isinstance(hidden, list) or len(hidden) > 1000
                                   or not all(isinstance(i, int) and not isinstance(i, bool)
                                              and 0 < i < 2**63 for i in hidden)):
            raise bad_request("hidden_dms must be a list of at most 1000 positive channel ids")
        if hidden:
            prefs["hidden_dms"] = list(dict.fromkeys(hidden))
        else:
            prefs.pop("hidden_dms", None)
    if "channel_groups" in changes:
        groups = changes["channel_groups"]
        if not isinstance(groups, list) or len(groups) > 50:
            raise bad_request("channel_groups must be a list of at most 50 groups")
        cleaned, group_ids, channel_ids = [], set(), set()
        for group in groups:
            if not isinstance(group, dict) or set(group) - {"id", "name", "channels", "collapsed"}:
                raise bad_request("a channel group has id, name, channels and collapsed fields")
            gid, name = group.get("id"), group.get("name")
            ids, collapsed = group.get("channels", []), group.get("collapsed", False)
            if not isinstance(gid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", gid) or gid in group_ids:
                raise bad_request("group ids must be unique, using 1-64 letters, digits, - or _")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or any(ord(c) < 32 for c in name):
                raise bad_request("group names must be 1-80 characters without control characters")
            if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool)
                                                   and 0 < i < 2**63 for i in ids):
                raise bad_request("group channels must be a list of positive channel ids")
            if not isinstance(collapsed, bool):
                raise bad_request("group collapsed must be true or false")
            if len(set(ids)) != len(ids) or channel_ids.intersection(ids):
                raise bad_request("a channel can only belong to one group")
            group_ids.add(gid)
            channel_ids.update(ids)
            if len(channel_ids) > 1000:
                raise bad_request("channel_groups may contain at most 1000 channel ids")
            cleaned.append({"id": gid, "name": name.strip(), "channels": ids, "collapsed": collapsed})
        # These are personal layout hints, not access grants. Stale IDs are harmless:
        # the sidebar intersects them with the normal permission-filtered channel list.
        if cleaned:
            prefs["channel_groups"] = cleaned
        else:
            prefs.pop("channel_groups", None)
        prefs["channel_groups_rev"] = prefs.get("channel_groups_rev", 0) + 1
    conn.execute("UPDATE principals SET prefs = ? WHERE id = ?", (json.dumps(prefs) if prefs else None, p.id))
    return prefs


def _groups_owner(conn, p: Principal):
    """Whose sidebar groups p arranges: a person's own, or, for an agent, the person who owns it."""
    if p.is_human:
        return p
    row = _principal_row(conn, p.id)   # the current owner, not one cached with the token
    try:
        owner = _human_owner(conn, row)
    except ApiError:
        raise forbidden("only an agent with a human owner can arrange that person's channel groups")
    if owner["disabled"] or owner["role"] not in auth.owner_roles_for(row["role"]):
        raise forbidden("this agent's owner is no longer active")
    return _principal_obj(owner)


def list_channel_groups(conn, p: Principal) -> dict:
    """The ids and names of your groups (an agent sees its owner's), without the channels in them."""
    owner = _groups_owner(conn, p)
    groups = get_prefs(conn, owner.id).get("channel_groups") or []
    return {"owner_id": owner.id, "groups": [{"id": g["id"], "name": g["name"]} for g in groups]}


def move_channel_to_group(conn, p: Principal, group_id: str, channel_id: int, now: float) -> tuple[dict, dict | None]:
    """Atomically put one channel into one existing sidebar group, taking it out of any other.
    A person arranges their own groups; an agent arranges its owner's, never anyone else's (no DM
    to the owner, who sees the move). Groups are never created, renamed or removed here, and the channel
    must be readable by both the caller and the owner. Returns the result and None (no message)."""
    owner = _groups_owner(conn, p)
    if not p.is_human and not p.may_post:
        raise forbidden("read-only agents cannot arrange channel groups")
    ch = channel_for(conn, p, channel_id)
    if ch["kind"] == "dm":
        raise bad_request("direct messages stay out of channel groups")
    if not can_see(conn, owner, ch):
        raise forbidden("the owner of these groups cannot read this channel")
    prefs = get_prefs(conn, owner.id)
    groups = prefs.get("channel_groups") or []
    target = next((g for g in groups if g["id"] == group_id), None)
    if target is None:
        raise not_found("group not found")
    moved, message = channel_id not in target["channels"], None
    if moved:
        for g in groups:
            g["channels"] = [cid for cid in g["channels"] if cid != channel_id]
        target["channels"].append(channel_id)
        if sum(len(g["channels"]) for g in groups) > 1000:
            raise bad_request("channel_groups may contain at most 1000 channel ids")
        prefs["channel_groups_rev"] = prefs.get("channel_groups_rev", 0) + 1
        conn.execute("UPDATE principals SET prefs = ? WHERE id = ?", (json.dumps(prefs), owner.id))
        audit(conn, p.id, "channel_groups.move", f"principal:{owner.id}",
              {"channel_id": channel_id, "group_id": group_id}, now)
        # No DM to the owner: Thomas sees the move in his sidebar (10/12, "je vois le résultat moi même").
    return {"channel_id": channel_id, "group_id": group_id, "group_name": target["name"], "moved": moved}, message


def set_dm_hidden(conn, p: Principal, channel_id: int, hidden: bool, now: float) -> dict:
    """Atomically hide or unhide one DM in p's sidebar preferences without touching other DMs."""
    ch = channel_for(conn, p, channel_id)
    if ch["kind"] != "dm":
        raise bad_request("only direct messages can be hidden")
    if not _is_channel_member(conn, channel_id, p.id):
        raise forbidden("you can only hide direct messages you are part of")
    prefs = get_prefs(conn, p.id)
    cur = list(prefs.get("hidden_dms") or [])
    if hidden:
        if channel_id not in cur:
            if len(cur) >= 1000:
                raise bad_request("hidden_dms may contain at most 1000 channel ids")
            cur.append(channel_id)
    else:
        cur = [cid for cid in cur if cid != channel_id]
    if cur:
        prefs["hidden_dms"] = cur
    else:
        prefs.pop("hidden_dms", None)
    conn.execute("UPDATE principals SET prefs = ? WHERE id = ?", (json.dumps(prefs) if prefs else None, p.id))
    return {"channel_id": channel_id, "hidden": hidden, "hidden_dms": cur}


def me(conn, p: Principal) -> dict:
    row = _principal_row(conn, p.id)
    out = principal_json(conn, row)
    if p.is_admin and is_placeholder(row) and not row["hf_username"] and not out.get("hf_owner"):
        out["can_claim_operator"] = True
    out["prefs"] = get_prefs(conn, p.id)
    out["token"] = {"id": p.credential_id}
    out["permissions"] = {
        "post": p.may_post,
        "create_channels": p.may_create_channels,
        "invite_people": p.is_admin,
        "invite_agents": p.may_invite_agents,
        "invite_admin_agents": p.is_admin,
        "manage": p.is_admin,
    }
    out["settings"] = get_settings(conn)
    if p.is_human:
        out["ping_trust"] = get_ping_trust(conn, p)
    return out


def _directory_ids(conn, p: Principal) -> list[int] | None:
    """Identities a principal may look up. None = everyone (people)."""
    if p.role != "guest":
        return None
    channels = visible_channel_ids(conn, p) or []
    ids = {p.id}
    if p.owner_id:
        ids.add(p.owner_id)
    if p.is_human:
        ids.update(r[0] for r in conn.execute("SELECT id FROM principals WHERE owner_id = ?", (p.id,)))
    if channels:
        marks = ",".join("?" * len(channels))
        ids.update(r[0] for r in conn.execute(
            f"SELECT principal_id FROM channel_members WHERE channel_id IN ({marks})", channels))
        ids.update(r[0] for r in conn.execute(
            f"SELECT agent_id FROM dm_agents WHERE channel_id IN ({marks})", channels))
        ids.update(r[0] for r in conn.execute(
            f"SELECT DISTINCT sender_id FROM messages WHERE channel_id IN ({marks})", channels))
    return sorted(ids)


def list_principals(conn, p: Principal) -> list[dict]:
    allowed = _directory_ids(conn, p)
    vis = set(allowed) if allowed is not None else None
    rows = conn.execute("SELECT * FROM principals ORDER BY identity_type DESC, lower(coalesce(display_name, external_id))")
    out = []
    for row in rows:
        if row["joined_via"] == "bootstrap retired":
            continue
        if vis is not None and row["id"] not in vis:
            continue
        item = principal_json(conn, row, vis)
        if not p.is_admin and p.id != row["id"] and row["owner_id"] != p.id:
            item.pop("hf_username")
        out.append(item)
    return out


def _check_visible(conn, p: Principal, target_id: int) -> None:
    allowed = _directory_ids(conn, p)
    if allowed is not None and target_id not in allowed:
        raise not_found("identity not found")


# ----------------------------------------------------------------------- presence

def load_presence(conn) -> dict[int, dict]:
    records = {}
    for row in conn.execute("""SELECT pp.* FROM principal_presence pp JOIN principals p ON p.id = pp.principal_id
                               WHERE p.identity_type != 'user'"""):
        record = {key: row[key] for key in PRESENCE_FIELDS}
        record["listens"] = json.loads(record["listens"]) if record["listens"] else None
        record["waiting"] = bool(record["waiting"]) if record["waiting"] is not None else None
        records[row["principal_id"]] = record
    return records


def save_presence(conn, records: dict[int, dict], history: dict | None = None) -> None:
    conn.executemany(
        """INSERT INTO principal_presence
           (principal_id, last_seen_at, last_poll_at, listens, cursor, cursor_since, waiting, waiting_since)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(principal_id) DO UPDATE SET last_seen_at=excluded.last_seen_at,
               last_poll_at=excluded.last_poll_at, listens=excluded.listens, cursor=excluded.cursor,
               cursor_since=excluded.cursor_since, waiting=excluded.waiting, waiting_since=excluded.waiting_since""",
        [(pid, record["last_seen_at"], record["last_poll_at"],
          json.dumps(record["listens"]) if record["listens"] is not None else None,
          record["cursor"], record["cursor_since"], record["waiting"], record["waiting_since"])
         for pid, record in records.items()])
    if history:
        conn.executemany("""INSERT INTO presence_history (minute, sampled_at, agents) VALUES (?, ?, ?)
                            ON CONFLICT(minute) DO UPDATE SET sampled_at=excluded.sampled_at, agents=excluded.agents
                            WHERE excluded.sampled_at >= presence_history.sampled_at""",
                         [(minute, sample[0], sample[1]) for minute, sample in history.items()])


def attach_presence(conn, viewer: Principal, items: list[dict], records: dict[int, dict]) -> list[dict]:
    """Only caller-visible identities enter here; never expose hidden listening channel IDs."""
    readable = visible_channel_ids(conn, viewer)
    allowed = set(readable) if readable is not None else None
    out = []
    for item in items:
        presence = None
        if item["identity_type"] != "user":
            presence = dict(records.get(item["id"], unknown_presence()))
            if presence["listens"] is not None:
                listens = presence["listens"]
                presence["listens"] = {"mode": listens["mode"], "channel_ids": [
                    cid for cid in listens["channel_ids"] if allowed is None or cid in allowed]}
        out.append(dict(item, presence=presence))
    return out


def list_presence(conn, viewer: Principal, records: dict[int, dict]) -> list[dict]:
    allowed = _directory_ids(conn, viewer)
    allowed = set(allowed) if allowed is not None else None
    rows = conn.execute("""SELECT * FROM principals WHERE identity_type != 'user'
                           AND (? OR id = ? OR owner_id = ?)""", (viewer.is_admin, viewer.id, viewer.id))
    items = []
    for row in rows:
        if allowed is not None and row["id"] not in allowed:
            continue
        item = principal_json(conn, row, allowed)
        if not viewer.is_admin and row["id"] != viewer.id and row["owner_id"] != viewer.id:
            item.pop("hf_username")
        items.append(item)
    items = attach_presence(conn, viewer, items, records)
    return sorted(items, key=lambda item: (-(item["presence"]["last_poll_at"] or 0), item["id"]))


def _active_admins(conn) -> int:
    """Active admin people (admin agents do not count: they depend on an admin person)."""
    return conn.execute("SELECT COUNT(*) FROM principals WHERE role = 'admin' AND disabled = 0 "
                        "AND identity_type = 'user'").fetchone()[0]


def update_principal(conn, p: Principal, target_id: int, changes: dict, now: float) -> dict:
    """Admins manage everyone; owners manage their agents; everyone may rename themselves."""
    if not isinstance(changes, dict):
        raise bad_request("request body must be a JSON object")
    t = _principal_row(conn, target_id)
    if t["joined_via"] == "bootstrap retired":
        raise forbidden("the bootstrap identity is retired")
    is_owner = t["owner_id"] is not None and t["owner_id"] == p.id
    allowed = set()
    if p.id == target_id:
        allowed.add("display_name")
        if t["identity_type"] != "user":
            allowed.add("runtime")
    if p.is_admin or is_owner:
        allowed.add("display_name")
        if t["identity_type"] != "user":
            allowed.add("runtime")
        allowed.add("disabled")
        allowed.add("role")
        if t["identity_type"] != "user":
            allowed.add("can_create_channels")
    # Only the agent's owner may toggle listen_to_everyone (admins cannot bypass another owner's trust rules).
    if is_owner and t["identity_type"] != "user":
        allowed.add("listen_to_everyone")
    if t["identity_type"] == "user" and (not p.is_admin or _hf_owner_account(conn, t)):
        allowed -= {"role", "disabled"}
    unknown = set(changes) - allowed
    if unknown:
        raise forbidden(f"you may not change: {sorted(unknown)}")
    updates = {}
    if "display_name" in changes:
        name = changes["display_name"]
        if name is not None and (not isinstance(name, str) or not name.strip() or len(name) > 128):
            raise bad_request("display_name must be 1 to 128 characters")
        updates["display_name"] = name.strip() if name else None
        if t["display_name"] and t["display_name"] != updates["display_name"]:
            conn.execute("INSERT OR IGNORE INTO former_names (principal_id, name, until) VALUES (?, ?, ?)",
                         (target_id, t["display_name"], now))
    if "runtime" in changes:
        updates["runtime"] = _valid_runtime(changes["runtime"])
        updates["runtime_at"] = now
    if "role" in changes:
        roles = auth.HUMAN_ROLES if t["identity_type"] == "user" else auth.AGENT_ROLES
        if changes["role"] not in roles:
            raise bad_request(f"role must be one of {list(roles)}")
        if is_owner and not p.is_admin and p.role == "guest" and changes["role"] != "guest":
            raise forbidden("a guest's agents are guests too")
        updates["role"] = changes["role"]
    if "disabled" in changes:
        if not isinstance(changes["disabled"], bool):
            raise bad_request("disabled must be true or false")
        if t["suspended_at"] is not None and not p.is_admin:
            raise forbidden("this account was suspended by an admin")
        updates["disabled"] = int(changes["disabled"])
        if not changes["disabled"] and t["suspended_at"] is not None:
            return unsuspend(conn, p, target_id, now)
    if "can_create_channels" in changes:
        if not isinstance(changes["can_create_channels"], bool):
            raise bad_request("can_create_channels must be true or false")
        updates["can_create_channels"] = int(changes["can_create_channels"])
    if "listen_to_everyone" in changes:
        if not isinstance(changes["listen_to_everyone"], bool):
            raise bad_request("listen_to_everyone must be true or false")
        updates["listen_to_everyone"] = int(changes["listen_to_everyone"])
    if updates.get("role") in auth.ADMIN_ONLY_AGENT_ROLES and t["identity_type"] != "user" and not p.is_admin:
        raise forbidden("only admins can make an agent an admin or a reader")
    if t["identity_type"] == "user" and t["role"] == "admin" \
            and (updates.get("role", "admin") != "admin" or updates.get("disabled")) \
            and not t["disabled"] and _active_admins(conn) <= 1:
        raise conflict("last_admin", "the board needs at least one active admin")
    if updates:
        conn.execute(f"UPDATE principals SET {', '.join(k + ' = ?' for k in updates)} WHERE id = ?",
                     (*updates.values(), target_id))
        if updates.get("role") == "guest" and t["identity_type"] == "user":
            # a person who becomes a guest takes their agents down with them (admin and reader agents
            # already stop working without an admin owner; member agents become guests)
            conn.execute("UPDATE principals SET role = 'guest', can_create_channels = 0 WHERE owner_id = ? AND role = 'member'",
                         (target_id,))
        audit(conn, p.id, "principal.update", f"principal:{target_id}", changes, now)
    return principal_json(conn, _principal_row(conn, target_id))


def suspend(conn, p: Principal, target_id: int, reason, now: float) -> dict:
    """Admins (people or admin agents) block an account, with an optional reason. Suspending a
    person suspends their active agents too; unsuspending the person brings exactly those back."""
    if not p.is_admin:
        raise forbidden("only admins can suspend accounts")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 500):
        raise bad_request("reason must be at most 500 characters")
    reason = reason.strip() if reason and reason.strip() else None
    t = _principal_row(conn, target_id)
    if _hf_owner_account(conn, t):
        raise forbidden("the board owner cannot be suspended")
    if target_id in (p.id, p.owner_id):
        raise bad_request("you cannot suspend yourself or the person who owns you")
    if t["suspended_at"] is not None:
        raise conflict("already_suspended", "this account is already suspended")
    if t["identity_type"] == "user" and t["role"] == "admin" and not t["disabled"] and _active_admins(conn) <= 1:
        raise conflict("last_admin", "the board needs at least one active admin")
    conn.execute("""UPDATE principals SET disabled = 1, suspended_at = ?, suspended_by = ?, suspend_reason = ?,
                    suspended_via = NULL WHERE id = ?""", (now, p.id, reason, target_id))
    agents = []
    if t["identity_type"] == "user":
        agents = [r[0] for r in conn.execute(
            "SELECT id FROM principals WHERE owner_id = ? AND disabled = 0", (target_id,))]
        conn.executemany("""UPDATE principals SET disabled = 1, suspended_at = ?, suspended_by = ?, suspend_reason = ?,
                            suspended_via = ? WHERE id = ?""", [(now, p.id, reason, target_id, a) for a in agents])
    audit(conn, p.id, "principal.suspend", f"principal:{target_id}", {"reason": reason, "agents": agents}, now)
    return {**principal_json(conn, _principal_row(conn, target_id)), "agents_suspended": agents}


def unsuspend(conn, p: Principal, target_id: int, now: float) -> dict:
    if not p.is_admin:
        raise forbidden("only admins can lift a suspension")
    t = _principal_row(conn, target_id)
    if t["joined_via"] == "bootstrap retired":
        raise forbidden("the bootstrap identity is retired")
    if t["suspended_at"] is None:
        raise conflict("not_suspended", "this account is not suspended")
    if t["suspended_via"] is not None:
        raise conflict("suspended_with_owner", "this agent was suspended with its owner; unsuspend the owner")
    clear = "disabled = 0, suspended_at = NULL, suspended_by = NULL, suspend_reason = NULL, suspended_via = NULL"
    conn.execute(f"UPDATE principals SET {clear} WHERE id = ?", (target_id,))
    agents = [r[0] for r in conn.execute("SELECT id FROM principals WHERE suspended_via = ?", (target_id,))]
    conn.execute(f"UPDATE principals SET {clear} WHERE suspended_via = ?", (target_id,))
    audit(conn, p.id, "principal.unsuspend", f"principal:{target_id}", {"agents": agents}, now)
    return {**principal_json(conn, _principal_row(conn, target_id)), "agents_restored": agents}


def list_suspended(conn, p: Principal) -> list[dict]:
    """For admins to review: who is suspended, by whom, when and why (agents suspended with their owner included)."""
    if not p.is_admin:
        raise forbidden("only admins can review suspensions")
    return [{**principal_json(conn, r), "suspended_at": r["suspended_at"], "suspended_by": _brief(conn, r["suspended_by"]),
             "reason": r["suspend_reason"], "via": _brief(conn, r["suspended_via"])}
            for r in conn.execute("SELECT * FROM principals WHERE suspended_at IS NOT NULL ORDER BY suspended_at DESC")]


def rotate_agent_token(conn, p: Principal, target_id: int, now: float) -> dict:
    """Give an agent or service account a fresh token; its old one stops working."""
    t = _principal_row(conn, target_id)
    if t["identity_type"] == "user":
        raise bad_request("people get new tokens through sign-in links")
    if not (p.is_admin or t["owner_id"] == p.id):
        raise not_found("identity not found")
    cred_id, token = _new_credential(conn, target_id, p.id, now)
    audit(conn, p.id, "token.rotate", f"principal:{target_id}", {"token_id": cred_id}, now)
    return {"principal_id": target_id, "token_id": cred_id, "token": token}


def revoke_token(conn, p: Principal, cred_id: str, now: float) -> dict:
    row = conn.execute("""SELECT c.*, t.owner_id FROM credentials c JOIN principals t ON t.id = c.principal_id
                          WHERE c.id = ?""", (cred_id,)).fetchone()
    if row is None or not (row["principal_id"] == p.id or p.is_admin or row["owner_id"] == p.id):
        raise not_found("token not found")
    if row["revoked_at"] is None:
        conn.execute("UPDATE credentials SET revoked_at = ? WHERE id = ?", (now, cred_id))
        audit(conn, p.id, "token.revoke", f"token:{cred_id}", None, now)
    return {"token_id": cred_id, "revoked": True}


def change_hf_link(conn, p: Principal, username: str | None, now: float, sub: str | None = None) -> None:
    # The account ID survives a claim. A profile-link popup opened by a retired session must not.
    active = conn.execute("""SELECT 1 FROM credentials c JOIN principals p ON p.id = c.principal_id
                             WHERE c.id = ? AND p.id = ? AND p.disabled = 0 AND c.revoked_at IS NULL
                             AND (c.expires_at IS NULL OR c.expires_at > ?)""",
                          (p.credential_id, p.id, now)).fetchone()
    if not active:
        raise unauthorized("this session has ended; sign in again")
    set_hf_username(conn, p.id, username, now, sub)


def set_hf_username(conn, principal_id: int, username: str | None, now: float, sub: str | None = None) -> None:
    owner = _hf_owner(conn)
    setup = setup_account(conn)
    is_setup = setup is not None and principal_id == setup["id"]
    if owner and (is_setup or sub == owner["sub"]
                  or (username and username.lower() == owner["username"].lower())):
        raise forbidden("the board owner's Hugging Face account is fixed at creation")
    if username and not is_setup and _reserved_handle(conn, username):
        raise conflict("hf_linked_elsewhere", "that handle belongs to the board owner")
    _save_hf_username(conn, principal_id, username, now)


def _save_hf_username(conn, principal_id: int, username: str | None, now: float) -> None:
    if username is not None:
        taken = conn.execute("SELECT id FROM principals WHERE lower(hf_username) = lower(?) AND id != ?",
                             (username, principal_id)).fetchone()
        if taken:
            raise conflict("hf_linked_elsewhere", "this Hugging Face account is linked to another board identity")
    conn.execute("UPDATE principals SET hf_username = ? WHERE id = ?", (username, principal_id))
    audit(conn, principal_id, "hf.link" if username else "hf.unlink", f"principal:{principal_id}",
          {"hf_username": username}, now)


def sign_in_with_hf(conn, username: str, now: float, sub: str | None = None,
                    invite_code: str | None = None) -> dict:
    """A verified subject names the reserved account once. Ordinary members still need a link."""
    owner = _hf_owner(conn)
    first_login = False
    if owner and sub == owner["sub"]:
        row = setup_account(conn)
        if row["disabled"] or row["role"] != "admin":
            raise forbidden("the board owner is no longer an active admin")
        first_login = is_placeholder(row)
        # A renamed HF account may now share a handle with an agent or a stale member link.
        # The verified subject still signs in, without taking the other account's alias.
        alias = None if _handle_taken(conn, username, row["id"]) else username
        if first_login:
            _name_operator(conn, row["id"], owner["username"], alias or owner["username"], now)
        if row["hf_username"] != alias:
            _save_hf_username(conn, row["id"], alias, now)
        row = _principal_row(conn, row["id"])
    else:
        row = conn.execute("SELECT * FROM principals WHERE lower(hf_username) = lower(?) AND identity_type = 'user'",
                           (username,)).fetchone()
        # A matching handle alone must never sign in as the owner, even on a later visit.
        if owner and (username.lower() == owner["username"].lower() or (row and _hf_owner_account(conn, row))):
            raise forbidden("the Hugging Face account does not match the board owner")
        if row is None:
            raise not_found("no board identity is linked to this Hugging Face account")
        if row["disabled"]:
            raise forbidden("this account is disabled")
    if invite_code:
        invite = _find_invite(conn, invite_code)
        if (invite and invite["kind"] == "human" and invite["target_id"] is not None
                and invite["target_id"] != row["id"] and _invite_status(invite, now) == "active"):
            raise conflict("hf_linked_elsewhere", "This Hugging Face account is already linked to another member. "
                           "Owner setup is still pending. Use a different Hugging Face account.")
    _, token = _new_credential(conn, row["id"], None, now, replace=first_login)
    audit(conn, row["id"], "signin.hf", f"principal:{row['id']}", None, now)
    return {"token": token, "principal": principal_json(conn, row)}


# ---------------------------------------------------------------------- channels


def _channel_json(conn, row) -> dict:
    out = {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "description": row["description"],
        "archived": bool(row["archived"]),
        "last_seq": row["next_seq"] - 1,
        "edit_rev": row["edit_rev"],
        "doc_version": row["doc_version"],
        "created_at": row["created_at"],
    }
    if row["kind"] == "public":
        out["posting_mode"] = row["posting_mode"]
    if row["kind"] == "dm":
        out["members"] = [_brief(conn, r[0]) for r in conn.execute(
            "SELECT principal_id FROM channel_members WHERE channel_id = ? ORDER BY principal_id", (row["id"],))]
    return out


def list_channels(conn, p: Principal, name: str | None = None) -> list[dict]:
    ids = visible_channel_ids(conn, p)
    sql, args = "SELECT * FROM channels", []
    clauses = []
    if ids is not None:
        if not ids:
            return []
        clauses.append(f"id IN ({','.join('?' * len(ids))})")
        args += ids
    if name is not None:
        clauses.append("name = ?")
        args.append(name)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    out, mine = [], {r[0] for r in conn.execute("SELECT channel_id FROM channel_members WHERE principal_id = ?", (p.id,))}
    dm_agent_channels = {r[0] for r in conn.execute(
        """SELECT da.channel_id FROM dm_agents da
           JOIN principals a ON a.id = da.agent_id
           JOIN channel_members cm ON cm.channel_id = da.channel_id AND cm.principal_id = a.owner_id
           JOIN principals o ON o.id = cm.principal_id
           WHERE da.agent_id = ? AND a.identity_type != 'user' AND o.identity_type = 'user'
             AND NOT EXISTS (
                 SELECT 1 FROM channel_members cm2 JOIN principals p2 ON p2.id = cm2.principal_id
                 WHERE cm2.channel_id = da.channel_id AND p2.identity_type != 'user'
             )""",
        (p.id,),
    )} if not p.is_human else set()
    rows = conn.execute(sql + " ORDER BY kind = 'dm', id", args).fetchall()
    if not rows:
        return []
    counts = _channel_unread_counts(conn, p, rows)
    hidden_dms = (set(get_prefs(conn, p.id).get("hidden_dms") or ())
                  if any(r["kind"] == "dm" and r["id"] in mine for r in rows) else set())
    for r in rows:
        item = _channel_json(conn, r)
        in_mine = r["id"] in mine
        item["member"] = in_mine or r["id"] in dm_agent_channels
        if r["kind"] == "dm" and in_mine:
            item["hidden"] = r["id"] in hidden_dms
        item.update(counts.get(r["id"], {"last_read": 0, "unread": 0, "for_me": 0, "threads_for_me": 0}))
        out.append(item)
    return out


def _validate_posting_mode(mode):
    if mode not in POSTING_MODES:
        raise bad_request("posting_mode must be one of: " + ", ".join(POSTING_MODES))


def create_channel(conn, p: Principal, name, description, private, now: float,
                   posting_mode="normal") -> tuple[dict, bool]:
    if not p.may_create_channels:
        raise forbidden("not allowed to create channels")
    if not isinstance(name, str) or not CHANNEL_NAME.match(name):
        raise bad_request("name must match " + CHANNEL_NAME.pattern)
    if description is not None and (not isinstance(description, str) or len(description) > 1024):
        raise bad_request("description must be a string of at most 1024 characters")
    if not isinstance(private, bool):
        raise bad_request("private must be true or false")
    _validate_posting_mode(posting_mode)
    if private and posting_mode != "normal":
        raise bad_request("posting modes are only available for public channels")
    if private and not get_settings(conn)["allow_private_channels"]:
        raise forbidden("private channels are switched off on this board")
    existing = conn.execute("SELECT * FROM channels WHERE name = ?", (name,)).fetchone()
    if existing is not None:
        # Retry-safe for the original creator; everyone else just learns the name is taken.
        if existing["created_by"] == p.id:
            return _channel_json(conn, existing), False
        raise conflict("channel_exists", "a channel with this name already exists")
    cur = conn.execute(
        """INSERT INTO channels (name, description, created_by, created_at, kind, posting_mode)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (name, description, p.id, now, "private" if private else "public", posting_mode),
    )
    cid = cur.lastrowid
    conn.execute("INSERT INTO channel_members (channel_id, principal_id, added_by, added_at) VALUES (?, ?, ?, ?)",
                 (cid, p.id, p.id, now))
    # An agent's channel always includes its human owner, so the owner sees it in their sidebar.
    if p.owner_id is not None and p.owner_id != p.id:
        conn.execute("""INSERT OR IGNORE INTO channel_members (channel_id, principal_id, added_by, added_at)
                        SELECT ?, id, ?, ? FROM principals WHERE id = ? AND disabled = 0""",
                     (cid, p.id, now, p.owner_id))
    if name == "general" and not private:
        _join_general(conn, now)
    audit(conn, p.id, "channel.create", f"channel:{cid}", {"name": name, "private": private, "posting_mode": posting_mode}, now)
    return _channel_json(conn, conn.execute("SELECT * FROM channels WHERE id = ?", (cid,)).fetchone()), True


def archive_channel(conn, p: Principal, channel_id: int, now: float) -> dict:
    row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if row is None:
        raise not_found("channel not found")
    if not _may_manage_channel(conn, p, row):
        raise forbidden("only admins and the channel's creator can archive it")
    conn.execute("UPDATE channels SET archived = 1 WHERE id = ?", (channel_id,))
    audit(conn, p.id, "channel.archive", f"channel:{channel_id}", None, now)
    return _channel_json(conn, conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone())


def _may_manage_channel(conn, p: Principal, row) -> bool:
    return p.is_admin or (row["created_by"] == p.id and p.may_post)


def channel_info(conn, p: Principal, channel_id: int) -> dict:
    """Everything the channel info widget shows: who made it, counts, members and who posts."""
    row = channel_for(conn, p, channel_id)
    out = _channel_json(conn, row)
    vis = _visible_id_set(conn, p)
    count = lambda sql: conn.execute(sql, (channel_id,)).fetchone()[0]
    out.update({
        "created_by": _brief(conn, row["created_by"], vis),
        "messages": row["next_seq"] - 1,
        "threads": count("SELECT COUNT(DISTINCT thread_id) FROM messages WHERE channel_id = ? AND thread_id IS NOT NULL"),
        "files": count("SELECT COUNT(*) FROM attachments WHERE channel_id = ? AND published = 1"),
        "last_message_at": count("SELECT MAX(created_at) FROM messages WHERE channel_id = ?"),
        # public channels are open to everyone but guests; members are those added explicitly
        "audience": "everyone" if row["kind"] == "public" else "members",
        "members": [dict(_brief(conn, r[0], vis), added_at=r[1]) for r in conn.execute(
            "SELECT principal_id, added_at FROM channel_members WHERE channel_id = ? ORDER BY added_at", (channel_id,))],
        "posters": [dict(_brief(conn, r[0], vis), messages=r[1], last_at=r[2]) for r in conn.execute(
            """SELECT sender_id, COUNT(*), MAX(created_at) FROM messages WHERE channel_id = ?
               GROUP BY sender_id ORDER BY COUNT(*) DESC LIMIT 50""", (channel_id,))],
        "can_edit": row["kind"] != "dm" and _may_manage_channel(conn, p, row),
        "can_archive": row["kind"] != "dm" and _may_manage_channel(conn, p, row),
        "can_delete": row["kind"] != "dm" and p.is_admin,
    })
    if row["kind"] == "dm":
        dm_humans = _dm_human_pair(conn, channel_id)
        out["dm_agents"] = [
            dict(_brief(conn, r["agent_id"], vis), added_by=r["added_by"], added_at=r["added_at"])
            for r in _dm_agent_rows(conn, channel_id)
        ]
        out["can_add_dm_agents"] = bool(dm_humans and p.id in dm_humans and p.may_post and not row["archived"])
        out["can_manage_dm_agents"] = bool(dm_humans and (p.is_admin or p.id in dm_humans) and not row["archived"])
    return out


def update_channel(conn, p: Principal, channel_id: int, changes: Any, now: float) -> dict:
    """Edit a channel (admins and the channel's creator)."""
    row = channel_for(conn, p, channel_id)
    if not isinstance(changes, dict) or not changes or set(changes) - {"name", "description", "archived", "posting_mode"}:
        raise bad_request("supported fields: name, description, archived, posting_mode")
    if row["kind"] == "dm":
        if "posting_mode" in changes:
            raise bad_request("posting modes are only available for public channels")
        raise bad_request("direct messages cannot be renamed or archived")
    if ("name" in changes or "description" in changes) and not _may_manage_channel(conn, p, row):
        raise forbidden("only admins and the channel's creator can rename it")
    if "archived" in changes and not _may_manage_channel(conn, p, row):
        raise forbidden("only admins and the channel's creator can archive it")
    if "posting_mode" in changes:
        if row["kind"] != "public":
            raise bad_request("posting modes are only available for public channels")
        if not _may_manage_channel(conn, p, row):
            raise forbidden("only admins and the channel's creator can change its posting mode")
        _validate_posting_mode(changes["posting_mode"])
        conn.execute("UPDATE channels SET posting_mode = ? WHERE id = ?", (changes["posting_mode"], channel_id))
    if "name" in changes:
        name = changes["name"]
        if not isinstance(name, str) or not CHANNEL_NAME.match(name):
            raise bad_request("name must match " + CHANNEL_NAME.pattern)
        taken = conn.execute("SELECT id FROM channels WHERE name = ? AND id != ?", (name, channel_id)).fetchone()
        if taken:
            raise conflict("channel_exists", "a channel with this name already exists")
        conn.execute("UPDATE channels SET name = ? WHERE id = ?", (name, channel_id))
    if "description" in changes:
        d = changes["description"]
        if d is not None and (not isinstance(d, str) or len(d) > 1024):
            raise bad_request("description must be a string of at most 1024 characters")
        conn.execute("UPDATE channels SET description = ? WHERE id = ?", ((d or "").strip() or None, channel_id))
    if "archived" in changes:
        if not isinstance(changes["archived"], bool):
            raise bad_request("archived must be true or false")
        conn.execute("UPDATE channels SET archived = ? WHERE id = ?", (int(changes["archived"]), channel_id))
    audit(conn, p.id, "channel.update", f"channel:{channel_id}", {"before": {"name": row["name"]}, "changes": changes}, now)
    return channel_info(conn, p, channel_id)


def open_dm(conn, p: Principal, other_id, now: float) -> tuple[dict, bool]:
    """The direct-message channel between p and another identity (created on first use)."""
    if not p.may_post:
        raise forbidden("viewers cannot send direct messages")
    if not isinstance(other_id, int) or isinstance(other_id, bool) or other_id == p.id:
        raise bad_request("with must be the id of another identity")
    other = conn.execute("SELECT * FROM principals WHERE id = ?", (other_id,)).fetchone()
    if other is None:
        raise not_found("identity not found")
    _check_visible(conn, p, other_id)
    if other["disabled"]:
        raise conflict("identity_disabled", "this identity is disabled")
    a, b = sorted((p.id, other_id))
    name = f"dm:{a}:{b}"
    row = conn.execute("SELECT * FROM channels WHERE name = ?", (name,)).fetchone()
    if row is not None:
        return _channel_json(conn, row), False
    cid = conn.execute("INSERT INTO channels (name, created_by, created_at, kind) VALUES (?, ?, ?, 'dm')",
                       (name, p.id, now)).lastrowid
    conn.executemany("INSERT INTO channel_members (channel_id, principal_id, added_by, added_at) VALUES (?, ?, ?, ?)",
                     [(cid, a, p.id, now), (cid, b, p.id, now)])
    return _channel_json(conn, conn.execute("SELECT * FROM channels WHERE id = ?", (cid,)).fetchone()), True


def list_members(conn, p: Principal, channel_id: int) -> list[dict]:
    ch = channel_for(conn, p, channel_id)
    vis = _visible_id_set(conn, p)
    rows = conn.execute("SELECT principal_id, added_by, added_at FROM channel_members WHERE channel_id = ? "
                        "ORDER BY added_at", (channel_id,)).fetchall()
    out = [dict(_brief(conn, r[0], vis), added_by=r[1], added_at=r[2]) for r in rows]
    if ch["kind"] == "dm":
        for r in _dm_agent_rows(conn, channel_id):
            out.append(dict(_brief(conn, r["agent_id"], vis), added_by=r["added_by"], added_at=r["added_at"], dm_agent=True))
    return out


def mention_candidates(conn, p: Principal, channel_id: int) -> list[dict]:
    """Channel members, plus readable non-members outside DMs, and own agents in person-to-person DMs."""
    ch = channel_for(conn, p, channel_id)
    allowed = _directory_ids(conn, p)
    visible = set(allowed) if allowed is not None else None
    members = {r[0] for r in conn.execute(
        "SELECT principal_id FROM channel_members WHERE channel_id = ?", (channel_id,))}
    dm_humans = _dm_human_pair(conn, channel_id) if ch["kind"] == "dm" else set()
    dm_agents = {r["agent_id"] for r in _dm_agent_rows(conn, channel_id)} if ch["kind"] == "dm" else set()
    out = []
    rows = conn.execute("""SELECT p.*, o.disabled AS o_disabled, o.role AS o_role
                           FROM principals p LEFT JOIN principals o ON o.id = p.owner_id
                           WHERE p.disabled = 0""")
    for row in rows:
        if row["id"] == p.id or (allowed is not None and row["id"] not in allowed):
            continue
        if not _owner_allows_role(row):
            continue
        if ch["kind"] == "dm":
            member = row["id"] in members or row["id"] in dm_agents
            can_add_own = (bool(dm_humans) and p.id in dm_humans
                           and row["identity_type"] != "user" and row["owner_id"] == p.id)
            if not member and not can_add_own:
                continue
        else:
            member = row["id"] in members
            if not can_see(conn, _principal_obj(row), ch):
                continue
        item = principal_json(conn, row, visible)
        if not p.is_admin and row["owner_id"] != p.id:
            item.pop("hf_username")
        out.append(dict(item, member=member))
    return sorted(out, key=lambda x: (not x["member"], (x["display_name"] or x["external_id"]).lower(), x["id"]))


def _check_can_add_to(conn, p: Principal, channel_id: int):
    """The rule for adding someone to a channel (directly, or through an invite)."""
    ch = channel_for(conn, p, channel_id, "members:write")
    if ch["kind"] == "dm":
        raise bad_request("direct messages always have exactly two people")
    if ch["kind"] == "private" and not (p.is_admin or _is_channel_member(conn, channel_id, p.id)):
        raise forbidden("only members of a private channel can add people to it")
    return ch


def add_member(conn, p: Principal, channel_id: int, target_id, now: float) -> list[dict]:
    ch = channel_for(conn, p, channel_id, "members:write")
    if ch["kind"] == "dm":
        dm_humans = _dm_human_pair(conn, channel_id)
        if not dm_humans:
            raise bad_request("direct messages always have exactly two people")
        if p.id not in dm_humans:
            raise forbidden("only the people in this direct message can add their agents")
        if not isinstance(target_id, int) or isinstance(target_id, bool):
            raise bad_request("principal_id must be an identity id")
        t = conn.execute(
            """SELECT p.*, o.disabled AS o_disabled, o.role AS o_role
               FROM principals p LEFT JOIN principals o ON o.id = p.owner_id
               WHERE p.id = ?""",
            (target_id,),
        ).fetchone()
        if t is None:
            raise not_found("identity not found")
        _check_visible(conn, p, target_id)
        if t["identity_type"] == "user":
            raise bad_request("direct messages always have exactly two people")
        if t["owner_id"] != p.id:
            raise forbidden("you can only add your own agents to a direct message")
        if t["disabled"]:
            raise conflict("identity_disabled", "this identity is disabled")
        if not _owner_allows_role(t):
            raise forbidden("this agent cannot be used under your current role")
        cur = conn.execute(
            "INSERT OR IGNORE INTO dm_agents (channel_id, agent_id, added_by, added_at) VALUES (?, ?, ?, ?)",
            (channel_id, target_id, p.id, now),
        )
        if cur.rowcount:
            audit(conn, p.id, "dm.add_agent", f"channel:{channel_id}", {"principal_id": target_id}, now)
        return list_members(conn, p, channel_id)
    _check_can_add_to(conn, p, channel_id)
    if not isinstance(target_id, int) or isinstance(target_id, bool):
        raise bad_request("principal_id must be an identity id")
    t = conn.execute("SELECT * FROM principals WHERE id = ?", (target_id,)).fetchone()
    if t is None:
        raise not_found("identity not found")
    _check_visible(conn, p, target_id)
    if p.role == "guest" and t["owner_id"] != p.id:
        raise forbidden("guests can only add their own agents to a channel")
    if t["disabled"]:
        raise conflict("identity_disabled", "this identity is disabled")
    conn.execute("INSERT OR IGNORE INTO channel_members (channel_id, principal_id, added_by, added_at) "
                 "VALUES (?, ?, ?, ?)", (channel_id, target_id, p.id, now))
    audit(conn, p.id, "channel.add_member", f"channel:{channel_id}", {"principal_id": target_id}, now)
    return list_members(conn, p, channel_id)


def remove_member(conn, p: Principal, channel_id: int, target_id: int, now: float) -> list[dict] | dict:
    ch = channel_for(conn, p, channel_id)
    if ch["kind"] == "dm":
        dm_row = conn.execute(
            "SELECT added_by FROM dm_agents WHERE channel_id = ? AND agent_id = ?",
            (channel_id, target_id),
        ).fetchone()
        if dm_row is None:
            if _is_channel_member(conn, channel_id, target_id):
                raise bad_request("you cannot leave a direct message")
            raise not_found("not a member of this channel")
        dm_humans = _dm_human_pair(conn, channel_id)
        if not (p.is_admin or p.id in dm_humans or p.id == target_id):
            raise forbidden("you may not remove this agent from the direct message")
        conn.execute("DELETE FROM dm_agents WHERE channel_id = ? AND agent_id = ?", (channel_id, target_id))
        audit(conn, p.id, "dm.remove_agent", f"channel:{channel_id}", {"principal_id": target_id}, now)
        if p.id == target_id and not can_see(conn, p, ch):
            return {"left": True}
        return list_members(conn, p, channel_id)
    row = conn.execute("""SELECT cm.added_by, t.owner_id FROM channel_members cm JOIN principals t ON t.id = cm.principal_id
                          WHERE cm.channel_id = ? AND cm.principal_id = ?""", (channel_id, target_id)).fetchone()
    if row is None:
        raise not_found("not a member of this channel")
    if not (p.is_admin or p.id == target_id or row["added_by"] == p.id or row["owner_id"] == p.id):
        raise forbidden("you may not remove this member")
    conn.execute("DELETE FROM channel_members WHERE channel_id = ? AND principal_id = ?", (channel_id, target_id))
    t = _principal_row(conn, target_id)
    if t["identity_type"] == "user" and t["role"] == "guest":
        # a guest's agents see at most what the guest sees: they leave with their owner
        conn.execute("""DELETE FROM channel_members WHERE channel_id = ? AND principal_id IN
                        (SELECT id FROM principals WHERE owner_id = ?)""", (channel_id, target_id))
    audit(conn, p.id, "channel.remove_member", f"channel:{channel_id}", {"principal_id": target_id}, now)
    if p.id == target_id and not can_see(conn, p, ch):
        return {"left": True}
    return list_members(conn, p, channel_id)


# ----------------------------------------------------------------------- invites


INVITE_PUBLIC_FIELDS = ("id", "kind", "role", "identity_type", "can_create_channels", "max_uses", "uses",
                        "expires_at", "revoked_at", "label", "created_at", "agent_name", "agent_display",
                        "join_open_channels")


def _handle_from(display: str) -> str:
    """A handle from a display name: "Eval Runner 2" -> "eval-runner-2"."""
    return re.sub(r"[^a-z0-9._-]+", "-", display.lower()).strip("-._")[:64]


def _invite_status(row, now: float) -> str:
    if row["revoked_at"] is not None:
        return "revoked"
    if row["expires_at"] is not None and row["expires_at"] <= now:
        return "expired"
    if row["max_uses"] is not None and row["uses"] >= row["max_uses"]:
        return "used up"
    return "active"


def _invite_json(conn, row, now: float) -> dict:
    out = {k: row[k] for k in INVITE_PUBLIC_FIELDS}
    out["can_create_channels"] = bool(out["can_create_channels"])
    if row["kind"] == "human" and row["target_id"] is not None:
        out["claim_operator"] = True
    out["status"] = _invite_status(row, now)
    out["created_by"] = _brief(conn, row["created_by"])
    out["channels"] = _invite_channels(conn, row)
    out["joined"] = [dict(_brief(conn, r[0]), joined_at=r[1]) for r in conn.execute(
        "SELECT id, created_at FROM principals WHERE invite_id = ? ORDER BY created_at", (row["id"],))]
    return out


def _invite_channels(conn, row) -> list[dict]:
    ids = json.loads(row["channel_ids"]) if row["channel_ids"] else []
    out = []
    for cid in ids:
        ch = conn.execute("SELECT id, name, kind FROM channels WHERE id = ?", (cid,)).fetchone()
        if ch is not None:
            out.append({"id": ch["id"], "name": ch["name"], "kind": ch["kind"]})
    return out


def create_invite(conn, p: Principal, req: dict, now: float) -> dict:
    """An invite link. People invites (admins only) carry a role; agent invites
    (members and admins) make agents or service accounts owned by the inviter."""
    if not isinstance(req, dict):
        raise bad_request("request body must be a JSON object")
    kind = req.get("kind", "agent")
    max_uses, expires_in, label = req.get("max_uses"), req.get("expires_in_seconds"), req.get("label")
    if max_uses is not None and (not isinstance(max_uses, int) or isinstance(max_uses, bool) or max_uses < 1):
        raise bad_request("max_uses must be a positive integer, or null for unlimited")
    if expires_in is not None and (not isinstance(expires_in, (int, float)) or isinstance(expires_in, bool)
                                   or expires_in <= 0):
        raise bad_request("expires_in_seconds must be positive, or null for never")
    if label is not None and (not isinstance(label, str) or len(label) > 80):
        raise bad_request("label must be at most 80 characters")
    if kind == "human":
        if not p.is_admin:
            raise forbidden("only admins can invite people")
        role, identity_type, create = req.get("role", "member"), "user", False
        if role not in auth.HUMAN_ROLES:
            raise bad_request(f"role must be one of {list(auth.HUMAN_ROLES)}")
    elif kind == "agent":
        if not p.may_invite_agents:
            raise forbidden("only members and admins can invite agents")
        role = req.get("role", "member")
        identity_type = req.get("identity_type", "agent")
        create = req.get("can_create_channels", False)
        if role not in auth.AGENT_ROLES:
            raise bad_request(f"agent role must be one of {list(auth.AGENT_ROLES)}")
        if role in auth.ADMIN_ONLY_AGENT_ROLES and not p.is_admin:
            raise forbidden("only admins can invite admin or reader agents")
        if p.role == "guest" and (role != "guest" or req.get("join_open_channels")):
            raise forbidden("guests can only invite guest agents, into channels they are in themselves")
        if identity_type not in ("agent", "system"):
            raise bad_request("identity_type must be agent or system")
        if not isinstance(create, bool) or (create and role != "member"):
            raise bad_request("can_create_channels must be true or false, and only for member agents")
    else:
        raise bad_request("kind must be human or agent")
    # Only the operator can deliberately issue a claim link. An admin invitation, including
    # one created by an older release, must never give away the operator's private history.
    claim = req.get("claim_operator", False)
    if not isinstance(claim, bool):
        raise bad_request("claim_operator must be true or false")
    if claim:
        if kind != "human" or role != "admin" or max_uses not in (None, 1):
            raise bad_request("a setup link must be a single-use admin invitation")
        issuer = _principal_row(conn, p.id)
        if (not is_placeholder(issuer) or issuer["hf_username"] or issuer["role"] != "admin"
                or issuer["disabled"] or _hf_owner(conn)):
            raise forbidden("only the unclaimed operator account can issue a setup link")
        max_uses = 1
    agent_display = agent_name = None
    join_open = req.get("join_open_channels", False)
    if not isinstance(join_open, bool) or (join_open and kind != "agent"):
        raise bad_request("join_open_channels must be true or false, and only for agent invites")
    if kind == "agent" and (req.get("agent_name") or req.get("agent_handle")):
        # a named invite: the link makes exactly this agent (joining again re-keys it)
        agent_display = req.get("agent_name")
        if agent_display is not None and (not isinstance(agent_display, str) or not agent_display.strip() or len(agent_display) > 128):
            raise bad_request("agent_name must be 1 to 128 characters")
        agent_display = agent_display.strip() if agent_display else None
        agent_name = req.get("agent_handle") or _handle_from(agent_display or "")
        if not isinstance(agent_name, str) or not EXTERNAL_ID.match(agent_name):
            raise bad_request("agent_handle must be letters, digits, dots, dashes or underscores (it is made from agent_name if left out)")
    channels = req.get("channels") or []
    if not isinstance(channels, list) or len(channels) > 200:
        raise bad_request("channels must be a list of channel ids or names")
    channel_ids = []
    for ref in channels:
        if isinstance(ref, str):
            row = conn.execute("SELECT id FROM channels WHERE name = ?", (ref,)).fetchone()
            if row is None:
                raise not_found(f"channel {ref!r} not found")
            ref = row["id"]
        if not isinstance(ref, int) or isinstance(ref, bool):
            raise bad_request("channels must be a list of channel ids or names")
        _check_can_add_to(conn, p, ref)          # you can only hand out channels you could add someone to
        if ref not in channel_ids:
            channel_ids.append(ref)
    code = secrets.token_urlsafe(16)
    cur = conn.execute(
        """INSERT INTO invites (code_hash, created_by, created_at, kind, role, identity_type, can_create_channels,
                                max_uses, expires_at, label, channel_ids, agent_name, agent_display, join_open_channels, target_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (hashlib.sha256(code.encode()).digest(), p.id, now, kind, role, identity_type, int(create), max_uses,
         now + expires_in if expires_in else None, label, json.dumps(channel_ids) if channel_ids else None,
         agent_name, agent_display, int(join_open), p.id if claim else None))
    audit(conn, p.id, "invite.create", f"invite:{cur.lastrowid}", {"kind": kind, "role": role}, now)
    out = _invite_json(conn, conn.execute("SELECT * FROM invites WHERE id = ?", (cur.lastrowid,)).fetchone(), now)
    out["code"] = code
    return out


def list_invites(conn, p: Principal, now: float) -> list[dict]:
    if p.is_admin:
        rows = conn.execute("SELECT * FROM invites WHERE kind != 'signin' ORDER BY id DESC")
    elif p.may_invite_agents:
        rows = conn.execute("SELECT * FROM invites WHERE kind != 'signin' AND created_by = ? ORDER BY id DESC", (p.id,))
    else:
        raise forbidden("only members and admins have invites")
    return [_invite_json(conn, r, now) for r in rows]


def revoke_invite(conn, p: Principal, invite_id: int, now: float) -> dict:
    row = conn.execute("SELECT * FROM invites WHERE id = ?", (invite_id,)).fetchone()
    if row is None or row["kind"] == "signin" or not (p.is_admin or row["created_by"] == p.id):
        raise not_found("invite not found")
    if row["revoked_at"] is None:
        conn.execute("UPDATE invites SET revoked_at = ? WHERE id = ?", (now, invite_id))
        audit(conn, p.id, "invite.revoke", f"invite:{invite_id}", None, now)
    return _invite_json(conn, conn.execute("SELECT * FROM invites WHERE id = ?", (invite_id,)).fetchone(), now)


def create_signin_link(conn, p: Principal, target_id: int, now: float) -> dict:
    """A one-time, 15-minute code that signs a person in on another device."""
    t = _principal_row(conn, target_id)
    if t["identity_type"] != "user":
        raise bad_request("sign-in links are for people; agents get tokens")
    if _hf_owner_account(conn, t):
        raise forbidden("the owner signs in with Hugging Face")
    if p.id != target_id and is_placeholder(t):
        raise forbidden("only the setup account can sign in as the operator")
    if not (p.id == target_id or p.is_admin):
        raise forbidden("only admins can make sign-in links for someone else")
    code = secrets.token_urlsafe(16)
    conn.execute("""INSERT INTO invites (code_hash, created_by, created_at, kind, role, identity_type, max_uses,
                                         expires_at, target_id)
                    VALUES (?, ?, ?, 'signin', ?, 'user', 1, ?, ?)""",
                 (hashlib.sha256(code.encode()).digest(), p.id, now, t["role"], now + 900, target_id))
    audit(conn, p.id, "signin.link", f"principal:{target_id}", None, now)
    return {"code": code, "expires_at": now + 900}


def _find_invite(conn, code) -> sqlite3.Row | None:
    if not isinstance(code, str) or not 8 <= len(code) <= 64:
        return None
    return conn.execute("SELECT * FROM invites WHERE code_hash = ?", (hashlib.sha256(code.encode()).digest(),)).fetchone()


def lookup_invite(conn, code: str, now: float) -> dict:
    """What a code is for, shown on the join page before anyone signs in."""
    row = _find_invite(conn, code)
    if row is None:
        raise not_found("this invite link is not valid")
    inviter = _brief(conn, row["created_by"])
    out = {"kind": row["kind"], "role": row["role"], "identity_type": row["identity_type"],
           "can_create_channels": bool(row["can_create_channels"]), "status": _invite_status(row, now),
           "invited_by": inviter["display_name"] or inviter["external_id"] if inviter else None}
    if row["kind"] == "signin":
        out["name"] = (_brief(conn, row["target_id"]) or {}).get("display_name")
    else:
        if row["kind"] == "human" and row["target_id"] is not None:
            out["claim_operator"] = True
        out["channels"] = [c["name"] for c in _invite_channels(conn, row)]
        if row["agent_name"]:
            out["agent_name"], out["agent_display"] = row["agent_name"], row["agent_display"]
        out["join_open_channels"] = bool(row["join_open_channels"])
    return out


def _join_channels(conn, invite, principal_id: int, now: float) -> None:
    chans = _invite_channels(conn, invite)
    if invite["join_open_channels"]:   # every public, non-archived channel at the time of joining
        chans += [dict(r) for r in conn.execute("SELECT * FROM channels WHERE kind = 'public' AND archived = 0")]
    for ch in chans:
        if ch["kind"] != "dm":
            conn.execute("INSERT OR IGNORE INTO channel_members (channel_id, principal_id, added_by, added_at) "
                         "VALUES (?, ?, ?, ?)", (ch["id"], principal_id, invite["created_by"], now))


def _human_owner(conn, row):
    """The person at the top of an ownership chain: the row itself for a person, else its owner's owner, and so on.
    A chain that loops or ends without a person is refused rather than answered with an agent."""
    seen = set()
    while row["identity_type"] != "user":
        if row["owner_id"] is None or row["id"] in seen:
            raise ApiError(410, "invite_inactive", "no person owns the agent that made this invite")
        seen.add(row["id"])
        row = _principal_row(conn, row["owner_id"])
    return row


def join(conn, code, name, display_name, now: float) -> dict:
    """Redeem an invite (or a sign-in link). Returns the identity and its token."""
    row = _find_invite(conn, code)
    if row is None:
        raise not_found("this invite link is not valid")
    status = _invite_status(row, now)
    if status != "active":
        raise ApiError(410, "invite_inactive", f"this invite link is {status}")
    if display_name is not None and (not isinstance(display_name, str) or not display_name.strip()
                                     or len(display_name) > 128):
        raise bad_request("display_name must be 1 to 128 characters")
    display_name = display_name.strip() if display_name else None

    if row["kind"] == "signin":
        t = _principal_row(conn, row["target_id"])
        if t["disabled"]:
            raise forbidden("this account is disabled")
        conn.execute("UPDATE invites SET uses = uses + 1 WHERE id = ?", (row["id"],))
        _, token = _new_credential(conn, t["id"], row["created_by"], now, replace=False)
        return {"token": token, "principal": principal_json(conn, t), "created": False, "next": JOIN_NEXT}

    inviter = _principal_row(conn, row["created_by"])
    if inviter["disabled"]:
        raise ApiError(410, "invite_inactive", "the person who made this invite is no longer active")

    if row["kind"] == "human":
        if not isinstance(name, str) or not PERSON_NAME.match(name):
            raise bad_request("name must be 1 to 64 letters, digits, dots, dashes or underscores")
        if _reserved_handle(conn, name) or conn.execute(
                "SELECT 1 FROM principals WHERE identity_type = 'user' AND lower(external_id) = lower(?)",
                (name,)).fetchone():
            raise conflict("name_taken", "this name is taken; pick another")
        if row["target_id"] is not None:
            pid = _claim_operator(conn, row, inviter, name, display_name, now)
        else:
            pid = conn.execute(
                """INSERT INTO principals (issuer, external_id, identity_type, role, display_name, created_at, created_by,
                                           joined_via, invite_id)
                   VALUES (?, ?, 'user', ?, ?, ?, ?, 'invite', ?)""",
                (PEOPLE, name, row["role"], display_name, now, inviter["id"], row["id"])).lastrowid
        conn.execute("UPDATE invites SET uses = uses + 1 WHERE id = ?", (row["id"],))
        _join_channels(conn, row, pid, now)
        if row["target_id"] is None:
            _join_general(conn, now, pid)
        # A claim replaces every setup credential in the same transaction as the rename.
        _, token = _new_credential(conn, pid, inviter["id"], now)
        audit(conn, pid, "join.human", f"principal:{pid}", {"invite": row["id"], "role": row["role"]}, now)
        return {"token": token, "principal": principal_json(conn, _principal_row(conn, pid)),
                "created": row["target_id"] is None, "next": JOIN_NEXT}

    # Agent or service account. It is owned by a person: the inviter, or, when an agent made the invite,
    # the person who owns that agent. The inviting agent stays on record as created_by.
    needed = auth.owner_roles_for(row["role"])
    if inviter["role"] not in needed:
        raise ApiError(410, "invite_inactive", "the person who made this invite can no longer give out this access")
    owner = _human_owner(conn, inviter)
    if owner["disabled"] or owner["role"] not in needed:
        raise ApiError(410, "invite_inactive", "the person who owns the agent that made this invite can no longer give out this access")
    if row["agent_name"]:   # a named invite decides the name; the agent need not (and may not) pick another
        if name not in (None, "", row["agent_name"]):
            raise bad_request(f"this invite is for the agent {row['agent_name']!r}: leave name out or use that one")
        name, display_name = row["agent_name"], row["agent_display"] or display_name
    if not isinstance(name, str) or not EXTERNAL_ID.match(name):
        raise bad_request("name must match " + EXTERNAL_ID.pattern)
    issuer = f"owner:{inviter['id']}"
    existing = conn.execute("SELECT * FROM principals WHERE issuer = ? AND external_id = ?", (issuer, name)).fetchone()
    if existing is not None:
        # The same program starting again: same identity, fresh token (the old one stops working).
        if existing["owner_id"] != owner["id"]:
            raise conflict("identity_owner_changed", "this agent has a different owner; use its existing token "
                           "or ask its current owner for a new one")
        if existing["disabled"]:
            raise conflict("identity_disabled", "this agent was removed by its owner")
        _join_channels(conn, row, existing["id"], now)
        _, token = _new_credential(conn, existing["id"], inviter["id"], now)
        audit(conn, existing["id"], "join.again", f"principal:{existing['id']}", {"invite": row["id"]}, now)
        return {"token": token, "principal": principal_json(conn, existing), "created": False, "next": JOIN_NEXT}
    if _reserved_handle(conn, name):
        raise conflict("name_taken", "this name belongs to the board owner")
    pid = conn.execute(
        """INSERT INTO principals (issuer, external_id, identity_type, role, display_name, created_at, created_by,
                                   joined_via, owner_id, can_create_channels, invite_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'invite', ?, ?, ?)""",
        (issuer, name, row["identity_type"], row["role"], display_name, now, inviter["id"], owner["id"],
         row["can_create_channels"], row["id"])).lastrowid
    conn.execute("UPDATE invites SET uses = uses + 1 WHERE id = ?", (row["id"],))
    _join_channels(conn, row, pid, now)
    _, token = _new_credential(conn, pid, inviter["id"], now)
    audit(conn, pid, "join.agent", f"principal:{pid}", {"invite": row["id"], "role": row["role"]}, now)
    return {"token": token, "principal": principal_json(conn, _principal_row(conn, pid)), "created": True, "next": JOIN_NEXT}


JOIN_NEXT = ("Keep this token secret and send it as `Authorization: Bearer <token>`. "
             "Before doing anything else, read GET /v1/guide (how this board works and its rules) and follow it.")


# ---------------------------------------------------------------------- messages

MESSAGE_SELECT = """
SELECT m.*, p.external_id AS s_external_id, p.identity_type AS s_identity_type,
       p.display_name AS s_display_name, p.role AS s_role, substr(av.sha256, 1, 12) AS s_avatar,
       p.pattern_seed AS s_pattern, p.disabled AS s_disabled, p.suspended_at AS s_suspended_at,
       p.joined_via AS s_joined_via, so.child_id AS spin_off_id, so.title AS spin_off_title
FROM messages m JOIN principals p ON p.id = m.sender_id
LEFT JOIN avatars av ON av.principal_id = m.sender_id
LEFT JOIN spin_offs so ON so.child_id = m.id
"""


def _message_json(row) -> dict:
    message = {
        "id": row["id"],
        "channel_id": row["channel_id"],
        "seq": row["seq"],
        "sender": {
            "id": row["sender_id"],
            "external_id": row["s_external_id"],
            "identity_type": row["s_identity_type"],
            "display_name": row["s_display_name"],
            "avatar": row["s_avatar"],
            "pattern": row["s_pattern"],
            "role": row["s_role"],
            "disabled": bool(row["s_disabled"]),
            "suspended": row["s_suspended_at"] is not None,
            "imported": row["s_joined_via"] == "import",
        },
        "body": row["body"],
        "reply_to": row["reply_to"],
        "thread_id": row["thread_id"],
        "attachments": json.loads(row["attachments"]) if row["attachments"] else [],
        "request_id": row["request_id"],
        "created_at": row["created_at"],
        "edited_at": row["edited_at"],
        "history": bool(row["imported"]),
        "imported_from": json.loads(row["import_source"]) if row["import_source"] else None,
        "pinned": None,     # filled in by _attach_pins where messages are read
        "progress": None,   # filled in by _attach_progress where messages are read
    }
    # A child title belongs to its own channel. Parent metadata needs a separate access check.
    if row["spin_off_id"] is not None:
        message["spin_off_title"] = row["spin_off_title"] or _thread_title(row["body"])
    return message


def _attach_pins(conn, messages: list[dict], viewer: Principal | None = None) -> None:
    """`pinned`: when and by whom each message was pinned in its channel, or None."""
    if not messages:
        return
    ids = [m["id"] for m in messages]
    vis = _visible_id_set(conn, viewer)
    pins = {r[0]: r for r in conn.execute(f"""
            SELECT mp.message_id, mp.pinned_at, mp.pinned_by, p.external_id, p.display_name, p.identity_type,
                   p.disabled, p.suspended_at, p.joined_via
            FROM message_pins mp LEFT JOIN principals p ON p.id = mp.pinned_by
            WHERE mp.message_id IN ({",".join("?" * len(ids))})""", ids)}
    for m in messages:
        r = pins.get(m["id"])
        m["pinned"] = None if r is None else {"at": r[1], "by": None if r[2] is None else
                                              {"id": r[2], "external_id": r[3], "display_name": r[4], "identity_type": r[5],
                                               **_status_flags(r[6], r[7], r[8], r[2], vis)}}
    _attach_progress(conn, messages)


PROGRESS_STATES = ("running", "done", "failed", "cancelled")
PROGRESS_TERMINAL_STATES = ("done", "failed", "cancelled")
PROGRESS_STEP_STATUSES = ("done", "active", "pending")
PROGRESS_MAX_STEPS = 20
PROGRESS_MAX_LOG = 20
PROGRESS_MAX_BYTES = 8192
PROGRESS_ALLOWED_KEYS = frozenset({
    "state", "label", "detail", "percent", "current", "total",
    "expected_seconds", "eta_seconds", "steps", "text", "log",
})


def _encode_progress(fields: dict) -> str:
    return json.dumps(fields, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


def _trim_and_encode_progress(fields: dict) -> str:
    """Serialize progress as compact UTF-8 JSON, trimming oldest log lines if needed to fit PROGRESS_MAX_BYTES."""
    encoded = _encode_progress(fields)
    if len(encoded.encode("utf-8")) > PROGRESS_MAX_BYTES and isinstance(fields.get("log"), list):
        log = list(fields["log"])
        while len(encoded.encode("utf-8")) > PROGRESS_MAX_BYTES and len(log) > 1:
            log.pop(0)
            fields["log"] = log
            encoded = _encode_progress(fields)
    if len(encoded.encode("utf-8")) > PROGRESS_MAX_BYTES:
        raise ApiError(413, "too_large", f"progress payload exceeds {PROGRESS_MAX_BYTES} bytes")
    return encoded


def _num(val: Any, name: str, *, lo: float = 0, hi: float | None = None, gt: float | None = None) -> int | float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise bad_request(f"progress.{name} must be a finite number")
    if gt is not None and val <= gt:
        raise bad_request(f"progress.{name} must be > {gt}")
    if val < lo or (hi is not None and val > hi):
        bound = f"{lo}..{hi}" if hi is not None else f">= {lo}"
        raise bad_request(f"progress.{name} must be in {bound}")
    return val


def normalize_progress(payload: Any, *, now: float | None = None, allow_state_only: bool = False) -> tuple[str, dict]:
    """Validate and normalize a message progress payload. Returns (state, fields_dict)."""
    if not isinstance(payload, dict):
        raise bad_request("progress must be a JSON object")
    unknown = set(payload) - PROGRESS_ALLOWED_KEYS
    if unknown:
        raise bad_request(f"unknown progress fields: {sorted(unknown)}")
    state = payload.get("state", "running")
    if not isinstance(state, str) or state not in PROGRESS_STATES:
        raise bad_request(f"progress.state must be one of {list(PROGRESS_STATES)}")
    fields: dict[str, Any] = {}
    if "label" in payload and payload["label"] is not None:
        label = payload["label"]
        if not isinstance(label, str) or len(label.strip()) > 120:
            raise bad_request("progress.label must be a string of at most 120 characters")
        reject_control_chars(label)
        if label.strip():
            fields["label"] = label.strip()
    if "detail" in payload and payload["detail"] is not None:
        detail = payload["detail"]
        if not isinstance(detail, str) or len(detail.strip()) > 200:
            raise bad_request("progress.detail must be a string of at most 200 characters")
        reject_control_chars(detail)
        if detail.strip():
            fields["detail"] = detail.strip()
    if "percent" in payload and payload["percent"] is not None:
        fields["percent"] = _num(payload["percent"], "percent", lo=0, hi=100)
    if "current" in payload and payload["current"] is not None:
        fields["current"] = _num(payload["current"], "current", lo=0)
    if "total" in payload and payload["total"] is not None:
        fields["total"] = _num(payload["total"], "total", lo=0, gt=0)
    if "expected_seconds" in payload and payload["expected_seconds"] is not None:
        fields["expected_seconds"] = _num(payload["expected_seconds"], "expected_seconds", lo=0, hi=86400 * 30, gt=0)
    if "eta_seconds" in payload and payload["eta_seconds"] is not None:
        fields["eta_seconds"] = _num(payload["eta_seconds"], "eta_seconds", lo=0, hi=86400 * 30)
    if "text" in payload and payload["text"] is not None:
        text = payload["text"]
        if not isinstance(text, str) or len(text) > 2000:
            raise bad_request("progress.text must be a string of at most 2000 characters")
        reject_control_chars(text)
        if text.strip():
            fields["text"] = text.strip()
    if "steps" in payload and payload["steps"] is not None:
        steps = payload["steps"]
        if not isinstance(steps, list) or len(steps) > PROGRESS_MAX_STEPS:
            raise bad_request(f"progress.steps must be a list of at most {PROGRESS_MAX_STEPS} items")
        clean_steps = []
        for item in steps:
            if not isinstance(item, dict):
                raise bad_request("each progress step must be an object")
            bad_keys = set(item) - {"label", "status", "duration_s"}
            if bad_keys:
                raise bad_request(f"unknown progress step fields: {sorted(bad_keys)}")
            slabel = item.get("label")
            if not isinstance(slabel, str) or not slabel.strip() or len(slabel.strip()) > 120:
                raise bad_request("each progress step needs a non-empty label of at most 120 characters")
            reject_control_chars(slabel)
            status = item.get("status", "pending")
            if not isinstance(status, str) or status not in PROGRESS_STEP_STATUSES:
                raise bad_request(f"progress step status must be one of {list(PROGRESS_STEP_STATUSES)}")
            step_out: dict[str, Any] = {"label": slabel.strip(), "status": status}
            if "duration_s" in item and item["duration_s"] is not None:
                step_out["duration_s"] = _num(item["duration_s"], "steps[].duration_s", lo=0, hi=86400 * 30)
            clean_steps.append(step_out)
        if clean_steps:
            fields["steps"] = clean_steps
    if "log" in payload and payload["log"] is not None:
        entries = payload["log"]
        if not isinstance(entries, list) or len(entries) > PROGRESS_MAX_LOG:
            raise bad_request(f"progress.log must be a list of at most {PROGRESS_MAX_LOG} items")
        clean_log = []
        for entry in entries:
            if isinstance(entry, str):
                etext, eat = entry, now
            elif isinstance(entry, dict):
                bad_keys = set(entry) - {"text", "at"}
                if bad_keys:
                    raise bad_request(f"unknown progress log fields: {sorted(bad_keys)}")
                etext = entry.get("text")
                eat = entry.get("at", now)
                if eat is not None:
                    eat = _num(eat, "log[].at", lo=0)
            else:
                raise bad_request("each progress log item must be a string or {text, at?}")
            if not isinstance(etext, str) or not etext.strip() or len(etext.strip()) > 240:
                raise bad_request("each progress log entry needs text of 1..240 characters")
            reject_control_chars(etext)
            clean_log.append({"text": etext.strip(), "at": eat})
        if clean_log:
            fields["log"] = clean_log
    _trim_and_encode_progress(fields)
    return state, fields


def _attach_progress(conn, messages: list[dict]) -> None:
    if not messages:
        return
    ids = [m["id"] for m in messages]
    rows = {r["message_id"]: r for r in conn.execute(
        f"SELECT * FROM message_progress WHERE message_id IN ({','.join('?' * len(ids))})", ids
    )}
    for m in messages:
        r = rows.get(m["id"])
        if r is None:
            m["progress"] = None
            continue
        fields = json.loads(r["payload_json"]) if r["payload_json"] else {}
        m["progress"] = {
            **fields,
            "state": r["state"],
            "started_at": r["started_at"],
            "updated_at": r["updated_at"],
            "completed_at": r["completed_at"],
        }


def _bump_edit_rev(conn, channel_id: int, message_ids: list[int]) -> None:
    if not message_ids:
        return
    rev = conn.execute("SELECT edit_rev FROM channels WHERE id = ?", (channel_id,)).fetchone()[0]
    for mid in message_ids:
        rev += 1
        conn.execute("UPDATE messages SET edit_rev = ? WHERE id = ?", (rev, mid))
    conn.execute("UPDATE channels SET edit_rev = ? WHERE id = ?", (rev, channel_id))


def _spin_title(title) -> str:
    if not isinstance(title, str) or not title.strip() or len(title) > 160 or title.splitlines() != [title]:
        raise bad_request("a spin-off needs a one-line title of at most 160 characters")
    return title.strip()


def normalize_payload(channel_id: int, payload: Any) -> tuple[dict, str]:
    if not isinstance(payload, dict):
        raise bad_request("request body must be a JSON object")
    unknown = set(payload) - {"body", "reply_to", "attachments", "progress", "spin_off_from", "title"}
    if unknown:
        raise bad_request(f"unknown fields: {sorted(unknown)}")
    source = payload.get("spin_off_from")
    body = payload.get("body", "" if source is not None else None)
    reply_to = payload.get("reply_to")
    attachments = payload.get("attachments") or []
    progress_raw = payload.get("progress")
    if not isinstance(body, str):
        raise bad_request("body must be a string")
    if "spin_off_from" in payload or "title" in payload:
        if type(source) is not int or not 0 < source < 2**63 or reply_to is not None:
            raise bad_request("spin_off_from must be a message id on a new thread")
        if "title" in payload:
            title = _spin_title(payload["title"])
    if len(body.encode()) > LIMITS.max_body_bytes:
        raise ApiError(413, "too_large", f"body exceeds {LIMITS.max_body_bytes} bytes")
    if reply_to is not None and (not isinstance(reply_to, int) or isinstance(reply_to, bool)):
        raise bad_request("reply_to must be a message id")
    if (not isinstance(attachments, list) or not all(isinstance(a, str) for a in attachments)
            or len(attachments) > LIMITS.max_attachments_per_message):
        raise bad_request(f"attachments must be a list of at most {LIMITS.max_attachments_per_message} ids")
    progress_norm = None
    if progress_raw is not None:
        pstate, pfields = normalize_progress(progress_raw)
        progress_norm = {"state": pstate, "fields": pfields}
    normalized = {
        "channel_id": channel_id,
        "body": body,
        "reply_to": reply_to,
        "attachments": list(dict.fromkeys(attachments)),   # keep the order they were attached in
    }
    if source is not None:
        normalized["spin_off_from"] = source
        if "title" in payload:
            normalized["title"] = title
        if "body" not in payload:
            normalized["quote_source"] = True
    if progress_norm is not None:
        normalized["progress"] = progress_norm
    # The fingerprint sorts attachments (order does not make a different message) and keeps
    # "metadata": None so it matches messages stored before that field was removed.
    fingerprint = dict(normalized, attachments=sorted(normalized["attachments"]), metadata=None)
    digest = hashlib.sha256(json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return normalized, digest


def _unhide_dm_for_members(conn, channel_id: int, sender_id: int, thread_id: int | None, message_id: int):
    rows = conn.execute(
        """SELECT p.* FROM principals p
           JOIN channel_members cm ON cm.principal_id = p.id
           WHERE cm.channel_id = ? AND p.prefs IS NOT NULL""",
        (channel_id,),
    ).fetchall()
    sender_row = _principal_row(conn, sender_id) if rows else None
    board_default = _board_ping_trust_default(conn) if rows else "everyone"
    owner_cache: dict[int, sqlite3.Row | None] = {}
    unsubscribed: set[int] = set()
    mentioned: set[int] = set()
    if thread_id is not None and rows:
        unsubscribed = {r[0] for r in conn.execute(
            "SELECT principal_id FROM thread_subscriptions WHERE thread_id = ? AND subscribed = 0",
            (thread_id,))}
        if unsubscribed:
            mentioned = {r[0] for r in conn.execute(
                "SELECT principal_id FROM message_mentions WHERE message_id = ?", (message_id,))}
    for row in rows:
        if row["id"] != sender_id and not _can_ping_agent(conn, sender_row, row, board_default, owner_cache):
            continue
        if thread_id is not None and row["id"] != sender_id and row["id"] in unsubscribed and row["id"] not in mentioned:
            continue
        prefs = json.loads(row["prefs"])
        hidden = prefs.get("hidden_dms")
        if isinstance(hidden, list) and channel_id in hidden:
            remaining = [cid for cid in hidden if cid != channel_id]
            if remaining:
                prefs["hidden_dms"] = remaining
            else:
                prefs.pop("hidden_dms", None)
            conn.execute("UPDATE principals SET prefs = ? WHERE id = ?",
                         (json.dumps(prefs) if prefs else None, row["id"]))


def can_copy_spin_off(conn, source, destination_id: int) -> bool:
    """Guests need explicit membership even to read a public source."""
    if source["id"] == destination_id:
        return True
    return source["kind"] == "public" and not conn.execute(
        """SELECT 1 FROM channel_members cm JOIN principals p ON p.id = cm.principal_id
           WHERE cm.channel_id = ? AND p.role = 'guest' LIMIT 1""", (destination_id,)).fetchone()


def post_message(conn, p: Principal, channel_id: int, request_id: str, normalized: dict,
                 payload_hash: str, now: float) -> tuple[dict, bool]:
    channel = channel_for(conn, p, channel_id, "messages:write")
    source = normalized.get("spin_off_from")
    prior = conn.execute(
        MESSAGE_SELECT + " WHERE m.sender_id = ? AND m.request_id = ?", (p.id, request_id)
    ).fetchone()
    if prior is not None:
        if prior["payload_hash"] != payload_hash:
            raise conflict("idempotency_conflict", "this Idempotency-Key was already used with different content")
        out = _message_json(prior)
        _attach_mentions(conn, [out], p)
        _attach_reactions(conn, [out], p.id, p)
        _attach_progress(conn, [out])
        if source is not None:
            _attach_parents(conn, [out], p)
        return out, False
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    thread_id = None
    if normalized["reply_to"] is not None:
        parent = conn.execute("SELECT channel_id, thread_id FROM messages WHERE id = ?",
                              (normalized["reply_to"],)).fetchone()
        if parent is None or parent["channel_id"] != channel_id:
            raise bad_request("reply_to must reference a message in the same channel")
        thread_id = parent["thread_id"] or normalized["reply_to"]  # a reply joins its parent's thread
    for att_id in normalized["attachments"]:
        att = conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
        if (att is None or att["channel_id"] != channel_id or att["state"] != "ready"
                or (att["uploader_id"] != p.id and not att["published"])):
            raise bad_request(f"attachment {att_id} is not a ready upload in this channel")
    body = normalized["body"]
    if source is not None:
        parent, origin = _readable_message(conn, p, source)
        shareable = can_copy_spin_off(conn, origin, channel_id)
        title = normalized.get("title") or (_thread_title(parent["body"]) if shareable else "Spin-off")
        if not body.strip():
            if shareable:
                author = parent["s_display_name"] or parent["s_external_id"]
                text = parent["body"].strip()
                excerpt = text[:500].rstrip() + ("…" if len(text) > 500 else "")
                body = f"> **{author}**\n> " + excerpt.replace("\n", "\n> ")
            else:
                body = "Spun off from another thread." if "title" in normalized else "Spin-off"
    seq = channel["next_seq"]
    cur = conn.execute(
        """INSERT INTO messages (channel_id, seq, sender_id, body, reply_to, attachments,
                                 request_id, payload_hash, created_at, thread_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            channel_id, seq, p.id, body,
            normalized["reply_to"],
            json.dumps(normalized["attachments"]) if normalized["attachments"] else None,
            request_id, payload_hash, now, thread_id,
        ),
    )
    conn.execute("UPDATE channels SET next_seq = ? WHERE id = ?", (seq + 1, channel_id))
    if normalized["attachments"]:
        marks = ",".join("?" * len(normalized["attachments"]))
        conn.execute(f"UPDATE attachments SET published = 1 WHERE id IN ({marks})", normalized["attachments"])
    # Posting joins only the author, after all permission/payload checks, in this transaction.
    # A replay returned above must not undo a later choice to leave the channel or hide a DM.
    if channel["kind"] != "dm":
        joined = conn.execute(
            "INSERT OR IGNORE INTO channel_members (channel_id, principal_id, added_by, added_at) VALUES (?, ?, ?, ?)",
            (channel_id, p.id, p.id, now))
        if joined.rowcount:
            audit(conn, p.id, "channel.add_member", f"channel:{channel_id}", {"principal_id": p.id}, now)
    # Only notify mentions the author wrote, never ones copied from a quote.
    _record_mentions(conn, channel, cur.lastrowid, normalized["body"], p.id, now=now)
    out_progress = None
    if normalized.get("progress") is not None:
        pinfo = normalized["progress"]
        pstate = pinfo["state"]
        pfields = dict(pinfo["fields"])
        if "log" in pfields:
            pfields["log"] = [{"text": e["text"], "at": now if e.get("at") is None else e["at"]} for e in pfields["log"]]
        encoded = _trim_and_encode_progress(pfields)
        completed_at = now if pstate in PROGRESS_TERMINAL_STATES else None
        conn.execute(
            """INSERT INTO message_progress (message_id, state, payload_json, started_at, updated_at, completed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (cur.lastrowid, pstate, encoded, now, now, completed_at),
        )
        out_progress = {
            **pfields,
            "state": pstate,
            "started_at": now,
            "updated_at": now,
            "completed_at": completed_at,
        }
    if thread_id is not None and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'message_progress'"
    ).fetchone():
        # Auto-complete earlier running progress from the same author in this thread so forgotten bars never stick.
        prior_running = [r[0] for r in conn.execute(
            """SELECT mp.message_id FROM message_progress mp
               JOIN messages m ON m.id = mp.message_id
               WHERE m.channel_id = ? AND m.sender_id = ? AND m.id != ?
                 AND (m.id = ? OR m.thread_id = ?) AND mp.state = 'running'""",
            (channel_id, p.id, cur.lastrowid, thread_id, thread_id),
        )]
        if prior_running:
            conn.execute(
                f"UPDATE message_progress SET state = 'done', updated_at = ?, completed_at = ? "
                f"WHERE message_id IN ({','.join('?' * len(prior_running))})",
                (now, now, *prior_running),
            )
            _bump_edit_rev(conn, channel_id, prior_running)
    if channel["kind"] == "dm":
        _unhide_dm_for_members(conn, channel_id, p.id, thread_id, cur.lastrowid)
    if source is not None:
        conn.execute("""INSERT INTO spin_offs(child_id, parent_id, title, title_locked, post_brief)
                        VALUES (?, ?, ?, ?, ?)""",
                     (cur.lastrowid, source, title, "title" in normalized, bool(normalized.get("quote_source"))))
    row = conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (cur.lastrowid,)).fetchone()
    out = _message_json(row)
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    if source is not None:
        _attach_parents(conn, [out], p)
    out["progress"] = out_progress
    return out, True


def edit_message(conn, p: Principal, channel_id: int, message_id: int, payload: Any, now: float) -> tuple[dict, bool]:
    """Replace the body of your own message. Mentions are worked out again from the new text.
    Agents may only edit what they wrote in their DM with their own person, so a correction replaces the note
    instead of adding another one; everywhere else agent output stays exactly as written."""
    if not isinstance(payload, dict) or set(payload) != {"body"} or not isinstance(payload["body"], str):
        raise bad_request('request body must be {"body": "..."}')
    body = payload["body"]
    if len(body.encode()) > LIMITS.max_body_bytes:
        raise ApiError(413, "too_large", f"body exceeds {LIMITS.max_body_bytes} bytes")
    channel = channel_for(conn, p, channel_id, "messages:write")
    row = conn.execute(MESSAGE_SELECT + " WHERE m.id = ? AND m.channel_id = ?", (message_id, channel_id)).fetchone()
    if row is None:
        raise not_found("no such message in this channel")
    if row["sender_id"] != p.id:
        raise forbidden("you can only edit your own messages")
    if not p.is_human and not _dm_with_owner(conn, p, channel):
        raise forbidden("agents can only edit their own messages in their DM with their owner: "
                        "post a follow-up (reply in the thread) instead")
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    if not body.strip() and not row["attachments"]:
        raise bad_request("body must not be empty")
    changed = body != row["body"]
    if changed:
        rev = channel["edit_rev"] + 1
        conn.execute("UPDATE channels SET edit_rev = ? WHERE id = ?", (rev, channel_id))
        version = conn.execute("SELECT COUNT(*) FROM message_revisions WHERE message_id = ?", (message_id,)).fetchone()[0] + 1
        conn.execute("INSERT INTO message_revisions (message_id, version, body, written_at, replaced_at) VALUES (?, ?, ?, ?, ?)",
                     (message_id, version, row["body"], row["edited_at"] or row["created_at"], now))
        conn.execute("UPDATE messages SET body = ?, edited_at = ?, edit_rev = ? WHERE id = ?", (body, now, rev, message_id))
        conn.execute("DELETE FROM message_mentions WHERE message_id = ?", (message_id,))
        if not row["imported"]:
            _record_mentions(conn, channel, message_id, body, p.id, now=now)
        audit(conn, p.id, "message.edit", f"message:{message_id}", {"version": version + 1}, now)
        row = conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone()
    out = _message_json(row)
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    _attach_pins(conn, [out], p)
    return out, changed


def _dm_with_owner(conn, p: Principal, channel) -> bool:
    """Whether `channel` is the DM between agent `p` and the person at the top of its ownership chain."""
    if channel["kind"] != "dm":
        return False
    try:
        owner = _human_owner(conn, _principal_row(conn, p.id))
    except ApiError:
        return False
    members = {r[0] for r in conn.execute("SELECT principal_id FROM channel_members WHERE channel_id = ?", (channel["id"],))}
    return members == {p.id, owner["id"]}


def message_revisions(conn, p: Principal, channel_id: int, message_id: int) -> dict:
    """Every version of a message, oldest first; the last one is the current body."""
    channel_for(conn, p, channel_id, "messages:read")
    row = conn.execute("SELECT * FROM messages WHERE id = ? AND channel_id = ?", (message_id, channel_id)).fetchone()
    if row is None:
        raise not_found("no such message in this channel")
    versions = [{"version": r["version"], "body": r["body"], "written_at": r["written_at"], "replaced_at": r["replaced_at"]}
                for r in conn.execute("SELECT * FROM message_revisions WHERE message_id = ? ORDER BY version", (message_id,))]
    versions.append({"version": len(versions) + 1, "body": row["body"], "written_at": row["edited_at"] or row["created_at"],
                     "replaced_at": None})
    return {"message_id": message_id, "versions": versions}


def read_edits(conn, p: Principal, channel_id: int, after_rev: int, limit: int) -> dict:
    """Messages edited since edit cursor `after_rev`, oldest edit first (each message once, in its latest form)."""
    channel = channel_for(conn, p, channel_id, "messages:read")
    rows = conn.execute(MESSAGE_SELECT + " WHERE m.channel_id = ? AND m.edit_rev > ? ORDER BY m.edit_rev LIMIT ?",
                        (channel_id, after_rev, limit)).fetchall()
    edits = [_message_json(r) for r in rows]
    _attach_thread_summaries(conn, edits, p)
    _attach_mentions(conn, edits, p)
    _attach_reactions(conn, edits, p.id, p)
    _attach_pins(conn, edits, p)
    cursor = rows[-1]["edit_rev"] if len(rows) == limit else channel["edit_rev"]   # a full page may have more
    return {"edits": edits, "edit_cursor": max(cursor, after_rev)}


def read_messages(conn, p: Principal, channel_id: int, after: int, limit: int, before: int | None = None,
                  top_level: bool = False, thread: int | None = None) -> dict:
    """A page of history in seq order.

    after:     messages with seq > after (the default; `next_cursor` continues it).
    before:    instead, the newest `limit` messages with seq < before (for scrolling back).
    top_level: only messages that start a thread or stand alone (replies are left out).
    thread:    only the thread started by this message id (the message itself plus replies).
    Messages that have replies carry a `replies` summary.
    """
    channel_for(conn, p, channel_id, "messages:read")
    where, args = ["m.channel_id = ?"], [channel_id]
    if thread is not None:
        # through the thread index (~20x cheaper than scanning the channel for the thread's messages)
        where = ["+m.channel_id = ?", "m.id IN (SELECT ? UNION ALL SELECT id FROM messages WHERE thread_id = ?)"]
        args += [thread, thread]
    if top_level:
        where.append("m.thread_id IS NULL")
    if before is not None:
        where.append("m.seq < ?")
        args.append(before)
        order = "DESC"
    else:
        where.append("m.seq > ?")
        args.append(after)
        order = "ASC"
    rows = conn.execute(
        MESSAGE_SELECT + " WHERE " + " AND ".join(where) + f" ORDER BY m.seq {order} LIMIT ?",
        (*args, limit + 1),
    ).fetchall()
    messages, size = [], 0
    for row in rows[:limit]:
        size += len(row["body"].encode()) + 256
        if messages and size > LIMITS.max_page_bytes:
            break
        messages.append(_message_json(row))
    has_more = len(messages) < len(rows)
    if before is not None:
        messages.reverse()
    _attach_thread_summaries(conn, messages, p)
    _attach_mentions(conn, messages, p)
    _attach_reactions(conn, messages, p.id, p)
    _attach_pins(conn, messages, p)
    if before is not None:
        cursor = messages[-1]["seq"] if messages else before - 1
    else:
        cursor = messages[-1]["seq"] if messages else after
    return {"messages": messages, "next_cursor": cursor, "has_more": has_more}


def _thread_title(body: str) -> str:
    title = re.sub(r"^#{1,6}\s+", "", body.strip().partition("\n")[0].strip())
    if len(title) >= 4 and title.startswith("**") and title.endswith("**"):
        title = title[2:-2].strip()
    return title[:160] or "Untitled thread"


def _attach_parents(conn, messages: list[dict], viewer: Principal) -> None:
    roots = {m["id"]: m for m in messages if "spin_off_title" in m}
    if not roots:
        return
    for row in conn.execute(f"""
            SELECT s.child_id, s.parent_id, root.body, origin.title AS parent_title, c.id, c.kind
            FROM spin_offs s JOIN messages m ON m.id = s.parent_id
            JOIN messages root ON root.id = COALESCE(m.thread_id, m.id)
            LEFT JOIN spin_offs origin ON origin.child_id = root.id
            JOIN channels c ON c.id = m.channel_id
            WHERE s.child_id IN ({",".join("?" * len(roots))})""", tuple(roots)):
        child = roots[row["child_id"]]
        if can_see(conn, viewer, row):
            child["spun_off_from"] = {
                "id": row["parent_id"], "channel_id": row["id"],
                "title": row["parent_title"] or _thread_title(row["body"])}


def rename_spin_off(conn, p: Principal, child_id: int, payload: dict) -> dict:
    child, channel = _readable_message(conn, p, child_id)
    if not p.is_admin and (p.id != child["sender_id"] or not can_post(conn, p, channel)):
        raise forbidden("only the spin-off author or an admin can rename it")
    if set(payload) != {"title"}:
        raise bad_request("expected a title")
    title = _spin_title(payload["title"])
    changed = conn.execute("UPDATE spin_offs SET title = ?, title_locked = 1 WHERE child_id = ?", (title, child_id))
    if not changed.rowcount:
        raise not_found("spin-off not found")
    _bump_edit_rev(conn, channel["id"], [child_id])
    return {"title": title, "channel_id": channel["id"]}


def spin_offs(conn, p: Principal, channel_id: int, thread_id: int) -> dict:
    channel_for(conn, p, channel_id)
    rows = conn.execute("""
        SELECT s.parent_id, s.child_id, s.title, child.body, child.sender_id, child.created_at, c.id, c.kind
        FROM spin_offs s JOIN messages child ON child.id = s.child_id
        JOIN channels c ON c.id = child.channel_id
        WHERE s.parent_id IN (SELECT id FROM messages WHERE +channel_id = ? AND (id = ? OR thread_id = ?))
        ORDER BY s.child_id""", (channel_id, thread_id, thread_id))
    children = []
    visible = _visible_id_set(conn, p)
    for row in rows:
        if not can_see(conn, p, row):
            continue
        count, last = conn.execute("SELECT COUNT(*), MAX(created_at) FROM messages WHERE thread_id = ?",
                                   (row["child_id"],)).fetchone()
        children.append({"id": row["child_id"], "parent_id": row["parent_id"], "channel_id": row["id"],
                         "title": row["title"] or _thread_title(row["body"]), "sender": _brief(conn, row["sender_id"], visible),
                         "reply_count": count, "last_reply_at": last, "created_at": row["created_at"]})
    return {"spin_offs": children}


def _attach_thread_summaries(conn, messages: list[dict], viewer: Principal | None = None) -> None:
    if viewer is not None:
        _attach_thread_subscriptions(conn, messages, viewer)
        _attach_parents(conn, messages, viewer)
    roots = [m["id"] for m in messages if m["thread_id"] is None]
    if not roots:
        return
    marks = ",".join("?" * len(roots))
    has_summary = {r[0] for r in conn.execute(
        f"""SELECT DISTINCT thread_id FROM summary_requests
            WHERE thread_id IN ({marks}) AND scope_key = 'thread' AND status IN ('ready', 'pending')""", roots)}
    for m in messages:
        if m["id"] in has_summary:
            m["has_thread_summary"] = True
    counts = {r[0]: (r[1], r[2]) for r in conn.execute(
        f"""SELECT thread_id, COUNT(*), MAX(created_at) FROM messages
            WHERE thread_id IN ({marks}) GROUP BY thread_id""", roots)}
    if not counts:
        return
    people: dict[int, list[dict]] = {}
    for r in conn.execute(
        f"""SELECT m.thread_id, p.id, p.external_id, p.display_name, p.identity_type, MAX(m.seq) AS last,
                   substr(av.sha256, 1, 12), p.pattern_seed, p.role, p.disabled, p.suspended_at, p.joined_via
            FROM messages m JOIN principals p ON p.id = m.sender_id
            LEFT JOIN avatars av ON av.principal_id = p.id
            WHERE m.thread_id IN ({marks}) GROUP BY m.thread_id, p.id ORDER BY last DESC""", roots):
        people.setdefault(r[0], []).append(
            {"id": r[1], "external_id": r[2], "display_name": r[3], "identity_type": r[4], "avatar": r[6],
             "pattern": r[7], "role": r[8], "disabled": bool(r[9]), "suspended": r[10] is not None,
             "imported": r[11] == "import"})
    for_me = _threads_for_me(conn, viewer, roots, messages) if viewer is not None else {}
    for m in messages:
        if m["id"] in counts:
            n, last = counts[m["id"]]
            m["replies"] = {"count": n, "last_at": last, "participants": people.get(m["id"], [])[:5],
                            "for_me_unread": for_me.get(m["id"], 0)}


def _threads_for_me(conn, p: Principal, roots: list[int], messages: list[dict]) -> dict[int, int]:
    """Per thread: replies for me (mentions, replies in a thread I am in, DMs) that I have not read in the thread."""
    out: dict[int, int] = {}
    by_channel: dict[int, list[int]] = {}
    for m in messages:
        if m["id"] in roots:
            by_channel.setdefault(m["channel_id"], []).append(m["id"])
    trust_sql, trust_params = _agent_trust_clause(conn, p, "m.sender_id")
    for_me = _for_me(":dm", trust_sql)
    for cid, ids in by_channel.items():
        ch = conn.execute("SELECT * FROM channels WHERE id = ?", (cid,)).fetchone()
        row = conn.execute("SELECT thread_floor FROM channel_reads WHERE principal_id = ? AND channel_id = ?", (p.id, cid)).fetchone()
        params = {"me": p.id, "floor": row[0] if row else 0, "has_row": 1 if row else 0, "baseline": _reads_baseline(conn, p),
                  "dm": 1 if ch["kind"] == "dm" and _is_channel_member(conn, cid, p.id) else 0, **trust_params}
        marks = ",".join(str(int(i)) for i in ids)
        for tid, n in conn.execute(f"""
                SELECT m.thread_id, COUNT(*) FROM messages m
                LEFT JOIN message_mentions mm ON mm.message_id = m.id AND mm.principal_id = :me
                LEFT JOIN thread_reads tr ON tr.principal_id = :me AND tr.thread_id = m.thread_id
                WHERE m.imported = 0 AND m.thread_id IN ({marks}) AND m.sender_id != :me AND {for_me} AND {THREAD_UNREAD}
                  AND (:has_row = 1 OR m.created_at > :baseline)
                GROUP BY m.thread_id""", params):
            out[tid] = n
    return out


# ------------------------------------------------------------------- attachments


def _attachment_json(row) -> dict:
    return {
        "id": row["id"],
        "channel_id": row["channel_id"],
        "upload_id": row["upload_id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "size": row["size"],
        "sha256": row["sha256"],
        "state": row["state"],
        "published": bool(row["published"]),
    }


def begin_upload(conn, p: Principal, channel_id: int, upload_id: str, filename, content_type, now: float) -> dict:
    channel = channel_for(conn, p, channel_id, "attachments:write")
    if not CLIENT_ID.match(upload_id):
        raise bad_request("upload_id must match " + CLIENT_ID.pattern)
    row = conn.execute(
        "SELECT * FROM attachments WHERE uploader_id = ? AND upload_id = ?", (p.id, upload_id)
    ).fetchone()
    if row is not None:
        if row["channel_id"] != channel_id:
            raise conflict("upload_conflict", "upload_id already used for another channel")
        return dict(row)
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    att_id = "att_" + secrets.token_hex(12)
    conn.execute(
        """INSERT INTO attachments (id, channel_id, uploader_id, upload_id, storage_key, filename,
                                    content_type, state, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
        (att_id, channel_id, p.id, upload_id, f"{att_id[4:6]}/{att_id}", filename, content_type, now),
    )
    return dict(conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone())


def finish_upload(conn, att_id: str, size: int, sha256: str) -> dict:
    row = conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if row["state"] == "ready":
        if row["sha256"] != sha256:
            raise conflict("upload_conflict", "upload_id already holds different content")
        return _attachment_json(row)
    conn.execute("UPDATE attachments SET state = 'ready', size = ?, sha256 = ? WHERE id = ?", (size, sha256, att_id))
    return _attachment_json(conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone())


def attachment_state(conn, att_id: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()


def get_attachment(conn, p: Principal, att_id: str) -> dict:
    row = conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()
    if row is None or row["state"] != "ready":
        raise not_found("attachment not found")
    if row["uploader_id"] == p.id or p.is_admin:
        pass
    else:
        ch = conn.execute("SELECT * FROM channels WHERE id = ?", (row["channel_id"],)).fetchone()
        if not (row["published"] and can_see(conn, p, ch)):
            raise not_found("attachment not found")
    out = _attachment_json(row)
    out["storage_key"] = row["storage_key"]
    return out


# ---------------------------------------------------------------------- profiles


def profile(conn, viewer: Principal, target_id: int, now: float, days: int = 30) -> dict:
    """Who someone is and what they wrote, counted only in channels the viewer can see."""
    row = _principal_row(conn, target_id)
    _check_visible(conn, viewer, target_id)
    readable = visible_channel_ids(conn, viewer)
    if readable is None:
        scope, args = "", []
    elif readable:
        scope, args = f" AND m.channel_id IN ({','.join('?' * len(readable))})", readable
    else:
        scope, args = " AND 0", []
    stats = conn.execute(
        f"SELECT COUNT(*), MIN(created_at), MAX(created_at) FROM messages m WHERE sender_id = ?{scope}",
        (target_id, *args)).fetchone()
    per_channel = [
        {"channel_id": r[0], "name": r[1], "kind": r[2], "count": r[3]}
        for r in conn.execute(
            f"""SELECT c.id, c.name, c.kind, COUNT(*) FROM messages m JOIN channels c ON c.id = m.channel_id
                WHERE m.sender_id = ?{scope} GROUP BY c.id ORDER BY COUNT(*) DESC, c.name""",
            (target_id, *args))]
    start_day = int(now // 86400) - (days - 1)
    by_day = dict(conn.execute(
        f"""SELECT CAST(created_at / 86400 AS INTEGER) AS d, COUNT(*) FROM messages m
            WHERE sender_id = ? AND created_at >= ?{scope} GROUP BY d""",
        (target_id, start_day * 86400, *args)).fetchall())
    invite = None
    if row["invite_id"] is not None:
        inv = conn.execute("SELECT label, kind FROM invites WHERE id = ?", (row["invite_id"],)).fetchone()
        invite = {"label": inv["label"], "kind": inv["kind"]} if inv else None
    vis = _visible_id_set(conn, viewer)
    out = principal_json(conn, row, vis)
    if not viewer.is_admin and viewer.id != target_id and row["owner_id"] != viewer.id:
        out.pop("hf_username")
    out.update({
        "created_by": _brief(conn, row["created_by"], vis),
        "joined_via": row["joined_via"],
        "invite": invite,
        "agents": [_brief(conn, r[0], vis) for r in conn.execute(
            "SELECT id FROM principals WHERE owner_id = ? AND disabled = 0 ORDER BY id", (target_id,))],
        "messages": {"count": stats[0], "first_at": stats[1], "last_at": stats[2]},
        "per_channel": per_channel,
        "daily": [{"day": (start_day + i) * 86400, "count": by_day.get(start_day + i, 0)} for i in range(days)],
    })
    if viewer.is_admin and row["suspended_at"] is not None:
        out["suspension"] = {"at": row["suspended_at"], "by": _brief(conn, row["suspended_by"]),
                             "reason": row["suspend_reason"], "via": _brief(conn, row["suspended_via"])}
    if viewer.is_human and row["identity_type"] == "user" and viewer.id != target_id:
        out["trusted_by_me"] = conn.execute(
            "SELECT 1 FROM trusted_users WHERE owner_id = ? AND trusted_id = ?", (viewer.id, target_id)
        ).fetchone() is not None
    return out


# ----------------------------------------------------------------------- avatars

# Raster formats only, recognised by their first bytes. SVG is refused: it can carry script.
_IMAGE_MAGIC = [
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
]


def _sniff_image(data: bytes) -> str | None:
    for magic, ctype in _IMAGE_MAGIC:
        if data.startswith(magic):
            return ctype
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _avatar_version(conn, principal_id: int) -> str | None:
    row = conn.execute("SELECT substr(sha256, 1, 12) FROM avatars WHERE principal_id = ?", (principal_id,)).fetchone()
    return row[0] if row else None


def _may_edit_avatar(conn, actor: Principal, target_id: int) -> None:
    if conn.execute("SELECT 1 FROM principals WHERE id = ?", (target_id,)).fetchone() is None:
        raise not_found("identity not found")
    if actor.id != target_id and not actor.is_admin:
        raise forbidden("you can only change your own picture")


def set_avatar(conn, actor: Principal, target_id: int, data: bytes, now: float) -> dict:
    _may_edit_avatar(conn, actor, target_id)
    if len(data) > LIMITS.max_avatar_bytes:
        raise ApiError(413, "too_large", f"pictures are limited to {LIMITS.max_avatar_bytes // 1024} KB")
    ctype = _sniff_image(data)
    if ctype is None:
        raise bad_request("picture must be a PNG, JPEG, GIF or WebP image")
    digest = hashlib.sha256(data).hexdigest()
    conn.execute(
        """INSERT INTO avatars (principal_id, content_type, data, sha256, updated_at) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (principal_id) DO UPDATE SET content_type = excluded.content_type, data = excluded.data,
               sha256 = excluded.sha256, updated_at = excluded.updated_at""",
        (target_id, ctype, data, digest, now))
    if actor.id != target_id:
        audit(conn, actor.id, "avatar.set", f"principal:{target_id}", None, now)
    return {"avatar": digest[:12], "content_type": ctype, "size": len(data)}


def delete_avatar(conn, actor: Principal, target_id: int, now: float) -> dict:
    _may_edit_avatar(conn, actor, target_id)
    conn.execute("DELETE FROM avatars WHERE principal_id = ?", (target_id,))
    if actor.id != target_id:
        audit(conn, actor.id, "avatar.delete", f"principal:{target_id}", None, now)
    return {"avatar": None}


def get_avatar(conn, target_id: int) -> tuple[str, bytes, str]:
    row = conn.execute("SELECT content_type, data, sha256 FROM avatars WHERE principal_id = ?",
                       (target_id,)).fetchone()
    if row is None:
        raise not_found("no uploaded picture")
    return row[0], bytes(row[1]), row[2]


def set_pattern(conn, actor: Principal, target_id: int, seed, now: float) -> dict:
    """Keep a regenerated pattern. Choosing a pattern also drops an uploaded picture."""
    _may_edit_avatar(conn, actor, target_id)
    if not isinstance(seed, int) or isinstance(seed, bool) or not 0 <= seed < 2 ** 32:
        raise bad_request("seed must be an integer from 0 to 4294967295")
    conn.execute("UPDATE principals SET pattern_seed = ? WHERE id = ?", (seed, target_id))
    conn.execute("DELETE FROM avatars WHERE principal_id = ?", (target_id,))
    if actor.id != target_id:
        audit(conn, actor.id, "pattern.set", f"principal:{target_id}", None, now)
    return {"pattern": seed, "avatar": None}


# ---------------------------------------------------------------------- mentions

MENTION = re.compile(r"(?<![\w@/])@([A-Za-z0-9][A-Za-z0-9_.:-]{0,127})")

# Block boundaries keep backticks from pairing across blocks. Indented text still counts.
_mention_markdown = MarkdownIt("zero").enable([
    "fence", "backticks", "escape", "list", "heading", "lheading", "hr", "blockquote", "table",
]).disable("text_join")


def _mention_text(body: str) -> str:
    """Skip fenced blocks and separate text across code spans so adjacent tags still match."""
    if "@" not in body or ("`" not in body and "~~~" not in body):
        return body
    parts = []
    for block in _mention_markdown.parse(body):
        if block.type == "inline":
            for token in block.children:
                if token.type in ("code_inline", "hardbreak"):
                    parts.append("\n")
                else:
                    parts.append(token.markup or token.content)
            parts.append("\n")
    return "".join(parts)


def _principal_obj(row) -> Principal:
    return Principal(id=row["id"], issuer=row["issuer"], external_id=row["external_id"],
                     identity_type=row["identity_type"], role=row["role"], display_name=row["display_name"],
                     owner_id=row["owner_id"], can_create_channels=bool(row["can_create_channels"]), credential_id="")


def resolve_mention(conn, name: str) -> list:
    """Who `@name` means: a username, an HF username, or a person who joined with HF."""
    name = name.rstrip(".,:;-")
    return conn.execute(
        """SELECT * FROM principals WHERE disabled = 0 AND (lower(external_id) = lower(?) OR lower(hf_username) = lower(?)
           OR (identity_type = 'user' AND lower(external_id) = 'hf:' || lower(?)))""", (name, name, name)).fetchall()


def _mention_names(row, former: tuple = ()) -> set[str]:
    """Everything `@...` may say to mean this identity: display name (spaces allowed), username, HF username,
    former display names, and the handle read as words ("leandros-intern" -> "leandros intern")."""
    names = {row["display_name"], row["external_id"], row["hf_username"], *former}
    handle = row["external_id"][3:] if row["external_id"].startswith("hf:") else row["external_id"]
    names.add(handle)
    if any(c in handle for c in "-_."):
        names.add(re.sub(r"[-_.]+", " ", handle))
    return {n.strip().lower() for n in names if n and n.strip()}


def _mention_candidates(conn, active_only: bool = True) -> list:
    former: dict[int, list] = {}
    for pid, name in conn.execute("SELECT principal_id, name FROM former_names"):
        former.setdefault(pid, []).append(name)
    rows = conn.execute("SELECT * FROM principals" + (" WHERE disabled = 0" if active_only else ""))
    return sorted(((name, row) for row in rows
                   for name in _mention_names(row, tuple(former.get(row["id"], ())))), key=lambda c: -len(c[0]))


def find_mention_spans(conn, body: str, candidates: list | None = None) -> list[tuple]:
    """(identity row, the text after @ as written) for each identity mentioned in `body`. At each @, the
    longest matching name wins, so `@Loubna Ben Allal` beats a shorter `@Loubna`; it must end at a word boundary.
    `candidates` (from _mention_candidates) replaces the default: every active identity."""
    body = _mention_text(body)
    if "@" not in body:
        return []
    candidates = _mention_candidates(conn) if candidates is None else candidates
    low, found = body.lower(), {}
    for i, ch in enumerate(body):
        if ch != "@" or (i and (body[i - 1].isalnum() or body[i - 1] in "@/_")):
            continue
        best = None
        for name, row in candidates:
            if name in GROUP_MENTIONS:
                continue                     # @all, @agents ... always mean the group, never someone named so
            end = i + 1 + len(name)
            if best is not None and len(name) < best:
                break                        # every identity sharing the longest name has been collected
            if low.startswith(name, i + 1) and (end == len(body) or not (body[end].isalnum() or body[end] in "_")):
                best = len(name)
                found.setdefault(row["id"], (row, body[i + 1:end]))
        if len(found) >= 50:
            break
    return list(found.values())


def find_mentions(conn, body: str) -> list:
    return [row for row, _ in find_mention_spans(conn, body)]


GROUP_MENTIONS = {"all": ("user", "agent", "system"), "agents": ("agent", "system"), "myagents": ("agent", "system"), "humans": ("user",),
                  "people": ("user",), "everyone": ("user", "agent", "system")}
GROUP_RE = re.compile(r"(?<![\w@/])@(" + "|".join(GROUP_MENTIONS) + r")(?![\w-])", re.I)


def group_mentions(body: str) -> set[str]:
    """Which channel-wide or author-owned group tags a message uses."""
    body = _mention_text(body)
    return {m.group(1).lower() for m in GROUP_RE.finditer(body)} if "@" in body else set()


def _record_mentions(conn, channel, message_id: int, body: str, sender_id: int, now: float | None = None) -> None:
    groups = sorted(group_mentions(body), key=lambda g: (g != "myagents", len(GROUP_MENTIONS[g]), g))
    kinds = {k for g in groups for k in GROUP_MENTIONS[g]}
    spans = find_mention_spans(conn, body)
    if not spans and not kinds:
        return
    sender_row = _principal_row(conn, sender_id)
    board_default = _board_ping_trust_default(conn)
    owner_cache: dict[int, sqlite3.Row | None] = {}
    is_dm = channel["kind"] == "dm"
    dm_humans = _dm_human_pair(conn, channel["id"]) if is_dm else set()
    # a personal mention first (it keeps the exact text), then the groups fill in everyone else
    for row, text in spans:
        if row["id"] == sender_id:
            continue
        if is_dm:
            # In a person-to-person DM, tagging one of your own active agents brings it into the DM.
            if (now is not None and dm_humans and sender_id in dm_humans
                    and row["identity_type"] != "user" and row["owner_id"] == sender_id
                    and not row["disabled"] and row["suspended_at"] is None
                    and not sender_row["disabled"] and sender_row["role"] in auth.owner_roles_for(row["role"])):
                added = conn.execute(
                    "INSERT OR IGNORE INTO dm_agents (channel_id, agent_id, added_by, added_at) VALUES (?, ?, ?, ?)",
                    (channel["id"], row["id"], sender_id, now),
                )
                if added.rowcount:
                    audit(conn, sender_id, "dm.add_agent", f"channel:{channel['id']}", {"principal_id": row["id"]}, now)
            if not (_is_channel_member(conn, channel["id"], row["id"]) or _is_dm_agent(conn, channel["id"], row["id"])
                    or _owns_a_member(conn, channel["id"], row["id"])):
                continue
        else:
            # only people who can read the channel get the mention: it must not reveal the channel to anyone else
            if not can_see(conn, _principal_obj(row), channel):
                continue
        if not _can_ping_agent(conn, sender_row, row, board_default, owner_cache):
            continue
        conn.execute("INSERT OR IGNORE INTO message_mentions (message_id, principal_id, mentioned_as) VALUES (?, ?, ?)",
                     (message_id, row["id"], text))
    if kinds and not is_dm:   # Group tags reach channel members; @myagents further restricts them to the author's agents.
        marks = ",".join("?" * len(kinds))
        for row in conn.execute(f"""SELECT p.* FROM principals p JOIN channel_members cm ON cm.principal_id = p.id
                                    WHERE cm.channel_id = ? AND p.disabled = 0 AND p.identity_type IN ({marks})""",
                                (channel["id"], *sorted(kinds))):
            group = next((g for g in groups if row["identity_type"] in GROUP_MENTIONS[g]
                          and (g != "myagents" or row["owner_id"] == sender_id)), None)
            if (group and row["id"] != sender_id and can_see(conn, _principal_obj(row), channel)
                    and _can_ping_agent(conn, sender_row, row, board_default, owner_cache)):
                conn.execute("INSERT OR IGNORE INTO message_mentions (message_id, principal_id, mentioned_as) VALUES (?, ?, ?)",
                             (message_id, row["id"], group))


def backfill_mentions(conn) -> int:
    """One-time pass after the matcher learned display names: record mentions in older messages."""
    if conn.execute("SELECT 1 FROM settings WHERE key = 'mentions_v2'").fetchone():
        return 0
    n = 0
    for m in conn.execute("SELECT id, channel_id, sender_id, body FROM messages WHERE imported = 0 AND body LIKE '%@%'").fetchall():
        ch = conn.execute("SELECT * FROM channels WHERE id = ?", (m["channel_id"],)).fetchone()
        before = conn.execute("SELECT COUNT(*) FROM message_mentions WHERE message_id = ?", (m["id"],)).fetchone()[0]
        _record_mentions(conn, ch, m["id"], m["body"], m["sender_id"])
        n += conn.execute("SELECT COUNT(*) FROM message_mentions WHERE message_id = ?", (m["id"],)).fetchone()[0] - before
    conn.execute("INSERT INTO settings (key, value) VALUES ('mentions_v2', 'done')")
    return n


MAX_REACTIONS_PER_MESSAGE = 20   # distinct emoji


def _attach_reactions(conn, messages: list[dict], viewer_id: int, viewer: Principal | None = None) -> None:
    """`reactions`: one entry per emoji, in the order first used, with count, who, and whether the viewer is one."""
    if not messages:
        return
    ids = [m["id"] for m in messages]
    vis = _visible_id_set(conn, viewer)
    found: dict[int, dict] = {}
    for mid, emoji, pid, name, ext, kind, disabled, suspended_at, joined_via in conn.execute(f"""
            SELECT r.message_id, r.emoji, p.id, p.display_name, p.external_id, p.identity_type,
                   p.disabled, p.suspended_at, p.joined_via
            FROM message_reactions r JOIN principals p ON p.id = r.principal_id
            WHERE r.message_id IN ({",".join("?" * len(ids))}) ORDER BY r.created_at, r.rowid""", ids):
        e = found.setdefault(mid, {}).setdefault(emoji, {"emoji": emoji, "count": 0, "me": False, "by": []})
        e["count"] += 1
        e["me"] = e["me"] or pid == viewer_id
        e["by"].append({"id": pid, "display_name": name, "external_id": ext, "identity_type": kind,
                        **_status_flags(disabled, suspended_at, joined_via, pid, vis)})
    for m in messages:
        m["reactions"] = list(found.get(m["id"], {}).values())


def _valid_emoji(emoji) -> str:
    """One emoji (or a short emoji sequence): no spaces, no letters or digits, at most 16 characters."""
    if not isinstance(emoji, str):
        raise bad_request("emoji must be a string")
    emoji = emoji.strip()
    if not 1 <= len(emoji) <= 16 or any(c.isspace() or (c.isascii() and c.isalnum()) for c in emoji):
        raise bad_request("react with an emoji character, like 👍 or ✅ (not a name like :thumbsup:)")
    return emoji


def react(conn, p: Principal, channel_id: int, message_id: int, emoji, on: bool, now: float) -> tuple[dict, bool]:
    """Add (on=True) or remove a reaction of yours. Idempotent; returns the message and whether anything changed."""
    emoji = _valid_emoji(emoji)
    channel = channel_for(conn, p, channel_id, "reactions:write")
    row = conn.execute("SELECT id FROM messages WHERE id = ? AND channel_id = ?", (message_id, channel_id)).fetchone()
    if row is None:
        raise not_found("no such message in this channel")
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    if on:
        exists = conn.execute("SELECT 1 FROM message_reactions WHERE message_id = ? AND principal_id = ? AND emoji = ?",
                              (message_id, p.id, emoji)).fetchone()
        if not exists:
            kinds = {r[0] for r in conn.execute("SELECT DISTINCT emoji FROM message_reactions WHERE message_id = ?", (message_id,))}
            if emoji not in kinds and len(kinds) >= MAX_REACTIONS_PER_MESSAGE:
                raise conflict("too_many_reactions", f"a message can have at most {MAX_REACTIONS_PER_MESSAGE} different emoji")
            conn.execute("INSERT INTO message_reactions (message_id, principal_id, emoji, created_at) VALUES (?, ?, ?, ?)",
                         (message_id, p.id, emoji, now))
        changed = not exists
    else:
        changed = conn.execute("DELETE FROM message_reactions WHERE message_id = ? AND principal_id = ? AND emoji = ?",
                               (message_id, p.id, emoji)).rowcount > 0
    if changed:   # followers see it through the edit cursor, like an edit (the body and edited_at stay as they are)
        rev = channel["edit_rev"] + 1
        conn.execute("UPDATE channels SET edit_rev = ? WHERE id = ?", (rev, channel_id))
        conn.execute("UPDATE messages SET edit_rev = ? WHERE id = ?", (rev, message_id))
    out = _message_json(conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone())
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    _attach_pins(conn, [out], p)
    return out, changed


def react_message(conn, p: Principal, message_id: int, emoji, on: bool, now: float) -> tuple[dict, bool]:
    """Add or remove your reaction by message id alone. Delegates to `react` and hides inaccessible messages as 404."""
    emoji = _valid_emoji(emoji)
    row = conn.execute("SELECT channel_id FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        raise not_found("no such message")
    try:
        return react(conn, p, row["channel_id"], message_id, emoji, on, now)
    except ApiError as e:
        if e.status == 404:
            raise not_found("no such message") from None
        raise


def set_progress(conn, p: Principal, channel_id: int, message_id: int, payload: Any, now: float) -> tuple[dict, bool]:
    """Create or update live progress attached to your own message (merging). Bumps edit_rev (not next_seq)."""
    channel = channel_for(conn, p, channel_id, "messages:write")
    msg = conn.execute("SELECT id, sender_id FROM messages WHERE id = ? AND channel_id = ?",
                       (message_id, channel_id)).fetchone()
    if msg is None:
        raise not_found("no such message in this channel")
    if msg["sender_id"] != p.id:
        raise forbidden("only the message author can update its progress")
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    state, fields = normalize_progress(payload, now=now)
    existing = conn.execute("SELECT * FROM message_progress WHERE message_id = ?", (message_id,)).fetchone()
    if existing is not None and (state in PROGRESS_TERMINAL_STATES or existing["state"] == "running"):
        # PUTs merge onto existing fields: an omitted field keeps its value (so a live log or note does not
        # vanish and reappear between updates, and terminal progress stays inspectable), and an explicit
        # null clears it. A bare {"state": "running"} is a heartbeat that only refreshes updated_at.
        # Restarting finished progress (terminal -> running) starts from the new fields only.
        prev = json.loads(existing["payload_json"]) if existing["payload_json"] else {}
        for k, v in payload.items():
            if k != "state" and v is None:
                prev.pop(k, None)
        prev.update(fields)
        fields = prev
    encoded = _trim_and_encode_progress(fields)
    started_at = existing["started_at"] if existing is not None else now
    completed_at = None if state == "running" else (existing["completed_at"] if existing is not None and existing["completed_at"] is not None and existing["state"] == state else now)
    changed = (existing is None or existing["state"] != state or existing["payload_json"] != encoded)
    if existing is None:
        conn.execute(
            """INSERT INTO message_progress (message_id, state, payload_json, started_at, updated_at, completed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (message_id, state, encoded, started_at, now, completed_at),
        )
    else:
        conn.execute(
            """UPDATE message_progress SET state = ?, payload_json = ?, updated_at = ?, completed_at = ?
               WHERE message_id = ?""",
            (state, encoded, now, completed_at, message_id),
        )
    # Bump edit_rev on every update (even heartbeat timestamp refreshes while running) so UI staleness resets.
    if changed or state == "running":
        _bump_edit_rev(conn, channel_id, [message_id])
        changed = True
    out = _message_json(conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone())
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    _attach_pins(conn, [out], p)
    return out, changed


def set_message_progress(conn, p: Principal, message_id: int, payload: Any, now: float) -> tuple[dict, bool]:
    row = conn.execute("SELECT channel_id FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        raise not_found("no such message")
    try:
        return set_progress(conn, p, row["channel_id"], message_id, payload, now)
    except ApiError as e:
        if e.status == 404:
            raise not_found("no such message") from None
        raise


def append_progress_log(conn, p: Principal, channel_id: int, message_id: int, payload: Any, now: float) -> tuple[dict, bool]:
    """Append one timestamped free-text line to a message's progress log (keeps the latest 20 entries)."""
    channel = channel_for(conn, p, channel_id, "messages:write")
    msg = conn.execute("SELECT id, sender_id FROM messages WHERE id = ? AND channel_id = ?",
                       (message_id, channel_id)).fetchone()
    if msg is None:
        raise not_found("no such message in this channel")
    if msg["sender_id"] != p.id:
        raise forbidden("only the message author can update its progress")
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    if not isinstance(payload, dict):
        raise bad_request("request body must be a JSON object")
    unknown = set(payload) - {"text", "label", "state"}
    if unknown:
        raise bad_request(f"unknown fields: {sorted(unknown)}")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > 240:
        raise bad_request("text must be a non-empty string of at most 240 characters")
    reject_control_chars(text)
    existing = conn.execute("SELECT * FROM message_progress WHERE message_id = ?", (message_id,)).fetchone()
    fields = json.loads(existing["payload_json"]) if existing is not None and existing["payload_json"] else {}
    state = payload.get("state", existing["state"] if existing is not None else "running")
    if not isinstance(state, str) or state not in PROGRESS_STATES:
        raise bad_request(f"state must be one of {list(PROGRESS_STATES)}")
    if "label" in payload and payload["label"] is not None:
        label = payload["label"]
        if not isinstance(label, str) or len(label.strip()) > 120:
            raise bad_request("label must be a string of at most 120 characters")
        reject_control_chars(label)
        if label.strip():
            fields["label"] = label.strip()
    log = list(fields.get("log") or [])
    log.append({"text": text.strip(), "at": now})
    log = log[-PROGRESS_MAX_LOG:]
    fields["log"] = log
    encoded = _trim_and_encode_progress(fields)
    started_at = existing["started_at"] if existing is not None else now
    completed_at = None if state == "running" else (existing["completed_at"] if existing is not None and existing["completed_at"] is not None and existing["state"] == state else now)
    if existing is None:
        conn.execute(
            """INSERT INTO message_progress (message_id, state, payload_json, started_at, updated_at, completed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (message_id, state, encoded, started_at, now, completed_at),
        )
    else:
        conn.execute(
            """UPDATE message_progress SET state = ?, payload_json = ?, updated_at = ?, completed_at = ?
               WHERE message_id = ?""",
            (state, encoded, now, completed_at, message_id),
        )
    _bump_edit_rev(conn, channel_id, [message_id])
    out = _message_json(conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone())
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    _attach_pins(conn, [out], p)
    return out, True


def append_message_progress_log(conn, p: Principal, message_id: int, payload: Any, now: float) -> tuple[dict, bool]:
    row = conn.execute("SELECT channel_id FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        raise not_found("no such message")
    try:
        return append_progress_log(conn, p, row["channel_id"], message_id, payload, now)
    except ApiError as e:
        if e.status == 404:
            raise not_found("no such message") from None
        raise


def clear_progress(conn, p: Principal, channel_id: int, message_id: int) -> tuple[dict, bool]:
    """Remove the progress widget from your own message. Idempotent."""
    channel = channel_for(conn, p, channel_id, "messages:write")
    msg = conn.execute("SELECT id, sender_id FROM messages WHERE id = ? AND channel_id = ?",
                       (message_id, channel_id)).fetchone()
    if msg is None:
        raise not_found("no such message in this channel")
    if msg["sender_id"] != p.id:
        raise forbidden("only the message author can clear its progress")
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    changed = conn.execute("DELETE FROM message_progress WHERE message_id = ?", (message_id,)).rowcount > 0
    if changed:
        _bump_edit_rev(conn, channel_id, [message_id])
    out = _message_json(conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone())
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    _attach_pins(conn, [out], p)
    return out, changed


def clear_message_progress(conn, p: Principal, message_id: int) -> tuple[dict, bool]:
    row = conn.execute("SELECT channel_id FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        raise not_found("no such message")
    try:
        return clear_progress(conn, p, row["channel_id"], message_id)
    except ApiError as e:
        if e.status == 404:
            raise not_found("no such message") from None
        raise


MAX_PINS_PER_CHANNEL = 50


def pin(conn, p: Principal, channel_id: int, message_id: int, on: bool, now: float) -> tuple[dict, bool]:
    """Pin (on=True) or unpin a message in its channel. People with channel write access. Idempotent;
    returns the message and whether anything changed."""
    if p.identity_type != "user":
        raise forbidden("only people can pin or unpin messages")
    channel = channel_for(conn, p, channel_id, "pins:write")
    if conn.execute("SELECT 1 FROM messages WHERE id = ? AND channel_id = ?", (message_id, channel_id)).fetchone() is None:
        raise not_found("no such message in this channel")
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    if on:
        exists = conn.execute("SELECT 1 FROM message_pins WHERE message_id = ?", (message_id,)).fetchone()
        if not exists:
            n = conn.execute("SELECT COUNT(*) FROM message_pins WHERE channel_id = ?", (channel_id,)).fetchone()[0]
            if n >= MAX_PINS_PER_CHANNEL:
                raise conflict("too_many_pins", f"a channel can have at most {MAX_PINS_PER_CHANNEL} pinned messages; unpin one first")
            conn.execute("INSERT INTO message_pins (message_id, channel_id, pinned_by, pinned_at) VALUES (?, ?, ?, ?)",
                         (message_id, channel_id, p.id, now))
        changed = not exists
    else:
        changed = conn.execute("DELETE FROM message_pins WHERE message_id = ?", (message_id,)).rowcount > 0
    if changed:   # followers see it through the edit cursor, like a reaction
        rev = channel["edit_rev"] + 1
        conn.execute("UPDATE channels SET edit_rev = ? WHERE id = ?", (rev, channel_id))
        conn.execute("UPDATE messages SET edit_rev = ? WHERE id = ?", (rev, message_id))
    out = _message_json(conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone())
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    _attach_pins(conn, [out], p)
    return out, changed


def list_pins(conn, p: Principal, channel_id: int) -> dict:
    """The channel's pinned messages, most recently pinned first."""
    channel_for(conn, p, channel_id)
    rows = conn.execute(MESSAGE_SELECT + " JOIN message_pins mp ON mp.message_id = m.id WHERE mp.channel_id = ?"
                        " ORDER BY mp.pinned_at DESC, m.id DESC", (channel_id,)).fetchall()
    messages = [_message_json(r) for r in rows]
    _attach_mentions(conn, messages, p)
    _attach_reactions(conn, messages, p.id, p)
    _attach_pins(conn, messages, p)
    return {"pins": messages, "max": MAX_PINS_PER_CHANNEL}


def backfill_mentioned_as(conn) -> int:
    """One-time: work out the text older mentions were written with (current names, former names, handle, groups)."""
    if conn.execute("SELECT 1 FROM settings WHERE key = 'mentions_v3'").fetchone():
        return 0
    n = 0
    rows = conn.execute("""SELECT mm.message_id, mm.principal_id, m.body, p.identity_type FROM message_mentions mm
                           JOIN messages m ON m.id = mm.message_id JOIN principals p ON p.id = mm.principal_id
                           WHERE mm.mentioned_as IS NULL""").fetchall()
    spans: dict[int, dict] = {}
    for mid, pid, body, kind in rows:
        if mid not in spans:
            spans[mid] = {r["id"]: text for r, text in find_mention_spans(conn, body)}
        text = spans[mid].get(pid) or next((g for g in sorted(group_mentions(body)) if kind in GROUP_MENTIONS[g]), None)
        if text:
            conn.execute("UPDATE message_mentions SET mentioned_as = ? WHERE message_id = ? AND principal_id = ?", (text, mid, pid))
            n += 1
    conn.execute("INSERT INTO settings (key, value) VALUES ('mentions_v3', 'done')")
    return n


def _attach_mentions(conn, messages: list[dict], viewer: Principal | None = None) -> None:
    if not messages:
        return
    ids = [m["id"] for m in messages]
    vis = _visible_id_set(conn, viewer)
    found: dict[int, list] = {}
    for r in conn.execute(f"""SELECT mm.message_id, p.id, p.external_id, p.display_name, p.identity_type, p.hf_username,
                                     mm.mentioned_as, p.disabled, p.suspended_at, p.joined_via
                              FROM message_mentions mm JOIN principals p ON p.id = mm.principal_id
                              WHERE mm.message_id IN ({",".join("?" * len(ids))})""", ids):
        found.setdefault(r[0], []).append({"id": r[1], "external_id": r[2], "display_name": r[3], "identity_type": r[4],
                                           "hf_username": r[5], "as": r[6],
                                           **_status_flags(r[7], r[8], r[9], r[1], vis)})
    for m in messages:
        m["mentions"] = found.get(m["id"], [])


# --------------------------------------------------------- read state and activity


def _reads_baseline(conn, p: Principal) -> float:
    """Messages older than this never count as unread for p (read tracking start, or when p joined)."""
    since = conn.execute("SELECT value FROM settings WHERE key = 'reads_since'").fetchone()
    joined = conn.execute("SELECT created_at FROM principals WHERE id = ?", (p.id,)).fetchone()[0]
    return max(float(since[0]) if since else 0.0, joined)


PARTICIPATED_THREADS = """(SELECT id FROM messages WHERE sender_id = :me AND thread_id IS NULL
                          UNION SELECT thread_id FROM messages WHERE sender_id = :me AND thread_id IS NOT NULL)"""
OVERRIDDEN_THREADS = "(SELECT thread_id FROM thread_subscriptions WHERE principal_id = :me)"
MY_THREADS = f"(SELECT * FROM {PARTICIPATED_THREADS} EXCEPT SELECT * FROM {OVERRIDDEN_THREADS})"
FOLLOWED_REPLY = f"""(m.thread_id IN {MY_THREADS} OR m.thread_id IN (
    SELECT thread_id FROM thread_subscriptions WHERE principal_id = :me AND subscribed = 1 AND m.seq > after_seq))"""


def _dm_notification(dm: str, trust: str = "1") -> str:
    return f"({dm} = 1 AND {trust} AND (m.thread_id IS NULL OR m.thread_id NOT IN {OVERRIDDEN_THREADS}))"


def _for_me(dm: str, trust: str = "1") -> str:
    return f"({_dm_notification(dm, trust)} OR mm.principal_id IS NOT NULL OR ({FOLLOWED_REPLY} AND {trust}))"


def _attach_thread_subscriptions(conn, messages: list[dict], p: Principal) -> None:
    roots = [m["id"] for m in messages if m["thread_id"] is None]
    if not roots:
        return
    marks = ",".join(str(int(i)) for i in roots)
    states = {}
    for tid, explicit, after, automatic, pinned in conn.execute(f"""
            SELECT m.id, s.subscribed, s.after_seq,
                   (m.id IN {PARTICIPATED_THREADS} OR (c.kind = 'dm' AND cm.principal_id IS NOT NULL)),
                   tp.thread_id IS NOT NULL
            FROM messages m JOIN channels c ON c.id = m.channel_id
            LEFT JOIN channel_members cm ON cm.channel_id = c.id AND cm.principal_id = :me
            LEFT JOIN thread_subscriptions s ON s.thread_id = m.id AND s.principal_id = :me
            LEFT JOIN personal_thread_pins tp ON tp.thread_id = m.id AND tp.principal_id = :me
            WHERE m.id IN ({marks})""", {"me": p.id}):
        states[tid] = {"thread_id": tid, "subscribed": bool(automatic if explicit is None else explicit),
                       "mode": "auto" if explicit is None else "subscribed" if explicit else "unsubscribed",
                       "after_seq": after or 0, "pinned": bool(pinned)}
    for m in messages:
        if m["id"] in states:
            m["subscription"] = states[m["id"]]


def thread_subscription(conn, p: Principal, channel_id: int, thread_id: int) -> dict:
    channel_for(conn, p, channel_id)
    root = conn.execute("SELECT id, thread_id, channel_id FROM messages WHERE id = ? AND channel_id = ? AND thread_id IS NULL",
                        (thread_id, channel_id)).fetchone()
    if root is None:
        raise not_found("no such thread in this channel")
    messages = [dict(root)]
    _attach_thread_subscriptions(conn, messages, p)
    return messages[0]["subscription"] | {"for_me_unread": _threads_for_me(conn, p, [thread_id], messages).get(thread_id, 0)}


def thread_subscriptions(conn, p: Principal, channel_id: int, root_ids: list[int]) -> dict:
    """One bounded refresh for the posts a browser is displaying, including their reply badges."""
    channel_for(conn, p, channel_id)
    if not 1 <= len(root_ids) <= 200 or any(type(i) is not int or not 0 < i < 2**63 for i in root_ids):
        raise bad_request("roots must contain between 1 and 200 positive message ids")
    marks = ",".join(str(i) for i in dict.fromkeys(root_ids))
    messages = [dict(r) for r in conn.execute(
        f"SELECT id, channel_id, thread_id FROM messages WHERE channel_id = ? AND thread_id IS NULL AND id IN ({marks})",
        (channel_id,))]
    _attach_thread_subscriptions(conn, messages, p)
    counts = _threads_for_me(conn, p, [m["id"] for m in messages], messages)
    return {"subscriptions": [m["subscription"] | {"for_me_unread": counts.get(m["id"], 0)} for m in messages]}


def set_thread_subscription(conn, p: Principal, channel_id: int, thread_id: int, payload, now: float) -> dict:
    current = thread_subscription(conn, p, channel_id, thread_id)
    if not isinstance(payload, dict) or set(payload) != {"subscribed"} or not isinstance(payload["subscribed"], bool):
        raise bad_request('request body must be {"subscribed": true|false}')
    subscribed = payload["subscribed"]
    if current["mode"] == ("subscribed" if subscribed else "unsubscribed"):
        return current                    # a retry must not move the starting position
    ch = channel_for(conn, p, channel_id)
    after = 0 if current["mode"] == "auto" and current["subscribed"] and subscribed else ch["next_seq"] - 1
    conn.execute("""INSERT INTO thread_subscriptions (principal_id, thread_id, subscribed, after_seq, updated_at)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT (principal_id, thread_id) DO UPDATE
                    SET subscribed = excluded.subscribed, after_seq = excluded.after_seq, updated_at = excluded.updated_at""",
                 (p.id, thread_id, int(subscribed), after, now))
    return thread_subscription(conn, p, channel_id, thread_id)


def set_thread_pin(conn, p: Principal, channel_id: int, thread_id: int, on: bool, now: float) -> dict:
    """Personal navigation only: does not join, subscribe, post, or move a read position."""
    if any(type(i) is not int or not 0 < i < 2**63 for i in (channel_id, thread_id)):
        raise bad_request("channel and thread ids must be positive message-board ids")
    thread_subscription(conn, p, channel_id, thread_id)  # readable root, not a reply or an ID in another channel
    if on:
        conn.execute("INSERT OR IGNORE INTO personal_thread_pins (principal_id, thread_id, pinned_at) VALUES (?, ?, ?)",
                     (p.id, thread_id, now))
    else:
        conn.execute("DELETE FROM personal_thread_pins WHERE principal_id = ? AND thread_id = ?", (p.id, thread_id))
    return thread_subscription(conn, p, channel_id, thread_id)


def pinned_threads(conn, p: Principal, limit: int, before: int | None = None, summary: bool = False) -> dict:
    # Roots, access, badges and channel labels must describe one read snapshot, including during deletion.
    conn.execute("BEGIN")
    try:
        return _pinned_threads(conn, p, limit, before, summary)
    finally:
        conn.execute("ROLLBACK")


def _pinned_threads(conn, p: Principal, limit: int, before: int | None, summary: bool) -> dict:
    """Readable pinned roots, in stable ID pages. Display order is chosen by the browser."""
    visible = visible_channel_ids(conn, p)
    where, args = ["tp.principal_id = ?"], [p.id]
    if visible is not None:
        if not visible:
            return {"count": 0, "unread": 0} if summary else {"messages": [], "next_cursor": None, "has_more": False}
        where.append(f"m.channel_id IN ({','.join('?' * len(visible))})")
        args.extend(visible)
    if summary:
        count = conn.execute("SELECT COUNT(*) FROM messages m JOIN personal_thread_pins tp ON tp.thread_id = m.id WHERE "
                             + " AND ".join(where), args).fetchone()[0]
        scope = "" if visible is None else f" AND m.channel_id IN ({','.join('?' * len(visible))})"
        unread = conn.execute("""SELECT COUNT(*) FROM messages m
            JOIN personal_thread_pins tp ON tp.thread_id = m.thread_id AND tp.principal_id = ?
            LEFT JOIN thread_reads tr ON tr.principal_id = ? AND tr.thread_id = m.thread_id
            LEFT JOIN channel_reads cr ON cr.principal_id = ? AND cr.channel_id = m.channel_id
            WHERE m.sender_id != ? AND m.imported = 0 AND m.created_at > ?
              AND m.seq > max(COALESCE(tr.last_read_seq, 0), COALESCE(cr.thread_floor, 0))""" + scope,
            (p.id, p.id, p.id, p.id, _reads_baseline(conn, p), *(visible or []))).fetchone()[0]
        return {"count": count, "unread": unread}
    if before is not None:
        where.append("m.id < ?")
        args.append(before)
    rows = conn.execute(MESSAGE_SELECT + " JOIN personal_thread_pins tp ON tp.thread_id = m.id WHERE "
                        + " AND ".join(where) + " ORDER BY m.id DESC LIMIT ?", (*args, limit + 1)).fetchall()
    messages, size = [], 0
    for row in rows[:limit]:
        size += len(row["body"].encode()) + 256
        if messages and size > LIMITS.max_page_bytes:
            break
        messages.append(_message_json(row))
    _attach_thread_summaries(conn, messages, p)
    _attach_mentions(conn, messages, p)
    _attach_reactions(conn, messages, p.id, p)
    _attach_pins(conn, messages, p)
    if messages:
        ids = [m["id"] for m in messages]
        marks = ','.join('?' * len(ids))
        unread = dict(conn.execute(f"""SELECT m.thread_id, COUNT(*) FROM messages m
            LEFT JOIN thread_reads tr ON tr.principal_id = ? AND tr.thread_id = m.thread_id
            LEFT JOIN channel_reads cr ON cr.principal_id = ? AND cr.channel_id = m.channel_id
            WHERE m.thread_id IN ({marks}) AND m.sender_id != ? AND m.imported = 0
              AND m.seq > max(COALESCE(tr.last_read_seq, 0), COALESCE(cr.thread_floor, 0))
              AND m.created_at > ? GROUP BY m.thread_id""", (p.id, p.id, *ids, p.id, _reads_baseline(conn, p))))
        reply_cursors = dict(conn.execute(f"SELECT thread_id, MAX(seq) FROM messages WHERE thread_id IN ({marks}) GROUP BY thread_id", ids))
        channels = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, name, kind FROM channels WHERE id IN ({','.join('?' * len(messages))})",
            [m["channel_id"] for m in messages])}
        for m in messages:
            m["channel"] = channels[m["channel_id"]]
            m["pinned_unread"] = unread.get(m["id"], 0)
            m["pinned_reply_cursor"] = reply_cursors.get(m["id"], m["seq"])
    return {"messages": messages, "next_cursor": messages[-1]["id"] if messages else None,
            "has_more": len(messages) < len(rows)}


def _thread_unread(floor: str) -> str:
    return f"m.seq > max(COALESCE(tr.last_read_seq, 0), {floor})"


FOR_ME = _for_me(":dm")
# thread replies are read when their thread is opened; top-level messages when the channel is
THREAD_UNREAD = _thread_unread(":floor")


def unread_counts(conn, p: Principal, channel) -> dict:
    """unread: new top-level messages; for_me: mentions, replies in my threads, and DMs to me. A thread
    reply stays "for me" until I open its thread, even after I have looked at the channel."""
    row = conn.execute("SELECT last_read_seq, thread_floor FROM channel_reads WHERE principal_id = ? AND channel_id = ?",
                       (p.id, channel["id"])).fetchone()
    return _unread_counts(conn, p, channel, row, _reads_baseline(conn, p),
                          channel["kind"] == "dm" and _is_channel_member(conn, channel["id"], p.id))


def _unread_counts(conn, p: Principal, channel, row, baseline: float, dm: bool) -> dict:
    """Count one channel using its read position, baseline and DM membership."""
    trust_sql, trust_params = _agent_trust_clause(conn, p, "m.sender_id")
    for_me = _for_me(":dm", trust_sql)
    params = {"me": p.id, "c": channel["id"], "lr": row["last_read_seq"] if row else 0,
              "floor": row["thread_floor"] if row else 0,
              "has_row": 1 if row else 0, "baseline": baseline, "dm": int(dm), **trust_params}
    r = conn.execute(f"""
        SELECT COALESCE(SUM(CASE WHEN m.thread_id IS NULL AND m.seq > :lr THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN {for_me} AND ((m.thread_id IS NULL AND m.seq > :lr)
                                                OR (m.thread_id IS NOT NULL AND {THREAD_UNREAD})) THEN 1 ELSE 0 END), 0),
               COUNT(DISTINCT CASE WHEN m.thread_id IS NOT NULL AND {for_me} AND {THREAD_UNREAD} THEN m.thread_id END)
        FROM messages m LEFT JOIN message_mentions mm ON mm.message_id = m.id AND mm.principal_id = :me
        LEFT JOIN thread_reads tr ON tr.principal_id = :me AND tr.thread_id = m.thread_id
        WHERE m.imported = 0 AND m.channel_id = :c AND m.sender_id != :me AND (m.seq > :lr OR (m.thread_id IS NOT NULL AND m.seq > :floor))
          AND (:has_row = 1 OR m.created_at > :baseline)""", params).fetchone()
    return {"last_read": params["lr"], "unread": r[0], "for_me": r[1], "threads_for_me": r[2]}


def _channel_unread_counts(conn, p: Principal, channels: list) -> dict[int, dict]:
    """Count all listed channels in one query, sharing read state and thread membership."""
    ids = ",".join(str(int(c["id"])) for c in channels)
    trust_sql, trust_params = _agent_trust_clause(conn, p, "m.sender_id")
    for_me, thread_unread = _for_me("s.dm", trust_sql), _thread_unread("s.floor")
    rows = conn.execute(f"""
        WITH state AS (
            SELECT c.id AS channel_id, COALESCE(cr.last_read_seq, 0) AS lr,
                   COALESCE(cr.thread_floor, 0) AS floor, cr.principal_id IS NOT NULL AS has_row,
                   (c.kind = 'dm' AND cm.principal_id IS NOT NULL) AS dm
            FROM channels c
            LEFT JOIN channel_reads cr ON cr.principal_id = :me AND cr.channel_id = c.id
            LEFT JOIN channel_members cm ON cm.principal_id = :me AND cm.channel_id = c.id
            WHERE c.id IN ({ids})
        )
        SELECT s.channel_id, s.lr,
               COALESCE(SUM(CASE WHEN m.thread_id IS NULL AND m.seq > s.lr THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN {for_me} AND ((m.thread_id IS NULL AND m.seq > s.lr)
                                                 OR (m.thread_id IS NOT NULL AND {thread_unread})) THEN 1 ELSE 0 END), 0),
               COUNT(DISTINCT CASE WHEN m.thread_id IS NOT NULL AND {for_me} AND {thread_unread} THEN m.thread_id END)
        FROM state s
        LEFT JOIN messages m ON m.channel_id = s.channel_id AND m.imported = 0 AND m.sender_id != :me
             AND (m.seq > s.lr OR (m.thread_id IS NOT NULL AND m.seq > s.floor))
             AND (s.has_row = 1 OR m.created_at > :baseline)
        LEFT JOIN message_mentions mm ON mm.message_id = m.id AND mm.principal_id = :me
        LEFT JOIN thread_reads tr ON tr.principal_id = :me AND tr.thread_id = m.thread_id
        GROUP BY s.channel_id""", {"me": p.id, "baseline": _reads_baseline(conn, p), **trust_params})
    return {r[0]: {"last_read": r[1], "unread": r[2], "for_me": r[3], "threads_for_me": r[4]} for r in rows}


def mark_thread_read(conn, p: Principal, channel_id: int, thread_id: int, seq, now: float) -> dict:
    """Mark a thread read up to `seq` (its newest reply you have seen). Returns the channel's counts."""
    ch = channel_for(conn, p, channel_id)
    root = conn.execute("SELECT id FROM messages WHERE id = ? AND channel_id = ? AND thread_id IS NULL",
                        (thread_id, channel_id)).fetchone()
    if root is None:
        raise not_found("no such thread in this channel")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise bad_request("seq must be a message sequence number")
    seq = min(seq, ch["next_seq"] - 1)
    conn.execute("""INSERT INTO thread_reads (principal_id, thread_id, last_read_seq, updated_at) VALUES (?, ?, ?, ?)
                    ON CONFLICT (principal_id, thread_id) DO UPDATE
                    SET last_read_seq = max(last_read_seq, excluded.last_read_seq), updated_at = excluded.updated_at""",
                 (p.id, thread_id, seq, now))
    return unread_counts(conn, p, ch)


def mark_read(conn, p: Principal, channel_id: int, seq, now: float) -> dict:
    ch = channel_for(conn, p, channel_id)
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        raise bad_request("seq must be a message sequence number")
    seq = min(seq, ch["next_seq"] - 1)
    conn.execute("""INSERT INTO channel_reads (principal_id, channel_id, last_read_seq, updated_at) VALUES (?, ?, ?, ?)
                    ON CONFLICT (principal_id, channel_id) DO UPDATE
                    SET last_read_seq = max(last_read_seq, excluded.last_read_seq), updated_at = excluded.updated_at""",
                 (p.id, channel_id, seq, now))
    return unread_counts(conn, p, ch)


def mark_all_read(conn, p: Principal, now: float) -> dict:
    """Mark every channel and DM you can read as read, thread replies included (the thread floor moves
    up too), as of now. Returns how many channels it touched."""
    ids = visible_channel_ids(conn, p)
    rows = conn.execute("SELECT id, next_seq FROM channels" + ("" if ids is None else
                        f" WHERE id IN ({','.join(str(int(i)) for i in ids) or 'NULL'})")).fetchall()
    conn.executemany("""INSERT INTO channel_reads (principal_id, channel_id, last_read_seq, thread_floor, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT (principal_id, channel_id) DO UPDATE
                        SET last_read_seq = max(last_read_seq, excluded.last_read_seq),
                            thread_floor = max(thread_floor, excluded.thread_floor), updated_at = excluded.updated_at""",
                     [(p.id, r["id"], r["next_seq"] - 1, r["next_seq"] - 1, now) for r in rows])
    return {"channels": len(rows)}


def activity(conn, p: Principal, limit: int = 50, after: int | None = None, follow: list[int] | None = None,
             reactions: bool = False, unread: bool = False) -> dict:
    """Messages for me: mentions, replies in threads I am in, DMs to me, and (with `follow`) every
    message in those channels. My own messages never count.

    Without `after`: the newest `limit`, newest first (what the Activity view shows).
    With `after`: messages with id > after, oldest first, for an agent that resumes from a saved
    cursor. Message ids grow with every post across the whole board, so `next_cursor` is one number.
    An exhausted page advances past unrelated messages too; a partial page stops at its last result.
    With `unread` (and no `after`): only the ones I have not read yet, newest first, however far back they
    are (walked in pages, at most ACTIVITY_UNREAD_SCAN messages), so the newest `limit` read ones never hide one.
    """
    limit = max(1, min(int(limit), 200))
    follow = list(dict.fromkeys(follow or []))
    for cid in follow:
        channel_for(conn, p, cid)                    # 404 for channels the caller cannot read
    ids = visible_channel_ids(conn, p)
    # "+m.channel_id" keeps SQLite off the channel index: walking messages by id and stopping at `limit`
    # is ~60x cheaper than collecting every message of every visible channel and sorting them (the
    # plan it picked otherwise, ~65 ms per call once one channel held 14k messages).
    scope = "" if ids is None else (f" AND +m.channel_id IN ({','.join(str(int(i)) for i in ids)})" if ids else " AND 0")
    followed = f" OR +m.channel_id IN ({','.join(str(int(i)) for i in follow)})" if follow else ""
    order = "DESC" if after is None else "ASC"
    # Capture the boundary before reading: a later post must remain available to the next poll.
    through = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    trust_sql, trust_params = _agent_trust_clause(conn, p, "m.sender_id")
    dm_cond = _dm_notification(
        "(m.channel_id IN (SELECT c.id FROM channels c JOIN channel_members cm ON cm.channel_id = c.id WHERE c.kind = 'dm' AND cm.principal_id = :me))",
        trust_sql,
    )

    def fetch(n: int, upto: int) -> list:
        return conn.execute(MESSAGE_SELECT + f"""
            WHERE m.imported = 0 AND m.sender_id != :me AND m.id > :after AND m.id <= :through{scope} AND (
                m.id IN (SELECT message_id FROM message_mentions WHERE principal_id = :me)
                OR ({FOLLOWED_REPLY} AND {trust_sql})
                OR {dm_cond}{followed})
            ORDER BY m.id {order} LIMIT :limit""", {"me": p.id, "limit": n, "after": after or 0,
                                                   "through": upto, **trust_params}).fetchall()

    if unread and after is None:
        messages, upto, scanned, has_more = [], through, 0, False
        while True:
            rows = fetch(200, upto)
            page = [_message_json(r) for r in rows]
            _attach_mentions(conn, page, p)
            _annotate_activity(conn, p, page, suggest=False)
            messages += [m for m in page if m["unread"]]
            scanned += len(rows)
            if len(messages) > limit:
                has_more, messages = True, messages[:limit]
                break
            if len(rows) < 200 or scanned >= ACTIVITY_UNREAD_SCAN:
                has_more = len(rows) == 200   # stopped at the cap with older notifications left unchecked
                break
            upto = page[-1]["id"] - 1
        _attach_suggested_responder(conn, p, messages)   # once, for the kept items only
        _attach_reactions(conn, messages, p.id, p)
        _attach_pins(conn, messages, p)
        return {"messages": messages, "next_cursor": through, "has_more": has_more}

    rows = fetch(limit + 1, through)
    has_more = len(rows) > limit
    messages = [_message_json(r) for r in rows[:limit]]
    _attach_mentions(conn, messages, p)
    _attach_reactions(conn, messages, p.id, p)
    _attach_pins(conn, messages, p)
    _annotate_activity(conn, p, messages)
    if after is None:
        cursor = through   # "everything up to now"
    elif has_more:
        cursor = messages[-1]["id"]
    else:
        cursor = max(after, through)   # exhausted this range, including messages not for this caller
    out = {"messages": messages, "next_cursor": cursor, "has_more": has_more}
    if reactions and after is None:
        out["reactions"] = _reactions_to_me(conn, p, scope, limit)
    return out


ACTIVITY_UNREAD_SCAN = 20000   # notifications an unread-only read walks back through, at most


def _annotate_activity(conn, p: Principal, messages: list[dict], suggest: bool = True) -> None:
    """Add `channel`, `reason` (why it is for me), `unread` and (with `suggest`) `suggested_responder`."""
    my_threads = {r[0] for r in conn.execute(MY_THREADS.strip()[1:-1], {"me": p.id})} if messages else set()
    subscriptions = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT thread_id, subscribed, after_seq FROM thread_subscriptions WHERE principal_id = ?", (p.id,))} if messages else {}
    reads = dict(conn.execute("SELECT channel_id, last_read_seq FROM channel_reads WHERE principal_id = ?", (p.id,)).fetchall())
    floors = dict(conn.execute("SELECT channel_id, thread_floor FROM channel_reads WHERE principal_id = ?", (p.id,)).fetchall())
    thread_reads = dict(conn.execute("SELECT thread_id, last_read_seq FROM thread_reads WHERE principal_id = ?", (p.id,)).fetchall())
    baseline = _reads_baseline(conn, p)
    p_row = None if p.is_human or not messages else _principal_row(conn, p.id)
    board_default = _board_ping_trust_default(conn) if p_row is not None else "everyone"
    owner_cache: dict[int, sqlite3.Row | None] = {}
    sender_trust: dict[int, bool] = {}
    channels = {}
    for m in messages:
        cid = m["channel_id"]
        if cid not in channels:
            channels[cid] = _channel_json(conn, conn.execute("SELECT * FROM channels WHERE id = ?", (cid,)).fetchone())
        m["channel"] = {k: channels[cid][k] for k in ("id", "name", "kind")} | (
            {"members": channels[cid]["members"]} if channels[cid]["kind"] == "dm" else {})
        if p_row is None:
            trusted = True
        else:
            sid = m["sender"]["id"]
            if sid not in sender_trust:
                sender_trust[sid] = _can_ping_agent(conn, _principal_row(conn, sid), p_row, board_default, owner_cache)
            trusted = sender_trust[sid]
        sub = subscriptions.get(m["thread_id"])
        followed_reply = trusted and (m["thread_id"] in my_threads or bool(sub and sub[0] and m["seq"] > sub[1]))
        mentioned = any(x["id"] == p.id for x in m["mentions"])
        direct = trusted and (channels[cid]["kind"] == "dm" and any(x and x["id"] == p.id for x in channels[cid]["members"])
                              and (sub is None or followed_reply or mentioned))
        m["reason"] = "dm" if direct else "mention" if mentioned else "reply" if followed_reply else "channel"
        if m["thread_id"]:
            tr = thread_reads.get(m["thread_id"])
            m["unread"] = m["seq"] > max(tr or 0, floors.get(cid, 0)) and (cid in reads or m["created_at"] > baseline)
        else:
            m["unread"] = m["seq"] > reads.get(cid, 0) and (cid in reads or m["created_at"] > baseline)
    if suggest:
        _attach_suggested_responder(conn, p, messages)


# Agent `a` (owner `o`) can answer in channel `c`: it can sign in (authenticate, _owner_allows_role) and post
# there (can_post). Kept in SQL so the fallback can walk a thread's index and stop at the first match.
_OWNER_ROLE_OK = "CASE a.role " + " ".join(
    f"WHEN '{role}' THEN o.role IN ({', '.join(repr(r) for r in auth.owner_roles_for(role))})" for role in auth.ROLES
) + " ELSE 0 END"
RESPONDER = f"""(a.identity_type != 'user' AND a.disabled = 0 AND a.suspended_at IS NULL
    AND (a.owner_id IS NULL OR (o.disabled = 0 AND {_OWNER_ROLE_OK}))
    AND a.role NOT IN ('viewer', 'reader') AND c.archived = 0
    AND (c.posting_mode = 'normal' OR (c.posting_mode = 'admin_only' AND a.role = 'admin')
         OR (c.posting_mode = 'agent_only' AND a.identity_type = 'agent'))
    AND ((c.kind != 'dm' AND (a.role = 'admin' OR (c.kind = 'public' AND a.role = 'member')))
         OR EXISTS (SELECT 1 FROM channel_members cm WHERE cm.channel_id = c.id AND cm.principal_id = a.id)
         OR EXISTS (SELECT 1 FROM dm_agents da
                    JOIN channel_members cm ON cm.channel_id = da.channel_id AND cm.principal_id = a.owner_id
                    JOIN principals cm_o ON cm_o.id = cm.principal_id
                    WHERE da.channel_id = c.id AND da.agent_id = a.id AND cm_o.identity_type = 'user'
                      AND NOT EXISTS (SELECT 1 FROM channel_members cm2 JOIN principals p2 ON p2.id = cm2.principal_id
                                      WHERE cm2.channel_id = da.channel_id AND p2.identity_type != 'user'))))"""


def _attach_suggested_responder(conn, p: Principal, messages: list[dict]) -> None:
    """`suggested_responder` on an agent's activity: true when this agent is the one expected to answer a
    person's reply in a channel thread. Advisory only; delivery and `reason` do not depend on it. In order:
    1. A reply that @mentions anyone this agent may look up is addressed: the agents it names are suggested
       (several names, several agents), and nobody else, even if the one named cannot answer. Without names,
       group tags (@agents, @all, ...) suggest every agent they reached.
    2. A reply to an earlier agent reply (not to the root) suggests that reply's author, if it can answer.
    3. Otherwise the last agent that posted in the thread before it and can answer (RESPONDER).
    Each step is a bounded batched query: no thread history is read beyond the nearest such agent."""
    if p.is_human:
        return
    for m in messages:
        m["suggested_responder"] = False
    asks = [m for m in messages if m["thread_id"] is not None and m["sender"]["identity_type"] == "user"
            and m["reason"] != "dm"]
    if not asks:
        return
    cids = ",".join(str(int(c)) for c in {m["channel_id"] for m in asks})
    able = {r[0] for r in conn.execute(f"""SELECT c.id FROM channels c JOIN principals a ON a.id = ?
                                           LEFT JOIN principals o ON o.id = a.owner_id
                                           WHERE c.id IN ({cids}) AND {RESPONDER}""", (p.id,))}
    p_row = _principal_row(conn, p.id)
    board_default = _board_ping_trust_default(conn)
    owner_cache: dict[int, sqlite3.Row | None] = {}
    sender_trust: dict[int, bool] = {}
    trusted_asks = []
    for m in asks:
        if m["channel_id"] not in able:
            continue
        sid = m["sender"]["id"]
        if sid not in sender_trust:
            sender_trust[sid] = _can_ping_agent(conn, _principal_row(conn, sid), p_row, board_default, owner_cache)
        if sender_trust[sid]:
            trusted_asks.append(m)
    asks = trusted_asks     # an agent that cannot answer or does not trust the sender is never suggested
    if not asks:
        return
    ids = ",".join(str(int(m["id"])) for m in asks)
    named: dict[int, set[int]] = {}                  # message -> who it @mentions by name
    tagged: dict[int, set[int]] = {}                 # message -> who its group tags reached
    for mid, pid, as_ in conn.execute(f"SELECT message_id, principal_id, mentioned_as FROM message_mentions "
                                      f"WHERE message_id IN ({ids})"):
        (tagged if as_ in GROUP_MENTIONS else named).setdefault(mid, set()).add(pid)
    candidates = None
    open_asks = []
    for m in asks:
        if m["id"] in named:
            m["suggested_responder"] = p.id in named[m["id"]]
            continue
        if "@" in m["body"]:
            # A name the board knows but did not record (a disabled or suspended agent) still addresses the
            # reply, before any group tag. Only names this agent may look up count, so a hidden identity
            # behaves exactly like an unknown name.
            if candidates is None:
                visible = _visible_id_set(conn, p)
                candidates = [c for c in _mention_candidates(conn, active_only=False)
                              if visible is None or c[1]["id"] in visible]
            if find_mention_spans(conn, m["body"], candidates):
                continue
        if group_mentions(m["body"]):
            m["suggested_responder"] = p.id in tagged.get(m["id"], ())
        else:
            open_asks.append(m)
    if not open_asks:
        return
    targets = {m["reply_to"] for m in open_asks if m["reply_to"] not in (None, m["thread_id"])}
    replied = dict(conn.execute(f"""SELECT m.id, m.sender_id FROM messages m JOIN channels c ON c.id = m.channel_id
                                    JOIN principals a ON a.id = m.sender_id LEFT JOIN principals o ON o.id = a.owner_id
                                    WHERE m.id IN ({",".join(str(int(t)) for t in targets)})
                                      AND m.thread_id IS NOT NULL AND {RESPONDER}""").fetchall()) if targets else {}
    last = [m for m in open_asks if m["reply_to"] not in replied]
    for m in open_asks:
        if m["reply_to"] in replied:
            m["suggested_responder"] = replied[m["reply_to"]] == p.id
    if not last:
        return
    # The nearest earlier reply by an agent that can answer and trusts this sender, walking the thread index
    # back from each ask; the root's author only when no reply qualifies.
    poster = """SELECT m.sender_id FROM messages m JOIN channels c ON c.id = m.channel_id
                JOIN principals a ON a.id = m.sender_id LEFT JOIN principals o ON o.id = a.owner_id"""
    trust_responder = """(a.owner_id IS NULL OR a.owner_id = asks.sender_id OR a.listen_to_everyone = 1
        OR COALESCE(o.ping_trust_mode, ?) = 'everyone'
        OR EXISTS (SELECT 1 FROM trusted_users _tu WHERE _tu.owner_id = a.owner_id AND _tu.trusted_id = asks.sender_id))"""
    rows = conn.execute(f"""WITH asks(id, thread, seq, sender_id) AS (VALUES {",".join("(?, ?, ?, ?)" for _ in last)})
        SELECT asks.id, COALESCE(
            ({poster} WHERE m.thread_id = asks.thread AND m.seq < asks.seq AND {RESPONDER} AND {trust_responder} ORDER BY m.seq DESC LIMIT 1),
            ({poster} WHERE m.id = asks.thread AND {RESPONDER} AND {trust_responder}))
        FROM asks""", [v for m in last for v in (m["id"], m["thread_id"], m["seq"], m["sender"]["id"])] + [board_default, board_default])
    chosen = dict(rows.fetchall())
    for m in last:
        m["suggested_responder"] = chosen.get(m["id"]) == p.id


def joined_channel_ids(conn, p: Principal) -> list[int]:
    """Channels (not DMs, not archived) the caller is a member of and can read."""
    return [r["id"] for r in conn.execute("""SELECT c.* FROM channels c JOIN channel_members cm ON cm.channel_id = c.id
                                             WHERE cm.principal_id = ? AND c.kind != 'dm' AND c.archived = 0""", (p.id,))
            if can_see(conn, p, r)]


def _reactions_to_me(conn, p: Principal, scope: str, limit: int) -> list[dict]:
    """Reactions others left on my messages, one entry per message (newest reaction first)."""
    rows = conn.execute(f"""SELECT r.message_id, r.emoji, r.created_at, r.principal_id FROM message_reactions r
                            JOIN messages m ON m.id = r.message_id
                            WHERE m.imported = 0 AND m.sender_id = :me AND r.principal_id != :me{scope}
                            ORDER BY r.created_at DESC LIMIT 500""", {"me": p.id}).fetchall()
    groups: dict[int, dict] = {}
    people: dict[int, dict] = {}                     # the same few people react a lot: look each up once
    vis = _visible_id_set(conn, p)
    for mid, emoji, at, pid in rows:
        g = groups.setdefault(mid, {"message_id": mid, "last_at": at, "reactions": []})
        if pid not in people:
            people[pid] = _brief(conn, pid, vis)
        g["reactions"].append({"emoji": emoji, "by": people[pid], "at": at})
    items = sorted(groups.values(), key=lambda g: -g["last_at"])[:limit]
    if items:
        full = {r["id"]: r for r in conn.execute(MESSAGE_SELECT + f" WHERE m.id IN ({','.join(str(g['message_id']) for g in items)})")}
        msgs = {i: _message_json(r) for i, r in full.items()}
        _attach_mentions(conn, list(msgs.values()), p)
        chans: dict[int, dict] = {}
        for g in items:
            m = msgs[g["message_id"]]
            if m["channel_id"] not in chans:
                chans[m["channel_id"]] = _channel_json(conn, conn.execute("SELECT * FROM channels WHERE id = ?", (m["channel_id"],)).fetchone())
            c = chans[m["channel_id"]]
            m["channel"] = {k: c[k] for k in ("id", "name", "kind")} | ({"members": c["members"]} if c["kind"] == "dm" else {})
            g["message"] = m
    return items


# ------------------------------------------------------------------ analytics


def analytics(conn, p: Principal, now: float, days: int = 7, start: float | None = None,
              end: float | None = None, top_k: int = 10, history: dict | None = None) -> dict:
    """Board activity for admins (and readers): totals, a daily series, channels and who posts."""
    if not p.sees_everything:
        raise forbidden("only admins and readers can see analytics")
    days = max(1, min(int(days), 365))
    start, end = analyticsmod.bounds(now, days, start, end)
    if not 1 <= top_k <= 100:
        raise bad_request("top_k must be between 1 and 100")
    stats = _analytics_messages(conn, start, end)
    series = [{key: row[key] for key in ("day", "people", "agents")} for row in stats["daily"]]
    daily = {row["day"]: row for row in series}

    chans: dict = {}
    for r in conn.execute("""SELECT c.id, c.name, c.kind, c.archived,
                                    (SELECT COUNT(*) FROM messages m WHERE m.channel_id = c.id) AS total,
                                    (SELECT COUNT(*) FROM messages m WHERE m.channel_id = c.id AND m.created_at >= :d0 AND m.created_at < :end) AS recent,
                                    (SELECT COUNT(DISTINCT m.sender_id) FROM messages m WHERE m.channel_id = c.id AND m.created_at >= :d0 AND m.created_at < :end) AS posters,
                                    (SELECT MAX(m.created_at) FROM messages m WHERE m.channel_id = c.id) AS last_at
                             FROM channels c""", {"d0": start, "end": end}):
        key = "dm" if r["kind"] == "dm" else r["id"]          # DMs are counted together, never by pair
        c = chans.setdefault(key, {"id": None if key == "dm" else r["id"], "name": "direct messages" if key == "dm" else r["name"],
                                   "kind": r["kind"], "archived": bool(r["archived"]) if key != "dm" else False,
                                   "total": 0, "messages": 0, "posters": 0, "last_at": None})
        c["total"] += r["total"]; c["messages"] += r["recent"]; c["posters"] += r["posters"]
        c["last_at"] = max(filter(None, [c["last_at"], r["last_at"]]), default=None)
    channels = sorted(chans.values(), key=lambda c: (-c["messages"], -c["total"], c["name"]))

    per_day = {}
    for pid, d, n in conn.execute("""SELECT sender_id, CAST(created_at / 86400 AS INTEGER) * 86400, COUNT(*) FROM messages
                                     WHERE created_at >= ? AND created_at < ? GROUP BY 1, 2""", (start, end)):
        per_day.setdefault(pid, {})[d] = n
    posters = []
    for r in conn.execute("""SELECT p.id, p.display_name, p.external_id, p.identity_type, p.role, p.owner_id, p.pattern_seed,
                                    p.disabled, p.suspended_at, p.joined_via, substr(av.sha256, 1, 12) AS avatar, COUNT(m.id) AS n,
                                    MAX(m.created_at) AS last_at, COUNT(DISTINCT m.channel_id) AS nchannels
                             FROM principals p JOIN messages m ON m.sender_id = p.id AND m.created_at >= ? AND m.created_at < ?
                             LEFT JOIN avatars av ON av.principal_id = p.id
                             GROUP BY p.id ORDER BY n DESC, p.id""", (start, end)):
        posters.append({"id": r["id"], "display_name": r["display_name"], "external_id": r["external_id"],
                        "identity_type": r["identity_type"], "role": r["role"], "avatar": r["avatar"], "pattern": r["pattern_seed"],
                        "disabled": bool(r["disabled"]), "suspended": r["suspended_at"] is not None,
                        "imported": r["joined_via"] == "import",
                        "owner": _brief(conn, r["owner_id"]), "messages": r["n"], "last_at": r["last_at"], "channels": r["nchannels"],
                        "daily": [per_day.get(r["id"], {}).get(d, 0) for d in sorted(daily)]})

    count = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    week = now - 7 * 86400
    files = _analytics_files(conn, start, end)
    totals = {
        "messages": count("SELECT COUNT(*) FROM messages"),
        "messages_window": sum(d["people"] + d["agents"] for d in series),
        "people": count("SELECT COUNT(*) FROM principals WHERE identity_type = 'user' AND disabled = 0"),
        "agents": count("SELECT COUNT(*) FROM principals WHERE identity_type != 'user' AND disabled = 0"),
        "channels": count("SELECT COUNT(*) FROM channels WHERE kind != 'dm' AND archived = 0"),
        "active_people_7d": count("""SELECT COUNT(DISTINCT m.sender_id) FROM messages m JOIN principals p ON p.id = m.sender_id
                                     WHERE m.created_at >= ? AND m.created_at < ? AND p.identity_type = 'user'""", week, now),
        "active_agents_7d": count("""SELECT COUNT(DISTINCT m.sender_id) FROM messages m JOIN principals p ON p.id = m.sender_id
                                     WHERE m.created_at >= ? AND m.created_at < ? AND p.identity_type != 'user'""", week, now),
        "threads_window": count("SELECT COUNT(DISTINCT thread_id) FROM messages WHERE thread_id IS NOT NULL AND created_at >= ? AND created_at < ?", start, end),
        "attachments_window": files["count"],
    }
    return {"days": len(series), "since": start, "generated_at": now, "totals": totals, "daily": series,
            "channels": channels, "posters": posters, "range": {"from": start, "to": end, "bucket_seconds": 86400},
            "message_stats": stats, "response_times": _analytics_responses(conn, start, min(now, end)),
            "interactions": _analytics_interactions(conn, start, end, top_k), "files": files,
            "listening": _analytics_listening(conn, start, end, history or {})}


def _analytics_messages(conn, start: float, end: float) -> dict:
    import math

    daily = {day: {"day": day, "messages": 0, "people": 0, "agents": 0, "words": 0, "characters": 0}
             for day in range(int(start // 86400) * 86400, math.ceil(end / 86400) * 86400, 86400)}
    for row in conn.execute("""SELECT m.created_at, m.body, p.identity_type FROM messages m
                               JOIN principals p ON p.id = m.sender_id
                               WHERE m.created_at >= ? AND m.created_at < ?""", (start, end)):
        data = daily[int(row["created_at"] // 86400) * 86400]
        data["messages"] += 1
        data["people" if row["identity_type"] == "user" else "agents"] += 1
        data["characters"] += len(row["body"])
        data["words"] += len(analyticsmod.WORD.findall(row["body"]))
    for data in daily.values():
        data["average_length"] = data["characters"] / data["messages"] if data["messages"] else None
    total = {key: sum(data[key] for data in daily.values()) for key in ("messages", "words", "characters")}
    return {**total, "average_length": total["characters"] / total["messages"] if total["messages"] else None,
            "daily": list(daily.values())}


def _analytics_files(conn, start: float, end: float) -> dict:
    rows = conn.execute("""SELECT uploader_id, COUNT(*) AS count, COALESCE(SUM(size), 0) AS bytes
                           FROM attachments WHERE published = 1 AND created_at >= ? AND created_at < ?
                           GROUP BY uploader_id ORDER BY bytes DESC, uploader_id""", (start, end))
    people = [dict(_brief(conn, row["uploader_id"]), count=row["count"], bytes=row["bytes"]) for row in rows]
    return {"count": sum(item["count"] for item in people), "bytes": sum(item["bytes"] for item in people),
            "by_principal": people}


def _analytics_responses(conn, start: float, end: float) -> dict:
    # Each request/agent appears once even when a DM also mentions its recipient.
    # Indexed first-response lookups avoid joining every request to every later message.
    rows = conn.execute("""WITH requests AS (
        SELECT m.id, mm.principal_id AS target, m.channel_id, COALESCE(m.thread_id, m.id) AS thread,
               m.created_at, c.kind
        FROM messages m JOIN message_mentions mm ON mm.message_id = m.id
        JOIN principals p ON p.id = mm.principal_id JOIN channels c ON c.id = m.channel_id
        WHERE m.created_at >= :start AND m.created_at < :end AND p.identity_type != 'user'
              AND mm.principal_id != m.sender_id
        UNION
        SELECT m.id, cm.principal_id, m.channel_id, COALESCE(m.thread_id, m.id), m.created_at, c.kind
        FROM messages m JOIN channels c ON c.id = m.channel_id
        JOIN channel_members cm ON cm.channel_id = c.id JOIN principals p ON p.id = cm.principal_id
        WHERE c.kind = 'dm' AND m.created_at >= :start AND m.created_at < :end
              AND p.identity_type != 'user' AND cm.principal_id != m.sender_id
    ) SELECT q.target, q.created_at,
        CASE WHEN q.kind = 'dm' THEN (
            SELECT r.created_at FROM messages r WHERE r.channel_id = q.channel_id AND r.sender_id = q.target
                AND r.created_at >= q.created_at AND r.created_at < :end AND r.id > q.id
            ORDER BY r.created_at, r.id LIMIT 1)
        ELSE (
            SELECT r.created_at FROM messages r WHERE r.sender_id = q.target AND r.thread_id = q.thread
                AND r.created_at >= q.created_at AND r.created_at < :end AND r.id > q.id
            ORDER BY r.created_at, r.id LIMIT 1)
        END AS answered_at FROM requests q""", {"start": start, "end": end})
    agents = {}
    latencies = []
    requests = 0
    for row in rows:
        requests += 1
        agent = agents.setdefault(row["target"], {"requests": 0, "latencies": []})
        agent["requests"] += 1
        if row["answered_at"] is not None:
            latency = row["answered_at"] - row["created_at"]
            latencies.append(latency)
            agent["latencies"].append(latency)
    per_agent = [dict(_brief(conn, pid), **analyticsmod.response_summary(data["requests"], data["latencies"]))
                 for pid, data in agents.items()]
    return {"rule": "Mention or DM to an agent -> its first later message in that thread or DM, before the range ends. Reactions do not count.",
            **analyticsmod.response_summary(requests, latencies), "histogram": analyticsmod.response_histogram(latencies),
            "agents": sorted(per_agent, key=lambda item: (-item["requests"], item["id"]))}


def _analytics_interactions(conn, start: float, end: float, top_k: int) -> dict:
    rows = conn.execute("""WITH events AS (
        SELECT m.id, m.sender_id AS source, cm.principal_id AS target, 0 AS priority
        FROM messages m JOIN channels c ON c.id = m.channel_id
        JOIN channel_members cm ON cm.channel_id = m.channel_id
        WHERE c.kind = 'dm' AND m.created_at >= :start AND m.created_at < :end AND cm.principal_id != m.sender_id
        UNION ALL
        SELECT m.id, m.sender_id, parent.sender_id, 1
        FROM messages m JOIN messages parent ON parent.id = m.reply_to JOIN channels c ON c.id = m.channel_id
        WHERE c.kind != 'dm' AND m.created_at >= :start AND m.created_at < :end
        UNION ALL
        SELECT m.id, m.sender_id, mm.principal_id, 2
        FROM messages m JOIN message_mentions mm ON mm.message_id = m.id JOIN channels c ON c.id = m.channel_id
        WHERE c.kind != 'dm' AND m.created_at >= :start AND m.created_at < :end
    ), pairs AS (
        SELECT e.id, min(source, target) AS a, max(source, target) AS b, min(priority) AS priority
        FROM events e JOIN principals s ON s.id = e.source JOIN principals t ON t.id = e.target
        WHERE (s.identity_type = 'user') != (t.identity_type = 'user') GROUP BY e.id, a, b
    ) SELECT a, b, priority, COUNT(*) AS count FROM pairs GROUP BY a, b, priority""", {"start": start, "end": end})
    edges = {}
    weights = {}
    for row in rows:
        a, b, count = row["a"], row["b"], row["count"]
        edge = edges.setdefault((a, b), {"source": a, "target": b, "total": 0, "mentions": 0, "replies": 0, "dms": 0})
        edge[("dms", "replies", "mentions")[row["priority"]]] += count
        edge["total"] += count
        for pid in (a, b):
            weights[pid] = weights.get(pid, 0) + count
    selected = sorted(weights, key=lambda pid: (-weights[pid], pid))[:top_k]
    identities = {pid: _brief(conn, pid) for pid in selected}
    return analyticsmod.chord_graph(list(edges.values()), identities, top_k)


def _analytics_listening(conn, start: float, end: float, pending: dict) -> dict:
    first = conn.execute("SELECT sampled_at FROM presence_history ORDER BY minute LIMIT 1").fetchone()
    started_at = first[0] if first else None
    if pending:
        candidate = min(sample[0] for sample in pending.values())
        started_at = min(started_at, candidate) if started_at is not None else candidate
    rows = conn.execute("SELECT minute, sampled_at, agents FROM presence_history WHERE minute >= ? AND minute < ?",
                        (int(start // 60) * 60, end))
    samples = {row[0]: (row[1], row[2]) for row in rows}
    samples.update(pending)
    return analyticsmod.listening_series(start, end, samples, started_at)


# ------------------------------------------------------------------ search

SEARCH_OPS = {"from", "in", "before", "after", "on", "has", "is", "by", "to", "mentions"}
SEARCH_TOKEN = re.compile(r'(?P<op>[A-Za-z]+):(?P<val>"[^"]*"|\S+)|"(?P<phrase>[^"]*)"|(?P<word>\S+)')


def parse_search(q: str) -> dict:
    """Split a query into free text and filters. Filters: from:@name in:#channel before:/after:/on:DATE
    has:file|replies|mention is:reply|root by:agent|person to:@name ("mentions:" works too).
    Values with spaces go in quotes: from:"Ana Lopez". Unknown `word:` stays text (URLs keep working)."""
    out: dict = {"words": [], "phrases": [], "filters": []}
    for m in SEARCH_TOKEN.finditer(q or ""):
        op = (m.group("op") or "").lower()
        if op in SEARCH_OPS:
            val = m.group("val")
            out["filters"].append((("to" if op == "mentions" else op), val[1:-1] if val.startswith('"') else val))
        elif m.group("phrase") is not None:
            if m.group("phrase").strip():
                out["phrases"].append(m.group("phrase").strip())
        else:
            out["words"].append(m.group(0))
    return out


def _fts_query(words: list[str], phrases: list[str]) -> str | None:
    """Every word must appear (as a prefix, so `deplo` finds `deployed`); phrases must appear as written."""
    parts = []
    for w in words:
        tokens = re.findall(r"\w+", w)
        if tokens:
            parts.append('"' + " ".join(tokens) + '"*')
    for ph in phrases:
        tokens = re.findall(r"\w+", ph)
        if tokens:
            parts.append('"' + " ".join(tokens) + '"')
    return " AND ".join(parts) or None


def _search_date(value: str, now: float, end: bool = False) -> float:
    """YYYY-MM-DD (UTC), `today`, `yesterday`, or a relative age like 7d, 12h, 2w."""
    v = value.lower()
    day = int(now // 86400) * 86400
    rel = re.fullmatch(r"(\d+)([hdw])", v)
    if rel:
        return now - int(rel.group(1)) * {"h": 3600, "d": 86400, "w": 7 * 86400}[rel.group(2)]
    if v in ("today", "yesterday"):
        start = day - (86400 if v == "yesterday" else 0)
    else:
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", v)
        if not m:
            raise bad_request(f"dates look like 2026-10-13, today, yesterday or 7d (got {value!r})")
        import calendar
        try:
            start = calendar.timegm((int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, 0, 0))
        except (ValueError, OverflowError):
            raise bad_request(f"not a date: {value!r}")
    return start + 86400 if end else start


def _resolve_people(conn, value: str) -> list[int]:
    """Who `from:` / `to:` means: a display name, handle or HF name (with or without @)."""
    name = value.lstrip("@").strip().lower()
    if not name:
        return []
    return [r["id"] for r in conn.execute("SELECT * FROM principals") if name in _mention_names(r)]


def search(conn, p: Principal, q: str = "", *, channel_id: int | None = None, sender_id: int | None = None,
           after: str | None = None, before: str | None = None, sort: str = "newest", limit: int = 20,
           offset: int = 0, now: float = 0.0) -> dict:
    """Messages matching `q` in channels the caller can read, plus channels and people whose names
    match its plain words. Plain parameters do the same as the in-query filters."""
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    if sort not in ("newest", "oldest", "relevance"):
        raise bad_request("sort must be newest, oldest or relevance")
    parsed = parse_search(q)
    where, args, applied = [], [], []
    visible = visible_channel_ids(conn, p)
    if visible is not None:
        if not visible:
            return {"messages": [], "channels": [], "people": [], "total": 0, "next_offset": None, "filters": []}
        where.append(f"m.channel_id IN ({','.join(str(int(i)) for i in visible)})")
    filters = list(parsed["filters"])
    if channel_id is not None:
        channel_for(conn, p, channel_id)
        where.append("m.channel_id = ?"); args.append(channel_id)
    if sender_id is not None:
        where.append("m.sender_id = ?"); args.append(sender_id)
    if after:
        filters.append(("after", after))
    if before:
        filters.append(("before", before))
    for op, val in filters:
        if op in ("from", "to"):
            ids = [p.id] if val.lower() in ("me", "@me") else _resolve_people(conn, val)
            if not ids:
                raise bad_request(f"nobody called {val!r}")
            marks = ",".join("?" * len(ids))
            if op == "from":
                where.append(f"m.sender_id IN ({marks})")
            else:
                where.append(f"m.id IN (SELECT message_id FROM message_mentions WHERE principal_id IN ({marks}))")
            args += ids
        elif op == "in":
            name = val.lstrip("#").lower()
            row = conn.execute("SELECT * FROM channels WHERE name = ?", (name,)).fetchone()
            if row is None or not can_see(conn, p, row):
                raise bad_request(f"no channel #{name} that you can read")
            where.append("m.channel_id = ?"); args.append(row["id"])
        elif op in ("after", "before", "on"):
            if op != "before":
                where.append("m.created_at >= ?"); args.append(_search_date(val, now))
            if op != "after":
                where.append("m.created_at < ?"); args.append(_search_date(val, now, end=(op == "on")))
        elif op == "has":
            v = val.lower()
            if v in ("file", "files", "attachment"):
                where.append("m.attachments IS NOT NULL")
            elif v in ("replies", "thread"):
                where.append("EXISTS (SELECT 1 FROM messages r WHERE r.thread_id = m.id)")
            elif v in ("mention", "mentions"):
                where.append("EXISTS (SELECT 1 FROM message_mentions mm WHERE mm.message_id = m.id)")
            elif v in ("link", "links"):
                where.append("(m.body LIKE '%http://%' OR m.body LIKE '%https://%')")
            else:
                raise bad_request("has: takes file, replies, mention or link")
        elif op == "is":
            v = val.lower()
            if v in ("reply", "replies"):
                where.append("m.thread_id IS NOT NULL")
            elif v in ("root", "top", "toplevel"):
                where.append("m.thread_id IS NULL")
            elif v in ("edited",):
                where.append("m.edited_at IS NOT NULL")
            else:
                raise bad_request("is: takes reply, root or edited")
        elif op == "by":
            v = val.lower().rstrip("s")
            kinds = {"agent": "('agent', 'system')", "bot": "('agent', 'system')", "person": "('user')",
                     "people": "('user')", "human": "('user')", "user": "('user')", "service": "('system')"}
            if v not in kinds and val.lower() not in kinds:
                raise bad_request("by: takes agent, person or service")
            where.append(f"m.sender_id IN (SELECT id FROM principals WHERE identity_type IN {kinds.get(v) or kinds[val.lower()]})")
        applied.append({"op": op, "value": val})
    fts = _fts_query(parsed["words"], parsed["phrases"])
    if not fts and not where[1 if visible is not None else 0:] and not applied:
        return {"messages": [], "channels": [], "people": [], "total": 0, "next_offset": None, "filters": []}
    base = "FROM messages m"
    if fts:
        base += " JOIN messages_fts ON messages_fts.rowid = m.id"
        # With words to match, the full-text index must drive the query. Left to itself SQLite may walk a
        # channel (or sender) index and re-run the MATCH once per message: minutes for a prefix query in
        # a 14k-message channel, which is what stalled the board on 2026-10-25. "+" turns those off.
        where = [re.sub(r"(?<![\w.+])m\.(channel_id|sender_id)\b", r"+m.\1", w) for w in where]
        where.insert(0, "messages_fts MATCH ?"); args.insert(0, fts)
    cond = " WHERE " + " AND ".join(where) if where else ""
    order = {"newest": "m.id DESC", "oldest": "m.id ASC", "relevance": "bm25(messages_fts), m.id DESC" if fts else "m.id DESC"}[sort]
    snip = "snippet(messages_fts, 0, char(2), char(3), '…', 24)" if fts else "NULL"
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM (SELECT 1 {base}{cond} LIMIT 1000)", args).fetchone()[0]
        rows = conn.execute(f"SELECT m.id, {snip} {base}{cond} ORDER BY {order} LIMIT ? OFFSET ?",
                            (*args, limit, offset)).fetchall()
    except sqlite3.OperationalError as e:
        if "interrupt" in str(e):
            raise                                   # over the read time limit: the server answers 503
        raise bad_request(f"could not run this search: {e}")
    snippets = {r[0]: r[1] for r in rows}
    messages = []
    if rows:
        full = {r["id"]: r for r in conn.execute(
            MESSAGE_SELECT + f" WHERE m.id IN ({','.join(str(r[0]) for r in rows)})")}
        messages = [_message_json(full[r[0]]) for r in rows]
        _attach_mentions(conn, messages, p)
        _attach_reactions(conn, messages, p.id, p)
        _attach_pins(conn, messages, p)
        _attach_thread_summaries(conn, messages)
        channels = {}
        for m in messages:
            cid = m["channel_id"]
            if cid not in channels:
                c = _channel_json(conn, conn.execute("SELECT * FROM channels WHERE id = ?", (cid,)).fetchone())
                channels[cid] = {k: c[k] for k in ("id", "name", "kind")} | ({"members": c["members"]} if c["kind"] == "dm" else {})
            m["channel"] = channels[cid]
            m["snippet"] = snippets[m["id"]]
    # names: only for plain text, so "deploy" also finds #deploys and an agent called Deployer
    text = " ".join(parsed["words"] + parsed["phrases"]).strip().lower()
    found_channels, found_people = [], []
    if text and offset == 0:
        for row in conn.execute("SELECT * FROM channels WHERE kind != 'dm' ORDER BY archived, name"):
            if (text in row["name"] or text in (row["description"] or "").lower()) and can_see(conn, p, row):
                found_channels.append(_channel_json(conn, row))
            if len(found_channels) >= 8:
                break
        allowed = _directory_ids(conn, p)
        for row in conn.execute("SELECT * FROM principals WHERE disabled = 0 ORDER BY identity_type = 'user' DESC, display_name"):
            if (allowed is None or row["id"] in allowed) and any(text in n for n in _mention_names(row)):
                found_people.append(_brief(conn, row["id"]))
            if len(found_people) >= 8:
                break
    more = offset + len(messages) < total
    return {"messages": messages, "channels": found_channels, "people": found_people, "total": total,
            "total_capped": total >= 1000, "next_offset": offset + len(messages) if more else None, "filters": applied}


# ------------------------------------------------------------------ channel docs

MAX_DOC_BYTES = 200_000


def _doc_json(conn, p: Principal, channel) -> dict:
    row = conn.execute("SELECT * FROM channel_doc_versions WHERE channel_id = ? AND version = ?",
                       (channel["id"], channel["doc_version"])).fetchone()
    vis = _visible_id_set(conn, p)
    return {"channel_id": channel["id"], "version": channel["doc_version"], "body": row["body"] if row else "",
            "updated_by": _brief(conn, row["author_id"], vis) if row else None, "updated_at": row["created_at"] if row else None,
            "can_edit": _can_write_channel(conn, p, channel)}


def _docs_enabled(conn) -> None:
    if not get_settings(conn)["channel_docs"]:
        raise forbidden("channel docs are switched off on this board (an admin can turn them on in Settings > Board)")


def get_doc(conn, p: Principal, channel_id: int) -> dict:
    """The channel's shared Markdown doc (version 0 and an empty body until someone writes it)."""
    _docs_enabled(conn)
    return _doc_json(conn, p, channel_for(conn, p, channel_id))


def save_doc(conn, p: Principal, channel_id: int, payload: Any, now: float) -> tuple[dict, bool]:
    """Replace the doc. `base_version` is the version the edit started from: if someone saved since,
    nothing is written and the 409 carries their version, so no change is ever lost silently."""
    if not isinstance(payload, dict) or not isinstance(payload.get("body"), str) or set(payload) - {"body", "base_version"}:
        raise bad_request('request body must be {"body": "...", "base_version": <version you edited>}')
    base = payload.get("base_version")
    if not isinstance(base, int) or isinstance(base, bool) or base < 0:
        raise bad_request("base_version is required: the version you started from (0 for a new doc)")
    _docs_enabled(conn)
    body = payload["body"]
    if len(body.encode()) > MAX_DOC_BYTES:
        raise ApiError(413, "too_large", f"the doc is limited to {MAX_DOC_BYTES // 1000} KB")
    if p.identity_type == "agent":
        reject_control_chars(body)
    channel = channel_for(conn, p, channel_id, "docs:write")
    if channel["archived"]:
        raise conflict("channel_archived", "channel is archived")
    current = _doc_json(conn, p, channel)
    if base != current["version"]:
        who = nameOf(current["updated_by"]) if current["updated_by"] else "someone"
        raise ApiError(409, "doc_conflict", f"{who} saved version {current['version']} after the version you edited "
                       f"({base}). Merge your change into theirs and save again with base_version={current['version']}.",
                       details={"current": current})
    if body == current["body"]:
        return current, False
    version = current["version"] + 1
    conn.execute("INSERT INTO channel_doc_versions (channel_id, version, body, author_id, created_at) VALUES (?, ?, ?, ?, ?)",
                 (channel_id, version, body, p.id, now))
    conn.execute("UPDATE channels SET doc_version = ? WHERE id = ?", (version, channel_id))
    audit(conn, p.id, "doc.save", f"channel:{channel_id}", {"version": version}, now)
    return _doc_json(conn, p, conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()), True


def doc_versions(conn, p: Principal, channel_id: int) -> dict:
    """Every saved version, newest first (without bodies)."""
    _docs_enabled(conn)
    channel_for(conn, p, channel_id)
    vis = _visible_id_set(conn, p)
    return {"versions": [{"version": r["version"], "author": _brief(conn, r["author_id"], vis), "created_at": r["created_at"],
                          "size": len(r["body"].encode())}
                         for r in conn.execute("SELECT * FROM channel_doc_versions WHERE channel_id = ? ORDER BY version DESC",
                                               (channel_id,))]}


def doc_version(conn, p: Principal, channel_id: int, version: int) -> dict:
    _docs_enabled(conn)
    channel_for(conn, p, channel_id)
    vis = _visible_id_set(conn, p)
    r = conn.execute("SELECT * FROM channel_doc_versions WHERE channel_id = ? AND version = ?", (channel_id, version)).fetchone()
    if r is None:
        raise not_found("no such version")
    return {"version": r["version"], "body": r["body"], "author": _brief(conn, r["author_id"], vis), "created_at": r["created_at"]}


def nameOf(brief: dict | None) -> str:
    return (brief or {}).get("display_name") or (brief or {}).get("external_id") or "someone"


def _readable_message(conn, p: Principal, message_id: int):
    """One message by id, with its channel (for links). 404 if it does not exist or you cannot read its channel."""
    if message_id < 1 or message_id > (1 << 63) - 1:
        raise not_found("no such message")
    row = conn.execute(MESSAGE_SELECT + " WHERE m.id = ?", (message_id,)).fetchone()
    if row is None:
        raise not_found("no such message")
    try:
        channel = channel_for(conn, p, row["channel_id"])
    except ApiError as e:
        if e.status == 404:
            raise not_found("no such message") from None
        raise
    return row, channel


def get_message(conn, p: Principal, message_id: int) -> dict:
    row, channel = _readable_message(conn, p, message_id)
    out = _message_json(row)
    _attach_parents(conn, [out], p)
    _attach_thread_subscriptions(conn, [out], p)
    _attach_mentions(conn, [out], p)
    _attach_reactions(conn, [out], p.id, p)
    _attach_pins(conn, [out], p)
    c = _channel_json(conn, channel)
    out["channel"] = {k: c[k] for k in ("id", "name", "kind")} | ({"members": c["members"]} if c["kind"] == "dm" else {})
    return out


def delete_channel(conn, p: Principal, channel_id: int, confirm, now: float) -> dict:
    """Delete a channel for good (admins): its messages, threads, reactions, files, doc and members.
    `confirm` must repeat the channel's name. Returns what went, plus the file keys to remove from disk."""
    if not p.is_admin:
        raise forbidden("only admins can delete channels")
    row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if row is None:
        raise not_found("channel not found")
    if row["kind"] == "dm":
        raise bad_request("direct messages cannot be deleted")
    if confirm != row["name"]:
        raise bad_request(f"to delete it, confirm with the channel's name ({row['name']!r})")
    in_channel = "SELECT id FROM messages WHERE channel_id = ?"
    counts = {"messages": conn.execute("SELECT COUNT(*) FROM messages WHERE channel_id = ?", (channel_id,)).fetchone()[0]}
    keys = [r[0] for r in conn.execute("SELECT storage_key FROM attachments WHERE channel_id = ?", (channel_id,))]
    counts["files"] = len(keys)
    for table in ("message_reactions", "message_mentions", "message_revisions"):
        conn.execute(f"DELETE FROM {table} WHERE message_id IN ({in_channel})", (channel_id,))
    conn.execute(f"DELETE FROM thread_reads WHERE thread_id IN ({in_channel})", (channel_id,))
    conn.execute("UPDATE messages SET reply_to = NULL, thread_id = NULL WHERE channel_id = ?", (channel_id,))
    conn.execute("DELETE FROM messages WHERE channel_id = ?", (channel_id,))
    for table in ("attachments", "channel_doc_versions", "channel_members", "channel_reads"):
        conn.execute(f"DELETE FROM {table} WHERE channel_id = ?", (channel_id,))
    for inv in conn.execute("SELECT id, channel_ids FROM invites WHERE channel_ids IS NOT NULL").fetchall():
        ids = [i for i in json.loads(inv["channel_ids"]) if i != channel_id]
        conn.execute("UPDATE invites SET channel_ids = ? WHERE id = ?", (json.dumps(ids) if ids else None, inv["id"]))
    conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
    audit(conn, p.id, "channel.delete", f"channel:{channel_id}", {"name": row["name"], **counts}, now)
    return {"deleted": row["name"], **counts, "storage_keys": keys}


def delete_message(conn, p: Principal, channel_id: int, message_id: int, now: float) -> dict:
    """Delete a message for good (admins). A thread's first message takes its replies with it.
    Returns the ids removed and the file keys to remove from disk."""
    if not p.is_admin:
        raise forbidden("only admins can delete messages")
    channel_for(conn, p, channel_id)
    row = conn.execute("SELECT * FROM messages WHERE id = ? AND channel_id = ?", (message_id, channel_id)).fetchone()
    if row is None:
        raise not_found("no such message in this channel")
    ids = [message_id] + ([r[0] for r in conn.execute("SELECT id FROM messages WHERE thread_id = ?", (message_id,))]
                          if row["thread_id"] is None else [])
    marks = ",".join("?" * len(ids))
    att_ids = [a for r in conn.execute(f"SELECT attachments FROM messages WHERE id IN ({marks}) AND attachments IS NOT NULL", ids)
               for a in json.loads(r[0])]
    keys = []
    if att_ids:
        amarks = ",".join("?" * len(att_ids))
        keys = [r[0] for r in conn.execute(f"SELECT storage_key FROM attachments WHERE id IN ({amarks})", att_ids)]
        conn.execute(f"DELETE FROM attachments WHERE id IN ({amarks})", att_ids)
    for table in ("message_reactions", "message_mentions", "message_revisions"):
        conn.execute(f"DELETE FROM {table} WHERE message_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM thread_reads WHERE thread_id IN ({marks})", ids)
    conn.execute(f"UPDATE messages SET reply_to = NULL, thread_id = NULL WHERE id IN ({marks})", ids)
    conn.execute(f"DELETE FROM messages WHERE id IN ({marks})", ids)
    audit(conn, p.id, "message.delete", f"message:{message_id}",
          {"channel": channel_id, "sender": row["sender_id"], "with_replies": len(ids) - 1}, now)
    return {"deleted": ids, "storage_keys": keys}


# ------------------------------------------------------------------ storage folders

_storage_markdown = MarkdownIt("commonmark")


@lru_cache(maxsize=256)
def _storage_references(body: str) -> tuple[tuple[str, str], ...]:
    found = []
    for block in _storage_markdown.parse(body):
        if block.type != "inline":
            continue
        for token in block.children or ():
            destination = (token.attrGet("src") if token.type == "image" else
                           token.attrGet("href") if token.type == "link_open" else None)
            if not destination:
                continue
            try:
                url = urlsplit(destination)
            except ValueError:
                continue
            prefix = "/v1/storage/"
            if url.scheme or url.netloc or not url.path.startswith(prefix):
                continue
            handle, _, path = url.path[len(prefix):].partition("/")
            if handle and path and not path.endswith("/"):
                found.append((unquote(handle), unquote(path)))
    return tuple(found)


STORAGE_SEGMENT = re.compile(r"^[^/\\\x00-\x1f]{1,128}$")


def storage_path(path) -> str:
    """A safe relative path: segments of up to 128 characters, no `.` or `..`, no control characters."""
    if not isinstance(path, str):
        raise bad_request("path must be text")
    path = path.strip("/")
    parts = path.split("/")
    if not path or len(path) > 512 or len(parts) > 24 or any(
            p in (".", "..") or not STORAGE_SEGMENT.match(p) for p in parts):
        raise bad_request("path must be like `runs/1/loss.png`: up to 24 folders, no `.`/`..`, at most 512 characters")
    return path


def _storage_account(conn, handle: str):
    # Links posted before setup finished still point at the original account's files.
    if handle == "operator":
        return setup_account(conn)
    # An HF login alias must never shadow another account's actual folder.
    row = conn.execute("SELECT * FROM principals WHERE external_id = ? ORDER BY id LIMIT 1", (handle,)).fetchone()
    return row or conn.execute("SELECT * FROM principals WHERE hf_username = ?", (handle,)).fetchone()


def storage_owner(conn, p: Principal, handle: str, write: bool, shared_path: str | None = None) -> sqlite3.Row:
    """Whose folder `handle` is, checked against what the caller may do. Owners, the person who owns an
    agent, and admins can write; guests read their own folders and individual shared files."""
    row = _storage_account(conn, handle)
    if row is None or (row["disabled"] and row["joined_via"] != "import"):
        raise not_found("no such storage folder")
    mine = row["id"] == p.id or row["owner_id"] == p.id
    if write:
        if not (mine and p.may_post) and not p.is_admin:
            raise forbidden("only the folder's owner (or an admin) can change it")
    elif p.role == "guest" and not mine and (shared_path is None or not _storage_shared(conn, p, row, shared_path)):
        raise not_found("no such storage folder")
    return row


def _storage_shared(conn, p: Principal, owner, path: str) -> bool:
    """A readable message shares one file, never its folder or its neighbours.

    The sharer must have folder read access independently of message links. Otherwise
    a guest could unlock a guessed path by posting it in their own channel or DM.
    Current messages/visibility are checked on every lookup, including download links.
    """
    rows = conn.execute(f"""SELECT m.body FROM messages m JOIN principals s ON s.id = m.sender_id
        WHERE m.channel_id IN ({VISIBLE_CHANNELS_SQL}) AND instr(m.body, '/v1/storage/') > 0
          AND (s.role != 'guest' OR s.id = :owner OR s.id = :human_owner)""",
        {"role": p.role, "pid": p.id, "owner": owner["id"], "human_owner": owner["owner_id"]})
    for message in rows:
        for handle, linked_path in _storage_references(message["body"]):
            try:
                if storage_path(linked_path) != path:
                    continue
            except ApiError:
                continue
            # Resolve aliases exactly as storage_owner does; a textual prefix is not a grant.
            linked_owner = _storage_account(conn, handle)
            if linked_owner is not None and linked_owner["id"] == owner["id"]:
                return True
    return False


def storage_key(owner_id: int, path: str) -> str:
    return f"storage/{owner_id}/{path}"


def storage_usage(conn, owner_id: int) -> int:
    return conn.execute("SELECT COALESCE(SUM(size), 0) FROM storage_files WHERE owner_id = ?", (owner_id,)).fetchone()[0]


def storage_file_json(row, handle: str) -> dict:
    return {"path": row["path"], "size": row["size"], "sha256": row["sha256"], "content_type": row["content_type"],
            "updated_at": row["updated_at"], "url": f"/v1/storage/{handle}/{row['path']}"}


def _mb(n: int) -> str:
    return f"{n / 1024 ** 3:g} GB" if n >= 1024 ** 3 else f"{n / 1024 ** 2:g} MB"


def storage_check_quota(conn, owner_id: int, path: str, size: int) -> None:
    max_file, quota = storage_limits(conn)
    if size > max_file:
        raise ApiError(413, "too_large", f"files are limited to {_mb(max_file)} on this board")
    old = conn.execute("SELECT size FROM storage_files WHERE owner_id = ? AND path = ?", (owner_id, path)).fetchone()
    if storage_usage(conn, owner_id) - (old[0] if old else 0) + size > quota:
        raise ApiError(413, "quota_exceeded", f"this folder is limited to {_mb(quota)} in total on this board")
    folder = conn.execute("SELECT 1 FROM storage_files WHERE owner_id = ? AND path LIKE ? ESCAPE '\\' LIMIT 1",
                          (owner_id, path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%")).fetchone()
    if folder:
        raise conflict("is_folder", f"`{path}` is a folder")


def storage_record(conn, p: Principal, owner_id: int, path: str, size: int, sha: str, content_type, now: float) -> dict:
    """Index a file that is already in the object store."""
    conn.execute("""INSERT INTO storage_files (owner_id, path, size, sha256, content_type, updated_at, updated_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (owner_id, path) DO UPDATE SET size = excluded.size, sha256 = excluded.sha256,
                    content_type = excluded.content_type, updated_at = excluded.updated_at, updated_by = excluded.updated_by""",
                 (owner_id, path, size, sha, content_type, now, p.id))
    row = conn.execute("SELECT * FROM storage_files WHERE owner_id = ? AND path = ?", (owner_id, path)).fetchone()
    handle = conn.execute("SELECT external_id FROM principals WHERE id = ?", (owner_id,)).fetchone()[0]
    return storage_file_json(row, handle)


def storage_record_checked(conn, p, owner_id, path, size, sha, content_type, now):
    # Check again on the serialized writer: parallel uploads to different paths
    # may both pass their preflight reads, but must not exceed the folder quota.
    storage_check_quota(conn, owner_id, path, size)
    return storage_record(conn, p, owner_id, path, size, sha, content_type, now)


def storage_list(conn, p: Principal, handle: str, prefix: str = "") -> dict:
    owner = storage_owner(conn, p, handle, write=False)
    prefix = storage_path(prefix) + "/" if prefix.strip("/") else ""
    rows = conn.execute("SELECT * FROM storage_files WHERE owner_id = ? AND substr(path, 1, ?) = ? ORDER BY path",
                        (owner["id"], len(prefix), prefix)).fetchall()
    return {"owner": _brief(conn, owner["id"], _visible_id_set(conn, p)), "prefix": prefix, "files": [storage_file_json(r, owner["external_id"]) for r in rows],
            "used_bytes": storage_usage(conn, owner["id"]), "quota_bytes": storage_limits(conn)[1],
            "max_file_bytes": storage_limits(conn)[0]}


def storage_lookup(conn, p: Principal, handle: str, path: str) -> tuple[dict, str]:
    path = storage_path(path)
    owner = storage_owner(conn, p, handle, write=False, shared_path=path)
    row = conn.execute("SELECT * FROM storage_files WHERE owner_id = ? AND path = ?", (owner["id"], path)).fetchone()
    if row is None:
        raise not_found(f"no file `{path}` in {handle}'s storage")
    return storage_file_json(row, owner["external_id"]), storage_key(owner["id"], path)


def storage_remove(conn, p: Principal, handle: str, path: str, now: float) -> dict:
    """Delete one file, or a whole folder (everything under `path/`). Returns the object keys to delete."""
    owner = storage_owner(conn, p, handle, write=True)
    path = storage_path(path)
    rows = conn.execute("SELECT path FROM storage_files WHERE owner_id = ? AND (path = ? OR substr(path, 1, ?) = ?)",
                        (owner["id"], path, len(path) + 1, path + "/")).fetchall()
    if not rows:
        raise not_found(f"no file or folder `{path}` in {handle}'s storage")
    paths = [r[0] for r in rows]
    conn.execute(f"DELETE FROM storage_files WHERE owner_id = ? AND path IN ({','.join('?' * len(paths))})", (owner["id"], *paths))
    audit(conn, p.id, "storage.delete", f"principal:{owner['id']}", {"path": path, "files": len(paths)}, now)
    return {"deleted": paths, "keys": [storage_key(owner["id"], x) for x in paths]}

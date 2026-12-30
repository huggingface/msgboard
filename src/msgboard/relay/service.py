"""Draft relay engine. No network operation runs inside a SQLite transaction."""

import asyncio
import hmac
import json
import random
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from ..errors import ApiError
from .models import AgentPatch, LegacyWake, Listen, Registration, Start, board_url
from .store import Store, digest

BUSY = ("dispatching", "accepted", "uncertain")
IN_FLIGHT = (*BUSY, "dispatched")
IN_FLIGHT_PARAMS = ",".join("?" for _ in IN_FLIGHT)
REPLY_STATES = (*IN_FLIGHT, "handled")
# Dispatched work is with the worker and no longer takes inbox capacity.
PENDING = ("queued", *BUSY, "parked")
PENDING_PARAMS = ",".join("?" for _ in PENDING)


def stamp(value):
    return (
        datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")
        if value is not None
        else None
    )


class Relay:
    def __init__(
        self,
        data_dir: str | Path,
        *,
        allowed_boards=(),
        adapters=None,
        credentials=None,
        relay_url="http://127.0.0.1:8877",
        max_queue=1000,
        max_agents=100,
        poll_wait=25,
        board_transport=None,
    ):
        self.allowed_boards = {board_url(x) for x in allowed_boards}
        self.adapters = adapters or {}
        self.credentials = credentials or {}
        self.relay_url = relay_url.rstrip("/")
        self.max_queue, self.max_agents = max_queue, max_agents
        self.poll_wait = max(0, min(25, poll_wait))
        self.store = Store(data_dir)
        # The journal has recovered interrupted claims and posts. Resume removals
        # before starting workers, even if no outstanding work remains to wake one.
        with self.store.write() as db:
            for row in db.execute("SELECT id FROM agents WHERE status='removing'").fetchall():
                self.finish_removal(db, row["id"])
        self.http = httpx.AsyncClient(
            timeout=10, follow_redirects=False, transport=board_transport
        )
        self.stop = asyncio.Event()

    def row(self, agent_id):
        rows = self.store.rows("SELECT * FROM agents WHERE id=?", (agent_id,))
        if not rows:
            raise ApiError(404, "not_found", "Registration not found.")
        return rows[0]

    def authenticate(self, token):
        if not token or not token.isascii() or len(token) > 512:
            raise ApiError(401, "unauthorized", "A local relay credential is required.")
        if hmac.compare_digest(token, self.store.admin):
            return "manage", None
        if token and hmac.compare_digest(token, self.store.observe):
            return "observe", None
        if token and token.startswith("rw_"):
            agent_id = token[3:].partition(":")[0]
            for row in self.store.rows("SELECT * FROM agents WHERE id=?", (agent_id,)):
                if hmac.compare_digest(token, self.store.worker_token(row)):
                    return "worker", row["id"], row["generation"]
        raise ApiError(401, "unauthorized", "A local relay credential is required.")

    def describe(self, row):
        agent_id = row["id"]
        blocked = row["board"] not in self.allowed_boards and row["status"] != "removed"
        counts = dict(
            self.store.rows(
                "SELECT state,count(*) FROM deliveries WHERE agent=? GROUP BY state",
                (agent_id,),
            )
        )
        oldest_accepted_at = self.store.rows(
            "SELECT MIN(accepted_at) FROM deliveries WHERE agent=? AND state='accepted'",
            (agent_id,),
        )[0][0]
        oldest_dispatched_at = self.store.rows(
            "SELECT MIN(dispatched_at) FROM deliveries WHERE agent=? AND state='dispatched'",
            (agent_id,),
        )[0][0]
        return {
            "id": row["id"],
            "board_url": row["board"],
            "principal": {"id": row["principal"], "handle": row["handle"]},
            "config_version": row["version"],
            "enabled": bool(row["enabled"]),
            "cursor": row["cursor"],
            "status": "blocked" if blocked and row["status"] != "removing" else row["status"],
            "listen": json.loads(row["listens"]),
            "wake": row["wake"],
            "legacy_wake": json.loads(row["legacy_wake"]) if row["legacy_wake"] else None,
            "strict_scope": bool(row["strict_scope"]),
            "adapter_ref": row["adapter"],
            "busy_mentions": self.supports_busy_mentions(row["adapter"]),
            "default_route": {"mode": "fixed", "session_ref": row["session"]},
            "last_poll_at": stamp(row["last_poll"]),
            "last_delivered_at": stamp(row["last_delivered"]),
            "last_handled_at": stamp(row["last_handled"]),
            "last_response_at": stamp(row["last_response"]),
            "response_tracking": "relay_outbox_only",
            "queued": counts.get("queued", 0) + counts.get("parked", 0),
            "parked": counts.get("parked", 0),
            "accepted_unhandled": counts.get("accepted", 0),
            "oldest_accepted_at": stamp(oldest_accepted_at),
            "dispatched": counts.get("dispatched", 0),
            "oldest_dispatched_at": stamp(oldest_dispatched_at),
            "uncertain": counts.get("uncertain", 0),
            "observed": counts.get("observed", 0),
            "failed": counts.get("failed", 0),
            "delivered_total": row["delivered_total"],
            "handled_total": row["handled_total"],
            "error_code": "board_not_allowed" if blocked else row["error"],
        }

    def agents(self, *, include_removed=False):
        return {
            "agents": [
                self.describe(r)
                for r in self.store.rows(
                    "SELECT * FROM agents WHERE (? OR status!='removed') ORDER BY seq",
                    (include_removed,),
                )
            ]
        }

    def delivery_row(self, delivery_id):
        rows = self.store.rows("SELECT * FROM deliveries WHERE id=?", (delivery_id,))
        if not rows:
            raise ApiError(404, "not_found", "Delivery not found.")
        return rows[0]

    def delivery(self, row):
        source = json.loads(row["message"])
        return {
            "id": row["id"],
            "agent_id": row["agent"],
            "message_id": row["message_id"],
            "channel_id": source["channel_id"],
            "thread_id": source.get("thread_id"),
            "state": row["state"],
            "session_ref": row["session"],
            "attempts": row["attempts"],
            "queued_at": stamp(row["queued_at"]),
            "accepted_at": stamp(row["accepted_at"]),
            "dispatched_at": stamp(row["dispatched_at"]),
            "handled_at": stamp(row["handled_at"]),
            "error_code": row["error"],
            "retry_at": stamp(row["retry_at"]) if row["retry_at"] else None,
            "mention": bool(row["mention"]),
            "steering": bool(row["steering"]),
        }

    def deliveries(self, agent_id, *, state=None, after=0, limit=50):
        self.row(agent_id)
        rows = self.store.rows(
            "SELECT * FROM deliveries WHERE agent=? AND seq>? AND (? IS NULL OR state=?) ORDER BY seq LIMIT ?",
            (agent_id, after, state, state, limit + 1),
        )
        return {
            "deliveries": [self.delivery(r) for r in rows[:limit]],
            "next_cursor": rows[limit - 1]["seq"] if len(rows) > limit else None,
        }

    def validate_route(self, adapter, session):
        if adapter != "pull" and (
            adapter not in self.adapters
            or session not in self.adapters[adapter].sessions
        ):
            raise ApiError(
                422,
                "unknown_adapter",
                "Select a session from the operator-configured adapter registry.",
            )

    def supports_busy_mentions(self, adapter):
        # The trusted registry can change between restarts while registrations
        # and their queued work survive. A stale route is not a global failure.
        return adapter != "pull" and bool(
            getattr(self.adapters.get(adapter), "busy_mentions", False)
        )

    def check_board(self, url):
        if url not in self.allowed_boards:
            raise ApiError(403, "board_not_allowed", "The operator must allow this board.")

    async def board(
        self,
        row,
        path,
        *,
        method="GET",
        params=None,
        body=None,
        request_key=None,
        wait=0,
    ):
        # Durable registrations can outlive the operator's allowlist.
        self.check_board(row["board"])
        headers = {"Authorization": "Bearer " + row["token"]}
        if request_key:
            headers["Idempotency-Key"] = request_key
        try:
            r = await self.http.request(
                method,
                row["board"] + "/v1" + path,
                headers=headers,
                params=params,
                json=body,
                timeout=10 + wait,
            )
        except httpx.HTTPError:
            raise ApiError(
                503, "board_unavailable", "Board request did not complete."
            ) from None
        if not r.is_success:
            code = (
                "board_auth_failed"
                if r.status_code in (401, 403)
                else "source_unavailable"
                if r.status_code == 404
                else "board_rejected"
            )
            retry = r.headers.get("Retry-After", "")
            raise ApiError(
                r.status_code,
                code,
                "Board request rejected.",
                {"Retry-After": retry} if retry else {},
            )
        try:
            return r.json()
        except ValueError:
            raise ApiError(
                503, "board_unavailable", "Board returned an invalid response."
            ) from None

    async def start_cursor(self, row, listen: Listen, start: Start):
        params = {"limit": 1, "channels": listen.query()}
        if start.mode == "after":
            params["after"] = start.message_id
        page = await self.board(row, "/activity", params=params)
        return page["next_cursor"] if start.mode == "now" else start.message_id

    async def register(self, data: Registration, key):
        self.check_board(data.board_url)
        values = data.model_dump(mode="json")
        if data.board_token:
            values["board_token"] = data.board_token.get_secret_value()
        hashed = digest(values)
        previous = self.store.rows("SELECT * FROM requests WHERE key=?", (key,))
        if previous:
            if previous[0]["digest"] != hashed:
                raise ApiError(
                    409, "request_conflict", "Idempotency key has different content."
                )
            row = self.row(previous[0]["agent"])
            return self.describe(row) | {
                "worker_token_file": self.store.worker_file(row)
            }
        token = values.get("board_token") or self.credentials.get(data.credential_ref)
        if not token:
            raise ApiError(
                422, "unknown_credential", "Credential reference is not configured."
            )
        self.validate_route(data.adapter_ref, data.default_route.session_ref)
        remote = {"board": data.board_url, "token": token}
        me = await self.board(remote, "/me")
        if me["identity_type"] == "user":
            raise ApiError(
                422,
                "agent_required",
                "Register an existing agent identity, not a human account.",
            )
        cursor = await self.start_cursor(remote, data.listen, data.start)
        agent_id = str(uuid.uuid4())
        try:
            with self.store.write() as db:
                # Recheck under the same transaction as registration: two callers may
                # have verified the same request while the network was in flight.
                prior = db.execute(
                    "SELECT * FROM requests WHERE key=?", (key,)
                ).fetchone()
                if prior:
                    if prior["digest"] != hashed:
                        raise ApiError(
                            409,
                            "request_conflict",
                            "Idempotency key has different content.",
                        )
                    agent_id = prior["agent"]
                else:
                    if (
                        db.execute(
                            "SELECT count(*) FROM agents WHERE status!='removed'"
                        ).fetchone()[0]
                        >= self.max_agents
                    ):
                        raise ApiError(429, "relay_full", "Registration limit reached.")
                    db.execute(
                        "INSERT INTO agents(id,board,principal,handle,token,adapter,session,listens,wake,cursor,enabled,status,legacy_wake,strict_scope) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            agent_id,
                            data.board_url,
                            me["id"],
                            me["external_id"],
                            token,
                            data.adapter_ref,
                            data.default_route.session_ref,
                            data.listen.model_dump_json(),
                            data.wake,
                            cursor,
                            data.enabled,
                            "listening" if data.enabled else "paused",
                            data.legacy_wake.model_dump_json() if data.legacy_wake else None,
                            data.strict_scope,
                        ),
                    )
                    db.execute(
                        "INSERT INTO requests VALUES(?,?,?)", (key, hashed, agent_id)
                    )
                    self.store.event(db, agent_id, "agent_added")
        except sqlite3.IntegrityError:
            raise ApiError(
                409,
                "already_registered",
                "This board identity is already registered; update its registration.",
            ) from None
        row = self.row(agent_id)
        return self.describe(row) | {"worker_token_file": self.store.worker_file(row)}

    def match(self, row, version):
        if version is None:
            raise ApiError(
                428,
                "version_required",
                "Send the agent configuration ETag in If-Match.",
            )
        if version != f'"{row["version"]}"':
            raise ApiError(412, "version_conflict", "Configuration changed; read and reapply the intended update.")

    async def import_state(self, agent_id, data, version, key):
        """Import a quiesced listener once, without replaying ambiguous submissions."""
        hashed = digest(data.model_dump(mode="json"))
        prior = self.store.rows("SELECT * FROM migration_imports WHERE key=?", (key,))
        if prior:
            if prior[0]["agent"] != agent_id or prior[0]["digest"] != hashed:
                raise ApiError(409, "request_conflict", "Import key has different content.")
            return self.describe(self.row(agent_id))
        row = self.row(agent_id)
        self.match(row, version)
        if row["enabled"] or row["status"] != "paused":
            raise ApiError(409, "pause_required", "Pause the registration before importing.")
        messages = [(m, state) for state, items in (("queued", data.queued), ("uncertain", data.uncertain)) for m in items]
        ids = [m.get("id") for m, _ in messages]
        if any(type(i) is not int or i <= 0 or i > data.cursor for i in ids) or len(set(ids)) != len(ids):
            raise ApiError(422, "invalid_import", "Import unique positive IDs at or before the cursor.")
        for message, _ in messages:
            source = await self.board(row, f"/messages/{message['id']}")
            if source.get("channel_id") != message.get("channel_id"):
                raise ApiError(422, "invalid_import", "Imported source channel does not match.")
        with self.store.write() as db:
            current = db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
            self.match(current, version)
            if current["enabled"] or current["status"] != "paused" or db.execute("SELECT 1 FROM deliveries WHERE agent=?", (agent_id,)).fetchone():
                raise ApiError(409, "import_not_empty", "Import only into a new paused registration.")
            used = db.execute(
                f"SELECT count(*) FROM deliveries WHERE state IN ({PENDING_PARAMS})", PENDING
            ).fetchone()[0]
            if used + len(messages) > self.max_queue:
                raise ApiError(429, "inbox_full", "Import exceeds available capacity.")
            for message, state in messages:
                delivery_id = str(uuid.uuid4())
                db.execute("INSERT INTO deliveries(id,agent,message_id,message,state,queued_at,evidence,error,mention) VALUES(?,?,?,?,?,?,?,?,?)", (delivery_id, agent_id, message["id"], json.dumps(message), state, time.time(), data.evidence, "legacy_submission_uncertain" if state == "uncertain" else None, self.explicit_mention(row, message)))
                self.store.event(db, agent_id, "delivery_imported", delivery_id)
            db.execute("UPDATE agents SET cursor=?,version=version+1 WHERE id=?", (data.cursor, agent_id))
            db.execute("INSERT INTO migration_imports VALUES(?,?,?)", (key, hashed, agent_id))
            self.store.event(db, agent_id, "state_imported")
        return self.describe(self.row(agent_id))

    async def patch(self, agent_id, changes: AgentPatch, version):
        row = self.row(agent_id)
        self.match(row, version)
        if changes.enabled:
            self.check_board(row["board"])
        token, cursor = row["token"], row["cursor"]
        if changes.board_token:
            token = changes.board_token.get_secret_value()
            me = await self.board({"board": row["board"], "token": token}, "/me")
            if me["id"] != row["principal"]:
                raise ApiError(
                    409,
                    "identity_mismatch",
                    "A replacement credential must authenticate the same identity.",
                )
        if changes.listen:
            cursor = await self.start_cursor(
                {"board": row["board"], "token": token}, changes.listen, changes.start
            )
        session = (
            changes.default_route.session_ref
            if changes.default_route
            else row["session"]
        )
        self.validate_route(row["adapter"], session)
        strict_scope = changes.strict_scope if changes.strict_scope is not None else bool(row["strict_scope"])
        scope_listen = changes.listen or Listen.model_validate_json(row["listens"])
        if strict_scope and scope_listen.mode != "channels":
            raise ApiError(422, "invalid_scope", "Strict scope requires explicit channels.")
        with self.store.write() as db:
            current = db.execute(
                "SELECT * FROM agents WHERE id=?", (agent_id,)
            ).fetchone()
            self.match(current, version)
            if current["status"] in ("removing", "removed"):
                raise ApiError(
                    409, "removed", "A removed registration cannot be resumed."
                )
            if (
                session != current["session"]
                and db.execute(
                    f"SELECT 1 FROM deliveries WHERE agent=? AND state IN ({IN_FLIGHT_PARAMS})",
                    (agent_id, *IN_FLIGHT),
                ).fetchone()
            ):
                raise ApiError(
                    409,
                    "agent_busy",
                    "Reconcile current deliveries before changing the session binding.",
                )
            enabled = (
                changes.enabled
                if changes.enabled is not None
                else bool(current["enabled"])
            )
            status = "listening" if enabled else "paused"
            generation = current["generation"] + (session != current["session"])
            db.execute(
                "UPDATE agents SET token=?,cursor=?,session=?,listens=?,wake=?,enabled=?,status=?,version=version+1,generation=?,error=NULL,poll_retry=0,poll_failures=0 WHERE id=?",
                (
                    token,
                    cursor if changes.listen else current["cursor"],
                    session,
                    changes.listen.model_dump_json()
                    if changes.listen
                    else current["listens"],
                    changes.wake or current["wake"],
                    enabled,
                    status,
                    generation,
                    agent_id,
                ),
            )
            if enabled:
                db.execute(
                    "UPDATE deliveries SET state='queued' WHERE agent=? AND state='parked'",
                    (agent_id,),
                )
            self.store.event(db, agent_id, "agent_changed")
            db.execute("UPDATE agents SET strict_scope=? WHERE id=?", (strict_scope, agent_id))
        self.store.worker_file(self.row(agent_id))
        return self.describe(self.row(agent_id))

    def finish_removal(self, db, agent_id):
        row = db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
        if row["status"] != "removing":
            return
        db.execute(
            "UPDATE deliveries SET state='parked' WHERE agent=? AND state='queued'",
            (agent_id,),
        )
        in_flight = db.execute(
            f"SELECT 1 FROM deliveries WHERE agent=? AND state IN ({IN_FLIGHT_PARAMS})",
            (agent_id, *IN_FLIGHT),
        ).fetchone()
        posts = db.execute(
            "SELECT 1 FROM outbox WHERE agent=? AND state IN ('queued','posting')",
            (agent_id,),
        ).fetchone()
        if not in_flight and not posts:
            db.execute("UPDATE agents SET status='removed' WHERE id=?", (agent_id,))
            self.store.event(db, agent_id, "agent_removed")

    def remove(self, agent_id, version):
        with self.store.write() as db:
            row = db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
            if row is None:
                raise ApiError(404, "not_found", "Registration not found.")
            self.match(row, version)
            if row["status"] not in ("removed", "removing"):
                db.execute(
                    "UPDATE agents SET enabled=0,status='removing',version=version+1 WHERE id=?",
                    (agent_id,),
                )
                self.store.event(db, agent_id, "agent_changed")
                self.finish_removal(db, agent_id)
        return self.describe(self.row(agent_id))

    def active(self, row):
        return (
            row["enabled"]
            and row["board"] in self.allowed_boards
            and row["status"] in ("listening", "backoff", "backpressure")
            and not self.stop.is_set()
        )

    def poll_error(self, row, exc):
        with self.store.write() as db:
            current = db.execute(
                "SELECT * FROM agents WHERE id=?", (row["id"],)
            ).fetchone()
            if current["version"] != row["version"] or not current["enabled"]:
                return
            state = (
                "auth_failed"
                if exc.status in (401, 403)
                else "scope_failed"
                if exc.status in (400, 404, 422)
                else "backoff"
            )
            retry = min(60, 2 ** min(current["poll_failures"], 6)) * random.uniform(
                1, 1.25
            )
            try:
                retry = max(retry, min(300, float(exc.headers.get("Retry-After", 0))))
            except ValueError:
                pass
            db.execute(
                "UPDATE agents SET status=?,error=?,poll_retry=?,poll_failures=poll_failures+1 WHERE id=?",
                (state, exc.code, time.time() + retry, row["id"]),
            )
            if state != current["status"] or exc.code != current["error"]:
                self.store.event(db, row["id"], "health_changed")

    async def poll_once(self, agent_id, *, wait=0):
        row = self.row(agent_id)
        if not self.active(row) or row["poll_retry"] > time.time():
            return False
        used = self.store.rows(
            f"SELECT count(*) FROM deliveries d JOIN agents a ON a.id=d.agent WHERE a.status!='removed' AND d.state IN ({PENDING_PARAMS})",
            PENDING,
        )[0][0]
        capacity = self.max_queue - used
        if capacity <= 0:
            with self.store.write() as db:
                current = db.execute(
                    "SELECT * FROM agents WHERE id=?", (agent_id,)
                ).fetchone()
                if current["version"] == row["version"] and current["enabled"]:
                    db.execute(
                        "UPDATE agents SET status='backpressure',error='inbox_full' WHERE id=?",
                        (agent_id,),
                    )
                    if current["status"] != "backpressure":
                        self.store.event(db, agent_id, "health_changed")
            return False
        listen = Listen.model_validate_json(row["listens"])
        try:
            page = await self.board(
                row,
                "/activity",
                params={
                    "after": row["cursor"],
                    "wait": wait,
                    "limit": min(100, capacity),
                    "channels": listen.query(),
                },
                wait=wait,
            )
        except ApiError as exc:
            self.poll_error(row, exc)
            return False
        if (
            not isinstance(page.get("messages"), list)
            or type(page.get("next_cursor")) is not int
        ):
            self.poll_error(
                row, ApiError(503, "invalid_activity", "Invalid activity page.")
            )
            return False
        with self.store.write() as db:
            current = db.execute(
                "SELECT * FROM agents WHERE id=?", (agent_id,)
            ).fetchone()
            if (
                current["version"] != row["version"]
                or not current["enabled"]
                or self.stop.is_set()
            ):
                return False  # an old in-flight poll cannot undo pause/remove/scope changes
            used = db.execute(
                f"SELECT count(*) FROM deliveries d JOIN agents a ON a.id=d.agent WHERE a.status!='removed' AND d.state IN ({PENDING_PARAMS})",
                PENDING,
            ).fetchone()[0]
            if used + len(page["messages"]) > self.max_queue:
                return False  # retain the old cursor, so the board can replay this page
            for message in page["messages"]:
                if row["strict_scope"]:
                    channel = message.get("channel") or {}
                    selected = channel.get("kind") == "public" and message.get("channel_id") in listen.channel_ids
                    own_dm = channel.get("kind") == "dm" and any(member and member.get("id") == row["principal"] for member in channel.get("members", []))
                    if not (selected or own_dm):
                        continue  # addressed traffic is additive in the board API; retain no out-of-scope source
                wake = (
                    row["wake"] == "all"
                    or message.get("reason") in ("mention", "dm")
                    or message.get("suggested_responder") is True
                    or (
                        message.get("reason") == "reply"
                        and "suggested_responder" not in message
                    )
                )
                if row["legacy_wake"]:
                    wake = LegacyWake.model_validate_json(row["legacy_wake"]).wanted(message, row["handle"])
                state = "queued" if wake else "observed"
                changed = db.execute(
                    "INSERT OR IGNORE INTO deliveries(id,agent,message_id,message,state,queued_at,mention) VALUES(?,?,?,?,?,?,?)",
                    (
                        str(uuid.uuid4()),
                        agent_id,
                        message["id"],
                        json.dumps(message),
                        state,
                        time.time(),
                        self.explicit_mention(row, message),
                    ),
                ).rowcount
                if changed and wake:
                    self.store.event(db, agent_id, "delivery_queued")
            db.execute(
                "UPDATE agents SET cursor=max(cursor,?),last_poll=?,status='listening',error=NULL,poll_retry=0,poll_failures=0 WHERE id=?",
                (page["next_cursor"], time.time(), agent_id),
            )
            if current["status"] != "listening":
                self.store.event(db, agent_id, "health_changed")
        return bool(page["messages"])

    def accepted(self, db, row, *, handled=False):
        now = time.time()
        if row["accepted_at"] is None:
            db.execute(
                "UPDATE agents SET delivered_total=delivered_total+1,last_delivered=? WHERE id=?",
                (now, row["agent"]),
            )
            self.store.event(db, row["agent"], "delivery_accepted", row["id"])
        if handled and row["handled_at"] is None:
            db.execute(
                "UPDATE agents SET handled_total=handled_total+1,last_handled=? WHERE id=?",
                (now, row["agent"]),
            )
            self.store.event(db, row["agent"], "delivery_handled", row["id"])
        db.execute(
            "UPDATE deliveries SET state=?,accepted_at=COALESCE(accepted_at,?),handled_at=COALESCE(handled_at,?),error=NULL WHERE id=?",
            (
                "handled" if handled else "accepted",
                now,
                now if handled else None,
                row["id"],
            ),
        )

    @staticmethod
    def explicit_mention(agent, message):
        return message.get("reason") in ("mention", "dm") and any(
            isinstance(p, dict) and p.get("id") == agent["principal"] for p in message.get("mentions") or ()
        )

    def claim(self, agent_id, *, pull=False, mentions_only=None):
        with self.store.write() as db:
            row = db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
            if not self.active(row):
                return None
            if db.execute("SELECT 1 FROM deliveries d JOIN agents a ON a.id=d.agent WHERE d.state='uncertain' AND (d.agent=? OR (COALESCE(d.adapter,a.adapter)=? AND COALESCE(d.session,a.session)=?))", (agent_id, row["adapter"], row["session"])).fetchone():
                return None
            if pull:
                accepted = db.execute(
                    "SELECT * FROM deliveries WHERE agent=? AND state='accepted' ORDER BY seq LIMIT 1",
                    (agent_id,),
                ).fetchone()
                if accepted:
                    return accepted
            capable = not pull and self.supports_busy_mentions(row["adapter"])
            delivery = db.execute(
                "SELECT * FROM deliveries WHERE agent=? AND state='queued' AND retry_at<=? AND (? IS NULL OR mention=?) ORDER BY CASE WHEN ? THEN mention ELSE 0 END DESC,seq LIMIT 1",
                (agent_id, time.time(), mentions_only if capable else None, mentions_only, capable),
            ).fetchone()
            if not delivery:
                return None
            try:
                db.execute(
                    "UPDATE deliveries SET state='dispatching',adapter=?,session=?,steering=?,submission_started=0,attempts=attempts+1 WHERE id=?",
                    (row["adapter"], row["session"], capable and delivery["mention"], delivery["id"]),
                )
            except sqlite3.IntegrityError:
                return (
                    None  # a durable lease serializes registrations sharing a session
                )
            return db.execute(
                "SELECT * FROM deliveries WHERE id=?", (delivery["id"],)
            ).fetchone()

    async def source(self, row):
        agent = self.row(row["agent"])
        old = json.loads(row["message"])
        if agent["strict_scope"]:
            listen = Listen.model_validate_json(agent["listens"])
            channel = old.get("channel") or {}
            selected = channel.get("kind") == "public" and old.get("channel_id") in listen.channel_ids
            own_dm = channel.get("kind") == "dm" and any(member and member.get("id") == agent["principal"] for member in channel.get("members", []))
            if not (selected or own_dm):
                raise ApiError(403, "outside_scope", "Source is outside this registration's explicit scope.")
        fresh = await self.board(agent, "/messages/" + str(row["message_id"]))
        return {
            **old,
            **fresh,
            **{k: old[k] for k in ("reason", "suggested_responder") if k in old},
        }

    async def react(self, delivery_id, emoji, *, on):
        emoji = emoji.strip()
        if (
            not 1 <= len(emoji) <= 16
            or emoji in (".", "..")
            or any(
                c.isspace() or c in "/\\" or (c.isascii() and c.isalnum())
                for c in emoji
            )
        ):
            raise ApiError(400, "invalid_emoji", "React with an emoji character.")
        row = self.delivery_row(delivery_id)
        agent = self.row(row["agent"])
        if agent["status"] == "removed":
            raise ApiError(409, "removed", "Registration is removed.")
        if row["state"] not in REPLY_STATES:
            raise ApiError(
                403, "source_required", "React only to an accepted delivery."
            )
        # The source ID comes from the journal, never from worker-supplied text.
        # The board checks current access and validates the emoji on each call.
        return await self.board(
            agent,
            f"/messages/{row['message_id']}/reactions/{quote(emoji, safe='')}",
            method="PUT" if on else "DELETE",
        )

    def failed(self, row, code):
        with self.store.write() as db:
            changed = db.execute(
                "UPDATE deliveries SET state='failed',error=? WHERE id=? AND state NOT IN ('dispatched','handled')",
                (code, row["id"]),
            ).rowcount
            if not changed:
                return
            self.store.event(db, row["agent"], "delivery_failed", row["id"])
            self.finish_removal(db, row["agent"])

    def submission_allowed(self, agent, row):
        current = self.row(agent["id"])
        return (
            self.active(current)
            and current["version"] == agent["version"]
            and self.delivery_row(row["id"])["state"] == "dispatching"
        )

    def source_error(self, agent, row, exc):
        # No adapter has been called yet: temporary read failures are safe to
        # retry. This must never be used for an ambiguous prompt submission.
        if exc.status in (408, 429) or 500 <= exc.status < 600:
            delay = min(60, 2 ** min(row["attempts"], 6))
            try:
                delay = max(delay, min(300, float(exc.headers.get("Retry-After", 0))))
            except ValueError:
                pass
            with self.store.write() as db:
                current = db.execute(
                    "SELECT * FROM deliveries WHERE id=?", (row["id"],)
                ).fetchone()
                if current["state"] != "dispatching":
                    return
                self.release(db, current, f"{exc.code}:http_{exc.status}")
                db.execute(
                    "UPDATE deliveries SET retry_at=? WHERE id=?",
                    (time.time() + delay, row["id"]),
                )
                self.store.event(db, row["agent"], "source_retry", row["id"])
                self.finish_removal(db, row["agent"])
        else:
            self.failed(row, exc.code)
            if exc.status in (401, 403):
                self.poll_error(agent, exc)

    def release(self, db, row, error):
        enabled = db.execute(
            "SELECT enabled FROM agents WHERE id=?", (row["agent"],)
        ).fetchone()[0]
        delay = 2
        if row["steering"] and error == "session_busy":
            # Cool down only this refused input. A new mention has its own
            # attempt count and can still be submitted immediately.
            delay = min(60, 2 ** min(row["attempts"], 6))
        db.execute(
            "UPDATE deliveries SET state=?,error=?,retry_at=?,submission_started=0 WHERE id=?",
            ("queued" if enabled else "parked", error, time.time() + delay, row["id"]),
        )

    async def prepare_submission(self, agent, row, delivery, prepared_at, *, busy):
        if busy and not row["steering"]:
            return "session_busy"
        if row["steering"]:
            # An Activity snapshot is only a queue hint. Edits, permission and
            # current notification/trust routing must still allow this mention.
            try:
                fresh = await self.source(row)
                page = await self.board(
                    self.row(agent["id"]), "/activity",
                    params={"after": row["message_id"] - 1, "limit": 1,
                            "channels": Listen.model_validate_json(agent["listens"]).query()},
                )
            except ApiError as exc:
                self.source_error(agent, row, exc)
                return exc.code
            still_addressed = any(
                m.get("id") == row["message_id"] and self.explicit_mention(agent, m)
                for m in page.get("messages", [])
            )
            if not self.explicit_mention(agent, fresh) or not still_addressed:
                with self.store.write() as db:
                    current = db.execute("SELECT * FROM deliveries WHERE id=?", (row["id"],)).fetchone()
                    if current["state"] == "dispatching":
                        self.release(db, current, "mention_changed")
                        db.execute("UPDATE deliveries SET mention=0,steering=0 WHERE id=?", (row["id"],))
                        self.store.event(db, agent["id"], "mention_changed", row["id"])
                        self.finish_removal(db, agent["id"])
                return "mention_changed"
            delivery["message"] = fresh
        with self.store.write() as db:
            if not self.submission_allowed(agent, row):
                return "configuration_changed"
            if db.execute(
                "SELECT 1 FROM deliveries d JOIN agents a ON a.id=d.agent WHERE COALESCE(d.adapter,a.adapter)=? AND COALESCE(d.session,a.session)=? AND d.id!=? AND (d.state='uncertain' OR (d.state='dispatching' AND (d.submission_started=1 OR (?=0 AND d.steering=1))))",
                (row["adapter"], row["session"], row["id"], row["steering"]),
            ).fetchone():
                return "session_busy"
            if not row["steering"] and self.supports_busy_mentions(row["adapter"]):
                pending = db.execute(
                    "SELECT 1 FROM deliveries d JOIN agents a ON a.id=d.agent WHERE a.adapter=? AND a.session=? AND a.enabled=1 AND a.status IN ('listening','backoff','backpressure') AND d.mention=1 AND d.state='queued' AND d.retry_at<=?",
                    (row["adapter"], row["session"], time.time()),
                ).fetchone()
                intervened = db.execute(
                    "SELECT 1 FROM deliveries WHERE adapter=? AND session=? AND steering=1 AND accepted_at>=?",
                    (row["adapter"], row["session"], prepared_at),
                ).fetchone()
                if pending or intervened:
                    return "session_busy"
            try:
                db.execute("UPDATE deliveries SET submission_started=1 WHERE id=?", (row["id"],))
            except sqlite3.IntegrityError:
                return "session_busy"
        return None

    async def dispatch_once(self, agent_id, *, mentions_only=None):
        prepared_at = time.time()
        agent = self.row(agent_id)
        if agent["adapter"] == "pull":
            return False
        self.validate_route(agent["adapter"], agent["session"])
        row = self.claim(agent_id, mentions_only=mentions_only)
        if row is None:
            return False
        try:
            message = await self.source(row)
        except ApiError as exc:
            self.source_error(agent, row, exc)
            return False
        delivery = self.delivery(row) | {"message": message}
        outcome, error = await self.adapters[row["adapter"]].send(
            row["session"],
            delivery,
            relay_url=self.relay_url,
            token_file=self.store.worker_file(agent),
            before_submit=lambda **kwargs: self.prepare_submission(agent, row, delivery, prepared_at, **kwargs),
        )
        with self.store.write() as db:
            current = db.execute(
                "SELECT * FROM deliveries WHERE id=?", (row["id"],)
            ).fetchone()
            # The worker can ACK before the prompt-submission HTTP response returns.
            if current["state"] != "dispatching":
                return True
            if outcome == "accepted":
                self.accepted(db, current)
            elif outcome in ("busy", "cancelled"):
                self.release(db, row, error)
            else:
                db.execute(
                    "UPDATE deliveries SET state='uncertain',error=? WHERE id=?",
                    (error, row["id"]),
                )
                self.store.event(db, agent_id, "delivery_uncertain", row["id"])
            self.finish_removal(db, agent_id)
        return True

    async def next_delivery(self, agent_id):
        agent = self.row(agent_id)
        if agent["adapter"] != "pull":
            raise ApiError(
                409, "push_registration", "This registration uses a push adapter."
            )
        row = self.claim(agent_id, pull=True)
        if row is None:
            return None
        try:
            message = await self.source(row)
            with self.store.write() as db:
                current = db.execute(
                    "SELECT * FROM deliveries WHERE id=?", (row["id"],)
                ).fetchone()
                if current["state"] == "dispatching":
                    if not self.submission_allowed(agent, row):
                        self.release(db, current, "configuration_changed")
                        self.finish_removal(db, agent_id)
                        return None
                    self.accepted(db, current)
            return self.delivery(self.delivery_row(row["id"])) | {"message": message}
        except ApiError as exc:
            self.source_error(agent, row, exc)
            raise

    def ack(self, delivery_id, *, status="handled"):
        with self.store.write() as db:
            row = db.execute(
                "SELECT * FROM deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, "not_found", "Delivery not found.")
            if row["state"] not in REPLY_STATES:
                raise ApiError(
                    409,
                    "not_accepted",
                    "Acknowledge a dispatching, accepted, uncertain, dispatched or handled delivery.",
                )
            if row["state"] == "handled" or row["state"] == status:
                return self.delivery(row)
            if status == "dispatched":
                if row["accepted_at"] is None:
                    self.accepted(db, row)
                db.execute(
                    "UPDATE deliveries SET state='dispatched',dispatched_at=?,error=NULL WHERE id=?",
                    (time.time(), delivery_id),
                )
                self.store.event(db, row["agent"], "delivery_dispatched", delivery_id)
            else:
                self.accepted(db, row, handled=True)
                self.finish_removal(db, row["agent"])
        return self.delivery(self.delivery_row(delivery_id))

    def resolve(self, delivery_id, resolution):
        with self.store.write() as db:
            row = db.execute(
                "SELECT * FROM deliveries WHERE id=?", (delivery_id,)
            ).fetchone()
            if row is None:
                raise ApiError(404, "not_found", "Delivery not found.")
            if resolution.resolution == "filtered":
                if row["state"] not in ("queued", "parked", "observed"):
                    raise ApiError(409, "already_submitted", "Do not filter a submitted delivery.")
                old = json.loads(row["message"])
                metadata = {k: old[k] for k in ("id", "channel_id", "channel", "thread_id", "reason") if k in old}
                db.execute("UPDATE deliveries SET state='observed',message=?,evidence=?,error=NULL WHERE id=?", (json.dumps(metadata), resolution.evidence, delivery_id))
                self.store.event(db, row["agent"], "delivery_filtered", delivery_id)
                return self.delivery(db.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone())
            if row["state"] not in ("uncertain", "failed", "parked"):
                raise ApiError(
                    409, "not_unresolved", "This delivery does not need reconciliation."
                )
            if resolution.resolution == "requeue":
                enabled = db.execute(
                    "SELECT enabled FROM agents WHERE id=?", (row["agent"],)
                ).fetchone()[0]
                db.execute(
                    "UPDATE deliveries SET state=?,retry_at=0,error=NULL,submission_started=0 WHERE id=?",
                    ("queued" if enabled else "parked", delivery_id),
                )
                self.store.event(db, row["agent"], "delivery_reconciled", delivery_id)
            else:
                try:
                    self.accepted(db, row, handled=resolution.resolution == "handled")
                except sqlite3.IntegrityError:
                    raise ApiError(
                        409,
                        "session_busy",
                        "Reconcile the active session delivery first.",
                    ) from None
            db.execute(
                "UPDATE deliveries SET evidence=? WHERE id=?",
                (resolution.evidence, delivery_id),
            )
            self.finish_removal(db, row["agent"])
        return self.delivery(self.delivery_row(delivery_id))

    def queue_reply(self, agent_id, payload, key, *, worker=False):
        row = self.row(agent_id)
        values = payload.model_dump()
        hashed = digest(values)
        previous = self.store.rows(
            "SELECT * FROM outbox WHERE agent=? AND request_key=?", (agent_id, key)
        )
        if previous:
            if previous[0]["digest"] != hashed:
                raise ApiError(
                    409, "request_conflict", "Idempotency key has different content."
                )
            return self.outgoing(previous[0])
        if row["status"] == "removed":
            raise ApiError(
                409, "removed", "A removed registration cannot send new replies."
            )
        self.check_board(row["board"])
        source = self.delivery_row(payload.delivery_id) if payload.delivery_id else None
        if worker and source is None:
            raise ApiError(
                403,
                "source_required",
                "A worker reply must name its accepted delivery.",
            )
        if source:
            incoming = json.loads(source["message"])
            if (
                source["agent"] != agent_id
                or source["state"] not in REPLY_STATES
                or payload.channel_id != incoming["channel_id"]
                or payload.reply_to not in (incoming["id"], incoming.get("thread_id"))
            ):
                raise ApiError(
                    403,
                    "source_mismatch",
                    "Keep the reply in its accepted source conversation.",
                )
        elif not row["enabled"]:
            raise ApiError(409, "paused", "Registration is paused or removed.")
        with self.store.write() as db:
            old = db.execute(
                "SELECT * FROM outbox WHERE agent=? AND request_key=?", (agent_id, key)
            ).fetchone()
            if old:
                if old["digest"] != hashed:
                    raise ApiError(
                        409,
                        "request_conflict",
                        "Idempotency key has different content.",
                    )
                return self.outgoing(old)
            if (
                db.execute(
                    "SELECT count(*) FROM outbox WHERE state IN ('queued','posting')"
                ).fetchone()[0]
                >= self.max_queue
            ):
                raise ApiError(
                    429, "outbox_full", "Outbox is full; retry with the same key."
                )
            outbox_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO outbox(id,agent,request_key,digest,payload) VALUES(?,?,?,?,?)",
                (outbox_id, agent_id, key, hashed, json.dumps(values)),
            )
            self.store.event(db, agent_id, "outbox_queued")
            return self.outgoing(
                db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            )

    def outgoing(self, row):
        return {
            "id": row["id"],
            "agent_id": row["agent"],
            "state": row["state"],
            "board_message_id": row["board_message_id"],
            "posted_at": stamp(row["posted_at"]),
            "error_code": row["error"],
        }

    async def flush_once(self, agent_id):
        agent = self.row(agent_id)
        if agent["board"] not in self.allowed_boards or agent["status"] in ("auth_failed", "scope_failed"):
            return False
        with self.store.write() as db:
            row = db.execute(
                "SELECT * FROM outbox WHERE agent=? AND state='queued' AND retry_at<=? ORDER BY seq LIMIT 1",
                (agent_id, time.time()),
            ).fetchone()
            if row is None:
                return False
            db.execute("UPDATE outbox SET state='posting' WHERE id=?", (row["id"],))
        body = json.loads(row["payload"])
        body.pop("delivery_id", None)
        channel = body.pop("channel_id")
        try:
            result = await self.board(
                agent,
                f"/channels/{channel}/messages",
                method="POST",
                body=body,
                request_key=row["id"],
            )
        except ApiError as exc:
            retryable = exc.status == 429 or exc.status >= 500
            try:
                delay = max(5, min(300, float(exc.headers.get("Retry-After", 0))))
            except ValueError:
                delay = 5
            with self.store.write() as db:
                db.execute(
                    "UPDATE outbox SET state=?,error=?,retry_at=? WHERE id=?",
                    (
                        "queued" if retryable else "failed",
                        exc.code,
                        time.time() + delay,
                        row["id"],
                    ),
                )
                self.store.event(
                    db, agent_id, "outbox_retry" if retryable else "outbox_failed"
                )
                self.finish_removal(db, agent_id)
            if exc.status in (401, 403):
                self.poll_error(agent, exc)
            return False
        with self.store.write() as db:
            db.execute(
                "UPDATE outbox SET state='posted',board_message_id=?,posted_at=?,error=NULL WHERE id=?",
                (result["id"], result["created_at"], row["id"]),
            )
            db.execute(
                "UPDATE agents SET last_response=max(COALESCE(last_response,0),?) WHERE id=?",
                (result["created_at"], agent_id),
            )
            self.store.event(db, agent_id, "response_posted")
            self.finish_removal(db, agent_id)
        return True

    async def run(self):
        jobs = {}

        async def loop(agent_id, kind):
            while not self.stop.is_set():
                row = self.row(agent_id)
                if kind != "outbox" and not self.active(row):
                    return
                if kind == "poll":
                    changed = await self.poll_once(agent_id, wait=self.poll_wait)
                elif kind in ("dispatch", "mentions"):
                    capable = self.supports_busy_mentions(row["adapter"])
                    changed = await self.dispatch_once(agent_id, mentions_only=kind == "mentions" if capable else None)
                else:
                    if not self.store.rows(
                        "SELECT 1 FROM outbox WHERE agent=? AND state='queued'",
                        (agent_id,),
                    ):
                        return
                    changed = await self.flush_once(agent_id)
                try:
                    await asyncio.wait_for(
                        self.stop.wait(), timeout=0.05 if changed else 0.5
                    )
                except TimeoutError:
                    pass

        try:
            while not self.stop.is_set():
                for row in self.store.rows("SELECT * FROM agents"):
                    if row["board"] not in self.allowed_boards:
                        continue
                    kinds = ["poll", "dispatch"] if self.active(row) else []
                    if self.active(row) and self.supports_busy_mentions(row["adapter"]):
                        kinds.append("mentions")
                    if self.store.rows(
                        "SELECT 1 FROM outbox WHERE agent=? AND state='queued'",
                        (row["id"],),
                    ) and row["status"] not in ("auth_failed", "scope_failed"):
                        kinds.append("outbox")
                    for kind in kinds:
                        key = row["id"], kind
                        old = jobs.get(key)
                        if (
                            old is not None
                            and old.done()
                            and not old.cancelled()
                            and old.exception() is not None
                        ):
                            error = old.exception()
                            with self.store.write() as db:
                                db.execute(
                                    "UPDATE agents SET status='worker_failed',error=? WHERE id=?",
                                    (error.code if isinstance(error, ApiError) else "internal_worker_error", row["id"]),
                                )
                                self.store.event(db, row["id"], "health_changed")
                            jobs.pop(key)
                            continue
                        if old is None or old.done():
                            jobs[key] = asyncio.create_task(loop(row["id"], kind))
                try:
                    await asyncio.wait_for(self.stop.wait(), timeout=0.25)
                except TimeoutError:
                    pass
        finally:
            self.stop.set()
            await asyncio.gather(*jobs.values(), return_exceptions=True)

    async def close(self):
        self.stop.set()
        await self.http.aclose()
        self.store.close()

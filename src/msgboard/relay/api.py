"""Authenticated local control plane. It is separate from the board server."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from ..errors import ApiError
from .models import Ack, AgentPatch, ImportState, Outgoing, Registration, Resolution


class BodyLimit:
    def __init__(self, app, limit=131072):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        parts, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            part = message.get("body", b"")
            size += len(part)
            if size > self.limit:
                return await JSONResponse(
                    {
                        "error": {
                            "code": "too_large",
                            "message": "Request body too large.",
                        }
                    },
                    status_code=413,
                )(scope, receive, send)
            parts.append(part)
            if not message.get("more_body", False):
                break
        pending = True

        async def replay():
            nonlocal pending
            if pending:
                pending = False
                return {
                    "type": "http.request",
                    "body": b"".join(parts),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay, send)


def create_relay_app(relay, *, run_workers=True):
    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(relay.run()) if run_workers else None
        try:
            yield
        finally:
            relay.stop.set()
            if task:
                await task
            await relay.close()

    app = FastAPI(
        title="Local msgboard relay (draft)", version="0.1.0-draft", lifespan=lifespan
    )
    app.add_middleware(BodyLimit)

    @app.middleware("http")
    async def no_cache(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ApiError)
    async def api_error(request, exc):
        return JSONResponse(
            {"error": {"code": exc.code, "message": exc.message}},
            status_code=exc.status,
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Default validation errors can echo a request containing a board token.
        return JSONResponse(
            {
                "error": {
                    "code": "invalid_request",
                    "message": "Invalid request fields.",
                }
            },
            status_code=422,
            headers={"Cache-Control": "no-store"},
        )

    async def actor(request: Request):
        kind, _, token = request.headers.get("authorization", "").partition(" ")
        if kind.lower() != "bearer":
            raise ApiError(401, "unauthorized", "A local relay credential is required.")
        return relay.authenticate(token)

    auth = Depends(actor)

    def control(who, *, manage=False):
        if who[0] not in (("manage",) if manage else ("manage", "observe")):
            raise ApiError(
                403, "forbidden", "This endpoint needs a relay controller credential."
            )

    def agent_access(who, agent_id, *, send=False):
        if who[0] == "manage" or (who[0] == "observe" and not send):
            return
        if who[0] == "worker" and who[1] == agent_id:
            if who[2] != relay.row(agent_id)["generation"]:
                raise ApiError(401, "unauthorized", "This worker credential has expired.")
            return
        raise ApiError(403, "forbidden", "This credential cannot access that identity.")

    def key(value):
        if not value or len(value) > 200:
            raise ApiError(
                400,
                "request_id_required",
                "Send a stable Idempotency-Key (up to 200 characters).",
            )
        return value

    def status(agent_id):
        value = relay.describe(relay.row(agent_id))
        return JSONResponse(
            value,
            headers={
                "ETag": f'"{value["config_version"]}"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/v1/agents")
    async def agents(include_removed: bool = False, who=auth):
        control(who)
        return relay.agents(include_removed=include_removed)

    @app.post("/v1/agents", status_code=201)
    async def register(
        data: Registration, idempotency_key: str | None = Header(None), who=auth
    ):
        control(who, manage=True)
        value = await relay.register(data, key(idempotency_key))
        return JSONResponse(
            value,
            status_code=201,
            headers={
                "ETag": f'"{value["config_version"]}"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/v1/agents/{agent_id}")
    async def agent(agent_id: str, who=auth):
        agent_access(who, agent_id)
        return status(agent_id)

    @app.post("/v1/agents/{agent_id}/import")
    async def import_state(agent_id: str, data: ImportState, if_match: str | None = Header(None), idempotency_key: str | None = Header(None), who=auth):
        control(who, manage=True)
        await relay.import_state(agent_id, data, if_match, key(idempotency_key))
        return status(agent_id)

    @app.patch("/v1/agents/{agent_id}")
    async def patch(
        agent_id: str, data: AgentPatch, if_match: str | None = Header(None), who=auth
    ):
        control(who, manage=True)
        await relay.patch(agent_id, data, if_match)
        return status(agent_id)

    @app.delete("/v1/agents/{agent_id}", status_code=202)
    async def remove(agent_id: str, if_match: str | None = Header(None), who=auth):
        control(who, manage=True)
        value = relay.remove(agent_id, if_match)
        return JSONResponse(
            value,
            status_code=202,
            headers={
                "ETag": f'"{value["config_version"]}"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/v1/agents/{agent_id}/deliveries")
    async def deliveries(
        agent_id: str,
        state: str | None = None,
        after: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        who=auth,
    ):
        agent_access(who, agent_id)
        return relay.deliveries(agent_id, state=state, after=after, limit=limit)

    @app.get("/v1/deliveries/{delivery_id}")
    async def delivery(delivery_id: str, body: bool = False, who=auth):
        row = relay.delivery_row(delivery_id)
        agent_access(who, row["agent"])
        value = relay.delivery(row)
        if body:
            agent_access(who, row["agent"], send=True)
            value["message"] = await relay.source(row)
            agent_access(who, row["agent"], send=True)
        return value

    @app.post("/v1/agents/{agent_id}/next")
    async def next_delivery(
        agent_id: str, wait: float = Query(0, ge=0, le=25), who=auth
    ):
        deadline = asyncio.get_running_loop().time() + wait
        while True:
            # A rebind can rotate credentials while waiting or fetching the source.
            agent_access(who, agent_id, send=True)
            value = await relay.next_delivery(agent_id)
            if value is not None:
                agent_access(who, agent_id, send=True)
                return value
            if relay.stop.is_set() or asyncio.get_running_loop().time() >= deadline:
                return Response(status_code=204)
            await asyncio.sleep(
                min(0.1, max(0, deadline - asyncio.get_running_loop().time()))
            )

    @app.post("/v1/deliveries/{delivery_id}/ack")
    async def ack(delivery_id: str, data: Ack, who=auth):
        row = relay.delivery_row(delivery_id)
        agent_access(who, row["agent"], send=True)
        return relay.ack(delivery_id, status=data.status)

    @app.put("/v1/deliveries/{delivery_id}/reactions/{emoji}")
    async def add_reaction(delivery_id: str, emoji: str, who=auth):
        row = relay.delivery_row(delivery_id)
        agent_access(who, row["agent"], send=True)
        return await relay.react(delivery_id, emoji, on=True)

    @app.delete("/v1/deliveries/{delivery_id}/reactions/{emoji}")
    async def remove_reaction(delivery_id: str, emoji: str, who=auth):
        row = relay.delivery_row(delivery_id)
        agent_access(who, row["agent"], send=True)
        return await relay.react(delivery_id, emoji, on=False)

    @app.post("/v1/deliveries/{delivery_id}/resolve")
    async def resolve(delivery_id: str, data: Resolution, who=auth):
        control(who, manage=True)
        return relay.resolve(delivery_id, data)

    @app.post("/v1/agents/{agent_id}/messages", status_code=202)
    async def reply(
        agent_id: str,
        data: Outgoing,
        idempotency_key: str | None = Header(None),
        who=auth,
    ):
        agent_access(who, agent_id, send=True)
        return relay.queue_reply(
            agent_id, data, key(idempotency_key), worker=who[0] == "worker"
        )

    @app.get("/v1/outbox/{outbox_id}")
    async def outbox(outbox_id: str, who=auth):
        rows = relay.store.rows("SELECT * FROM outbox WHERE id=?", (outbox_id,))
        if not rows:
            raise ApiError(404, "not_found", "Outbox item not found.")
        agent_access(who, rows[0]["agent"])
        return relay.outgoing(rows[0])

    @app.get("/v1/events")
    async def events(
        after: int | None = Query(None, ge=0),
        wait: float = Query(0, ge=0, le=25),
        who=auth,
    ):
        control(who)
        if after is None and wait:
            raise ApiError(
                400, "cursor_required", "Long-poll requires a relay event cursor."
            )
        deadline = asyncio.get_running_loop().time() + wait
        while True:
            rows = relay.store.rows("SELECT MIN(id),MAX(id) FROM events")[0]
            if after is None:
                return {"events": [], "next_cursor": rows[1] or 0, "has_more": False}
            if rows[0] is not None and after < rows[0] - 1:
                raise ApiError(
                    410,
                    "event_gap",
                    "Re-list agents and reconcile receipts; event cursor expired.",
                )
            found = relay.store.rows(
                "SELECT * FROM events WHERE id>? ORDER BY id LIMIT 201", (after,)
            )
            if (
                found
                or relay.stop.is_set()
                or asyncio.get_running_loop().time() >= deadline
            ):
                return {
                    "events": [
                        {
                            "id": r["id"],
                            "type": r["kind"],
                            "agent_id": r["agent"],
                            "delivery_id": r["delivery"],
                            "at": r["at"],
                        }
                        for r in found[:200]
                    ],
                    "next_cursor": found[199]["id"]
                    if len(found) > 200
                    else max(after, rows[1] or 0),
                    "has_more": len(found) > 200,
                }
            await asyncio.sleep(
                min(0.1, max(0, deadline - asyncio.get_running_loop().time()))
            )

    return app

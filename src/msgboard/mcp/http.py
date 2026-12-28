"""Stateless MCP with a separate SDK client per authenticated HTTP request."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..errors import ApiError
from ..server import Board as BoardServer
from ..server import _bearer, _json_body
from .board import Board
from .config import ConfigError, Settings, board_url
from .onboarding import onboard_text
from .policy import HEADER, Policy, read_policy, save_policy
from .server import build_server

MAX_RPC_BYTES = 512 * 1024
NO_CACHE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class BoardTransport(httpx.BaseTransport):
    """Run the synchronous SDK's requests on this board's ASGI app, without a network hop."""

    def __init__(self, app: ASGIApp):
        self.app = app

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        # FastMCP dispatches synchronous tools and resources on AnyIO workers.
        # Return to the board's own event loop for its locks, queues and long polls.
        return anyio.from_thread.run(self.dispatch, request)

    async def dispatch(self, request: httpx.Request) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app)) as client:
            response = await client.request(
                request.method, request.url, headers=request.headers, content=request.content
            )
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)


def trusted_request(request: Request, public_origin: str | None) -> bool:
    # Use the listener's port, never the forwarded headers, for loopback hosts.
    server = request.scope.get("server")
    port = server[1] if server else None
    suffix = f":{port}" if port and port != 80 else ""
    hosts = {f"{host}{suffix}" for host in ("localhost", "127.0.0.1", "[::1]")}
    origins = {"http://" + host for host in hosts}
    if public_origin:
        hosts.add(urlsplit(public_origin).netloc)
        origins.add(public_origin)
    host = request.headers.getlist("host")
    origin = request.headers.getlist("origin")
    return len(host) == 1 and host[0] in hosts and (not origin or (len(origin) == 1 and origin[0] in origins))


async def disabled_request_id(request: Request) -> int | str | None:
    """Let a connected client correlate a policy error with its pending RPC."""
    if request.method != "POST":
        return None
    try:
        async with asyncio.timeout(2):
            body = await _json_body(request, max_bytes=MAX_RPC_BYTES)
    except (ApiError, ClientDisconnect, RecursionError, TimeoutError):
        return None
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
        return None
    value = body.get("id")
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 256 and value.isprintable():
        return value
    return None


class MCPAccess:
    """Check a fresh identity and policy on every MCP or marked SDK request."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        board: BoardServer,
        public_url: str | None,
        endpoints: dict[bool, ASGIApp],
    ) -> None:
        self.app = app
        self.board = board
        self.public_origin = None
        self.endpoints = endpoints
        self.guide_headers = {}
        if public_url:
            # Only the configured external address can affect links in the authenticated guide.
            url = urlsplit(public_url)
            self.public_origin = f"https://{url.netloc}"
            self.guide_headers = {
                "X-Forwarded-Host": url.netloc,
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Prefix": url.path.rstrip("/"),
            }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        path = scope["path"]
        mcp = path in ("/mcp", "/mcp/")
        settings = path.rstrip("/") == "/v1/mcp/settings"
        marked = HEADER in request.headers and path.startswith("/v1/") and not settings
        if not (mcp or marked or settings):
            await self.app(scope, receive, send)
            return
        try:
            if not trusted_request(request, self.public_origin):
                raise ApiError(403, "forbidden_origin", "Untrusted host or origin.")
            if mcp or marked:
                policy, _ = await self.board.db.read(read_policy, _bearer(request))
                policy.check(write=marked and request.method not in {"GET", "HEAD"})
        except ApiError as exc:
            message = "The board rejected the token." if exc.status == 401 else exc.message
            # Only inspect a body once both the origin and board token have passed.
            # A null ID leaves a connected client waiting for its pending call.
            request_id = await disabled_request_id(request) if mcp and exc.code == "mcp_disabled" else None
            payload = (
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32000,
                        "message": message,
                        "data": {"reason": exc.code, "http_status": exc.status},
                    },
                }
                if mcp
                else {"error": {"code": exc.code, "message": message}}
            )
            response = JSONResponse(payload, status_code=exc.status, headers=NO_CACHE | (exc.headers or {}))
            await response(scope, receive, send)
            return
        if mcp:
            # This address is only used for URL generation. BoardTransport always
            # re-enters the same app, including the policy gate for marked calls.
            config = Settings(
                "http://" + request.headers["host"], _bearer(request), read_only=policy.read_only
            )
            with Board(
                config,
                transport=BoardTransport(request.app),
                guide_headers=self.guide_headers,
            ) as client:
                request.state.msgboard_client = client
                await self.endpoints[policy.read_only](
                    {**scope, "path": "/mcp", "raw_path": b"/mcp"}, receive, send
                )
        elif marked:

            async def annotate(message: Message) -> None:
                if message["type"] == "http.response.start":
                    message["headers"].append(
                        (b"x-msgboard-mcp-read-only", b"1" if policy.read_only else b"0")
                    )
                await send(message)

            await self.app(scope, receive, annotate)
        else:
            await self.app(scope, receive, send)


def install(app: FastAPI, board: BoardServer, public_url: str | None):
    """Install routes and return the two MCP session managers' lifespan."""
    if public_url is not None:
        public_url = board_url(public_url)
        if urlsplit(public_url).scheme != "https":
            raise ConfigError("Use the HTTPS board root for --mcp-public-url.")

    def view(policy: Policy, manage: bool) -> JSONResponse:
        return JSONResponse(
            policy.model_dump() | {"can_manage": manage, "onboard": onboard_text()},
            headers=NO_CACHE,
        )

    @app.get("/v1/mcp/settings")
    async def show(request: Request) -> JSONResponse:
        policy, manage = await board.db.read(read_policy, _bearer(request))
        return view(policy, manage)

    @app.patch("/v1/mcp/settings")
    async def update(request: Request) -> JSONResponse:
        data = await _json_body(request, max_bytes=1024)
        policy = await board.db.write(save_policy, _bearer(request), data)
        return view(policy, True)

    endpoints = {
        mode: build_server(read_only=mode).http_app(
            path="/mcp",
            stateless_http=True,
            json_response=True,
            max_request_body_size=MAX_RPC_BYTES,
            # MCPAccess validates both Host and Origin against the actual listener
            # port (including ephemeral ports) and the optional configured proxy.
            host_origin_protection=False,
        )
        for mode in (True, False)
    }
    app.add_middleware(MCPAccess, board=board, public_url=public_url, endpoints=endpoints)

    @asynccontextmanager
    async def lifespan() -> AsyncIterator[None]:
        async with endpoints[True].lifespan(endpoints[True]), endpoints[False].lifespan(endpoints[False]):
            yield

    return lifespan

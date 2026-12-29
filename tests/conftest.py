from __future__ import annotations

import contextlib
import gzip
import http.server
import json
import os
import socket
import struct
import threading
import time
import zlib
from argparse import Namespace
from pathlib import Path

import httpx
import pytest

from msgboard.cli import cmd_init
from msgboard.client import Client
from msgboard.config import OPERATOR_TOKEN_FILE
from msgboard.local import ThreadedServer


def init_board(data_dir: Path) -> str:
    assert cmd_init(Namespace(data_dir=str(data_dir))) == 0
    return (data_dir / OPERATOR_TOKEN_FILE).read_text().strip()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Env:
    """A running board plus helpers to create identities."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        bootstrap_token = init_board(data_dir)
        self.server = ThreadedServer(data_dir).start()
        self.url = self.server.url
        # Most tests exercise a board already claimed by a real administrator.
        # The bootstrap credential is deliberately unusable after this join.
        with Client(self.url, bootstrap_token) as bootstrap:
            invite = bootstrap.create_invite("human", role="admin", claim_operator=True)
        self.op = Client.join(self.url, invite["code"], "board-admin")
        self.operator_token = self.op.token
        self.admin_handle = self.op.me()["external_id"]
        self.admin_storage = f"/v1/storage/{self.admin_handle}"
        self._clients = [self.op]

    def client(self, token: str, **kw) -> Client:
        c = Client(self.url, token, **kw)
        self._clients.append(c)
        return c

    def http(self, token: str | None) -> httpx.Client:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.Client(base_url=self.url + "/v1", headers=headers, timeout=20)

    def _track(self, client: Client) -> Client:
        self._clients.append(client)
        return client

    def human(self, name: str, role: str = "member", display_name: str | None = None):
        """A person who joined with an admin's invite."""
        invite = self.op.create_invite("human", role=role)
        c = self._track(Client.join(self.url, invite["code"], name, display_name=display_name))
        return c.identity, c.token, c

    def agent(self, name: str, owner: Client | None = None, role: str = "member", identity_type: str = "agent",
              can_create_channels: bool = False, channels=(), display_name: str | None = None):
        """An agent invited by `owner` (default: the human board admin), added to `channels`."""
        owner = owner or self.op
        invite = owner.create_invite("agent", role=role, identity_type=identity_type,
                                     can_create_channels=can_create_channels)
        c = self._track(Client.join(self.url, invite["code"], name, display_name=display_name))
        for channel in channels:
            owner.add_member(owner.channel_id(channel), c.identity["id"])
        return c.identity, c.token, c

    def restart(self) -> None:
        for c in self._clients:
            c.close()
        self.server.stop()
        self.server = ThreadedServer(self.data_dir).start()
        self.url = self.server.url
        self.op = Client(self.url, self.operator_token)
        self._clients = [self.op]

    def close(self) -> None:
        for c in self._clients:
            c.close()
        self.server.stop()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path / "board")
    yield e
    e.close()


CDN = "https://cdnjs.cloudflare.com/**"


def serve_cdn(route) -> None:
    """Answer a CDN request from tests/fixtures/cdn, so Markdown and math render offline."""
    name = route.request.url.rsplit("/", 1)[-1]
    path = Path(__file__).parent / "fixtures" / "cdn" / f"{name}.gz"
    if path.exists():
        route.fulfill(content_type="text/css" if name.endswith(".css") else "application/javascript",
                      body=gzip.decompress(path.read_bytes()))
    else:
        route.abort()


@contextlib.contextmanager
def open_browser(env, **launch):
    """A real browser for the board. Yields `open_page`; at the end, no page may have raised a script error.

    `open_page(token, "/#general")` opens that address signed in, each call in a context of its own (`page.context`).
    Without a path the page stays blank, for a test that sets up routes first. `storage` presets more of localStorage."""
    pw = pytest.importorskip("playwright.sync_api")
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), **launch)

        def open_page(token=None, path=None, *, size=None, phone=False, markdown=False, storage=None, **options):
            width, height = size or ((390, 844) if phone else (1280, 900))
            context = browser.new_context(viewport={"width": width, "height": height}, is_mobile=phone,
                                          **{"has_touch": phone, **options})
            stored = {**({"msgboard:token": token} if token else {}), **(storage or {})}
            if stored:   # a blank page and a sandboxed frame have no storage
                context.add_init_script(
                    f"if (window === window.top && location.origin !== 'null') Object.assign(localStorage, {json.dumps(stored)})")
            context.route(CDN, serve_cdn if markdown else lambda route: route.abort())
            context.on("weberror", lambda e: errors.append(str(e.error)))
            page = context.new_page()
            if path is not None:
                page.goto(env.url + path)
                if markdown:
                    page.wait_for_function("window.marked && window.DOMPurify")
            return page

        yield open_page
        for context in browser.contexts:   # some tests end while their routes still hold a request
            for page in context.pages:
                page.unroute_all(behavior="ignoreErrors")
        browser.close()
    assert not errors, errors


@pytest.fixture
def open_page(env):
    with open_browser(env) as open_page:
        yield open_page


def wait_until(page, condition, timeout=10) -> None:
    """Let the browser run until something its route handlers record has happened."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        page.wait_for_timeout(20)


def settle(page) -> None:
    """Let responses the page already has be handled and drawn."""
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def png(width=16, height=16) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\0" + b"\x5a\x8c\xdc" * width) * height)) + chunk(b"IEND", b""))


def select_text(field, value, start, end) -> None:
    field.fill(value)
    field.evaluate("(el, [s, e]) => { el.focus(); el.setSelectionRange(s, e); }", [start, end])


def caret(field) -> list[int]:
    return field.evaluate("el => [el.selectionStart, el.selectionEnd]")


@pytest.fixture
def open_launcher(env, open_page):
    """`open_launcher(token)` opens a launcher's page with the board signed in inside its iframe `#f`: another origin, which
    is all the board sees of it. There `tell(message)` posts to the board and `__msgs` keeps what the board posted back."""
    html = """<!doctype html><body style="margin:0;height:100vh"><iframe id="f" style="width:100%;height:100%;border:0"></iframe>
        <script>
        const board = BOARD, frame = document.getElementById("f");
        window.__msgs = [];
        addEventListener("message", (e) => { if (e.origin === board) __msgs.push(e.data); });
        window.tell = (message) => frame.contentWindow.postMessage(message, board);
        frame.src = board + "/embed?" + new URLSearchParams({ embed: location.origin });
        </script>""".replace("BOARD", json.dumps(env.url)).encode()

    class Launcher(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass

    def open_as(token):
        page = open_page(size=(1200, 720))
        page.add_init_script(
            f"if (location.origin === {json.dumps(env.url)}) localStorage.setItem('msgboard:token', {json.dumps(token)})")
        page.goto(f"http://127.0.0.1:{server.server_port}/")
        page.wait_for_function("window.__msgs.some(m => m && m.type === 'msgboard:hello')")
        return page

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Launcher) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield open_as
        server.shutdown()

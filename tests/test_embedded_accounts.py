"""Real HTTPS boards and browser-bound OAuth across partitioned Space origins."""

import contextlib
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest
import uvicorn

from msgboard.client import Client
from msgboard.server import Board, create_app
from msgboard.space import accounts

from .conftest import free_port, init_board
from .test_file_previews import _serve_pinned_cdn
from .test_space_accounts import fake_provider

pw = pytest.importorskip("playwright.sync_api")


@contextlib.contextmanager
def https_board(folder, hostname, cert, key, monkeypatch):
    operator = init_board(folder)
    board = Board(folder)
    app = create_app(board)
    port = free_port()
    monkeypatch.setenv("SPACE_HOST", f"{hostname}:{port}")
    accounts.install(app, board)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                            ssl_certfile=str(cert), ssl_keyfile=str(key), timeout_graceful_shutdown=5))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("HTTPS board did not start")
        threading.Event().wait(0.02)
    loopback = f"https://127.0.0.1:{port}"
    client = Client(loopback, operator, transport=httpx.HTTPTransport(verify=False))
    try:
        yield f"https://{hostname}:{port}", loopback, client
    finally:
        client.close()
        board.begin_shutdown()
        server.should_exit = True
        thread.join(15)
        board.close()


@pytest.fixture
def boards(tmp_path, monkeypatch, request):
    monkeypatch.setenv("OAUTH_CLIENT_ID", "local-client")
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", "local-secret")
    monkeypatch.setattr(accounts, "_transport", httpx.MockTransport(fake_provider))
    # External authorize boundary: a real local HTTP server, with a consent click and
    # COOP that severs the opener AFTER the same-board bootstrap has delivered proof.
    class Provider(BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            assert urlparse(self.path).path == "/oauth/authorize"
            assert q["client_id"] == ["local-client"]
            assert q["scope"] == ["openid profile"]
            destination = q["redirect_uri"][0] + "?" + urlencode({"state": q["state"][0], "code": "code-bob"})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(('<!doctype html><button id="approve">Continue HF</button><script>'
                              'document.getElementById("approve").onclick=()=>location.href='
                              + json.dumps(destination) + ';</script>').encode())

        def log_message(self, *args):
            pass  # no OAuth state/code logging

    provider = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=provider.serve_forever, daemon=True).start()
    monkeypatch.setenv("OPENID_PROVIDER_URL", f"http://127.0.0.1:{provider.server_port}")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=local-test", "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
    try:
        with https_board(tmp_path / "a", "host.hf.space", cert, key, monkeypatch) as a:
            mode = request.node.callspec.params.get("mode", "") if hasattr(request.node, "callspec") else ""
            if mode.startswith("open"):
                monkeypatch.setenv("MSGBOARD_HF_OPEN_SIGNUP", "1")
                monkeypatch.setenv("MSGBOARD_ALLOW_PRIVATE_CHANNELS", "false")
                if mode == "open_admin":
                    monkeypatch.setenv("MSGBOARD_HF_ADMIN_USERS", "bob-hf")
            with https_board(tmp_path / "b", "child.hf.space", cert, key, monkeypatch) as b:
                yield a, b
    finally:
        provider.shutdown()
        provider.server_close()


def join(operator, name, role="member"):
    invite = operator.create_invite("human", role=role)
    return Client.join(operator.base_url, invite["code"], name, transport=httpx.HTTPTransport(verify=False))


def launch_partitioned(p):
    executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
    # Preserve Playwright switches except its third-party partitioning disable.
    with p.chromium.launch(executable_path=executable, args=["--enable-automation"]) as probe:
        page = probe.new_page()
        command = page.context.new_cdp_session(page).send("Browser.getBrowserCommandLine")["arguments"]
        disabled = next(x for x in command if x.startswith("--disable-features="))
        enabled = next(x for x in command if x.startswith("--enable-features="))
    return p.chromium.launch(executable_path=executable, args=["--enable-automation", "--no-proxy-server",
             "--host-resolver-rules=MAP *.hf.space 127.0.0.1",
             "--disable-features=" + ",".join(x for x in disabled.split("=", 1)[1].split(",") if x != "ThirdPartyStoragePartitioning"),
             enabled + ",ThirdPartyStoragePartitioning"])


@pytest.mark.parametrize("mode", ["existing", "fresh", "collision", "open", "open_collision", "open_admin"])
def test_hf_completion_returns_to_partitioned_hidden_frame(boards, mode):
    (host, host_api, bootstrap), (child_origin, child_api, child_owner) = boards
    with join(bootstrap, "host-admin", "admin") as host_owner, contextlib.ExitStack() as stack:
        host_owner.create_channel("general")
        channel = child_owner.create_channel("general")
        child_owner.post(channel["id"], "Waiting unread while the board tab is hidden")
        with httpx.Client(base_url=host_api, verify=False) as h:
            assert h.put("/v1/me/prefs", headers={"X-Msgboard-Token": host_owner.token},
                         json={"boards": [{"url": child_origin, "label": "Child"}]}).status_code == 200
        with httpx.Client(base_url=child_api, verify=False, follow_redirects=False) as h:
            if mode == "existing":
                person = stack.enter_context(join(child_owner, "reader"))
                url = h.post("/v1/me/hf-link", headers={"X-Msgboard-Token": person.token}).json()["url"]
                state = parse_qs(urlparse(url).query)["state"][0]
                assert h.get("/login/callback", params={"code": "code-bob", "state": state}).status_code == 200
            elif mode in ("collision", "open_collision"):
                stack.enter_context(join(child_owner, "bob-hf"))
            invite = child_owner.create_invite("human", role="admin")["code"] if mode in ("fresh", "collision") else None

        with pw.sync_playwright() as p, launch_partitioned(p) as browser:
            context = browser.new_context(ignore_https_errors=True)
            context.add_init_script("if (location.origin === " + json.dumps(host) + ") localStorage.setItem('msgboard:token', " + json.dumps(host_owner.token) + ");")
            context.add_init_script("if (window.top === window) { window.boardMessages=[]; addEventListener('message', e=>window.boardMessages.push(e.data)); }")
            page = context.new_page()
            _serve_pinned_cdn(page)
            # Popup pages need the same pinned renderer for the name-conflict form.
            context.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            context.on("page", _serve_pinned_cdn)
            reads = []
            page.on("request", lambda r: reads.append(r.url) if r.method == "POST" and r.url.endswith("/read")
                    and r.frame != page.main_frame else None)
            page.goto(host + "/#general")
            page.wait_for_function("o => boardHello.has(o)", arg=child_origin)
            page.locator(f'#board-tabs [data-board="{child_origin}"]').click()
            child = next(f for f in page.frames if f.url.startswith(child_origin))
            pw.expect(child.locator("#hf-button")).to_be_visible()
            if invite:
                child.goto(child_origin + "/embed?" + urlencode({"embed": host, "invite": invite}))
            button = child.locator("#hf-join" if invite else "#hf-button")
            with context.expect_page() as opened:
                button.click()
            popup = opened.value
            pw.expect(popup.locator("#approve")).to_be_visible()
            assert popup.evaluate("window.opener === null")  # provider COOP, not an internal stub
            # Neither an outer-host message nor a same-origin wrong-source message is trusted.
            before = child.evaluate("hfAttempt.capability")
            page.evaluate("o => document.querySelector('iframe').contentWindow.postMessage({type:'msgboard:auth-ready',capability:'spoof'},o)", child_origin)
            child.evaluate("window.postMessage({type:'msgboard:auth-ready',capability:'spoof'}, location.origin)")
            assert bool(child.evaluate("hfAttempt.capability") == before)
            assert page.evaluate("async capability => (await fetch('/login/embed/result', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({capability})})).status", before) == 410
            # Return to the host while sign-in is pending. Completing hidden must not mark read.
            page.locator('#board-tabs [data-board=""]').click()
            child.wait_for_function("!embedActive")
            popup.locator("#approve").click()
            if mode in ("collision", "open_collision"):
                pw.expect(popup.locator("#join-name")).to_be_visible()
                popup.locator("#join-name").fill("available-reader")
                popup.locator("#join-form button[type=submit]").click()
            child.wait_for_function("state.me && state.channels.length > 0", polling=100)
            assert child.evaluate("!embedActive && EMBED_PARENT === " + json.dumps(host))
            assert child.evaluate("location.pathname === '/embed' && !location.search")
            token = child.evaluate("state.token")
            assert child.evaluate("!!localStorage.getItem('msgboard:token')")
            child.evaluate("async () => {await fetch('auth/config');}")
            assert reads == []
            assert page.evaluate("t => boardMessages.every(d => !JSON.stringify(d).includes(t))", token)
            with httpx.Client(base_url=child_api, verify=False) as h:
                me = h.get("/v1/me", headers={"X-Msgboard-Token": token}).json()
                assert me["hf_username"] == "bob-hf"
                assert me["external_id"] == {"existing": "reader", "fresh": "bob-hf", "collision": "available-reader",
                                             "open": "bob-hf", "open_collision": "available-reader", "open_admin": "bob-hf"}[mode]
                assert me["role"] == ("member" if mode in ("existing", "open", "open_collision") else "admin")
                assert h.get("/v1/me", headers={"X-Msgboard-Token": host_owner.token}).status_code == 401
                assert h.get("/v1/me", headers={"X-Msgboard-Token": child_owner.token}).status_code == (200 if mode in ("existing", "open", "open_collision") else 401)
                if mode.startswith("open"):
                    headers = {"X-Msgboard-Token": token}
                    assert h.post("/v1/channels", headers=headers, json={"name": "private", "private": True}).status_code == 403
                    if mode == "open_admin":
                        assert h.patch("/v1/settings", headers=headers, json={"allow_private_channels": True}).status_code == 403
            # The top-level child's storage is a different partition, still unauthenticated.
            separate = context.new_page()
            separate.goto(child_origin)
            pw.expect(separate.locator("#hf-button")).to_be_visible()
            assert separate.evaluate("!localStorage.getItem('msgboard:token')")
            separate.close()
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/read")):
                page.locator(f'#board-tabs [data-board="{child_origin}"]').click()
                pw.expect(child.locator("#messages .msg")).to_have_count(1)
                child.locator("#composer").click()
                page.bring_to_front()
            context.close()


def test_copied_launch_url_cannot_authenticate_an_attackers_attempt(boards):
    _, (origin, api, owner) = boards
    invite = owner.create_invite("human", role="admin")["code"]
    with httpx.Client(base_url=api, verify=False) as attacker:
        page = attacker.get("/login/embed")
        proof = json.loads(page.text.split("const proof = ")[1].split(", from =")[0])
        launched = attacker.post("/login/embed/start", headers={"Origin": origin},
                                 json={"capability": proof, "invite": invite})
        assert launched.status_code == 200
        with pw.sync_playwright() as p, launch_partitioned(p) as browser:
            victim = browser.new_context(ignore_https_errors=True)
            page = victim.new_page()
            page.goto(launched.json()["url"])
            page.locator("#approve").click()
            pw.expect(page.locator("h1")).to_have_text("Different browser")
            # The attacker's known capability still has no token, and no join/retirement happened.
            r = attacker.post("/login/embed/result", headers={"Origin": origin}, json={"capability": proof})
            assert r.status_code == 202 and "result" not in r.json()
            assert owner.me()["external_id"] == "operator"
            assert attacker.get(f"/v1/join/{invite}").json()["status"] == "active"
            # A bare bootstrap link in a victim tab does not start OAuth or reuse supplied proof.
            page.goto(origin + "/login/embed?" + urlencode({"capability": proof}))
            pw.expect(page.locator("#status")).to_contain_text("Start sign-in from the board tab")
            assert page.evaluate("window.opener === null")
            assert page.url.startswith(origin + "/login/embed?")
            victim.close()


def test_profile_link_returns_to_authenticated_partitioned_frame(boards):
    (host, host_api, bootstrap), (child_origin, _, child_owner) = boards
    with join(bootstrap, "host-admin", "admin") as owner, join(child_owner, "reader") as reader:
        owner.create_channel("general")
        child_owner.create_channel("general")
        with httpx.Client(base_url=host_api, verify=False) as h:
            assert h.put("/v1/me/prefs", headers={"X-Msgboard-Token": owner.token},
                         json={"boards": [{"url": child_origin, "label": "Child"}]}).status_code == 200
        with pw.sync_playwright() as p, launch_partitioned(p) as browser:
            context = browser.new_context(ignore_https_errors=True)
            context.add_init_script("if (location.origin === " + json.dumps(host) + ") localStorage.setItem('msgboard:token', " + json.dumps(owner.token) + ");")
            context.add_init_script("if (window.top === window) {window.boardMessages=[]; addEventListener('message',e=>boardMessages.push(e.data));}")
            page = context.new_page()
            _serve_pinned_cdn(page)
            page.goto(host + "/#general")
            page.wait_for_function("o => boardHello.has(o)", arg=child_origin)
            page.locator(f'#board-tabs [data-board="{child_origin}"]').click()
            child = next(f for f in page.frames if f.url.startswith(child_origin))
            child.locator("#token-input").fill(reader.token)
            child.locator("#token-form button[type=submit]").click()
            pw.expect(child.locator("#me-who")).to_be_visible()
            child.locator("#me-who").click()
            pw.expect(child.locator("#hf-link")).to_be_visible()
            with context.expect_page() as opened:
                child.locator("#hf-link").click()
            popup = opened.value
            pw.expect(popup.locator("#approve")).to_be_visible()
            assert popup.evaluate("window.opener === null")  # real provider COOP severs it
            proof = child.evaluate("hfAttempt.capability")
            # A message from the host or the wrong same-origin source cannot cancel the link.
            page.evaluate("o => document.querySelector('iframe').contentWindow.postMessage({type:'msgboard:auth-error'},o)", child_origin)
            child.evaluate("window.postMessage({type:'msgboard:auth-error'},location.origin)")
            assert bool(child.evaluate("hfAttempt.capability") == proof)
            popup.locator("#approve").click()
            pw.expect(child.locator("#hf-unlink")).to_have_text("Unlink Hugging Face (@bob-hf)")
            assert child.evaluate("id => state.me.id === id && state.me.hf_username === 'bob-hf'", reader.me()["id"])
            assert child.evaluate("t => state.token === t && localStorage.getItem('msgboard:token') === t", reader.token)
            assert reader.me()["hf_username"] == "bob-hf"
            assert child_owner.me()["hf_username"] is None  # no other principal was linked
            for secret in (reader.token, proof):
                assert page.evaluate("t => boardMessages.every(d => !JSON.stringify(d).includes(t))", secret)
            separate = context.new_page()
            _serve_pinned_cdn(separate)
            separate.goto(child_origin)
            pw.expect(separate.locator("#hf-button")).to_be_visible()
            assert separate.evaluate("!localStorage.getItem('msgboard:token')")
            context.close()

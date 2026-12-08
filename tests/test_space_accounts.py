from __future__ import annotations

from argparse import Namespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from msgboard.cli import cmd_init
from msgboard.config import OPERATOR_TOKEN_FILE
from msgboard.server import Board, create_app
from msgboard.space import accounts

USERS = {"code-alice": {"sub": "sub-alice", "preferred_username": "alice-hf", "name": "Alice A"},
         "code-bob": {"sub": "sub-bob", "preferred_username": "bob-hf", "name": "Bob B"},
         "code-spoof": {"sub": "sub-spoof", "preferred_username": "mallory-hf", "name": "carol-hf"},
         "code-carol": {"sub": "sub-carol", "preferred_username": "Carol-HF", "name": "Carol Admin"},
         "code-dave": {"sub": "sub-dave", "preferred_username": "dave-renamed", "name": "Dave Admin"}}


def fake_provider(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/oauth/token":
        code = parse_qs(request.content.decode())["code"][0]
        return httpx.Response(200, json={"access_token": "at-" + code}) if code in USERS else httpx.Response(400)
    if request.url.path == "/oauth/userinfo":
        return httpx.Response(200, json=USERS[request.headers["authorization"].split("at-")[1]])
    if request.url.path == "/api/users/alice-hf/overview":
        return httpx.Response(200, json={"avatarUrl": "/avatars/alice.png"})
    if request.url.path == "/avatars/alice.png":
        return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
    if request.url.path == "/api/users/bob-hf/overview":           # default avatars are SVG: not adopted
        return httpx.Response(200, json={"avatarUrl": "/avatars/bob.svg"})
    if request.url.path == "/avatars/bob.svg":
        return httpx.Response(200, content=b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    return httpx.Response(404)


PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002"
                    "0000050001e226059b0000000049454e44ae426082")


@pytest.fixture
def space(tmp_path, monkeypatch):
    monkeypatch.setenv("OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("SPACE_HOST", "example.hf.space")
    monkeypatch.setattr(accounts, "_transport", httpx.MockTransport(fake_provider))
    assert cmd_init(Namespace(data_dir=str(tmp_path))) == 0
    operator = (tmp_path / OPERATOR_TOKEN_FILE).read_text().strip()
    board = Board(tmp_path)
    app = create_app(board)
    accounts.install(app, board)
    with TestClient(app, follow_redirects=False) as client:
        client.operator = operator
        yield client
    board.close()


def oauth(client, start_url, code):
    q = parse_qs(urlparse(start_url).query)
    assert q["redirect_uri"] == ["https://example.hf.space/login/callback"]
    return client.get("/login/callback", params={"code": code, "state": q["state"][0]})


def token_from(page) -> str:
    return page.text.split('setItem("msgboard:token", "')[1].split('"')[0]


def join_person(client, name):
    h = {"X-Msgboard-Token": client.operator}
    code = client.post("/v1/invites", headers=h, json={"kind": "human"}).json()["code"]
    return client.post("/v1/join", json={"code": code, "name": name}).json()


def test_hf_sign_in_needs_a_linked_account(space):
    assert space.get("/auth/config").json() == {"hf_login": True}
    page = oauth(space, space.get("/login").headers["location"], "code-alice")
    assert page.status_code == 404 and "No account linked" in page.text     # HF alone creates nothing

    alice = join_person(space, "alice")
    h = {"X-Msgboard-Token": alice["token"]}
    linked = oauth(space, space.post("/v1/me/hf-link", headers=h).json()["url"], "code-alice")
    assert linked.status_code == 200 and "@alice-hf" in linked.text
    assert space.get("/v1/me", headers=h).json()["hf_username"] == "alice-hf"

    signed_in = oauth(space, space.get("/login").headers["location"], "code-alice")
    assert signed_in.headers["cache-control"] == "no-store"
    second = {"X-Msgboard-Token": token_from(signed_in)}
    assert space.get("/v1/me", headers=second).json()["external_id"] == "alice"
    assert space.get("/v1/me", headers=h).status_code == 200                 # the first device keeps working


def test_one_hf_account_per_person_and_unlink(space):
    alice, bob = join_person(space, "alice"), join_person(space, "bob")
    ha, hb = {"X-Msgboard-Token": alice["token"]}, {"X-Msgboard-Token": bob["token"]}
    oauth(space, space.post("/v1/me/hf-link", headers=ha).json()["url"], "code-alice")
    taken = oauth(space, space.post("/v1/me/hf-link", headers=hb).json()["url"], "code-alice")
    assert taken.status_code == 409
    space.delete("/v1/me/hf-link", headers=ha)
    assert oauth(space, space.get("/login").headers["location"], "code-alice").status_code == 404


def test_state_is_single_use_and_agents_cannot_link(space):
    alice = join_person(space, "alice")
    h = {"X-Msgboard-Token": alice["token"]}
    url = space.post("/v1/me/hf-link", headers=h).json()["url"]
    assert oauth(space, url, "code-alice").status_code == 200
    assert oauth(space, url, "code-alice").status_code == 400
    assert space.get("/login/callback", params={"code": "code-bob", "state": "forged"}).status_code == 400
    invite = space.post("/v1/invites", headers=h, json={"kind": "agent"}).json()
    agent = space.post("/v1/join", json={"code": invite["code"], "name": "bot"}).json()
    assert space.post("/v1/me/hf-link", headers={"X-Msgboard-Token": agent["token"]}).status_code == 400


def test_shared_invite_code_is_imported(space, tmp_path):
    import asyncio
    board = space.app.state.board
    asyncio.run(accounts.import_shared_invite(board, "old-shared-code-123", space.operator))
    joined = space.post("/v1/join", json={"code": "old-shared-code-123", "name": "newcomer"})
    assert joined.status_code == 201 and joined.json()["principal"]["role"] == "member"


def test_linking_hf_adopts_the_hf_picture_but_never_replaces_an_upload(space):
    alice = join_person(space, "alice")
    h = {"X-Msgboard-Token": alice["token"]}
    assert space.get("/v1/me", headers=h).json()["avatar"] is None
    oauth(space, space.post("/v1/me/hf-link", headers=h).json()["url"], "code-alice")
    me = space.get("/v1/me", headers=h).json()
    assert me["avatar"] is not None                                             # the HF picture
    assert space.get(f"/v1/principals/{me['id']}/avatar", headers=h).content == PNG

    bob = join_person(space, "bob")
    hb = {"X-Msgboard-Token": bob["token"]}
    oauth(space, space.post("/v1/me/hf-link", headers=hb).json()["url"], "code-bob")
    assert space.get("/v1/me", headers=hb).json()["avatar"] is None             # SVG default: pattern kept

    own = PNG + b"own"                                                          # an upload always wins
    space.delete(f"/v1/principals/{me['id']}/avatar", headers=h)
    assert space.put(f"/v1/principals/{me['id']}/avatar", headers=h, content=own).status_code == 200
    oauth(space, space.get("/login").headers["location"], "code-alice")         # signing in again
    assert space.get(f"/v1/principals/{me['id']}/avatar", headers=h).content == own


def test_hf_signin_does_not_rejoin_general_after_leaving(space):
    operator = {"X-Msgboard-Token": space.operator}
    general = space.post("/v1/channels", headers=operator, json={"name": "general"}).json()["id"]
    alice = join_person(space, "alice")
    pid = alice["principal"]["id"]
    h = {"X-Msgboard-Token": alice["token"]}
    assert pid in {p["id"] for p in space.get(f"/v1/channels/{general}/members", headers=operator).json()["members"]}
    oauth(space, space.post("/v1/me/hf-link", headers=h).json()["url"], "code-alice")
    assert space.delete(f"/v1/channels/{general}/members/{pid}", headers=h).status_code == 200
    signed_in = oauth(space, space.get("/login").headers["location"], "code-alice")
    assert signed_in.status_code == 200
    assert pid not in {p["id"] for p in space.get(f"/v1/channels/{general}/members", headers=operator).json()["members"]}


def person_invite(client, **extra):
    return client.post("/v1/invites", headers={"X-Msgboard-Token": client.operator},
                       json={"kind": "human", **extra}).json()["code"]


@pytest.mark.parametrize("role", ["member", "admin"])
def test_join_with_hf_from_the_invite_link(space, role):
    code = person_invite(space, role=role)
    page = oauth(space, space.get("/login", params={"invite": code}).headers["location"], "code-alice")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    h = {"X-Msgboard-Token": token_from(page)}
    me = space.get("/v1/me", headers=h).json()
    assert (me["external_id"], me["display_name"], me["hf_username"]) == ("alice-hf", "Alice A", "alice-hf")
    assert me["role"] == role
    assert space.get("/v1/me", headers={"X-Msgboard-Token": space.operator}).status_code == (401 if role == "admin" else 200)
    assert space.get(f"/v1/principals/{me['id']}/avatar", headers=h).content == PNG        # the HF picture
    again = oauth(space, space.get("/login").headers["location"], "code-alice")            # sign in elsewhere
    assert space.get("/v1/me", headers={"X-Msgboard-Token": token_from(again)}).json()["id"] == me["id"]


def test_join_with_hf_when_already_linked_signs_in_and_keeps_the_invite(space):
    alice = join_person(space, "alice")
    oauth(space, space.post("/v1/me/hf-link", headers={"X-Msgboard-Token": alice["token"]}).json()["url"], "code-alice")
    code = person_invite(space, max_uses=1)
    page = oauth(space, space.get("/login", params={"invite": code}).headers["location"], "code-alice")
    assert space.get("/v1/me", headers={"X-Msgboard-Token": token_from(page)}).json()["external_id"] == "alice"
    assert space.get(f"/v1/join/{code}").json()["status"] == "active"                       # not used up


def test_join_with_hf_when_the_name_is_taken_asks_for_another(space):
    join_person(space, "alice-hf")
    code = person_invite(space)
    page = oauth(space, space.get("/login", params={"invite": code}).headers["location"], "code-alice")
    assert page.status_code == 303
    q = parse_qs(urlparse(page.headers["location"]).query)
    assert q["invite"] == [code] and q["hf_user"] == ["alice-hf"]
    ticket = q["hf"][0]
    taken = space.post("/v1/join/hf", json={"ticket": ticket, "code": code, "name": "alice-hf"})
    assert taken.status_code == 409                                                        # the ticket survives
    joined = space.post("/v1/join/hf", json={"ticket": ticket, "name": "alice2"})
    assert joined.status_code == 201
    me = space.get("/v1/me", headers={"X-Msgboard-Token": joined.json()["token"]}).json()
    assert (me["external_id"], me["display_name"], me["hf_username"]) == ("alice2", "Alice A", "alice-hf")
    assert space.post("/v1/join/hf", json={"ticket": ticket, "name": "alice3"}).status_code == 410   # single use
    assert space.post("/v1/join/hf", json={"ticket": "forged", "name": "alice3"}).status_code == 410


def test_join_with_hf_needs_a_valid_people_invite(space):
    page = oauth(space, space.get("/login", params={"invite": "not-a-real-code"}).headers["location"], "code-alice")
    assert page.status_code == 404 and "No account linked" not in page.text
    agent_code = space.post("/v1/invites", headers={"X-Msgboard-Token": space.operator}, json={"kind": "agent"}).json()["code"]
    page = oauth(space, space.get("/login", params={"invite": agent_code}).headers["location"], "code-bob")
    assert page.status_code == 400
    assert oauth(space, space.get("/login").headers["location"], "code-bob").status_code == 404   # nothing was created


def _make_open_space(tmp_path, monkeypatch, *, admin_users="", admin_subs="", allow_private=None):
    monkeypatch.setenv("OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("SPACE_HOST", "example.hf.space")
    monkeypatch.setenv("MSGBOARD_HF_OPEN_SIGNUP", "1")
    if admin_users:
        monkeypatch.setenv("MSGBOARD_HF_ADMIN_USERS", admin_users)
    else:
        monkeypatch.delenv("MSGBOARD_HF_ADMIN_USERS", raising=False)
    if admin_subs:
        monkeypatch.setenv("MSGBOARD_HF_ADMIN_SUBS", admin_subs)
    else:
        monkeypatch.delenv("MSGBOARD_HF_ADMIN_SUBS", raising=False)
    if allow_private is None:
        monkeypatch.delenv("MSGBOARD_ALLOW_PRIVATE_CHANNELS", raising=False)
    else:
        monkeypatch.setenv("MSGBOARD_ALLOW_PRIVATE_CHANNELS", "true" if allow_private else "false")
    monkeypatch.setattr(accounts, "_transport", httpx.MockTransport(fake_provider))
    assert cmd_init(Namespace(data_dir=str(tmp_path))) == 0
    operator = (tmp_path / OPERATOR_TOKEN_FILE).read_text().strip()
    board = Board(tmp_path)
    app = create_app(board)
    accounts.install(app, board)
    return board, app, operator


def test_open_hf_signup_admin_binding_and_private_channel_lockout(tmp_path, monkeypatch):
    board, app, operator = _make_open_space(
        tmp_path, monkeypatch, admin_users="carol-hf", admin_subs="sub-dave", allow_private=False)
    try:
        with TestClient(app, follow_redirects=False) as client:
            client.operator = operator
            op = {"X-Msgboard-Token": operator}
            assert client.get("/auth/config").json() == {"hf_login": True, "hf_open_signup": True}
            # Anonymous callers never see board data.
            assert client.get("/v1/me").status_code == 401
            assert client.get("/v1/channels").status_code == 401

            general = client.post("/v1/channels", headers=op, json={"name": "general"}).json()["id"]
            assert client.post("/v1/channels", headers=op, json={"name": "op-priv", "private": True}).status_code == 403

            # First ordinary HF visitor (even with a display name matching an admin handle) stays a member.
            spoof_page = oauth(client, client.get("/login").headers["location"], "code-spoof")
            assert spoof_page.status_code == 200
            spoof_h = {"X-Msgboard-Token": token_from(spoof_page)}
            spoof_me = client.get("/v1/me", headers=spoof_h).json()
            assert (spoof_me["external_id"], spoof_me["role"], spoof_me["hf_username"]) == ("mallory-hf", "member", "mallory-hf")
            assert client.get("/v1/me", headers=op).status_code == 200  # ordinary visitor never retires bootstrap
            assert client.post("/v1/channels", headers=spoof_h, json={"name": "m-priv", "private": True}).status_code == 403
            assert client.post("/v1/channels", headers=spoof_h, json={"name": "m-pub"}).status_code == 201
            assert spoof_me["id"] in {m["id"] for m in client.get(f"/v1/channels/{general}/members", headers=op).json()["members"]}

            # Returning HF visitor reuses their identity and does not rejoin #general after leaving.
            assert client.delete(f"/v1/channels/{general}/members/{spoof_me['id']}", headers=spoof_h).status_code == 200
            again = oauth(client, client.get("/login").headers["location"], "code-spoof")
            assert client.get("/v1/me", headers={"X-Msgboard-Token": token_from(again)}).json()["id"] == spoof_me["id"]
            assert spoof_me["id"] not in {m["id"] for m in client.get(f"/v1/channels/{general}/members", headers=op).json()["members"]}

            # Name collision on open signup issues a single-use ticket and ignores client-supplied role.
            join_person(client, "bob-hf")
            taken_page = oauth(client, client.get("/login").headers["location"], "code-bob")
            assert taken_page.status_code == 303
            q = parse_qs(urlparse(taken_page.headers["location"]).query)
            assert "invite" not in q and q["hf_user"] == ["bob-hf"]
            ticket = q["hf"][0]
            assert client.post("/v1/join/hf", json={"ticket": ticket, "name": "bob-hf"}).status_code == 409
            bob_joined = client.post("/v1/join/hf", json={"ticket": ticket, "name": "bob2", "role": "admin"})
            assert bob_joined.status_code == 201
            bob_me = client.get("/v1/me", headers={"X-Msgboard-Token": bob_joined.json()["token"]}).json()
            assert (bob_me["external_id"], bob_me["role"], bob_me["hf_username"]) == ("bob2", "member", "bob-hf")
            assert client.post("/v1/join/hf", json={"ticket": ticket, "name": "bob3"}).status_code == 410

            # Provider-verified preferred_username admin (case-insensitive) gets admin and retires bootstrap.
            carol_page = oauth(client, client.get("/login").headers["location"], "code-carol")
            assert carol_page.status_code == 200
            carol_h = {"X-Msgboard-Token": token_from(carol_page)}
            carol_me = client.get("/v1/me", headers=carol_h).json()
            assert (carol_me["external_id"], carol_me["role"], carol_me["hf_username"]) == ("Carol-HF", "admin", "Carol-HF")
            assert client.get("/v1/me", headers=op).status_code == 401  # bootstrap retired
            # Even verified admins cannot create private channels or flip the locked policy on.
            assert client.post("/v1/channels", headers=carol_h, json={"name": "c-priv", "private": True}).status_code == 403
            assert client.patch("/v1/settings", headers=carol_h, json={"allow_private_channels": True}).status_code == 403
            assert client.post("/v1/channels", headers=carol_h, json={"name": "c-pub"}).status_code == 201

            # Provider-verified immutable OIDC `sub` also grants admin even if username changed.
            dave_page = oauth(client, client.get("/login").headers["location"], "code-dave")
            assert dave_page.status_code == 200
            dave_h = {"X-Msgboard-Token": token_from(dave_page)}
            dave_me = client.get("/v1/me", headers=dave_h).json()
            assert (dave_me["external_id"], dave_me["role"], dave_me["hf_username"]) == ("dave-renamed", "admin", "dave-renamed")
            assert client.post("/v1/channels", headers=dave_h, json={"name": "d-priv", "private": True}).status_code == 403

            # Disabled accounts cannot create a duplicate account by logging in again.
            assert client.patch(f"/v1/principals/{bob_me['id']}", headers=carol_h, json={"disabled": True}).status_code == 200
            assert oauth(client, client.get("/login").headers["location"], "code-bob").status_code == 403
    finally:
        board.close()


def test_open_hf_signup_and_private_channel_policy_ui(tmp_path, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    import os
    import threading
    import time
    import uvicorn
    from .conftest import free_port

    port = free_port()
    board, app, operator = _make_open_space(
        tmp_path, monkeypatch, admin_users="carol-hf", allow_private=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base}/v1/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)
        httpx.post(f"{base}/v1/channels", headers={"X-Msgboard-Token": operator}, json={"name": "general"}).raise_for_status()

        # Perform mocked OAuth sign-ins through the real HTTP server to obtain real session tokens.
        def sign_in(code):
            r = httpx.get(f"{base}/login", follow_redirects=False)
            state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
            cb = httpx.get(f"{base}/login/callback", params={"code": code, "state": state}, follow_redirects=False)
            assert cb.status_code == 200
            return token_from(cb)

        member_tok = sign_in("code-alice")
        admin_tok = sign_in("code-carol")

        with pw.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
            # 1. Anonymous entry shows HF sign-in without asking for an invite link.
            ctx = browser.new_context(viewport={"width": 1280, "height": 850})
            page = ctx.new_page()
            page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page.goto(base + "/")
            pw.expect(page.locator("#hf-button")).to_be_visible()
            pw.expect(page.locator("#login-box")).to_contain_text("Sign in with your Hugging Face account")
            pw.expect(page.locator("#login-box")).not_to_contain_text("invite link")
            ctx.close()

            # 2. Name-taken open HF signup redirects to /?hf=<ticket> and lets the person pick a handle.
            inv = httpx.post(f"{base}/v1/invites", headers={"X-Msgboard-Token": admin_tok}, json={"kind": "human"}).json()
            httpx.post(f"{base}/v1/join", json={"code": inv["code"], "name": "bob-hf"}).raise_for_status()
            r = httpx.get(f"{base}/login", follow_redirects=False)
            state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
            cb = httpx.get(f"{base}/login/callback", params={"code": "code-bob", "state": state}, follow_redirects=False)
            assert cb.status_code == 303
            ctx = browser.new_context(viewport={"width": 1280, "height": 850})
            page = ctx.new_page()
            page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page.goto(base + cb.headers["location"])
            pw.expect(page.locator("#join-name")).to_be_visible()
            page.fill("#join-name", "bob-browser")
            page.click('#join-form button[type="submit"]')
            pw.expect(page.locator("#new-channel")).to_be_visible()
            ctx.close()

            # 3. Both member and admin UI hide the private-channel toggle; admin Settings shows it locked off.
            for tok, is_admin in ((member_tok, False), (admin_tok, True)):
                ctx = browser.new_context(viewport={"width": 1280, "height": 850})
                ctx.add_init_script(f"localStorage.setItem('msgboard:token', {tok!r})")
                page = ctx.new_page()
                page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
                page.goto(base + "/")
                pw.expect(page.locator("#new-channel")).to_be_visible()
                page.locator("#new-channel").click()
                page.get_by_role("menuitem", name="New channel…").click()
                pw.expect(page.locator("#channel-dialog")).to_be_visible()
                pw.expect(page.locator("#private-row")).to_be_hidden()
                page.locator("#channel-cancel").click()
                if is_admin:
                    page.locator("#settings-open").click()
                    page.locator('[data-tab="board"]').click()
                    pw.expect(page.locator("#set-private")).not_to_be_checked()
                    pw.expect(page.locator("#set-private")).to_be_disabled()
                    pw.expect(page.locator("#sbody")).to_contain_text("Disabled by server configuration")
                ctx.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        board.close()

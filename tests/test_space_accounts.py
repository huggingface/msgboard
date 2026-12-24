from __future__ import annotations

import json
import re
import time
from argparse import Namespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from msgboard.cli import cmd_init
from msgboard.config import OPERATOR_TOKEN_FILE
from msgboard.server import Board, create_app
from msgboard.space import accounts

USERS = {"code-alice": {"preferred_username": "alice-hf", "name": "Alice A"},
         "code-bob": {"preferred_username": "bob-hf", "name": "Bob B"}}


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
    with TestClient(app, base_url="https://example.hf.space", follow_redirects=False) as client:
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
    with TestClient(space.app, base_url="https://example.hf.space") as other_browser:
        assert other_browser.post("/v1/join/hf", json={"ticket": ticket, "name": "stolen"}).status_code == 403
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


def embed_attempt(client, invite=None):
    page = client.get("/login/embed")
    proof = json.loads(page.text.split("const proof = ")[1].split(", from =")[0])
    started = client.post("/login/embed/start", headers={"Origin": "https://example.hf.space"},
                          json={"capability": proof, "invite": invite})
    assert started.status_code == 200
    return proof, started.json()["url"]


def test_oauth_is_browser_bound_before_invite_link_or_bootstrap_changes(space, monkeypatch):
    """An attacker-known launch/state/capability cannot collect a victim's authentication."""
    calls = []
    def provider(request):
        calls.append(request.url.path)
        return fake_provider(request)
    monkeypatch.setattr(accounts, "_transport", httpx.MockTransport(provider))
    alice = join_person(space, "alice")
    invite = person_invite(space, role="admin")
    proof, embedded = embed_attempt(space, invite)
    linking = space.post("/v1/me/hf-link", headers={"X-Msgboard-Token": alice["token"]}).json()["url"]
    standalone = space.get("/login", params={"invite": invite}).headers["location"]
    with TestClient(space.app, base_url="https://example.hf.space", follow_redirects=False) as victim:
        # Forging Origin does not supply the attacker's HttpOnly cookie in the victim browser.
        r = victim.post("/login/embed/start", headers={"Origin": "https://example.hf.space"},
                        json={"capability": proof, "invite": invite})
        assert r.status_code == 403
        for url in (embedded, linking, standalone):
            assert oauth(victim, url, "code-bob").status_code == 403
        # A bare bootstrap URL always creates a fresh capability, never reuses the supplied one.
        page = victim.get("/login/embed", params={"capability": proof})
        other = json.loads(page.text.split("const proof = ")[1].split(", from =")[0])
        assert bool(other != proof)
    assert calls == []  # rejected before even the provider exchange, let alone identity changes
    h = {"X-Msgboard-Token": space.operator}
    assert space.get("/v1/me", headers=h).status_code == 200  # bootstrap has not retired
    assert space.get(f"/v1/join/{invite}").json()["status"] == "active"
    assert space.get("/v1/me", headers={"X-Msgboard-Token": alice["token"]}).json()["hf_username"] is None
    assert {p["external_id"] for p in space.get("/v1/principals", headers=h).json()["principals"]} == {"operator", "alice"}


def test_embedded_claims_are_private_single_use_cancelled_and_expiring(space, monkeypatch):
    origin = {"Origin": "https://example.hf.space"}
    def request(path, proof, headers=origin):
        return space.post("/login/embed/" + path, headers=headers, json={"capability": proof})
    invite = person_invite(space, role="admin")
    proof, url = embed_attempt(space, invite)
    assert request("result", proof, {"Origin": "https://outer.example"}).status_code == 403
    assert request("result", "unknown").status_code == 410
    assert request("result", proof).status_code == 202
    response = oauth(space, url, "code-alice")
    assert response.status_code == 200 and "localStorage.setItem" not in response.text
    result = request("result", proof).json()
    assert result["status"] == "done"
    assert space.get("/v1/me", headers={"X-Msgboard-Token": result["result"]["token"]}).json()["role"] == "admin"
    assert space.get("/v1/me", headers={"X-Msgboard-Token": space.operator}).status_code == 401
    assert request("result", proof).status_code == 410
    assert oauth(space, url, "code-alice").status_code == 400

    proof, url = embed_attempt(space)
    assert request("cancel", proof).status_code == 200
    assert oauth(space, url, "code-alice").status_code == 410
    assert request("result", proof).status_code == 410
    proof, url = embed_attempt(space)
    assert oauth(space, url, "").status_code == 400
    assert request("result", proof).json()["status"] == "error"
    assert request("result", proof).status_code == 410

    proof, url = embed_attempt(space)
    now = time.time()
    # Advance the external wall clock; keep the real board, state, cookies and endpoints.
    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: now + accounts.LOGIN_TTL + 1)
        assert oauth(space, url, "code-alice").status_code == 400
        assert request("result", proof).status_code == 410


def test_simultaneous_embedded_attempts_keep_their_own_identity(space):
    attempts = [embed_attempt(space, person_invite(space)) for _ in range(2)]
    for (_, url), code in zip(attempts, ("code-alice", "code-bob")):
        assert oauth(space, url, code).status_code == 200
    for (proof, _), username in zip(reversed(attempts), ("bob-hf", "alice-hf")):
        result = space.post("/login/embed/result", headers={"Origin": "https://example.hf.space"},
                            json={"capability": proof}).json()
        assert result["status"] == "done"
        me = space.get("/v1/me", headers={"X-Msgboard-Token": result["result"]["token"]}).json()
        assert me["hf_username"] == username


def test_embedded_link_binds_authenticated_principal_and_callback_browser(space):
    alice, bob = join_person(space, "alice"), join_person(space, "bob")
    origin = {"Origin": "https://example.hf.space"}
    page = space.get("/login/embed")
    proof = json.loads(page.text.split("const proof = ")[1].split(", from =")[0])
    body = {"capability": proof, "principal_id": bob["principal"]["id"]}
    assert space.post("/v1/me/hf-link", headers=origin, json=body).status_code == 401
    headers = {**origin, "X-Msgboard-Token": alice["token"]}
    assert space.post("/v1/me/hf-link", headers=headers, json=body).json() == {"embedded": True}
    # Caller-supplied principal ids are ignored; another principal cannot rebind the attempt.
    assert space.post("/v1/me/hf-link", headers={**origin, "X-Msgboard-Token": bob["token"]}, json=body).status_code == 409
    url = space.post("/login/embed/start", headers=origin, json={"capability": proof}).json()["url"]
    with TestClient(space.app, base_url="https://example.hf.space", follow_redirects=False) as other:
        assert oauth(other, url, "code-alice").status_code == 403
    for person in (alice, bob):
        assert space.get("/v1/me", headers={"X-Msgboard-Token": person["token"]}).json()["hf_username"] is None
    assert oauth(space, url, "code-alice").status_code == 200
    result = space.post("/login/embed/result", headers=origin, json={"capability": proof}).json()
    assert result["result"] == {"linked": True, "principal_id": alice["principal"]["id"], "hf_username": "alice-hf"}
    assert "token" not in result["result"]
    assert space.get("/v1/me", headers={"X-Msgboard-Token": alice["token"]}).json()["hf_username"] == "alice-hf"
    assert space.get("/v1/me", headers={"X-Msgboard-Token": bob["token"]}).json()["hf_username"] is None
    assert oauth(space, url, "code-alice").status_code == 400


ORIGIN = {"Origin": "https://example.hf.space"}


def confirmation_form(page):
    assert page.status_code == 200 and "location" not in page.headers
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["content-security-policy"] == "frame-ancestors 'none'; base-uri 'none'"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["cache-control"] == "no-store"
    cookie = page.headers["set-cookie"]
    assert cookie.startswith("__Host-msgboard-confirm-")
    assert all(attr in cookie.lower() for attr in ("httponly", "secure", "samesite=lax", "path=/"))
    return {"csrf": re.search(r'name="csrf" value="([^"]+)"', page.text)[1]}


def test_handoff_confirm_in_another_browser_and_claim_once(space):
    alice = join_person(space, "alice")
    headers = {"X-Msgboard-Token": alice["token"]}
    oauth(space, space.post("/v1/me/hf-link", headers=headers).json()["url"], "code-alice")
    response = space.post("/login/handoff", headers=ORIGIN)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    attempt = response.json()
    assert attempt["expires_in"] == accounts.LOGIN_TTL
    assert re.fullmatch(r"[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{4}-[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{4}", attempt["user_code"])
    url, proof = attempt["url"], {"capability": attempt["capability"]}
    assert url.startswith("https://example.hf.space/login/confirm/") and "?" not in url
    assert space.post("/login/embed/start", headers=ORIGIN, json=proof).status_code == 403
    assert space.post("/v1/me/hf-link", headers={**ORIGIN, **headers}, json=proof).status_code == 409

    def poll():
        return space.post("/login/embed/result", headers=ORIGIN, json=proof)

    with TestClient(space.app, base_url=ORIGIN["Origin"], follow_redirects=False) as browser:
        page = browser.get(url)
        form = confirmation_form(page)
        assert attempt["user_code"] in page.text
        assert bool(attempt["capability"] not in url + page.text)
        # Missing cookie, another browser's cookie, and a mismatched form are all refused.
        assert space.post(url, data=form).status_code == 403
        confirmation_form(space.get(url))
        assert space.post(url, data=form).status_code == 403
        assert browser.post(url, data={"csrf": "wrong"}).status_code == 403
        assert browser.post(url, data=form, headers={"Origin": "https://outer.example"}).status_code == 403
        assert poll().json() == {"status": "waiting"}
        redirect = browser.post(url, data=form)
        assert redirect.status_code == 303 and redirect.headers["cache-control"] == "no-store"
        auth = redirect.headers["location"]
        assert auth.startswith("https://huggingface.co/oauth/authorize?")
        assert bool(attempt["capability"] not in auth)
        assert browser.post(url, data=form).status_code == 409
        assert oauth(space, auth, "code-alice").status_code == 403
        assert poll().json() == {"status": "pending"}
        done = oauth(browser, auth, "code-alice")
        assert done.status_code == 200 and "localStorage" not in done.text
        assert "close this tab" in done.text
    claim = poll()
    assert claim.headers["cache-control"] == "no-store" and claim.json()["status"] == "done"
    token = claim.json()["result"]["token"]
    assert space.get("/v1/me", headers={"X-Msgboard-Token": token}).json()["external_id"] == "alice"
    assert poll().status_code == space.get(url).status_code == 410


def test_handoff_validation_cancel_expiry_and_unlinked_error(space, monkeypatch):
    for headers in ({}, {"Origin": "https://outer.example"}):
        assert space.post("/login/handoff", headers=headers).status_code == 403
    for body in ([], {"mode": "other"}, {"mode": "join"}, {"invite": 1}, {"invite": " "},
                 {"mode": "link", "invite": "code"}, {"mode": "signin", "invite": "code"}):
        assert space.post("/login/handoff", headers=ORIGIN, json=body).status_code == 400
    assert space.post("/login/handoff", headers=ORIGIN, json={"mode": "link", "principal_id": 1}).status_code == 401

    invite = person_invite(space, role="admin")
    for scenario in ("cancel", "expire", "pending", "unlinked"):
        body = {} if scenario == "unlinked" else {"invite": invite}
        attempt = space.post("/login/handoff", headers=ORIGIN, json=body).json()
        proof = {"capability": attempt["capability"]}
        url = attempt["url"]
        form = confirmation_form(space.get(url))
        if scenario in ("pending", "unlinked"):
            start = space.post(url, data=form).headers["location"]
        if scenario in ("cancel", "pending"):
            assert space.post("/login/embed/cancel", headers=ORIGIN, json=proof).status_code == 200
            if scenario == "pending":
                assert oauth(space, start, "code-bob").status_code == 410
        if scenario == "unlinked":
            assert oauth(space, start, "code-bob").status_code == 404
            error = space.post("/login/embed/result", headers=ORIGIN, json=proof).json()
            assert error["status"] == "error" and "@bob-hf" in error["message"]
        with monkeypatch.context() as clock:
            if scenario == "expire":
                now = time.time()
                clock.setattr(time, "time", lambda: now + accounts.LOGIN_TTL + 1)
            assert space.get(url).status_code == space.post(url, data=form).status_code == 410
            assert space.post("/login/embed/result", headers=ORIGIN, json=proof).status_code == 410
        assert space.get(f"/v1/join/{invite}").json()["status"] == "active"

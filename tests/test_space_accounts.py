from __future__ import annotations

import json
import time
from argparse import Namespace
from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from msgboard.auth import new_token
from msgboard.cli import cmd_init
from msgboard.config import OPERATOR_TOKEN_FILE
from msgboard.server import Board, create_app
from msgboard.space import accounts
from msgboard.space.app import ensure_board

USERS = {"code-alice": {"preferred_username": "alice-hf", "name": "Alice A", "sub": "user-a"},
         "code-bob": {"preferred_username": "bob-hf", "name": "Bob B", "sub": "user-b"}}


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


@contextmanager
def running_space(tmp_path, monkeypatch, operator):
    monkeypatch.setenv("OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("SPACE_HOST", "example.hf.space")
    monkeypatch.setattr(accounts, "_transport", httpx.MockTransport(fake_provider))
    board = Board(tmp_path)
    app = create_app(board)
    accounts.install(app, board)
    with TestClient(app, base_url="https://example.hf.space", follow_redirects=False) as client:
        client.operator = operator
        yield client
    board.close()


@pytest.fixture
def space(tmp_path, monkeypatch):
    assert cmd_init(Namespace(data_dir=str(tmp_path))) == 0
    with running_space(tmp_path, monkeypatch, (tmp_path / OPERATOR_TOKEN_FILE).read_text().strip()) as client:
        yield client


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


def test_reserved_owner_signs_in_without_an_invite_and_keeps_the_setup_account(tmp_path, monkeypatch):
    operator = new_token()[1]
    monkeypatch.setenv("MSGBOARD_HF_OWNER", json.dumps({"username": "alice-hf", "sub": "user-a"}))
    ensure_board(tmp_path, operator)
    h = {"X-Msgboard-Token": operator}

    def login(code):
        return oauth(client, client.get("/login").headers["location"], code)

    # A changed setting cannot retarget even an unclaimed board.
    monkeypatch.setenv("MSGBOARD_HF_OWNER", json.dumps({"username": "bob-hf", "sub": "user-b"}))
    ensure_board(tmp_path, operator)
    with running_space(tmp_path, monkeypatch, operator) as client:
        setup = client.get("/v1/me", headers=h).json()
        pid = setup["id"]
        assert setup["hf_owner"] and not setup.get("can_claim_operator")
        assert client.post("/v1/invites", headers=h, json={
            "kind": "human", "role": "admin", "claim_operator": True}).status_code == 403
        assert client.post(f"/v1/principals/{pid}/signin-link", headers=h).status_code == 403
        assert login("code-bob").status_code == 404
        monkeypatch.setitem(USERS, "no-id", {"preferred_username": "alice-hf"})
        monkeypatch.setitem(USERS, "wrong-id", {"preferred_username": "ALICE-HF", "sub": "user-b"})
        for code in ("no-id", "wrong-id"):
            assert login(code).status_code == 403
        assert client.get("/v1/invites", headers=h).json()["invites"] == []
        code = client.post("/v1/invites", headers=h, json={"kind": "agent"}).json()["code"]
        for name in ("Alice-HF", "operator"):
            assert client.post("/v1/join", json={"code": code, "name": name}).status_code == 409
        agent = client.post("/v1/join", json={"code": code, "name": "helper"}).json()
        agent_h = {"X-Msgboard-Token": agent["token"]}
        assert client.get("/v1/me", headers=agent_h).json()["owner"]["id"] == pid

        first = {"X-Msgboard-Token": token_from(login("code-alice"))}
        me = client.get("/v1/me", headers=first).json()
        assert (me["id"], me["role"], me["external_id"], me["hf_username"]) == (pid, "admin", "alice-hf", "alice-hf")
        assert client.get("/v1/me", headers=h).status_code == 401
        assert client.get("/v1/me", headers=agent_h).json()["owner"]["id"] == pid
        assert client.delete("/v1/me/hf-link", headers=first).status_code == 403
        assert login("wrong-id").status_code == 403
        people = client.get("/v1/principals", headers=first).json()["principals"]
        assert [p["id"] for p in people if p["identity_type"] == "user"] == [pid]

    replacement = new_token()[1]
    monkeypatch.delenv("MSGBOARD_HF_OWNER")
    ensure_board(tmp_path, replacement)
    with running_space(tmp_path, monkeypatch, replacement) as client:
        assert client.get("/v1/me", headers={"X-Msgboard-Token": replacement}).status_code == 401
        monkeypatch.setitem(USERS, "renamed", {"preferred_username": "new-alice", "sub": "user-a"})
        proof, url = embed_attempt(client)
        assert oauth(client, url, "renamed").status_code == 200
        result = client.post("/login/embed/result", headers={"Origin": "https://example.hf.space"},
                             json={"capability": proof}).json()["result"]
        assert result["principal"]["id"] == pid
        assert client.get("/v1/me", headers=first).json()["hf_username"] == "new-alice"
        assert client.get("/v1/me", headers=agent_h).json()["owner"]["id"] == pid
        monkeypatch.setitem(USERS, "reused-name", {"preferred_username": "new-alice", "sub": "user-b"})
        assert login("reused-name").status_code == 403


def test_renamed_hf_owner_does_not_take_an_existing_alias(tmp_path, monkeypatch):
    operator = new_token()[1]
    monkeypatch.setenv("MSGBOARD_HF_OWNER", json.dumps({"username": "alice-hf", "sub": "user-a"}))
    ensure_board(tmp_path, operator)
    with running_space(tmp_path, monkeypatch, operator) as client:
        setup = {"X-Msgboard-Token": operator}
        pid = client.get("/v1/me", headers=setup).json()["id"]
        member = {"X-Msgboard-Token": join_person(client, "member")["token"]}
        url = client.post("/v1/me/hf-link", headers=member).json()["url"]
        assert oauth(client, url, "code-bob").status_code == 200
        monkeypatch.setitem(USERS, "renamed", {"preferred_username": "bob-hf", "sub": "user-a"})
        for code in ("renamed", "code-alice", "renamed"):
            page = oauth(client, client.get("/login").headers["location"], code)
            me = client.get("/v1/me", headers={"X-Msgboard-Token": token_from(page)}).json()
            assert (me["id"], me["external_id"], me["role"]) == (pid, "alice-hf", "admin")
            assert me["hf_username"] == ("alice-hf" if code == "code-alice" else None)
            assert client.get("/v1/me", headers=member).json()["hf_username"] == "bob-hf"
            assert client.get("/v1/me", headers=setup).status_code == 401


def test_owner_reservation_cannot_be_claimed_through_a_member_invite_or_profile(tmp_path, monkeypatch):
    operator = new_token()[1]
    monkeypatch.setenv("MSGBOARD_HF_OWNER", json.dumps({"username": "alice-hf", "sub": "user-a"}))
    ensure_board(tmp_path, operator)
    with running_space(tmp_path, monkeypatch, operator) as client:
        code = person_invite(client, role="admin")
        assert client.post("/v1/join", json={"code": code, "name": "Alice-HF"}).status_code == 409
        member = client.post("/v1/join", json={"code": code, "name": "member"}).json()
        for token, provider in ((member["token"], "code-alice"), (operator, "code-bob")):
            start = client.post("/v1/me/hf-link", headers={"X-Msgboard-Token": token}).json()["url"]
            assert oauth(client, start, provider).status_code == 403
        incoming = person_invite(client, max_uses=1)
        page = oauth(client, client.get("/login?invite=" + incoming).headers["location"], "code-alice")
        me = client.get("/v1/me", headers={"X-Msgboard-Token": token_from(page)}).json()
        assert me["hf_owner"] and me["role"] == "admin"
        assert client.get("/v1/join/" + incoming).json()["status"] == "active"
        other = {"X-Msgboard-Token": member["token"]}
        target = f"/v1/principals/{me['id']}"
        for change in ({"role": "member"}, {"disabled": True}):
            assert client.patch(target, headers=other, json=change).status_code == 403
        for action in ("/suspend", "/signin-link"):
            assert client.post(target + action, headers=other).status_code == 403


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
    code = person_invite(space, role=role, claim_operator=role == "admin")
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

    claim = person_invite(space, role="admin", claim_operator=True)
    page = oauth(space, space.get("/login?invite=" + claim).headers["location"], "code-alice")
    assert page.status_code == 409 and "Owner setup is still pending" in page.text
    assert space.get(f"/v1/join/{claim}").json()["status"] == "active"
    assert space.get("/v1/me", headers={"X-Msgboard-Token": space.operator}).status_code == 200


def test_claim_invalidates_pending_profile_links(space):
    h = {"X-Msgboard-Token": space.operator}
    standalone = space.post("/v1/me/hf-link", headers=h).json()["url"]
    origin = {"Origin": "https://example.hf.space"}
    page = space.get("/login/embed")
    proof = json.loads(page.text.split("const proof = ")[1].split(", from =")[0])
    body = {"capability": proof}
    assert space.post("/v1/me/hf-link", headers={**h, **origin}, json=body).status_code == 200
    embedded = space.post("/login/embed/start", headers=origin, json=body).json()["url"]
    claim = person_invite(space, role="admin", claim_operator=True)
    signed = oauth(space, space.get("/login?invite=" + claim).headers["location"], "code-alice")
    owner = {"X-Msgboard-Token": token_from(signed)}
    assert space.get("/v1/me", headers=h).status_code == 401
    for url in (standalone, embedded):
        assert oauth(space, url, "code-bob").status_code == 401
        assert space.get("/v1/me", headers=owner).json()["hf_username"] == "alice-hf"
    assert oauth(space, space.get("/login").headers["location"], "code-bob").status_code == 404


@pytest.mark.parametrize("claim", [False, True])
def test_join_with_hf_when_the_name_is_taken_asks_for_another(space, claim):
    member = {"X-Msgboard-Token": join_person(space, "alice-hf")["token"]}
    path = "/v1/storage/alice-hf/note.txt"
    space.put(path, headers=member, content=b"member file").raise_for_status()
    code = person_invite(space, role="admin", claim_operator=True) if claim else person_invite(space)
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
    assert space.get(path, headers=member).content == b"member file"
    space.put(path, headers=member, content=b"updated").raise_for_status()
    assert space.get(path, headers=member).content == b"updated"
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
    invite = person_invite(space, role="admin", claim_operator=True)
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

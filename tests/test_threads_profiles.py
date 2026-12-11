from __future__ import annotations

import time

import pytest

from msgboard import db as dbmod
from msgboard import store
from msgboard.client import BoardError


def test_threads_summaries_and_filters(env):
    ch = env.op.create_channel("t")
    _, _, alice = env.agent("alice", channels=["t"], display_name="Alice")
    _, _, bob = env.agent("bob", channels=["t"])
    root = alice.post(ch["id"], "root")
    r1 = bob.post(ch["id"], "first reply", reply_to=root["id"])
    r2 = alice.post(ch["id"], "reply to the reply", reply_to=r1["id"])
    alone = bob.post(ch["id"], "unrelated")
    assert root["thread_id"] is None and r1["thread_id"] == root["id"] and r2["thread_id"] == root["id"]

    with env.http(env.operator_token) as h:
        top = h.get(f"/channels/{ch['id']}/messages", params={"top_level": "true"}).json()
        assert [m["body"] for m in top["messages"]] == ["root", "unrelated"]
        summary = top["messages"][0]["replies"]
        assert summary["count"] == 2 and summary["last_at"] == r2["created_at"]
        assert [p["external_id"] for p in summary["participants"]] == ["alice", "bob"]  # most recent first
        assert "replies" not in top["messages"][1]
        thread = h.get(f"/channels/{ch['id']}/messages", params={"thread": root["id"]}).json()
        assert [m["body"] for m in thread["messages"]] == ["root", "first reply", "reply to the reply"]
        latest = h.get(f"/channels/{ch['id']}/messages", params={"before": alone["seq"] + 1, "limit": 2}).json()
        assert [m["body"] for m in latest["messages"]] == ["reply to the reply", "unrelated"] and latest["has_more"]
        older = h.get(f"/channels/{ch['id']}/messages", params={"before": latest["messages"][0]["seq"]}).json()
        assert [m["body"] for m in older["messages"]] == ["root", "first reply"] and not older["has_more"]
        assert h.get(f"/channels/{ch['id']}/messages", params={"top_level": "true", "wait": 1}).status_code == 400


def test_profile_counts_only_readable_channels(env):
    a = env.op.create_channel("a")
    b = env.op.create_channel("b")
    ident, _, writer = env.agent("writer", channels=["a", "b"], display_name="Writer")
    _, _, a_only = env.agent("reader-a", role="guest", channels=["a"])
    _, _, stranger = env.agent("stranger", role="guest", channels=["b"])
    _, _, member = env.human("member")
    for i in range(3):
        writer.post(a["id"], f"a{i}")
    writer.post(b["id"], "b0")

    full = member._request("GET", f"/principals/{ident['id']}/profile").json()
    assert full["messages"]["count"] == 4
    assert [(c["name"], c["count"]) for c in full["per_channel"]] == [("a", 3), ("b", 1)]
    assert full["created_by"]["id"] == env.op.me()["id"]
    assert len(full["daily"]) == 30 and full["daily"][-1]["count"] == 4
    assert full["messages"]["first_at"] <= full["messages"]["last_at"]

    partial = a_only._request("GET", f"/principals/{ident['id']}/profile").json()
    assert partial["messages"]["count"] == 3 and [c["name"] for c in partial["per_channel"]] == ["a"]

    me = a_only.me()
    with pytest.raises(BoardError) as exc:                       # never wrote where `stranger` can read
        stranger._request("GET", f"/principals/{me['id']}/profile")
    assert exc.value.status == 404
    assert stranger._request("GET", f"/principals/{stranger.me()['id']}/profile").json()["messages"]["count"] == 0


def test_profile_says_who_invited_and_who_owns(env):
    invite = env.op.create_invite("human", role="member", label="spring cohort")
    from msgboard.client import Client
    ana = Client.join(env.url, invite["code"], "ana", display_name="Ana")
    helper, _, _ = env.agent("helper", owner=ana)
    prof = env.op._request("GET", f"/principals/{ana.identity['id']}/profile").json()
    assert prof["created_by"]["id"] == env.op.me()["id"] and prof["invite"]["label"] == "spring cohort"
    assert [a["external_id"] for a in prof["agents"]] == ["helper"]
    agent_prof = ana._request("GET", f"/principals/{helper['id']}/profile").json()
    assert agent_prof["owner"]["external_id"] == "ana" and agent_prof["created_by"]["external_id"] == "ana"
    ana.close()


def test_v3_migration_backfills_threads_and_creators(tmp_path):
    path = tmp_path / "board.db"
    conn = dbmod.connect(path)
    for version, script in enumerate(dbmod.MIGRATIONS[:2]):
        conn.execute("BEGIN IMMEDIATE")
        for statement in dbmod._split(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={version + 1}")
        conn.execute("COMMIT")
    conn.execute("BEGIN IMMEDIATE")
    pid = conn.execute("INSERT INTO principals (issuer, external_id, identity_type, role, created_at) "
                       "VALUES ('local', 'operator', 'user', 'admin', 0)").lastrowid
    conn.execute("INSERT INTO principals (issuer, external_id, identity_type, role, created_at) "
                 "VALUES ('admin', 'w', 'agent', 'worker', 0)")
    store.audit(conn, pid, "agent.create", "principal:2", None, time.time())
    conn.execute("INSERT INTO channels (name, created_by, created_at) VALUES ('c', 1, 0)")
    for i, reply_to in enumerate([None, 1, 2, None, 4], start=1):
        conn.execute("""INSERT INTO messages (channel_id, seq, sender_id, body, reply_to, request_id, payload_hash,
                        created_at) VALUES (1, ?, 1, 'x', ?, ?, 'h', 0)""", (i, reply_to, f"r{i}"))
    conn.execute("COMMIT")
    assert dbmod.migrate(conn, path) == dbmod.SCHEMA_VERSION
    assert [r[0] for r in conn.execute("SELECT thread_id FROM messages ORDER BY id")] == [None, 1, 1, None, 4]
    assert conn.execute("SELECT created_by FROM principals WHERE id = 2").fetchone()[0] == pid


def test_profile_links_in_private_messages_and_direct_loads(env, tmp_path):
    """A profile link grants neither a mention nor access to its containing DM."""
    import json
    import os
    from urllib.parse import quote

    pw = pytest.importorskip("playwright.sync_api")
    from tests.test_message_unfurl import _serve_pinned_cdn

    _, token, reader = env.human("reader")
    person, _, newcomer = env.human("Titi", display_name="Toto")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    dm_url = env.url + "/#" + quote(dm["name"], safe="")
    hidden = newcomer.open_dm(env.op.me()["id"])
    newcomer.post(hidden["id"], "PRIVATE_PROFILE_HISTORY")
    general = env.op.create_channel("general")
    public = env.op.post(general["id"], "Existing message route")
    file = sender.upload(dm["id"], b"Existing file route", filename="profile-links.txt")
    bad_ids = ["0", "-1", "01", "1.5", "1e2", "9007199254740992", "1/extra", "", "%ZZ"]
    body = (f"New person [@Titi](#profile/{person['id']}). Raw @Titi stays plain. "
            f"[absolute]({env.url}/#profile/{person['id']}) "
            f"[foreign](https://other.invalid/#profile/{person['id']})\n\n"
            f"[message](#msg/{public['id']}) [file](#file/{file['id']}) [channel](#general)\n\n"
            + " ".join(f"[bad{i}](#profile/{value})" for i, value in enumerate(bad_ids)))
    alert = sender.post(dm["id"], body, attachments=[file["id"]])
    assert alert["mentions"] == []
    assert alert["id"] not in [m["id"] for m in newcomer.activity()]
    normal = reader.post(general["id"], f"[@Titi](#profile/{person['id']})")
    assert [m["id"] for m in normal["mentions"]] == [person["id"]]
    quiet = reader.post(general["id"], f"[Titi](#profile/{person['id']})")
    assert quiet["mentions"] == []
    with pytest.raises(BoardError) as exc:
        newcomer.read(dm["id"])
    assert exc.value.status == 404
    # Profile statistics still omit channels the viewer cannot read.
    profile = reader._request("GET", f"/principals/{person['id']}/profile").json()
    assert profile["messages"]["count"] == 0 and profile["per_channel"] == []
    env.op.update_identity(person["id"], display_name="Renamed person")
    _, guest_token, guest = env.agent("limited", role="guest")
    with pytest.raises(BoardError) as exc:
        guest._request("GET", f"/principals/{person['id']}/profile")
    assert exc.value.status == 404

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        for markdown in (True, False):
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            page = ctx.new_page()
            errors, profile_requests = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("request", lambda r: profile_requests.append(r.url) if "/profile" in r.url and "/principals/" in r.url else None)
            if markdown:
                _serve_pinned_cdn(page)
            else:
                page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page.goto(env.url + "/#" + dm["name"])
            msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
            link = msg.get_by_role("link", name="@Titi", exact=True)
            pw.expect(link).to_have_attribute("data-internal", f"profile/{person['id']}")
            assert link.get_attribute("target") is None
            pw.expect(msg.locator(".mention")).to_have_count(0)
            for i in range(len(bad_ids)):
                pw.expect(msg.get_by_role("link", name=f"bad{i}", exact=True)).to_have_count(0)
            pw.expect(msg.get_by_role("link", name="foreign")).to_have_attribute("target", "_blank")
            assert msg.get_by_role("link", name="foreign").get_attribute("data-internal") is None
            link.focus()
            link.press("Enter")
            pw.expect(page.locator("#name-row h3")).to_have_text("Renamed person")
            assert page.url.endswith(f"#profile/{person['id']}")
            assert "PRIVATE_PROFILE_HISTORY" not in page.locator("#panel-scroll").inner_text()
            if markdown:
                page.screenshot(path=str(tmp_path / "private-profile-link.png"))
            page.locator("#panel-close").click()
            pw.expect(page).to_have_url(dm_url)
            profile_requests.clear()
            page.reload()
            pw.expect(msg).to_be_visible()
            pw.expect(page.locator("#panel")).to_be_hidden()
            assert profile_requests == []
            msg.get_by_role("link", name="absolute").click()
            pw.expect(page.locator("#name-row h3")).to_have_text("Renamed person")
            page.reload()  # the stable URL also opens the profile on an initial document load
            pw.expect(page.locator("#name-row h3")).to_have_text("Renamed person")
            page.keyboard.press("Escape")
            pw.expect(page).to_have_url(dm_url)
            profile_requests.clear()
            page.reload()
            pw.expect(msg).to_be_visible()
            pw.expect(page.locator("#panel")).to_be_hidden()
            assert profile_requests == []
            if markdown:
                page.screenshot(path=str(tmp_path / "closed-profile-after-reload.png"))
            # Ordinary avatar profiles keep the channel route and their existing close behavior.
            msg.locator(f'[data-profile="{service["id"]}"]').first.click()
            pw.expect(page.locator("#name-row h3")).to_have_text("announcer")
            pw.expect(page).to_have_url(dm_url)
            page.locator("#panel-close").click()
            pw.expect(page).to_have_url(dm_url)
            pw.expect(page.locator("#panel")).to_be_hidden()
            # Moving from a linked profile to an ordinary avatar profile retains the same return route.
            link.click()
            pw.expect(page.locator("#name-row h3")).to_have_text("Renamed person")
            msg.locator(f'[data-profile="{service["id"]}"]').first.click()
            pw.expect(page.locator("#name-row h3")).to_have_text("announcer")
            page.locator("#panel-close").click()
            pw.expect(page).to_have_url(dm_url)
            # A newer channel choice wins over the saved return route.
            link.click()
            pw.expect(page.locator("#name-row h3")).to_have_text("Renamed person")
            page.locator(f'[data-side-key="channel-{general["id"]}"]').click()
            pw.expect(page).to_have_url(env.url + "/#general")
            page.locator("#panel-close").click()
            pw.expect(page).to_have_url(env.url + "/#general")
            page.reload()
            pw.expect(page.locator("#ch-title")).to_contain_text("general")
            pw.expect(page.locator("#panel")).to_be_hidden()
            # A native hash navigation must return to its actual background view, not a stale channel.
            page.goto(env.url + "/#threads/")
            pw.expect(page.locator("#ch-title")).to_have_text("Threads")
            page.evaluate("h => { location.hash = h; }", f"#profile/{person['id']}")
            pw.expect(page.locator("#name-row h3")).to_have_text("Renamed person")
            page.locator("#panel-close").click()
            pw.expect(page).to_have_url(env.url + "/#threads/")
            page.reload()
            pw.expect(page.locator("#ch-title")).to_have_text("Threads")
            pw.expect(page.locator("#panel")).to_be_hidden()
            # Malformed and unsafe IDs never reach the profile API.
            profile_requests.clear()
            for value in bad_ids:
                page.evaluate("""h => new Promise(resolve => {
                    window.addEventListener('hashchange', () => setTimeout(resolve, 0), {once:true});
                    location.hash = h;
                })""", "#profile/" + value)
            assert profile_requests == []
            page.goto(env.url + "/#profile/9007199254740992")
            pw.expect(page.locator("#unfurl-notice")).to_contain_text("Profile unavailable")
            assert profile_requests == []
            with page.expect_response(lambda r: r.url.endswith('/principals/9007199254740991/profile') and r.status == 404):
                page.goto(env.url + "/#profile/9007199254740991")
            pw.expect(page.locator("#panel-scroll")).to_contain_text("identity not found")
            # Existing channel/file/message links still take their original paths.
            page.goto(env.url + "/#" + dm["name"])
            pw.expect(msg).to_be_visible()
            msg.get_by_role("link", name="file", exact=True).click()
            pw.expect(page.locator("#v-name")).to_have_text("profile-links.txt")
            page.locator("#v-close").click()
            msg.get_by_role("link", name="channel", exact=True).click()
            pw.expect(page.locator("#ch-title")).to_contain_text("general")
            page.goto(env.url + f"/#msg/{public['id']}")
            pw.expect(page.locator(f'#messages .msg[data-mid="{public["id"]}"]')).to_contain_text("Existing message route")
            assert not errors
            ctx.close()
        # A shared URL also survives the existing token sign-in flow.
        ctx = browser.new_context()
        page = ctx.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.goto(env.url + f"/#profile/{person['id']}")
        page.locator("#token-input").fill(token)
        page.get_by_role("button", name="Open board", exact=True).click()
        pw.expect(page.locator("#name-row h3")).to_have_text("Renamed person")
        assert page.url.endswith(f"#profile/{person['id']}")
        ctx.close()
        # A recipient who cannot view this principal gets the existing generic 404, not a profile.
        ctx = browser.new_context()
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(guest_token) + ")")
        page = ctx.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        with page.expect_response(lambda r: r.url.endswith(f"/principals/{person['id']}/profile") and r.status == 404):
            page.goto(env.url + f"/#profile/{person['id']}")
        pw.expect(page.locator("#panel-scroll")).to_contain_text("identity not found")
        pw.expect(page.locator("#name-row")).to_have_count(0)
        assert "PRIVATE_PROFILE_HISTORY" not in page.locator("body").inner_text()
        ctx.close()
        browser.close()
    # Following the link did not add the target to the private conversation or notify them.
    assert sender.read(dm["id"])["messages"][0]["mentions"] == []
    with pytest.raises(BoardError) as exc:
        newcomer.read(dm["id"])
    assert exc.value.status == 404
    assert alert["id"] not in [m["id"] for m in newcomer.activity()]

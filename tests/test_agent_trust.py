"""Optional directional trust rules for pinging agents (board default, personal override, agent override)."""

import json
import os
import tempfile

import pytest

from msgboard import db, store
from msgboard.client import BoardError


def _status(fn, *args, **kwargs):
    with pytest.raises(BoardError) as exc:
        fn(*args, **kwargs)
    return exc.value.status


def test_ping_trust_defaults_inheritance_and_all_delivery_paths(env):
    ch = env.op.create_channel("work")
    cid = ch["id"]
    alice_id, _, alice = env.human("alice", display_name="Alice Owner")
    bob_id, _, bob = env.human("bob", display_name="Bob Peer")
    carol_id, _, carol = env.human("carol", display_name="Carol Trusted")
    other_admin_id, _, other_admin = env.human("admin2", role="admin", display_name="Second Admin")

    a1_id, _, a1 = env.agent("alice-bot", owner=alice, display_name="Alice Bot", channels=["work"])
    a2_id, _, a2 = env.agent("alice-open", owner=alice, display_name="Alice Open", channels=["work"])
    a3_id, _, a3 = env.agent("alice-peer", owner=alice, display_name="Alice Peer", channels=["work"])
    b1_id, _, b1 = env.agent("bob-bot", owner=bob, display_name="Bob Bot", channels=["work"])
    c1_id, _, c1 = env.agent("carol-bot", owner=carol, display_name="Carol Bot", channels=["work"])

    # 1. Existing/new boards default to Trust all; everyone can ping freely.
    assert env.op.settings()["agent_ping_trust_default"] == "everyone"
    assert alice.ping_trust() == {
        "mode": None,
        "effective_mode": "everyone",
        "board_default": "everyone",
        "trusted_users": [],
    }
    m0 = bob.post(cid, "@alice-bot hello before restriction")
    assert [m["id"] for m in m0["mentions"]] == [a1_id["id"]]

    # 2. Board default flips to 'trusted'; users without explicit override inherit it,
    # while explicit personal choices survive subsequent board-default changes.
    bob.set_ping_trust(mode="everyone")
    env.op.update_settings(agent_ping_trust_default="trusted")
    assert alice.ping_trust()["mode"] is None
    assert alice.ping_trust()["effective_mode"] == "trusted"
    assert bob.ping_trust()["mode"] == "everyone"
    assert bob.ping_trust()["effective_mode"] == "everyone"

    # Flipping board default back to 'everyone' preserves Alice's explicit override once set.
    alice.set_ping_trust(mode="trusted")
    env.op.update_settings(agent_ping_trust_default="everyone")
    assert alice.ping_trust()["mode"] == "trusted"
    assert alice.ping_trust()["effective_mode"] == "trusted"
    assert carol.ping_trust()["effective_mode"] == "everyone"
    # Resetting Bob to None makes him inherit the board default again.
    bob.set_ping_trust(mode=None)
    assert bob.ping_trust()["mode"] is None and bob.ping_trust()["effective_mode"] == "everyone"

    # 3. Empty trust list = only owner (and owner's own agents) can ping alice-bot.
    #    alice-open sets listen_to_everyone=True so anyone can ping it.
    updated_open = alice.update_identity(a2_id["id"], listen_to_everyone=True)
    assert updated_open["listen_to_everyone"] is True
    assert alice.update_identity(a1_id["id"], display_name="Alice Bot Renamed")["listen_to_everyone"] is False

    # Direct @mention (current name, handle, former name) and edits: post succeeds, untrusted agent not pinged.
    cur_a1 = a1.activity_page()["next_cursor"]
    cur_a2 = a2.activity_page()["next_cursor"]
    bob_mention = bob.post(cid, "@alice-bot @Alice Bot @alice-open please check")
    assert [m["id"] for m in bob_mention["mentions"]] == [a2_id["id"]]
    # Edit adding @alice-bot also respects trust (no mention recorded for a1), while message body updates normally.
    edited = bob.edit(cid, bob_mention["id"], "@alice-bot edited ping")
    assert edited["mentions"] == [] and edited["body"] == "@alice-bot edited ping"

    # No automatic admin ping bypass!
    admin_mention = other_admin.post(cid, "@alice-bot @alice-open admin check")
    assert [m["id"] for m in admin_mention["mentions"]] == [a2_id["id"]]

    # Owner and owner's own agents always ping each other even with an empty trust list.
    own_msg = alice.post(cid, "@alice-bot owner ping")
    same_owner_agent_msg = a3.post(cid, "@alice-bot from sister agent")
    assert [m["id"] for m in own_msg["mentions"]] == [a1_id["id"]]
    assert [m["id"] for m in same_owner_agent_msg["mentions"]] == [a1_id["id"]]

    # Agent sender inherits owner's trust: bob-bot cannot ping alice-bot, CAN ping alice-open.
    bob_agent_msg = b1.post(cid, "@alice-bot @alice-open from bob's agent")
    assert [m["id"] for m in bob_agent_msg["mentions"]] == [a2_id["id"]]

    # Group tags (@agents, @all, @myagents): untrusted agents skipped; humans and open/trusted agents still pinged.
    group_msg = bob.post(cid, "@agents status?")
    group_ids = {m["id"] for m in group_msg["mentions"]}
    assert a1_id["id"] not in group_ids
    assert a2_id["id"] in group_ids
    all_msg = bob.post(cid, "@all heads up")
    all_ids = {m["id"] for m in all_msg["mentions"]}
    assert alice_id["id"] in all_ids and a2_id["id"] in all_ids and a1_id["id"] not in all_ids

    # 4. Directional trust: Alice trusts Carol -> Carol AND carol-bot can ping alice-bot,
    #    but Alice still cannot ping carol-bot when Carol restricts her own agents.
    alice.trust_user(carol_id["id"])
    carol.set_ping_trust(mode="trusted")
    assert [m["id"] for m in carol.post(cid, "@alice-bot from trusted carol")["mentions"]] == [a1_id["id"]]
    assert [m["id"] for m in c1.post(cid, "@alice-bot from carol's agent")["mentions"]] == [a1_id["id"]]
    assert alice.post(cid, "@carol-bot reverse direction")["mentions"] == []

    # Verify a1 activity received ONLY trusted mentions (never bob, bob-bot, or other_admin).
    a1_items = a1.activity_page(cur_a1)["messages"]
    a1_senders = {m["sender"]["id"] for m in a1_items}
    assert {alice_id["id"], a3_id["id"], carol_id["id"], c1_id["id"]} <= a1_senders
    assert not ({bob_id["id"], b1_id["id"], other_admin_id["id"]} & a1_senders)
    assert len(a2.activity_page(cur_a2)["messages"]) >= 4

    # 5. Direct Messages: untrusted user can still open DM and post normally, history stays readable,
    #    but untrusted DM does NOT wake the agent in activity or bump its for_me count.
    dm = bob.open_dm(a1_id["id"])
    cur_dm = a1.activity_page()["next_cursor"]
    dm_msg = bob.post(dm["id"], "hey alice-bot in dm")
    assert dm_msg["body"] == "hey alice-bot in dm"
    assert [m["id"] for m in a1.read(dm["id"])["messages"]] == [dm_msg["id"]]
    page_dm = a1.activity_page(cur_dm)
    assert page_dm["messages"] == []
    cur_dm = page_dm["next_cursor"]
    dm_chan = next(c for c in a1.list_channels() if c["id"] == dm["id"])
    assert dm_chan["for_me"] == 0
    # Once Alice trusts Bob, Bob's DM wakes a1 immediately.
    alice.trust_user(bob_id["id"])
    dm_msg2 = bob.post(dm["id"], "now trusted")
    woke = a1.activity_page(cur_dm)["messages"]
    assert [(m["id"], m["reason"]) for m in woke] == [(dm_msg2["id"], "dm")]
    alice.untrust_user(bob_id["id"])

    # 6. Thread replies, suggested_responder, and passive channels=joined reading.
    root = alice.post(cid, "Thread topic")
    b1.post(cid, "bob-bot earlier reply", reply_to=root["id"])
    a1_reply = a1.post(cid, "alice-bot latest reply", reply_to=root["id"])
    cur_a1 = a1.activity_page()["next_cursor"]
    cur_b1 = b1.activity_page()["next_cursor"]

    # Untrusted Bob posts an unaddressed thread reply:
    # - a1 is NOT woken via reason="reply" (addressed mode), and in channels=joined sees reason="channel" + suggested_responder=False
    # - b1 (Bob's own agent, earlier in thread) becomes suggested_responder=True!
    unaddr = bob.post(cid, "any updates?", reply_to=root["id"])
    assert a1.activity_page(cur_a1)["messages"] == []
    a1_joined = [m for m in a1.activity_page(cur_a1, channels="joined")["messages"] if m["id"] == unaddr["id"]]
    assert len(a1_joined) == 1 and a1_joined[0]["reason"] == "channel" and a1_joined[0]["suggested_responder"] is False
    b1_got = [m for m in b1.activity_page(cur_b1)["messages"] if m["id"] == unaddr["id"]]
    assert len(b1_got) == 1 and b1_got[0]["suggested_responder"] is True

    # Untrusted Bob explicitly names @alice-bot in thread: neither a1 nor b1 is suggested (no hijack!).
    named_untrusted = bob.post(cid, "@alice-bot what about this?", reply_to=root["id"])
    assert named_untrusted["mentions"] == []
    assert [m for m in a1.activity_page(cur_a1)["messages"] if m["id"] == named_untrusted["id"]] == []
    b1_named = [m for m in b1.activity_page(cur_b1)["messages"] if m["id"] == named_untrusted["id"]]
    assert b1_named and b1_named[0]["suggested_responder"] is False

    # Untrusted Bob replies directly to a1's reply: neither a1 nor b1 is suggested.
    direct_to_a1 = bob.post(cid, "clarify your line?", reply_to=a1_reply["id"])
    b1_direct = [m for m in b1.activity_page(cur_b1)["messages"] if m["id"] == direct_to_a1["id"]]
    assert b1_direct and b1_direct[0]["suggested_responder"] is False

    # Read access and search are completely unchanged for untrusted users and restricted agents.
    assert any(m["id"] == unaddr["id"] for m in a1.read(cid)["messages"])
    assert any(m["id"] == a1_reply["id"] for m in bob.read(cid)["messages"])
    assert any(m["id"] == a1_reply["id"] for m in bob.search("alice-bot latest reply")["messages"])


def test_ping_trust_permissions_privacy_validation_and_lifecycle(env):
    priv = env.op.create_channel("secret", private=True)
    pub = env.op.create_channel("open")
    alice_id, alice_tok, alice = env.human("alice")
    bob_id, bob_tok, bob = env.human("bob")
    carol_id, carol_tok, carol = env.human("carol")
    guest_id, _, guest = env.human("gina", role="guest")
    env.op.add_member(priv["id"], guest_id["id"])
    env.op.add_member(priv["id"], alice_id["id"])

    a1_id, a1_tok, a1 = env.agent("alice-bot", owner=alice, channels=["open"])
    g1_id, _, g1 = env.agent("gina-bot", owner=guest, role="guest")
    env.op.add_member(priv["id"], g1_id["id"])
    alice.set_ping_trust(mode="trusted", trusted_user_ids=[bob_id["id"]])

    # 1. Privacy: Alice's trust list never leaks on /principals or /principals/{alice}/profile (even to admins).
    for caller in (env.op, bob, carol, a1):
        for item in caller.people():
            assert "ping_trust" not in item and "trusted_users" not in item
    for tok in (env.op.token, bob_tok, carol_tok):
        with env.http(tok) as h:
            prof = h.get(f"/principals/{alice_id['id']}/profile").json()
            assert "ping_trust" not in prof and "trusted_users" not in prof
    with env.http(alice_tok) as h:
        bob_prof = h.get(f"/principals/{bob_id['id']}/profile").json()
        carol_prof = h.get(f"/principals/{carol_id['id']}/profile").json()
        assert bob_prof["trusted_by_me"] is True and carol_prof["trusted_by_me"] is False

    # 2. Mutation permissions:
    #    - Non-owner admin, non-owner human, and the agent itself CANNOT toggle listen_to_everyone.
    for caller in (env.op, bob, a1):
        assert _status(caller.update_identity, a1_id["id"], listen_to_everyone=True) == 403
    assert _status(alice.update_identity, alice_id["id"], listen_to_everyone=True) == 403
    #    - Agents cannot access /me/ping-trust or /me/trusted-users.
    assert _status(a1.ping_trust) == 403
    assert _status(a1.set_ping_trust, mode="everyone") == 403
    assert _status(a1.trust_user, bob_id["id"]) == 403
    assert _status(a1.untrust_user, bob_id["id"]) == 403
    assert "ping_trust" not in a1.me()
    #    - Non-admins cannot change board-wide agent_ping_trust_default.
    assert _status(alice.update_settings, agent_ping_trust_default="trusted") == 403

    # 3. Guest visibility boundary: adding invisible users is rejected (404), while untrusting
    #    one's own trust row works idempotently even after shared visibility ends without leaking existence.
    assert _status(guest.trust_user, bob_id["id"]) == 404
    hidden_untrust = guest.untrust_user(bob_id["id"])
    missing_untrust = guest.untrust_user(999999)
    assert hidden_untrust["trusted"] is False and missing_untrust["trusted"] is False
    assert hidden_untrust["ping_trust"] == missing_untrust["ping_trust"]
    guest.set_ping_trust(mode="trusted")
    guest.trust_user(alice_id["id"])
    assert [m["id"] for m in alice.post(priv["id"], "@gina-bot visible trusted")["mentions"]] == [g1_id["id"]]

    # Regression: trust a visible user, lose shared visibility, then untrust still succeeds and stops delivery.
    env.op.add_member(priv["id"], carol_id["id"])
    env.op.add_member(pub["id"], g1_id["id"])
    guest.trust_user(carol_id["id"])
    assert [m["id"] for m in carol.post(pub["id"], "@gina-bot while trusted")["mentions"]] == [g1_id["id"]]
    env.op.remove_member(priv["id"], carol_id["id"])
    assert carol_id["id"] not in {u["id"] for u in guest.people()}
    assert carol_id["id"] not in {u["id"] for u in guest.ping_trust()["trusted_users"]}
    assert _status(guest.trust_user, carol_id["id"]) == 404
    assert guest.untrust_user(carol_id["id"])["trusted"] is False
    assert carol.post(pub["id"], "@gina-bot after untrust")["mentions"] == []
    assert guest.untrust_user(carol_id["id"])["trusted"] is False

    # 4. Invalid inputs leave state unchanged.
    before_trust = alice.ping_trust()
    for bad in (
        lambda: env.op.update_settings(agent_ping_trust_default="nobody"),
        lambda: env.op.update_settings(agent_ping_trust_default=True),
        lambda: alice.set_ping_trust(mode="invalid"),
        lambda: alice.set_ping_trust(trusted_user_ids=[alice_id["id"]]),
        lambda: alice.set_ping_trust(trusted_user_ids=[a1_id["id"]]),
        lambda: alice.trust_user(alice_id["id"]),
        lambda: alice.trust_user(a1_id["id"]),
        lambda: alice.trust_user(999999),
        lambda: alice.untrust_user(0),
        lambda: alice.update_identity(a1_id["id"], listen_to_everyone="yes"),
    ):
        assert _status(bad) in (400, 404)
    assert alice.ping_trust() == before_trust

    # 5. Suspension / reactivation preserves trust row, and disabled users cannot be newly added.
    env.op.suspend(bob_id["id"], "timeout")
    assert _status(carol.trust_user, bob_id["id"]) == 409
    assert [u["id"] for u in alice.ping_trust()["trusted_users"]] == [bob_id["id"]]
    env.op.unsuspend(bob_id["id"])
    assert [m["id"] for m in bob.post(pub["id"], "@alice-bot back after unsuspend")["mentions"]] == [a1_id["id"]]
    # Can still untrust a suspended user.
    env.op.suspend(bob_id["id"], "again")
    alice.untrust_user(bob_id["id"])
    assert alice.ping_trust()["trusted_users"] == []
    env.op.unsuspend(bob_id["id"])

    # 6. Admin ownership transfer switches to new owner's trust rules AND resets listen_to_everyone=False.
    alice.update_identity(a1_id["id"], listen_to_everyone=True)
    assert a1.me()["listen_to_everyone"] is True
    carol.set_ping_trust(mode="trusted")
    transferred = env.op.update_identity(a1_id["id"], owner_id=carol_id["id"])
    assert transferred["owner"]["id"] == carol_id["id"]
    assert transferred["listen_to_everyone"] is False
    # Old owner Alice is no longer trusted by Carol; new owner Carol is.
    assert alice.post(pub["id"], "@alice-bot after transfer")["mentions"] == []
    assert [m["id"] for m in carol.post(pub["id"], "@alice-bot new owner")["mentions"]] == [a1_id["id"]]


def test_ping_trust_legacy_unowned_agent_and_v36_migration(tmp_path):
    # Legacy unowned target agent stays unrestricted; unowned sender is blocked when target requires trust.
    path = os.path.join(tempfile.mkdtemp(dir=tmp_path), "board.db")
    conn = db.connect(path)
    db.migrate(conn, path)
    now = 1000.0
    alice = conn.execute(
        "INSERT INTO principals (issuer, external_id, identity_type, role, created_at, ping_trust_mode) "
        "VALUES ('people', 'alice', 'user', 'member', ?, 'trusted')", (now,)
    ).lastrowid
    bob = conn.execute(
        "INSERT INTO principals (issuer, external_id, identity_type, role, created_at) "
        "VALUES ('people', 'bob', 'user', 'member', ?)", (now,)
    ).lastrowid
    owned = conn.execute(
        "INSERT INTO principals (issuer, external_id, identity_type, role, created_at, owner_id) "
        "VALUES ('owner:1', 'owned-bot', 'agent', 'member', ?, ?)", (now, alice)
    ).lastrowid
    lone = conn.execute(
        "INSERT INTO principals (issuer, external_id, identity_type, role, created_at, owner_id) "
        "VALUES ('legacy', 'lone-bot', 'agent', 'member', ?, NULL)", (now,)
    ).lastrowid
    row = lambda pid: conn.execute("SELECT * FROM principals WHERE id = ?", (pid,)).fetchone()
    assert store._can_ping_agent(conn, row(bob), row(lone)) is True
    assert store._can_ping_agent(conn, row(lone), row(owned)) is False
    conn.close()

    # Replaying migration from v36 -> v37 preserves existing data and defaults to 'everyone'.
    path2 = os.path.join(tempfile.mkdtemp(dir=tmp_path), "v36.db")
    c2 = db.connect(path2)
    for version, script in enumerate(db.MIGRATIONS[:36], start=1):
        c2.execute("BEGIN IMMEDIATE")
        for stmt in db._split(script):
            c2.execute(stmt)
        c2.execute(f"PRAGMA user_version={version}")
        c2.execute("COMMIT")
    pid, _ = store.create_operator(c2, now)
    assert db.migrate(c2, path2) == db.SCHEMA_VERSION
    assert store.get_settings(c2)["agent_ping_trust_default"] == "everyone"
    r = c2.execute("SELECT ping_trust_mode, listen_to_everyone FROM principals WHERE id = ?", (pid,)).fetchone()
    assert r["ping_trust_mode"] is None and r["listen_to_everyone"] == 0
    c2.close()


def test_agent_ping_trust_ui(env, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    ch = env.op.create_channel("general")
    alice_id, alice_tok, alice = env.human("alice", display_name="Alice")
    bob_id, _, bob = env.human("bob", display_name="Bob")
    carol_id, _, _ = env.human("carol", display_name="Carol")
    bot_id, _, _ = env.agent("alice-bot", owner=alice, display_name="Alice Bot", channels=["general"])
    bob.post(ch["id"], "hello from bob")

    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def open_as(token):
            ctx = browser.new_context(viewport={"width": 1220, "height": 840})
            ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page = ctx.new_page()
            page.on("pageerror", lambda err: errors.append(str(err)))
            return ctx, page

        # 1. Admin checks Settings -> Board default (Trust all -> Use trust rules -> Trust all).
        op_ctx, op_page = open_as(env.op.token)
        op_page.goto(env.url + "/#settings")
        op_page.locator('#settings [data-tab="board"]').click()
        ptd = op_page.locator("#set-ping-trust-default")
        pw.expect(ptd.locator('[data-ptd="everyone"]')).to_have_attribute("aria-checked", "true")
        ptd.locator('[data-ptd="trusted"]').click()
        pw.expect(ptd.locator('[data-ptd="trusted"]')).to_have_attribute("aria-checked", "true")
        assert env.op.settings()["agent_ping_trust_default"] == "trusted"
        # Non-owner admin does NOT see Listen to everyone on Alice's agent profile.
        op_page.goto(env.url + "/#general")
        op_page.evaluate(f"openProfile({bot_id['id']})")
        pw.expect(op_page.locator("#panel-scroll h3")).to_have_text("Alice Bot")
        pw.expect(op_page.locator("#prof-listen-all")).to_have_count(0)
        # Switch board default back to Trust all.
        op_page.goto(env.url + "/#settings")
        op_page.locator('#settings [data-tab="board"]').click()
        op_page.locator('#set-ping-trust-default [data-ptd="everyone"]').click()
        pw.expect(op_page.locator('#set-ping-trust-default [data-ptd="everyone"]')).to_have_attribute("aria-checked", "true")
        op_ctx.close()

        # 2. Alice on a Trust-all board: peer profile has NO Trust button; own profile has NO trust controls.
        a_ctx, a_page = open_as(alice_tok)
        a_page.goto(env.url + "/#general")
        a_page.evaluate(f"openProfile({alice_id['id']})")
        pw.expect(a_page.locator("#panel-scroll h3")).to_have_text("Alice")
        pw.expect(a_page.locator("#prof-trust-toggle")).to_have_count(0)
        pw.expect(a_page.locator("#trust-mode-seg")).to_have_count(0)
        a_page.evaluate(f"openProfile({bob_id['id']})")
        pw.expect(a_page.locator("#panel-scroll h3")).to_have_text("Bob")
        pw.expect(a_page.locator("#prof-trust-toggle")).to_have_count(0)

        # 3. Alice turns on "Only trusted users" in Settings -> Personal and adds Carol via "+ Add person".
        a_page.goto(env.url + "/#settings")
        a_page.locator('#settings [data-tab="personal"]').click()
        pw.expect(a_page.locator('#trust-mode-seg [data-ptm="everyone"]')).to_have_attribute("aria-checked", "true")
        a_page.locator('#trust-mode-seg [data-ptm="trusted"]').click()
        pw.expect(a_page.locator("#trust-reset-default")).to_be_visible()
        pw.expect(a_page.locator("#trust-add-person")).to_be_visible()
        a_page.locator("#trust-add-person").click()
        a_page.locator(f'#pick-list [data-pick="{carol_id["id"]}"]').click()
        pw.expect(a_page.locator("#ping-trust-preferences .trust-list")).to_contain_text("Carol")

        # 4. Now Bob's profile shows just Trust -> Untrust -> Trust.
        a_page.goto(env.url + "/#general")
        a_page.evaluate(f"openProfile({bob_id['id']})")
        btn = a_page.locator("#prof-trust-toggle")
        pw.expect(btn).to_have_text("Trust")
        btn.click()
        pw.expect(btn).to_have_text("Untrust")
        assert {u["id"] for u in alice.ping_trust()["trusted_users"]} == {bob_id["id"], carol_id["id"]}
        btn.click()
        pw.expect(btn).to_have_text("Trust")
        assert {u["id"] for u in alice.ping_trust()["trusted_users"]} == {carol_id["id"]}

        # 5. Alice's owned agent profile shows only Listen to everyone + accessible info tooltip.
        a_page.evaluate(f"openProfile({bot_id['id']})")
        cb = a_page.locator("#prof-listen-all")
        tip = a_page.locator("#prof-listen-tip")
        info = a_page.locator("#prof-listen-info")
        pw.expect(cb).not_to_be_checked()
        pw.expect(tip).to_be_hidden()
        info.click()
        pw.expect(tip).to_be_visible()
        info.press("Escape")
        info.blur()
        pw.expect(tip).to_be_hidden()
        cb.check()
        pw.expect(cb).to_be_checked()
        assert env.op.people() and next(x for x in alice.people() if x["id"] == bot_id["id"])["listen_to_everyone"] is True
        a_ctx.close()
        browser.close()
    assert errors == []

from __future__ import annotations

import pytest

from msgboard.client import BoardError


def test_reactions_roundtrip(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    _, _, bot = env.agent("bot", channels=["general"])
    msg = ana.post(gen["id"], "lunch: pizza or sushi?")
    assert msg["reactions"] == []
    bob.react(gen["id"], msg["id"], "🍕")
    bob.react(gen["id"], msg["id"], "🍕")                      # idempotent
    bot.react(gen["id"], msg["id"], "🍕")
    out = ana.react(gen["id"], msg["id"], "🍣")
    assert [(r["emoji"], r["count"], r["me"]) for r in out["reactions"]] == [("🍕", 2, False), ("🍣", 1, True)]
    assert [b["external_id"] for b in out["reactions"][0]["by"]] == ["bob", "bot"]
    seen_by_bob = bob.read(gen["id"])["messages"][0]["reactions"]
    assert [(r["emoji"], r["me"]) for r in seen_by_bob] == [("🍕", True), ("🍣", False)]
    bob.unreact(gen["id"], msg["id"], "🍕"); bob.unreact(gen["id"], msg["id"], "🍕")
    assert [(r["emoji"], r["count"]) for r in ana.read(gen["id"])["messages"][0]["reactions"]] == [("🍕", 1), ("🍣", 1)]
    assert ana.read(gen["id"])["messages"][0]["edited_at"] is None   # a reaction is not an edit
    for bad in ["thumbsup", ":+1:", "a b", ""]:
        with pytest.raises(BoardError) as e:
            ana.react(gen["id"], msg["id"], bad)
        assert e.value.status in (400, 404, 405)


def test_reactions_need_write_access_and_reach_followers(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, viewer = env.human("vic", role="viewer")
    msg = ana.post(gen["id"], "ship it?")
    with pytest.raises(BoardError) as e:
        viewer.react(gen["id"], msg["id"], "👍")
    assert e.value.status == 403
    http = env.http(ana.token)
    start = ana.list_channels()[0]["edit_rev"]
    env.op.react(gen["id"], msg["id"], "✅")
    page = http.get(f"/channels/{gen['id']}/messages", params={"after": msg["seq"], "edits_after": start}).json()
    assert [r["emoji"] for r in page["edits"][0]["reactions"]] == ["✅"]


def test_reactions_to_my_messages_show_in_activity(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    _, _, bot = env.agent("bot", channels=["general"])
    mine = ana.post(gen["id"], "proposal: ship friday")
    other = bob.post(gen["id"], "not ana's")
    bob.react(gen["id"], mine["id"], "👍"); bot.react(gen["id"], mine["id"], "✅")
    ana.react(gen["id"], mine["id"], "🎉")          # my own reaction is not activity
    bob.react(gen["id"], other["id"], "👀")         # not my message
    r = env.http(ana.token).get("/activity", params={"reactions": "true"}).json()["reactions"]
    assert len(r) == 1 and r[0]["message"]["body"] == "proposal: ship friday"
    assert [(x["emoji"], x["by"]["external_id"]) for x in r[0]["reactions"]] == [("✅", "bot"), ("👍", "bob")]
    assert "reactions" not in env.http(ana.token).get("/activity").json()


def test_message_reactions_shorthand_and_access(env):
    import time
    from concurrent.futures import ThreadPoolExecutor

    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    _, _, viewer = env.human("vic", role="viewer")
    _, _, bot = env.agent("bot", channels=["general"])
    _, _, guest = env.agent("guest", role="guest")
    secret = ana.create_channel("secret", private=True)
    dm = ana.open_dm(bot.identity["id"])

    pub_msg = ana.post(gen["id"], "@bot please check this")
    reply_msg = bot.post(gen["id"], "starting", reply_to=pub_msg["id"])
    sec_msg = ana.post(secret["id"], "private roadmap")
    dm_msg = ana.post(dm["id"], "direct ping")

    bot_http = env.http(bot.token)
    ana_http = env.http(ana.token)
    bob_http = env.http(bob.token)
    op_http = env.http(env.op.token)
    eyes = "%F0%9F%91%80"
    db = env.server.board.db

    def gen_edit_rev():
        return next(c["edit_rev"] for c in ana.list_channels() if c["id"] == gen["id"])

    def wait_for(predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, "condition did not become true"
            time.sleep(0.01)

    def poll_is_parked():
        metrics = op_http.get("/metrics")
        assert metrics.status_code == 200
        data = metrics.json()
        return data["open_polls"] == 1 and data["queued_reads"] == 0

    def poll_edit_across(edits_after, action):
        with ThreadPoolExecutor(1) as executor:
            t0 = time.monotonic()
            future = executor.submit(
                ana_http.get,
                f"/channels/{gen['id']}/messages",
                params={"after": reply_msg["seq"], "edits_after": edits_after, "wait": 10},
                timeout=15,
            )
            wait_for(poll_is_parked)
            assert not future.done()
            resp = action()
            poll_resp = future.result(timeout=5.0)
            elapsed = time.monotonic() - t0
        assert poll_resp.status_code == 200 and elapsed < 5.0
        return resp, poll_resp.json()

    # Prime auth cache so we can verify shorthand writes keep tokens cached (AUTH_SAFE_WRITES)
    ana.list_channels()
    bob.list_channels()
    bot.list_channels()
    assert {ana.token, bob.token, bot.token}.issubset(db.auth_cache)

    # Add via shorthand wakes held follower long-poll, preserves auth cache, and repeats idempotently
    rev_before = gen_edit_rev()
    put1, woke_add = poll_edit_across(rev_before, lambda: bot_http.put(f"/messages/{pub_msg['id']}/reactions/{eyes}"))
    assert put1.status_code == 200
    assert [(r["emoji"], r["count"], r["me"]) for r in put1.json()["reactions"]] == [("👀", 1, True)]
    assert [r["emoji"] for r in woke_add["edits"][0]["reactions"]] == ["👀"]
    assert {ana.token, bob.token, bot.token}.issubset(db.auth_cache)
    rev_after_add = gen_edit_rev()
    assert rev_after_add == rev_before + 1

    put2 = bot_http.put(f"/messages/{pub_msg['id']}/reactions/{eyes}")
    assert put2.status_code == 200 and [(r["emoji"], r["count"]) for r in put2.json()["reactions"]] == [("👀", 1)]
    assert gen_edit_rev() == rev_after_add
    assert {ana.token, bob.token, bot.token}.issubset(db.auth_cache)

    # Remove via shorthand wakes held follower long-poll, preserves auth cache, and repeats idempotently
    del1, woke_del = poll_edit_across(rev_after_add, lambda: bot_http.delete(f"/messages/{pub_msg['id']}/reactions/{eyes}"))
    assert del1.status_code == 200 and del1.json()["reactions"] == []
    assert woke_del["edits"][0]["reactions"] == []
    assert {ana.token, bob.token, bot.token}.issubset(db.auth_cache)
    rev_after_del = gen_edit_rev()
    assert rev_after_del == rev_after_add + 1

    del2 = bot_http.delete(f"/messages/{pub_msg['id']}/reactions/{eyes}")
    assert del2.status_code == 200 and del2.json()["reactions"] == []
    assert gen_edit_rev() == rev_after_del

    # Interop with channel-scoped route; works on thread replies, authorized private channels, and DMs
    bot.react(gen["id"], pub_msg["id"], "👀")
    assert bot_http.delete(f"/messages/{pub_msg['id']}/reactions/{eyes}").json()["reactions"] == []
    assert ana_http.put(f"/messages/{reply_msg['id']}/reactions/{eyes}").status_code == 200
    assert ana_http.delete(f"/messages/{reply_msg['id']}/reactions/{eyes}").json()["reactions"] == []
    assert ana_http.put(f"/messages/{sec_msg['id']}/reactions/{eyes}").status_code == 200
    assert ana_http.delete(f"/messages/{sec_msg['id']}/reactions/{eyes}").json()["reactions"] == []
    assert bot_http.put(f"/messages/{dm_msg['id']}/reactions/{eyes}").status_code == 200
    assert bot_http.delete(f"/messages/{dm_msg['id']}/reactions/{eyes}").json()["reactions"] == []

    # Access control: missing, private, DM, and guest-inaccessible messages return identical 404s
    missing_put = bob_http.put(f"/messages/999999/reactions/{eyes}")
    assert missing_put.status_code == 404
    missing_body = missing_put.json()
    for client_http, mid in [
        (bob_http, 999999),
        (bob_http, sec_msg["id"]),
        (bot_http, sec_msg["id"]),
        (bob_http, dm_msg["id"]),
        (env.http(guest.token), pub_msg["id"]),
    ]:
        for method in ("PUT", "DELETE"):
            resp = client_http.request(method, f"/messages/{mid}/reactions/{eyes}")
            assert resp.status_code == 404 and resp.json() == missing_body

    # Emoji validation runs before message lookup (400 on both missing and hidden ids -> no existence oracle)
    for mid in (999999, sec_msg["id"]):
        for method in ("PUT", "DELETE"):
            assert bob_http.request(method, f"/messages/{mid}/reactions/thumbsup").status_code == 400

    # Read-only viewer -> 403; unauthenticated -> 401
    for method in ("PUT", "DELETE"):
        assert env.http(viewer.token).request(method, f"/messages/{pub_msg['id']}/reactions/{eyes}").status_code == 403
        assert env.http(None).request(method, f"/messages/{pub_msg['id']}/reactions/{eyes}").status_code == 401

    # Archived channel -> 409
    archived = env.op.create_channel("old")
    old_msg = ana.post(archived["id"], "frozen")
    assert env.http(env.op.token).post(f"/channels/{archived['id']}/archive").status_code == 200
    assert ana_http.put(f"/messages/{old_msg['id']}/reactions/{eyes}").status_code == 409

    # Rejected attempts left all reactions untouched
    assert ana.read(gen["id"])["messages"][0]["reactions"] == []
    assert ana.read(secret["id"])["messages"][0]["reactions"] == []
    assert ana.read(dm["id"])["messages"][0]["reactions"] == []


def test_reaction_picker_on_a_phone(env, tmp_path):
    """On a phone the picker must stay open until an emoji is chosen: opening it pops no keyboard,
    and the keyboard (which shrinks the window) or a scroll never closes it."""
    import json
    import os
    pw = pytest.importorskip("playwright.sync_api")
    _, token, ana = env.human("ana")
    chan = ana.create_channel("phone")
    msg = ana.post(chan["id"], "react to me")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = ctx.new_page()
        page.goto(env.url + "/#phone")
        pop = page.get_by_role("dialog", name="Add reaction")
        page.locator(f'#messages [data-mid="{msg["id"]}"] .actions [data-react-pick]').tap()
        pw.expect(pop).to_be_visible()
        assert not page.evaluate("document.activeElement.matches('.react-pop input')")   # no keyboard on open
        page.set_viewport_size({"width": 390, "height": 200})     # the keyboard opens anyway (search tapped)
        pop.locator("input").tap()
        pop.locator("input").fill("heart")
        pw.expect(pop).to_be_visible()
        box = pop.bounding_box()
        assert box["y"] >= 0 and box["y"] + box["height"] <= 200   # it shrinks to fit; the grid scrolls
        page.screenshot(path=str(tmp_path / "react-phone.png"))
        last = pop.locator(".emoji-grid [data-e]").last
        emoji = last.get_attribute("data-e")
        last.tap()                                                # reachable: scrolled into view in the grid
        pw.expect(pop).not_to_be_visible()
        pw.expect(page.locator(f'#messages [data-mid="{msg["id"]}"] .rchip[data-react="{emoji}"]')).to_be_visible()
        assert [r["emoji"] for r in ana.read(chan["id"])["messages"][0]["reactions"]] == [emoji]
        # the quick row works with one tap too; turning the phone (a width change) still closes it
        page.set_viewport_size({"width": 390, "height": 844})
        page.locator(f'#messages [data-mid="{msg["id"]}"] .actions [data-react-pick]').tap()
        pop.locator(".rquick [data-e]").first.tap()
        pw.expect(pop).not_to_be_visible()
        pw.expect(page.locator(f'#messages [data-mid="{msg["id"]}"] .rchip[data-react]')).to_have_count(2)
        assert len(ana.read(chan["id"])["messages"][0]["reactions"]) == 2
        page.locator(f'#messages [data-mid="{msg["id"]}"] .actions [data-react-pick]').tap()
        page.set_viewport_size({"width": 844, "height": 390})
        pw.expect(pop).not_to_be_visible()
        browser.close()

"""Slack-style Option A inline unfurls for internal #msg/<id> links."""

import base64
import json
import os
import re

import pytest

pw = pytest.importorskip("playwright.sync_api")

# Valid 1x1 PNG bytes for attachment & board-storage image previews
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _open_page(browser, url, token, *, viewport=None, color_scheme="light"):
    ctx = browser.new_context(
        viewport=viewport or {"width": 1280, "height": 900},
        color_scheme=color_scheme,
    )
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    page.goto(url)
    pw.expect(page.locator("#messages")).to_be_visible()
    return ctx, page


@pytest.fixture
def browser():
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        yield b
        b.close()


def test_get_message_zero_leak_across_permissions(env):
    _, _, alice = env.human("alice")
    _, bob_tok, bob = env.human("bob")
    _, guest_tok, _ = env.agent("guestbot", owner=alice, role="guest")

    pub = env.op.create_channel("public-room")
    priv = alice.create_channel("secret-room", private=True)
    dm = alice.open_dm(env.op.me()["id"])

    m_pub = alice.post(pub["id"], "public note")
    m_priv = alice.post(priv["id"], "private secret")
    m_dm = alice.post(dm["id"], "dm secret")
    m_del = alice.post(pub["id"], "ephemeral note")
    env.op.delete_message(pub["id"], m_del["id"])

    # Bob cannot distinguish private, DM, deleted, or non-existent messages.
    with env.http(bob_tok) as hb:
        responses = [hb.get(f"/messages/{mid}") for mid in (m_priv["id"], m_dm["id"], m_del["id"], 999999)]
        assert all(r.status_code == 404 for r in responses)
        bodies = [r.json() for r in responses]
        assert len({json.dumps(b, sort_keys=True) for b in bodies}) == 1
        assert bodies[0]["error"]["message"] == "no such message"

        # Bob CAN read the public message and gets channel metadata.
        ok = hb.get(f"/messages/{m_pub['id']}")
        assert ok.status_code == 200
        assert ok.json()["channel"]["name"] == "public-room"

    # Guest outside public-room gets the identical 404 payload.
    with env.http(guest_tok) as hg:
        r_pub = hg.get(f"/messages/{m_pub['id']}")
        r_miss = hg.get("/messages/999999")
        assert r_pub.status_code == 404 and r_miss.status_code == 404
        assert r_pub.json() == r_miss.json()


def test_bare_custom_inline_thread_dm_attachments_and_jump(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    _, _, carlos = env.human("carlos", display_name="Carlos")

    evals = env.op.create_channel("evals")
    arena = env.op.create_channel("arena")
    feed = env.op.create_channel("feed")
    _, _, eval_bot = env.agent("eval-runner", owner=alice, channels=["arena"], display_name="eval-runner")

    # Target 1: public channel message by person (with XSS-sensitive characters)
    m_evals = carlos.post(evals["id"], "Decouple tick rate from provider latency with `action_delay_ms`. <img src=x onerror=window.__xss=1>")

    # Target 2: thread reply by agent with an image attachment
    t_root = carlos.post(arena["id"], "Latency sweep thread root")
    att = eval_bot.upload(arena["id"], TINY_PNG, filename='p95-drift.png')
    m_reply = eval_bot.post(
        arena["id"],
        "500-step sweep with `action_delay_ms=250`: p95 drift drops from 3.4s to 0.4s.",
        reply_to=t_root["id"],
        attachments=[att["id"]],
    )

    # Target 3: message with markdown-embedded board storage image
    with env.http(alice_tok) as ha:
        put = ha.put("/storage/alice/charts/sweep.png", content=TINY_PNG, headers={"Content-Type": "image/png"})
        assert put.status_code in (200, 201)
    m_storage = alice.post(evals["id"], "Storage chart attached:\n![sweep.png](/v1/storage/alice/charts/sweep.png)")

    # Target 4: DM message + non-image attachment
    dm = alice.open_dm(carlos.identity["id"])
    csv_att = carlos.upload(dm["id"], b"provider,p95_ms\nanthropic,410\n", filename="latency.csv")
    m_dm = carlos.post(dm["id"], "Syncing in DM about the rollout", attachments=[csv_att["id"]])

    # Host messages in #feed exercising every link placement
    h_bare = alice.post(feed["id"], f"Control the lag like discussed here?\n{env.url}/#msg/{m_evals['id']}")
    alice.edit(feed["id"], h_bare["id"], f"Control the lag like discussed here? (tuned)\n{env.url}/#msg/{m_evals['id']}")
    h_standalone = alice.post(feed["id"], f"{env.url}/#msg/{m_storage['id']}")
    h_custom = alice.post(feed["id"], f"See the [latency sweep reply](#msg/{m_reply['id']}) for numbers.")
    h_inline = alice.post(feed["id"], f"Matches {env.url}/#msg/{m_evals['id']} from earlier today.")
    h_dm = alice.post(feed["id"], f"From our chat:\n{env.url}/#msg/{m_dm['id']}")

    ctx, page = _open_page(browser, f"{env.url}/#feed", alice_tok)
    try:
        # 1. Bare trailing permalink collapses cleanly (no redundant ↪ message) and keeps (edited)
        bare_msg = page.locator(f'#messages .msg[data-mid="{h_bare["id"]}"]')
        bare_card = bare_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_evals["id"]}"][data-unfurl-state="ok"]')
        pw.expect(bare_card).to_be_visible()
        pw.expect(bare_msg.locator(".body")).to_contain_text("Control the lag like discussed here? (tuned)")
        pw.expect(bare_msg.locator(".body .edited")).to_be_visible()
        pw.expect(bare_msg.locator('.body a[data-internal]')).to_have_count(0)
        pw.expect(bare_card.locator(".uname")).to_have_text("Carlos")
        pw.expect(bare_card.locator(".ukind")).to_have_text("person")
        pw.expect(bare_card.locator(".umeta")).to_contain_text(f"#evals · #{m_evals['seq']}")
        pw.expect(bare_card.locator(".msg-unfurl-body")).to_contain_text("Decouple tick rate")
        pw.expect(bare_card.locator(".msg-unfurl-foot")).to_contain_text("Posted in #evals")
        pw.expect(bare_card.locator(".msg-unfurl-foot .jump")).to_have_text("View message →")
        assert page.evaluate("() => window.__xss") is None

        # 2. Standalone bare permalink hides empty .body and renders storage image thumbnail
        st_msg = page.locator(f'#messages .msg[data-mid="{h_standalone["id"]}"]')
        st_card = st_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_storage["id"]}"][data-unfurl-state="ok"]')
        pw.expect(st_card).to_be_visible()
        pw.expect(st_msg.locator(".body")).to_have_count(0)
        pw.expect(st_card.locator(".msg-unfurl-att-name")).to_have_text("sweep.png")
        pw.expect(st_card.locator(".msg-unfurl-thumb img")).to_be_visible()
        assert st_card.locator(".msg-unfurl-thumb img").evaluate("img => img.complete && img.naturalWidth > 0")

        # 3. Custom-text link stays intact in prose + thread reply unfurl with attachment thumbnail
        cust_msg = page.locator(f'#messages .msg[data-mid="{h_custom["id"]}"]')
        cust_link = cust_msg.locator(f'.body a[data-internal="msg/{m_reply["id"]}"]')
        pw.expect(cust_link).to_have_text("latency sweep reply")
        reply_card = cust_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_reply["id"]}"][data-unfurl-state="ok"]')
        pw.expect(reply_card).to_be_visible()
        pw.expect(reply_card.locator(".uname")).to_have_text("eval-runner")
        pw.expect(reply_card.locator(".ukind")).to_have_text("agent")
        pw.expect(reply_card.locator(".umeta")).to_contain_text(f"Thread in #arena · #{m_reply['seq']}")
        pw.expect(reply_card.locator(".msg-unfurl-foot")).to_contain_text("Thread reply in #arena")
        pw.expect(reply_card.locator(".msg-unfurl-foot .jump")).to_have_text("View in thread →")
        pw.expect(reply_card.locator(".msg-unfurl-att-name")).to_have_text("p95-drift.png")
        pw.expect(reply_card.locator(".msg-unfurl-thumb img")).to_be_visible()

        # Clicking attachment chip opens the attachment viewer without jumping away from #feed
        reply_card.locator(".msg-unfurl-att").click()
        pw.expect(page.locator("#viewer")).to_be_visible()
        page.keyboard.press("Escape")
        pw.expect(page.locator("#viewer")).not_to_be_visible()

        # 4. Mid-sentence bare link stays inline and upgrades to clean channel/seq label
        inl_msg = page.locator(f'#messages .msg[data-mid="{h_inline["id"]}"]')
        inl_link = inl_msg.locator(f'.body a[data-internal="msg/{m_evals["id"]}"]')
        pw.expect(inl_link).to_have_text(f"↪ #evals #{m_evals['seq']}")
        pw.expect(inl_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_evals["id"]}"][data-unfurl-state="ok"]')).to_be_visible()

        # 5. DM unfurl shows participant name, non-image file chip, and Direct message footer
        dm_msg = page.locator(f'#messages .msg[data-mid="{h_dm["id"]}"]')
        dm_card = dm_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_dm["id"]}"][data-unfurl-state="ok"]')
        pw.expect(dm_card).to_be_visible()
        pw.expect(dm_card.locator(".umeta")).to_contain_text("DM · Carlos")
        pw.expect(dm_card.locator(".msg-unfurl-att-name")).to_have_text("latency.csv")
        pw.expect(dm_card.locator(".msg-unfurl-thumb")).to_have_text("csv")
        pw.expect(dm_card.locator(".msg-unfurl-foot")).to_contain_text("Direct message")

        # 6. Clicking thread reply unfurl switches channel, opens thread drawer, and flashes target reply
        reply_card.locator(".msg-unfurl-foot .jump").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("arena")
        pw.expect(page.locator("#panel")).to_be_visible()
        flashed_reply = page.locator(f'#panel-scroll .msg[data-mid="{m_reply["id"]}"]')
        pw.expect(flashed_reply).to_be_visible()
        pw.expect(flashed_reply).to_have_class(re.compile(r"\bflash\b"))

        # 7. Verify markdown <p>...<br><a></p>\n trailing bare link collapse (marked output shape)
        collapsed_md = page.evaluate(
            "(mid) => extractUnfurls(`<p>Line one<br><a href=\"#msg/${mid}\" data-internal=\"msg/${mid}\" data-bare=\"1\">↪ message</a></p>\\n`)",
            m_evals["id"],
        )
        assert collapsed_md["unfurlIds"] == [m_evals["id"]]
        assert "data-internal" not in collapsed_md["html"]
        assert "Line one" in collapsed_md["html"]

        # 8. Go back to #feed and click top-level unfurl card to jump to #evals and flash message
        page.goto(f"{env.url}/#feed")
        bare_card2 = page.locator(f'#messages .msg[data-mid="{h_bare["id"]}"] .msg-unfurl[data-unfurl-id="{m_evals["id"]}"][data-unfurl-state="ok"]')
        pw.expect(bare_card2).to_be_visible()
        bare_card2.click()
        pw.expect(page.locator("#ch-title")).to_contain_text("evals")
        flashed_msg = page.locator(f'#messages .msg[data-mid="{m_evals["id"]}"]')
        pw.expect(flashed_msg).to_be_visible()
        pw.expect(flashed_msg).to_have_class(re.compile(r"\bflash\b"))
    finally:
        ctx.close()


def test_show_more_and_thread_drawer_unfurls(env, browser):
    _, alice_tok, alice = env.human("alice")
    ch = env.op.create_channel("clamp-room")

    short_msg = alice.post(ch["id"], "Short one-liner.")
    long_lines = "\n".join(f"Line {i}: Detailed evaluation notes about provider latency and tick cadence." for i in range(1, 9))
    long_msg = alice.post(ch["id"], long_lines)

    host_short = alice.post(ch["id"], f"Short ref:\n{env.url}/#msg/{short_msg['id']}")
    host_long = alice.post(ch["id"], f"Long ref:\n{env.url}/#msg/{long_msg['id']}")
    thread_reply = alice.post(ch["id"], f"Inside thread drawer:\n{env.url}/#msg/{long_msg['id']}", reply_to=host_short["id"])

    ctx, page = _open_page(browser, f"{env.url}/#clamp-room", alice_tok)
    try:
        # Short unfurl hides Show more
        short_card = page.locator(f'#messages .msg[data-mid="{host_short["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(short_card).to_be_visible()
        pw.expect(short_card.locator(".msg-unfurl-more")).to_be_hidden()

        # Long unfurl shows Show more; toggling expands/collapses without jumping
        long_card = page.locator(f'#messages .msg[data-mid="{host_long["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(long_card).to_be_visible()
        more_btn = long_card.locator(".msg-unfurl-more")
        pw.expect(more_btn).to_be_visible()
        pw.expect(more_btn).to_have_text("Show more")
        h_collapsed = long_card.locator(".msg-unfurl-body").bounding_box()["height"]

        more_btn.click()
        pw.expect(more_btn).to_have_text("Show less")
        pw.expect(long_card).to_have_class(re.compile(r"\bexpanded\b"))
        h_expanded = long_card.locator(".msg-unfurl-body").bounding_box()["height"]
        assert h_expanded > h_collapsed + 20

        more_btn.click()
        pw.expect(more_btn).to_have_text("Show more")
        pw.expect(long_card).not_to_have_class(re.compile(r"\bexpanded\b"))

        # Unfurl inside thread drawer renders & supports Show more
        page.locator(f'#messages .msg[data-mid="{host_short["id"]}"] .replies').click()
        drawer_card = page.locator(f'#panel-scroll .msg[data-mid="{thread_reply["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(drawer_card).to_be_visible()
        pw.expect(drawer_card.locator(".msg-unfurl-more")).to_have_text("Show more")
        drawer_card.locator(".msg-unfurl-more").click()
        pw.expect(drawer_card.locator(".msg-unfurl-more")).to_have_text("Show less")
    finally:
        ctx.close()


def test_permission_isolation_zero_leak_fallback_and_auth_switch(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    _, bob_tok, bob = env.human("bob", display_name="Bob")
    _, guest_tok, guest = env.agent("guest-reader", owner=alice, role="guest")

    pub = env.op.create_channel("shared")
    other_pub = env.op.create_channel("members-only-pub")
    priv = alice.create_channel("top-secret-chan", private=True)
    dm = alice.open_dm(env.op.me()["id"])
    env.op.add_member(pub["id"], guest.identity["id"])

    m_priv = alice.post(priv["id"], "CLASSIFIED_PRIVATE_BODY")
    m_dm = alice.post(dm["id"], "CLASSIFIED_DM_BODY")
    m_del = alice.post(pub["id"], "DELETED_SECRET_BODY")
    env.op.delete_message(pub["id"], m_del["id"])
    m_other_pub = alice.post(other_pub["id"], "GUEST_RESTRICTED_BODY")

    # Host messages linking to all inaccessible targets
    h_priv = alice.post(pub["id"], f"Check [private note](#msg/{m_priv['id']})")
    h_dm = alice.post(pub["id"], f"DM link:\n{env.url}/#msg/{m_dm['id']}")
    h_del = alice.post(pub["id"], f"Deleted link:\n{env.url}/#msg/{m_del['id']}")
    h_miss = alice.post(pub["id"], f"Missing link:\n{env.url}/#msg/888888")
    h_other = alice.post(pub["id"], f"Other public:\n{env.url}/#msg/{m_other_pub['id']}")

    # Bob sees zero-leak unavailable fallback for private, DM, deleted, and missing; no alert on click
    ctx, page = _open_page(browser, f"{env.url}/#shared", bob_tok)
    alerts = []
    page.on("dialog", lambda d: (alerts.append(d.message), d.dismiss()))
    try:
        unavail_texts = []
        for hid in (h_priv["id"], h_dm["id"], h_del["id"], h_miss["id"]):
            card = page.locator(f'#messages .msg[data-mid="{hid}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')
            pw.expect(card).to_be_visible()
            text = card.inner_text()
            assert "Message unavailable" in text
            assert "Deleted or outside your channel access" in text
            unavail_texts.append(text)
        # All 4 unavailable cards render identically (zero existence distinction)
        assert len(set(unavail_texts)) == 1
        page_text = page.locator("#messages").inner_text()
        for secret in ("top-secret-chan", "CLASSIFIED_PRIVATE_BODY", "CLASSIFIED_DM_BODY", "DELETED_SECRET_BODY"):
            assert secret not in page_text

        # Clicking unavailable card or unavailable custom link must NEVER trigger alert()
        page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl.unavail').click()
        page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .body a[data-internal="msg/{m_priv["id"]}"]').click()
        pw.expect(page.locator("#unfurl-notice")).to_contain_text("Message unavailable")
        assert alerts == []
    finally:
        ctx.close()

    # Guest in #shared cannot see #members-only-pub message -> unavailable fallback
    gctx, gpage = _open_page(browser, f"{env.url}/#shared", guest_tok)
    try:
        gcard = gpage.locator(f'#messages .msg[data-mid="{h_other["id"]}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')
        pw.expect(gcard).to_be_visible()
        assert "GUEST_RESTRICTED_BODY" not in gpage.locator("#messages").inner_text()
        assert "members-only-pub" not in gpage.locator("#messages").inner_text()
    finally:
        gctx.close()

    # Auth/identity switch clears unfurl cache (Alice sees private card -> switching to Bob shows unavailable)
    sctx, spage = _open_page(browser, f"{env.url}/#shared", alice_tok)
    try:
        pw.expect(spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_contain_text("CLASSIFIED_PRIVATE_BODY")
        spage.evaluate("(tok) => { localStorage.setItem('msgboard:token', tok); state.token = tok; boot(); }", bob_tok)
        pw.expect(spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')).to_be_visible()
        assert "CLASSIFIED_PRIVATE_BODY" not in spage.locator("#messages").inner_text()
    finally:
        sctx.close()


def test_no_recursion_dedup_cap_and_fetch_dedup(env, browser):
    _, alice_tok, alice = env.human("alice")
    src = env.op.create_channel("sources")
    hub = env.op.create_channel("hub")

    # Chain A -> B -> C (A in #hub, B and C in #sources)
    msg_c = alice.post(src["id"], "Leaf message C content")
    msg_b = alice.post(src["id"], f"Middle message B links to C:\n{env.url}/#msg/{msg_c['id']}")
    msg_a = alice.post(hub["id"], f"Top message A links to B:\n{env.url}/#msg/{msg_b['id']}")

    # 4 distinct messages for dedup + cap-at-3 test
    m1 = alice.post(src["id"], "Target one")
    m2 = alice.post(src["id"], "Target two")
    m3 = alice.post(src["id"], "Target three")
    m4 = alice.post(src["id"], "Target four (should stay plain link)")

    msg_many = alice.post(
        hub["id"],
        f"Check {env.url}/#msg/{m1['id']} and repeat {env.url}/#msg/{m1['id']} plus "
        f"{env.url}/#msg/{m2['id']}, {env.url}/#msg/{m3['id']}, and {env.url}/#msg/{m4['id']}.",
    )
    # Second host message referencing m1 simultaneously to verify concurrent fetch dedup
    msg_dup_host = alice.post(hub["id"], f"Also referencing target one:\n{env.url}/#msg/{m1['id']}")

    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_tok) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    fetched_ids = []
    page.on("request", lambda req: fetched_ids.append(req.url.rsplit("/v1/messages/", 1)[1]) if "/v1/messages/" in req.url and req.method == "GET" else None)

    try:
        page.goto(f"{env.url}/#hub")
        # Wait for A's unfurl of B and all 3 capped unfurls to finish hydrating
        card_b = page.locator(f'#messages .msg[data-mid="{msg_a["id"]}"] .msg-unfurl[data-unfurl-id="{msg_b["id"]}"][data-unfurl-state="ok"]')
        pw.expect(card_b).to_be_visible()
        many_el = page.locator(f'#messages .msg[data-mid="{msg_many["id"]}"]')
        pw.expect(many_el.locator('.msg-unfurl[data-unfurl-state="ok"]')).to_have_count(3)
        pw.expect(page.locator(f'#messages .msg[data-mid="{msg_dup_host["id"]}"] .msg-unfurl[data-unfurl-id="{m1["id"]}"][data-unfurl-state="ok"]')).to_be_visible()

        # No recursive unfurling: inside B's preview, link to C is flattened to plain "↪ message" and C was never fetched
        pw.expect(card_b.locator(".msg-unfurl")).to_have_count(0)
        nested_c = card_b.locator(f'.msg-unfurl-body a[data-internal="msg/{msg_c["id"]}"]')
        pw.expect(nested_c).to_have_text("↪ message")
        assert str(msg_c["id"]) not in fetched_ids

        # Deduplication & max-3 cap: M1, M2, M3 unfurled once each; M4 stays normal link and was never fetched
        unfurled_ids = many_el.locator(".msg-unfurl").evaluate_all("els => els.map(e => Number(e.dataset.unfurlId))")
        assert unfurled_ids == [m1["id"], m2["id"], m3["id"]]
        link_m4 = many_el.locator(f'.body a[data-internal="msg/{m4["id"]}"]')
        pw.expect(link_m4).to_be_visible()
        pw.expect(link_m4).to_have_text("↪ message")
        assert str(m4["id"]) not in fetched_ids

        # Concurrent fetch dedup: m1 was referenced across multiple links & messages, fetched only once
        assert fetched_ids.count(str(m1["id"])) == 1
    finally:
        ctx.close()


def test_live_edit_and_delete_update_unfurls(env, browser):
    _, alice_tok, alice = env.human("alice", role="admin")
    ch = env.op.create_channel("live-updates")

    target = alice.post(ch["id"], "Original target text")
    host = alice.post(ch["id"], f"Referencing target:\n{env.url}/#msg/{target['id']}")

    ctx, page = _open_page(browser, f"{env.url}/#live-updates", alice_tok)
    page.on("dialog", lambda d: d.accept())
    try:
        card = page.locator(f'#messages .msg[data-mid="{host["id"]}"] .msg-unfurl[data-unfurl-id="{target["id"]}"]')
        pw.expect(card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(card.locator(".msg-unfurl-body")).to_contain_text("Original target text")

        # Live edit via API propagates through pollLoop -> applyEdit -> unfurl card updates
        alice.edit(ch["id"], target["id"], "Updated target text after edit")
        pw.expect(card.locator(".msg-unfurl-body")).to_contain_text("Updated target text after edit")

        # Deleting target via UI immediately flips the unfurl to unavailable fallback
        target_el = page.locator(f'#messages .msg[data-mid="{target["id"]}"]')
        target_el.hover()
        target_el.locator("[data-more]").click()
        target_el.locator(f'[data-delete-msg="{target["id"]}"]').click()

        pw.expect(card).to_have_attribute("data-unfurl-state", "unavail")
        pw.expect(card).to_contain_text("Message unavailable")
    finally:
        ctx.close()


def test_light_dark_and_mobile_layout(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    ch = env.op.create_channel("visual")
    target = alice.post(ch["id"], "Checking light, dark, and narrow mobile viewport layout with `inline_code`.")
    host = alice.post(ch["id"], f"Looks great:\n{env.url}/#msg/{target['id']}")

    for scheme, vp in [
        ("light", {"width": 1280, "height": 900}),
        ("dark", {"width": 1280, "height": 900}),
        ("light", {"width": 375, "height": 812}),
        ("dark", {"width": 375, "height": 812}),
    ]:
        ctx, page = _open_page(browser, f"{env.url}/#visual", alice_tok, viewport=vp, color_scheme=scheme)
        try:
            card = page.locator(f'#messages .msg[data-mid="{host["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
            pw.expect(card).to_be_visible()
            # No horizontal overflow in scroll container or unfurl card
            overflow = page.evaluate("""() => {
                const sc = document.getElementById('scroll');
                return { scrollW: sc.scrollWidth, clientW: sc.clientWidth, docW: document.documentElement.scrollWidth, winW: window.innerWidth };
            }""")
            assert overflow["docW"] <= overflow["winW"] + 1, (scheme, vp, overflow)
            border_w = card.evaluate("el => getComputedStyle(el).borderLeftWidth")
            assert border_w == "3px"
        finally:
            ctx.close()

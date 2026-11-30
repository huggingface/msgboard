"""Slack-style Option A inline unfurls for internal #msg/<id> links."""

import base64
import gzip
import json
import os
import re
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
CDN_DIR = Path(__file__).parent / "fixtures" / "cdn"


def _serve_pinned_cdn(page):
    """Serve SRI-verified marked, DOMPurify, and KaTeX locally so markdown tests run offline."""
    def handle(route):
        url = route.request.url
        name = url.rsplit("/", 1)[-1]
        gz = CDN_DIR / f"{name}.gz"
        if gz.exists():
            ctype = "text/css" if name.endswith(".css") else "application/javascript"
            return route.fulfill(status=200, content_type=ctype, body=gzip.decompress(gz.read_bytes()))
        return route.abort()

    page.route("https://cdnjs.cloudflare.com/**", handle)


def _open_page(browser, url, token, *, viewport=None, color_scheme="light", markdown=False):
    ctx = browser.new_context(
        viewport=viewport or {"width": 1280, "height": 900},
        color_scheme=color_scheme,
    )
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
    page = ctx.new_page()
    if markdown:
        _serve_pinned_cdn(page)
    else:
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    page.goto(url)
    pw.expect(page.locator("#messages")).to_be_visible()
    if markdown:
        page.wait_for_function("() => typeof window.marked !== 'undefined' && typeof window.DOMPurify !== 'undefined'")
    return ctx, page


@pytest.fixture
def browser():
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        yield b
        b.close()


def test_bare_custom_inline_thread_dm_attachments_jump_and_keyboard(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    _, _, carlos = env.human("carlos", display_name="Carlos")

    evals = env.op.create_channel("evals")
    arena = env.op.create_channel("arena")
    feed = env.op.create_channel("feed")
    _, _, eval_bot = env.agent("eval-runner", owner=alice, channels=["arena"], display_name="eval-runner")

    m_evals = carlos.post(evals["id"], "Decouple tick rate from provider latency with `action_delay_ms`. <img src=x onerror=window.__xss=1>")

    t_root = carlos.post(arena["id"], "Latency sweep thread root")
    att = eval_bot.upload(arena["id"], TINY_PNG, filename="p95-drift.png")
    m_reply = eval_bot.post(
        arena["id"],
        "500-step sweep with `action_delay_ms=250`: p95 drift drops from 3.4s to 0.4s.",
        reply_to=t_root["id"],
        attachments=[att["id"]],
    )

    with env.http(alice_tok) as ha:
        put = ha.put("/storage/alice/charts/sweep.png", content=TINY_PNG, headers={"Content-Type": "image/png"})
        assert put.status_code in (200, 201)
    m_storage = alice.post(evals["id"], "Storage chart attached:\n![sweep.png](/v1/storage/alice/charts/sweep.png)")

    dm = alice.open_dm(carlos.identity["id"])
    csv_att = carlos.upload(dm["id"], b"provider,p95_ms\nanthropic,410\n", filename="latency.csv")
    m_dm = carlos.post(dm["id"], "Syncing in DM about the rollout", attachments=[csv_att["id"]])

    # Bare trailing on its own line (edited), standalone bare, custom link, same-line trailing/block-prefixed, and DM
    h_bare = alice.post(feed["id"], f"Control the lag like discussed here?\n{env.url}/#msg/{m_evals['id']}")
    alice.edit(feed["id"], h_bare["id"], f"Control the lag like discussed here? (tuned)\n{env.url}/#msg/{m_evals['id']}")
    h_standalone = alice.post(feed["id"], f"{env.url}/#msg/{m_storage['id']}")
    h_custom = alice.post(feed["id"], f"See the [latency sweep reply](#msg/{m_reply['id']}) for numbers.")
    h_inline = alice.post(feed["id"], f"Three refs: {env.url}/#msg/{m_evals['id']} and {env.url}/#msg/{m_dm['id']}")
    h_block = alice.post(feed["id"], f"- {env.url}/#msg/{m_evals['id']}")
    h_dm = alice.post(feed["id"], f"From our chat:\n{env.url}/#msg/{m_dm['id']}")

    ctx, page = _open_page(browser, f"{env.url}/#feed", alice_tok)
    try:
        # 1. Bare trailing permalink on its own line collapses cleanly and keeps (edited)
        bare_msg = page.locator(f'#messages .msg[data-mid="{h_bare["id"]}"]')
        bare_card = bare_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_evals["id"]}"][data-unfurl-state="ok"]')
        pw.expect(bare_card).to_be_visible()
        pw.expect(bare_msg.locator(".body")).to_contain_text("Control the lag like discussed here? (tuned)")
        pw.expect(bare_msg.locator(".body .edited")).to_be_visible()
        pw.expect(bare_msg.locator(".body a[data-internal]")).to_have_count(0)
        pw.expect(bare_card.locator(".uname")).to_have_text("Carlos")
        pw.expect(bare_card.locator(".ukind")).to_have_text("person")
        umeta = bare_card.locator(".umeta").inner_text()
        assert not umeta.startswith("·")
        assert f"#evals · #{m_evals['seq']}" in umeta
        pw.expect(bare_card.locator(".msg-unfurl-body")).to_contain_text("Decouple tick rate")
        pw.expect(bare_card.locator(".msg-unfurl-foot")).to_contain_text("Posted in #evals")
        # Semantics (#15): card is not a nested role=link; excerpt is inert; jump is a real <a>
        assert bare_card.get_attribute("role") is None and bare_card.get_attribute("tabindex") is None
        assert bare_card.locator(".msg-unfurl-body").get_attribute("inert") is not None
        jump_a = bare_card.locator("a.jump")
        pw.expect(jump_a).to_have_text("View message →")
        assert jump_a.get_attribute("href") == f"#msg/{m_evals['id']}"
        assert page.evaluate("() => window.__xss") is None

        # 2. Standalone bare permalink hides empty .body and renders storage image thumbnail with empty alt
        st_msg = page.locator(f'#messages .msg[data-mid="{h_standalone["id"]}"]')
        st_card = st_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_storage["id"]}"][data-unfurl-state="ok"]')
        pw.expect(st_card).to_be_visible()
        pw.expect(st_msg.locator(".body")).to_have_count(0)
        pw.expect(st_card.locator(".msg-unfurl-att-name")).to_have_text("sweep.png")
        thumb = st_card.locator(".msg-unfurl-thumb img")
        pw.expect(thumb).to_be_visible()
        assert thumb.get_attribute("alt") == ""
        assert thumb.evaluate("img => img.complete && img.naturalWidth > 0")

        # 3. Custom link stays intact + thread reply unfurl with attachment chip opening #viewer
        cust_msg = page.locator(f'#messages .msg[data-mid="{h_custom["id"]}"]')
        pw.expect(cust_msg.locator(f'.body a[data-internal="msg/{m_reply["id"]}"]')).to_have_text("latency sweep reply")
        reply_card = cust_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_reply["id"]}"][data-unfurl-state="ok"]')
        pw.expect(reply_card).to_be_visible()
        pw.expect(reply_card.locator(".uname")).to_have_text("eval-runner")
        pw.expect(reply_card.locator(".ukind")).to_have_text("agent")
        pw.expect(reply_card.locator(".umeta")).to_contain_text(f"Thread in #arena · #{m_reply['seq']}")
        pw.expect(reply_card.locator(".msg-unfurl-foot")).to_contain_text("Thread reply in #arena")
        pw.expect(reply_card.locator("a.jump")).to_have_text("View in thread →")
        pw.expect(reply_card.locator(".msg-unfurl-att-name")).to_have_text("p95-drift.png")
        pw.expect(reply_card.locator(".msg-unfurl-thumb img")).to_be_visible()
        reply_card.locator(".msg-unfurl-att").click()
        pw.expect(page.locator("#viewer")).to_be_visible()
        page.keyboard.press("Escape")
        pw.expect(page.locator("#viewer")).not_to_be_visible()

        # 4. Same-line trailing and block-prefixed bare links stay inline with upgraded labels (#13)
        inl_msg = page.locator(f'#messages .msg[data-mid="{h_inline["id"]}"]')
        pw.expect(inl_msg.locator(f'.body a[data-internal="msg/{m_evals["id"]}"]')).to_have_text(f"↪ #evals #{m_evals['seq']}")
        pw.expect(inl_msg.locator(f'.body a[data-internal="msg/{m_dm["id"]}"]')).to_have_text(f"↪ DM #{m_dm['seq']}")
        blk_msg = page.locator(f'#messages .msg[data-mid="{h_block["id"]}"]')
        pw.expect(blk_msg.locator(".body")).to_contain_text(f"- ↪ #evals #{m_evals['seq']}")

        # 5. DM unfurl shows participant name, CSV chip, and Direct message footer
        dm_card = page.locator(f'#messages .msg[data-mid="{h_dm["id"]}"] .msg-unfurl[data-unfurl-id="{m_dm["id"]}"][data-unfurl-state="ok"]')
        pw.expect(dm_card).to_be_visible()
        pw.expect(dm_card.locator(".umeta")).to_contain_text("DM · Carlos")
        pw.expect(dm_card.locator(".msg-unfurl-att-name")).to_have_text("latency.csv")
        pw.expect(dm_card.locator(".msg-unfurl-thumb")).to_have_text("csv")
        pw.expect(dm_card.locator(".msg-unfurl-foot")).to_contain_text("Direct message")

        # 6. Keyboard activation (Enter on focused real <a>) jumps into thread drawer and flashes reply
        reply_card.locator("a.jump").focus()
        page.keyboard.press("Enter")
        pw.expect(page.locator("#ch-title")).to_contain_text("arena")
        pw.expect(page.locator("#panel")).to_be_visible()
        flashed_reply = page.locator(f'#panel-scroll .msg[data-mid="{m_reply["id"]}"]')
        pw.expect(flashed_reply).to_be_visible()
        pw.expect(flashed_reply).to_have_class(re.compile(r"\bflash\b"))

        # 7. Whole-card pointer click jumps to top-level message in #evals and flashes it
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


def test_show_more_scroll_stability_and_thread_drawer(env, browser):
    _, alice_tok, alice = env.human("alice")
    src = env.op.create_channel("clamp-src")
    ch = env.op.create_channel("clamp-room")

    short_msg = alice.post(src["id"], "Short one-liner.")
    long_lines = "\n\n".join(f"Paragraph {i}: Detailed latency sweep notes and tick cadence settings." for i in range(1, 9))
    long_msg = alice.post(src["id"], long_lines)
    # Create enough messages so the feed scrolls and we can verify mid-feed scroll stability
    host_top = alice.post(ch["id"], f"Top hydrated card:\n{env.url}/#msg/{long_msg['id']}")
    mids = [alice.post(ch["id"], f"Spacer message {i} with enough text to occupy vertical feed height.").get("id") for i in range(20)]
    host_short = alice.post(ch["id"], f"Short ref:\n{env.url}/#msg/{short_msg['id']}")
    host_long = alice.post(ch["id"], f"Long ref:\n{env.url}/#msg/{long_msg['id']}")
    thread_reply = alice.post(ch["id"], f"Inside thread drawer:\n{env.url}/#msg/{long_msg['id']}", reply_to=host_short["id"])
    for i in range(20, 32):
        alice.post(ch["id"], f"Trailing spacer message {i} to keep mid-feed scrollable.")

    ctx = browser.new_context(viewport={"width": 1280, "height": 700})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_tok) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())

    # Hold long_msg fetch so we can release it while scrolled up mid-history and verify scroll stability (#4)
    hold = {"release": False}
    def gate_long(route):
        if not hold["release"] and route.request.url.endswith(f"/v1/messages/{long_msg['id']}"):
            page.wait_for_timeout(50)
        route.continue_()

    held_routes = []
    def hold_long(route):
        if route.request.url.endswith(f"/v1/messages/{long_msg['id']}") and not hold["release"]:
            held_routes.append(route)
            return
        route.continue_()

    page.route(f"**/v1/messages/{long_msg['id']}", hold_long)
    try:
        page.goto(f"{env.url}/#clamp-room")
        pw.expect(page.locator("#messages")).to_be_visible()
        # Scroll to host_top + first spacer so host_top's loading card enters viewport, while spacer sits below it
        anchor_msg = page.locator(f'#messages .msg[data-mid="{mids[0]}"]')
        anchor_msg.scroll_into_view_if_needed()
        page.wait_for_function("() => document.querySelectorAll('.msg-unfurl[data-unfurl-state=\"loading\"]').length > 0")
        # Wait briefly for IntersectionObserver to enqueue the fetch
        page.wait_for_function(
            "() => true",
        )
        # Ensure the held route fired, then measure anchor Y before releasing
        for _ in range(40):
            if held_routes:
                break
            page.wait_for_timeout(50)
        assert held_routes, "expected viewport card fetch to be intercepted"
        y_before = anchor_msg.bounding_box()["y"]
        hold["release"] = True
        for r in held_routes:
            r.continue_()
        top_card = page.locator(f'#messages .msg[data-mid="{host_top["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(top_card).to_be_visible()
        y_after = anchor_msg.bounding_box()["y"]
        assert abs(y_after - y_before) < 6, f"anchor shifted during hydration: {y_before} -> {y_after}"

        # Short unfurl hides Show more
        short_el = page.locator(f'#messages .msg[data-mid="{host_short["id"]}"]')
        short_el.scroll_into_view_if_needed()
        short_card = short_el.locator('.msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(short_card).to_be_visible()
        pw.expect(short_card.locator(".msg-unfurl-more")).to_be_hidden()

        # Long unfurl: Show more has >=24px hit height, aria-controls, and stays under pointer when toggled (#4, #15)
        long_card = page.locator(f'#messages .msg[data-mid="{host_long["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        long_card.scroll_into_view_if_needed()
        pw.expect(long_card).to_be_visible()
        more_btn = long_card.locator(".msg-unfurl-more")
        pw.expect(more_btn).to_be_visible()
        pw.expect(more_btn).to_have_text("Show more")
        assert more_btn.bounding_box()["height"] >= 24
        ctrl_id = more_btn.get_attribute("aria-controls")
        assert ctrl_id and long_card.locator(f"#{ctrl_id}").count() == 1
        # Plain-mode blank lines were collapsed so 3 real lines of content fit before clamp
        h_collapsed = long_card.locator(".msg-unfurl-body").bounding_box()["height"]
        assert h_collapsed <= 68
        btn_y_before = more_btn.bounding_box()["y"]
        more_btn.click()
        pw.expect(more_btn).to_have_text("Show less")
        pw.expect(long_card).to_have_class(re.compile(r"\bexpanded\b"))
        assert abs(more_btn.bounding_box()["y"] - btn_y_before) < 6
        assert long_card.locator(".msg-unfurl-body").bounding_box()["height"] > h_collapsed + 20
        more_btn.click()
        pw.expect(more_btn).to_have_text("Show more")

        # Unfurl inside thread drawer renders & expands cleanly
        short_el.locator(".replies").click()
        drawer_card = page.locator(f'#panel-scroll .msg[data-mid="{thread_reply["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(drawer_card).to_be_visible()
        pw.expect(drawer_card.locator(".msg-unfurl-more")).to_have_text("Show more")
        drawer_card.locator(".msg-unfurl-more").click()
        pw.expect(drawer_card.locator(".msg-unfurl-more")).to_have_text("Show less")
    finally:
        ctx.close()


def test_markdown_mode_tables_math_and_xss_regressions(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    src = env.op.create_channel("md-src")
    ch = env.op.create_channel("md-feed")

    table_msg = alice.post(
        src["id"],
        "| Provider | p50 | p95 | Status |\n| --- | --- | --- | --- |\n"
        + "\n".join(f"| prov-{i} | {100 + i}ms | {200 + i}ms | ok |" for i in range(6)),
    )
    math_msg = alice.post(src["id"], "$$\n\\begin{aligned}\na &= b + c \\\\\nd &= e + f \\\\\ng &= h + i \\\\\nj &= k + l\n\\end{aligned}\n$$")
    h_table = alice.post(ch["id"], f"Markdown newline collapse:\n{env.url}/#msg/{table_msg['id']}")
    h_para = alice.post(ch["id"], f"Markdown paragraph collapse:\n\n{env.url}/#msg/{math_msg['id']}")

    # #1 XSS payloads (plain mode + markdown mode where >*20000 forces md() to throw into renderPlain)
    xss_link = "hi https://e.com[x](/v1/a/onmouseover=window.onerror=alert;throw/1///)"
    xss_img = "hi https://e.com![x](https://a.b/onmouseover=window.onerror=alert;throw/2///)"
    xss_throw = ">" * 20000 + " " + xss_link
    m_xss1 = alice.post(ch["id"], xss_link)
    m_xss2 = alice.post(ch["id"], xss_img)
    m_xss3 = alice.post(ch["id"], xss_throw)

    # #12 renderPlain edge cases (adjacent URL, code inside link label, balanced parens, linked image, ![] local hash)
    m_plain_edge = alice.post(
        ch["id"],
        "Harmless https://example.com[docs](https://example.org) · "
        "See [`renderPlain`](https://github.com/x/y) · "
        "[wiki](https://en.wikipedia.org/wiki/Foo_(bar)) · "
        "[![badge](https://img.shields.io/x.svg)](https://example.com) · "
        "![x](#msg/5)",
    )

    for markdown in (True, False):
        ctx, page = _open_page(browser, f"{env.url}/#md-feed", alice_tok, markdown=markdown)
        dialogs = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        try:
            # Verify ZERO on* attributes and ZERO dialogs on all XSS payloads in BOTH modes
            for mid in (m_xss1["id"], m_xss2["id"], m_xss3["id"]):
                body = page.locator(f'#messages .msg[data-mid="{mid}"] .body')
                pw.expect(body).to_be_visible()
                handlers = body.evaluate(
                    "e => [...e.querySelectorAll('*')].flatMap(n => [...n.attributes].filter(a => a.name.startsWith('on')).map(a => a.name))"
                )
                assert handlers == [], (markdown, mid, handlers)
            assert dialogs == []

            if markdown:
                # Real marked <p>...<br><a></p>\n and <p><a></p>\n collapse cleanly (scroll into view for viewport-gated fetch)
                t_msg = page.locator(f'#messages .msg[data-mid="{h_table["id"]}"]')
                t_msg.scroll_into_view_if_needed()
                pw.expect(t_msg.locator(".body.md")).to_be_visible()
                pw.expect(t_msg.locator(".body a[data-internal]")).to_have_count(0)
                t_card = t_msg.locator(f'.msg-unfurl[data-unfurl-id="{table_msg["id"]}"][data-unfurl-state="ok"]')
                pw.expect(t_card).to_be_visible()
                # 6-row table is capped at 3 lines and reveals Show more (#7)
                assert t_card.locator(".msg-unfurl-body").bounding_box()["height"] <= 70
                pw.expect(t_card.locator(".msg-unfurl-more")).to_be_visible()

                p_msg = page.locator(f'#messages .msg[data-mid="{h_para["id"]}"]')
                p_msg.scroll_into_view_if_needed()
                pw.expect(p_msg.locator(".body a[data-internal]")).to_have_count(0)
                p_card = p_msg.locator(f'.msg-unfurl[data-unfurl-id="{math_msg["id"]}"][data-unfurl-state="ok"]')
                pw.expect(p_card).to_be_visible()
                assert p_card.locator(".msg-unfurl-body").bounding_box()["height"] <= 70
                pw.expect(p_card.locator(".msg-unfurl-more")).to_be_visible()
            else:
                # #12 renderPlain multi-pass restore, balanced parens, and adjacent URL preservation
                pe = page.locator(f'#messages .msg[data-mid="{m_plain_edge["id"]}"] .body')
                text = pe.inner_text()
                assert "\x00" not in text
                assert "See renderPlain" in text
                assert "wiki)" not in text and "wiki" in text
                assert "badge" in text and "0" not in text
                assert "![x](#msg/5)" in text
                assert pe.locator('a[href="https://en.wikipedia.org/wiki/Foo_(bar)"]').count() == 1
                assert pe.locator('a[href="https://example.com"]').count() >= 2
                assert pe.locator('a[href="https://example.org"]').count() == 1
        finally:
            ctx.close()


def test_permission_isolation_observing_revalidation_and_auth_switch(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    _, bob_tok, bob = env.human("bob", display_name="Bob")
    _, guest_tok, guest = env.agent("guest-reader", owner=alice, role="guest")

    pub = env.op.create_channel("shared")
    other_pub = env.op.create_channel("members-only-pub")
    priv = alice.create_channel("top-secret-chan", private=True)
    dm = alice.open_dm(env.op.me()["id"])
    dm_ab = alice.open_dm(bob.identity["id"])
    env.op.add_member(pub["id"], guest.identity["id"])

    with env.http(alice_tok) as ha:
        assert ha.put("/storage/alice/priv/secret.png", content=TINY_PNG, headers={"Content-Type": "image/png"}).status_code in (200, 201)
    m_priv = alice.post(priv["id"], "CLASSIFIED_PRIVATE_BODY\n![secret.png](/v1/storage/alice/priv/secret.png)")
    m_dm = alice.post(dm["id"], "CLASSIFIED_DM_BODY")
    m_dm_ab = alice.post(dm_ab["id"], "SALARY_DETAILS_BETWEEN_ALICE_AND_BOB")
    m_del = alice.post(pub["id"], "DELETED_SECRET_BODY")
    env.op.delete_message(pub["id"], m_del["id"])
    m_other_pub = alice.post(other_pub["id"], "GUEST_RESTRICTED_BODY")

    h_priv = alice.post(pub["id"], f"Check [private note](#msg/{m_priv['id']})")
    h_dm = alice.post(pub["id"], f"DM link:\n{env.url}/#msg/{m_dm['id']}")
    h_dm_ab = alice.post(pub["id"], f"Alice+Bob DM:\n{env.url}/#msg/{m_dm_ab['id']}")
    h_del = alice.post(pub["id"], f"Deleted link:\n{env.url}/#msg/{m_del['id']}")
    h_miss = alice.post(pub["id"], f"Missing link:\n{env.url}/#msg/888888")
    h_other = alice.post(pub["id"], f"Other public:\n{env.url}/#msg/{m_other_pub['id']}")
    # 4th+ link is uncached so clicking it tests the uncached-404 routeHash toast branch without alert()
    h_uncached = alice.post(
        pub["id"],
        f"{env.url}/#msg/{m_del['id']} {env.url}/#msg/{m_dm['id']} {env.url}/#msg/{m_priv['id']} [uncached missing](#msg/777777)",
    )

    # 1. Bob sees identical zero-leak fallbacks, no alerts on click (cached OR uncached), and can open after gaining access (#3)
    ctx, page = _open_page(browser, f"{env.url}/#shared", bob_tok)
    alerts = []
    page.on("dialog", lambda d: (alerts.append(d.message), d.dismiss()))
    try:
        unavail_texts = []
        for hid in (h_priv["id"], h_dm["id"], h_del["id"], h_miss["id"]):
            card = page.locator(f'#messages .msg[data-mid="{hid}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')
            pw.expect(card).to_be_visible()
            t = card.inner_text()
            assert "Message unavailable" in t and "Deleted or outside your channel access" in t
            unavail_texts.append(t)
        assert len(set(unavail_texts)) == 1
        page_text = page.locator("#messages").inner_text()
        for secret in ("top-secret-chan", "CLASSIFIED_PRIVATE_BODY", "CLASSIFIED_DM_BODY", "DELETED_SECRET_BODY"):
            assert secret not in page_text

        # Clicking unavailable card, cached-unavailable link, AND uncached-404 link never triggers alert()
        page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl.unavail').click()
        page.locator(f'#messages .msg[data-mid="{h_uncached["id"]}"] .body a[data-internal="msg/777777"]').click()
        notice = page.locator("#unfurl-notice")
        pw.expect(notice).to_contain_text("Message unavailable")
        # Toast sits above the composer (#17)
        assert notice.bounding_box()["y"] + notice.bounding_box()["height"] <= page.locator("#composer").bounding_box()["y"] + 2
        assert alerts == []

        # #3: Alice adds Bob to #top-secret-chan -> clicking [private note] ALWAYS fetches fresh (never short-circuits on cached unavail)
        alice.add_member(priv["id"], bob.identity["id"])
        page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .body a[data-internal="msg/{m_priv["id"]}"]').click()
        pw.expect(page.locator("#ch-title")).to_contain_text("top-secret-chan")
        pw.expect(page.locator(f'#messages .msg[data-mid="{m_priv["id"]}"]')).to_be_visible()

        # Back in #shared, Bob sees the resolved #top-secret-chan unfurl; then Alice removes Bob -> refreshChannels evicts it (#2)
        page.locator('#channels button:has-text("shared")').click()
        pw.expect(page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_contain_text("CLASSIFIED_PRIVATE_BODY")
        with env.http(alice_tok) as ha:
            assert ha.delete(f"/channels/{priv['id']}/members/{bob.identity['id']}").status_code == 200
        # Trigger channel refresh by switching to #members-only-pub (or reloading channels via nav) and returning to #shared
        page.locator('#channels button:has-text("members-only-pub")').click()
        pw.expect(page.locator("#ch-title")).to_contain_text("members-only-pub")
        page.locator('#channels button:has-text("shared")').click()
        pw.expect(page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')).to_be_visible()
        assert "CLASSIFIED_PRIVATE_BODY" not in page.locator("#messages").inner_text()
    finally:
        ctx.close()

    # 2. Guest in #shared cannot see #members-only-pub message -> unavailable fallback
    gctx, gpage = _open_page(browser, f"{env.url}/#shared", guest_tok)
    try:
        pw.expect(gpage.locator(f'#messages .msg[data-mid="{h_other["id"]}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')).to_be_visible()
        assert "GUEST_RESTRICTED_BODY" not in gpage.locator("#messages").inner_text()
    finally:
        gctx.close()

    # 3. #11 Observing card: operator (not in Alice<->Bob DM) sees collapsed eye-marked card, NEVER the body
    octx, opage = _open_page(browser, f"{env.url}/#shared", env.operator_token)
    try:
        obs_card = opage.locator(f'#messages .msg[data-mid="{h_dm_ab["id"]}"] .msg-unfurl.observing[data-unfurl-state="ok"]')
        pw.expect(obs_card).to_be_visible()
        pw.expect(obs_card.locator(".uobs")).to_contain_text("not a member")
        assert "SALARY_DETAILS_BETWEEN_ALICE_AND_BOB" not in obs_card.inner_text()
    finally:
        octx.close()

    # 4. #8, #9, #10 Real UI account switch via Settings -> Sign out -> #token-input, with in-flight request held across switch
    sctx, spage = _open_page(browser, f"{env.url}/#shared", alice_tok)
    held_priv = []
    def hold_once(route):
        if len(held_priv) == 0 and route.request.headers.get("x-msgboard-token") == alice_tok:
            held_priv.append(route)
            return
        route.continue_()
    try:
        # First confirm Alice sees private card and storage thumbnail
        pw.expect(spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_contain_text("CLASSIFIED_PRIVATE_BODY")
        pw.expect(spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl-att-name')).to_have_text("secret.png")

        # Hold a routeHash navigation to m_priv for Alice, then sign out and sign in as Bob via #token-input before releasing
        spage.route(f"**/v1/messages/{m_priv['id']}", hold_once)
        spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .body a[data-internal="msg/{m_priv["id"]}"]').click()
        for _ in range(40):
            if held_priv:
                break
            spage.wait_for_timeout(50)
        assert held_priv, "expected held routeHash request"

        # Revoke Alice's token and wake her active poll so the real 401 handler opens #token-input in-page
        with env.http(alice_tok) as ha:
            tok_id = ha.get("/me").json()["token"]["id"]
            assert ha.delete(f"/tokens/{tok_id}").status_code == 200
        bob.post(pub["id"], "wake poll after token revocation")
        pw.expect(spage.locator("#token-input")).to_be_visible()
        spage.locator("#token-input").fill(bob_tok)
        spage.locator('#token-form button[type="submit"]').click()
        pw.expect(spage.locator('#channels button:has-text("shared")')).to_be_visible()

        # Release Alice's stale in-flight response now that Bob is signed in -> epoch check must discard it
        held_priv[0].continue_()
        spage.locator('#channels button:has-text("shared")').click()
        pw.expect(spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')).to_be_visible()
        body_text = spage.locator("#messages").inner_text()
        assert "CLASSIFIED_PRIVATE_BODY" not in body_text
        assert "secret.png" not in body_text
    finally:
        sctx.close()


def test_no_recursion_dedup_cap_concurrency_and_transient_retry(env, browser):
    _, alice_tok, alice = env.human("alice")
    src = env.op.create_channel("sources")
    hub = env.op.create_channel("hub")

    # Chain A -> B -> C where B uses a CUSTOM-TEXT link so decorate() doesn't already flatten it (#8)
    msg_c = alice.post(src["id"], "Leaf message C content")
    msg_b = alice.post(src["id"], f"Middle message B links to [custom label for C](#msg/{msg_c['id']})")
    msg_a = alice.post(hub["id"], f"Top message A links to B:\n{env.url}/#msg/{msg_b['id']}")

    # 4 distinct targets for dedup + max-3 cap + fetch dedup
    targets = [alice.post(src["id"], f"Target number {i}") for i in range(1, 10)]
    m1, m2, m3, m4 = targets[:4]
    msg_many = alice.post(
        hub["id"],
        f"Check {env.url}/#msg/{m1['id']} and repeat {env.url}/#msg/{m1['id']} plus "
        f"{env.url}/#msg/{m2['id']}, {env.url}/#msg/{m3['id']}, and {env.url}/#msg/{m4['id']}.",
    )
    msg_dup_host = alice.post(hub["id"], f"Also referencing target one:\n{env.url}/#msg/{m1['id']}")
    # Extra host messages for 503 retry + concurrency cap check
    m_retry_target = targets[4]
    msg_retry_host = alice.post(hub["id"], f"Retry target:\n{env.url}/#msg/{m_retry_target['id']}")
    extra_hosts = [alice.post(hub["id"], f"Batch item {i}:\n{env.url}/#msg/{t['id']}") for i, t in enumerate(targets[5:], start=5)]

    ctx = browser.new_context(viewport={"width": 1280, "height": 1200})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_tok) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())

    fetched_ids = []
    fail_retry = {"on": True, "count": 0}
    in_flight = {"cur": 0, "peak": 0}

    def track_and_route(route):
        url = route.request.url
        if route.request.method == "GET" and "/v1/messages/" in url:
            mid = url.rsplit("/v1/messages/", 1)[1].split("?")[0]
            fetched_ids.append(mid)
            if mid == str(m_retry_target["id"]) and fail_retry["on"]:
                fail_retry["count"] += 1
                return route.fulfill(
                    status=503,
                    headers={"Retry-After": "10", "Content-Type": "application/json"},
                    body=json.dumps({"error": {"code": "overloaded", "message": "try later"}}),
                )
            in_flight["cur"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["cur"])
            resp = route.fetch()
            in_flight["cur"] -= 1
            return route.fulfill(response=resp)
        return route.continue_()

    page.route("**/v1/messages/*", track_and_route)
    try:
        page.goto(f"{env.url}/#hub")
        card_b = page.locator(f'#messages .msg[data-mid="{msg_a["id"]}"] .msg-unfurl[data-unfurl-id="{msg_b["id"]}"][data-unfurl-state="ok"]')
        pw.expect(card_b).to_be_visible()
        many_el = page.locator(f'#messages .msg[data-mid="{msg_many["id"]}"]')
        pw.expect(many_el.locator('.msg-unfurl[data-unfurl-state="ok"]')).to_have_count(3)
        pw.expect(page.locator(f'#messages .msg[data-mid="{msg_dup_host["id"]}"] .msg-unfurl[data-unfurl-id="{m1["id"]}"][data-unfurl-state="ok"]')).to_be_visible()
        for h in extra_hosts:
            pw.expect(page.locator(f'#messages .msg[data-mid="{h["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_be_visible()

        # 1. Recursion guard flattened CUSTOM-TEXT link to plain "↪ message" and never fetched C
        pw.expect(card_b.locator(".msg-unfurl")).to_have_count(0)
        pw.expect(card_b.locator(f'.msg-unfurl-body a[data-internal="msg/{msg_c["id"]}"]')).to_have_text("↪ message")
        assert str(msg_c["id"]) not in fetched_ids

        # 2. Deduplication, max-3 cap, concurrent fetch dedup, and concurrency <= 4
        assert many_el.locator(".msg-unfurl").evaluate_all("els => els.map(e => Number(e.dataset.unfurlId))") == [m1["id"], m2["id"], m3["id"]]
        pw.expect(many_el.locator(f'.body a[data-internal="msg/{m4["id"]}"]')).to_have_text("↪ message")
        assert str(m4["id"]) not in fetched_ids
        assert fetched_ids.count(str(m1["id"])) == 1
        assert in_flight["peak"] <= 4

        # 3. #5 Transient 503 shows distinct Retry state (NOT unavailable), respects Retry-After on re-render, and Retry button recovers
        err_card = page.locator(f'#messages .msg[data-mid="{msg_retry_host["id"]}"] .msg-unfurl.error[data-unfurl-state="error"]')
        pw.expect(err_card).to_be_visible()
        pw.expect(err_card).to_contain_text("Couldn’t load preview")
        assert "Deleted or outside your channel access" not in err_card.inner_text()
        pw.expect(err_card.locator("a.jump")).to_have_text("Open message →")
        assert fail_retry["count"] == 1

        # Trigger a feed re-render (new message via API) — backoff must prevent retry storm
        alice.post(hub["id"], "Trigger poll re-render")
        pw.expect(page.locator("#messages")).to_contain_text("Trigger poll re-render")
        assert fail_retry["count"] == 1

        # Clear 503 and click Retry -> loads cleanly
        fail_retry["on"] = False
        err_card.locator(".msg-unfurl-retry").click()
        ok_retry = page.locator(f'#messages .msg[data-mid="{msg_retry_host["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(ok_retry).to_be_visible()
        pw.expect(ok_retry.locator(".msg-unfurl-body")).to_contain_text("Target number 5")
    finally:
        ctx.close()


def test_live_edits_cross_channel_revalidation_deletes_and_identity_updates(env, browser):
    _, alice_tok, alice = env.human("alice", role="admin", display_name="Alice")
    _, bob_tok, bob = env.human("bob", display_name="Bob Before")
    src = env.op.create_channel("edit-src")
    ch = env.op.create_channel("live-updates")

    same_target = alice.post(ch["id"], "Original same-channel text")
    reply_target = alice.post(ch["id"], "Original thread-reply text", reply_to=same_target["id"])
    cross_target = bob.post(src["id"], "Original cross-channel text")
    host_same = alice.post(ch["id"], f"Same channel:\n{env.url}/#msg/{same_target['id']}")
    host_reply = alice.post(ch["id"], f"Closed thread reply:\n{env.url}/#msg/{reply_target['id']}")
    host_cross = alice.post(ch["id"], f"Cross channel:\n{env.url}/#msg/{cross_target['id']}")

    ctx, page = _open_page(browser, f"{env.url}/#live-updates", alice_tok)
    page.on("dialog", lambda d: d.accept())
    try:
        same_card = page.locator(f'#messages .msg[data-mid="{host_same["id"]}"] .msg-unfurl[data-unfurl-id="{same_target["id"]}"]')
        reply_card = page.locator(f'#messages .msg[data-mid="{host_reply["id"]}"] .msg-unfurl[data-unfurl-id="{reply_target["id"]}"]')
        cross_card = page.locator(f'#messages .msg[data-mid="{host_cross["id"]}"] .msg-unfurl[data-unfurl-id="{cross_target["id"]}"]')
        pw.expect(same_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(reply_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(cross_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(cross_card.locator(".uname")).to_have_text("Bob Before")

        # 1. Same-channel edit (top-level via state.byId AND closed thread reply via unfurlCache branch of applyEdit)
        alice.edit(ch["id"], same_target["id"], "Updated same-channel text")
        alice.edit(ch["id"], reply_target["id"], "Updated thread-reply text")
        pw.expect(same_card.locator(".msg-unfurl-body")).to_contain_text("Updated same-channel text")
        pw.expect(reply_card.locator(".msg-unfurl-body")).to_contain_text("Updated thread-reply text")

        # 2. Cross-channel edit + sender rename revalidate on channel switch (#2, #8)
        bob.edit(src["id"], cross_target["id"], "Updated cross-channel text")
        with env.http(bob_tok) as hb:
            assert hb.patch(f"/principals/{bob.identity['id']}", json={"display_name": "Bob After"}).status_code == 200
        page.locator('#channels button:has-text("edit-src")').click()
        pw.expect(page.locator("#ch-title")).to_contain_text("edit-src")
        pw.expect(page.locator(f'#messages .msg[data-mid="{cross_target["id"]}"]')).to_contain_text("Updated cross-channel text")
        page.locator('#channels button:has-text("live-updates")').click()
        pw.expect(cross_card.locator(".msg-unfurl-body")).to_contain_text("Updated cross-channel text")
        pw.expect(cross_card.locator(".uname")).to_have_text("Bob After")

        # 3. Deleting same-channel target immediately flips unfurl to unavailable fallback
        target_el = page.locator(f'#messages .msg[data-mid="{same_target["id"]}"]')
        target_el.hover()
        target_el.locator("[data-more]").click()
        target_el.locator(f'[data-delete-msg="{same_target["id"]}"]').click()
        pw.expect(same_card).to_have_attribute("data-unfurl-state", "unavail")
        pw.expect(same_card).to_contain_text("Message unavailable")
    finally:
        ctx.close()


def test_overflow_and_dark_theme(env, browser):
    long_name = "AlexandriaVeryLongUnbrokenDisplayNameForMobileOverflowTesting2026"
    long_chan = "infrastructure_latency_regression_investigation_q4_2026_longname"
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    _, _, carlos = env.human("carlos", display_name=long_name)
    src = env.op.create_channel(long_chan)
    ch = env.op.create_channel("visual")
    target = carlos.post(src["id"], "Checking light, dark, and long unbroken channel/display name overflow with `inline_code`.")
    host = alice.post(ch["id"], f"Looks great:\n{env.url}/#msg/{target['id']}")
    alice.post(ch["id"], f"Reply with long-name unfurl:\n{env.url}/#msg/{target['id']}", reply_to=host["id"])

    colors = {}
    for scheme, vp in [
        ("light", {"width": 1280, "height": 900}),
        ("dark", {"width": 1280, "height": 900}),
        ("light", {"width": 390, "height": 844}),
    ]:
        ctx, page = _open_page(browser, f"{env.url}/#visual", alice_tok, viewport=vp, color_scheme=scheme)
        try:
            card = page.locator(f'#messages .msg[data-mid="{host["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
            pw.expect(card).to_be_visible()
            overflow = page.evaluate("""() => {
                const sc = document.getElementById('scroll');
                return { scrollW: sc.scrollWidth, clientW: sc.clientWidth, docW: document.documentElement.scrollWidth, winW: window.innerWidth };
            }""")
            assert overflow["scrollW"] <= overflow["clientW"] + 1, (scheme, vp, overflow)
            assert overflow["docW"] <= overflow["winW"] + 1, (scheme, vp, overflow)
            if vp["width"] == 1280:
                colors[scheme] = card.evaluate("el => ({ border: getComputedStyle(el).borderLeftColor, bg: getComputedStyle(document.body).backgroundColor })")
                # Also verify no overflow inside the 400px thread drawer
                page.locator(f'#messages .msg[data-mid="{host["id"]}"] .replies').click()
                pw.expect(page.locator('#panel-scroll .msg-unfurl[data-unfurl-state="ok"]')).to_have_count(2)
                drawer_ov = page.evaluate("() => { const p = document.getElementById('panel-scroll'); return { s: p.scrollWidth, c: p.clientWidth }; }")
                assert drawer_ov["s"] <= drawer_ov["c"] + 1, drawer_ov
        finally:
            ctx.close()
    assert colors["light"]["bg"] != colors["dark"]["bg"]
    assert colors["light"]["border"] != colors["dark"]["border"]

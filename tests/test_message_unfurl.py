"""Slack-style Option A inline unfurls for internal #msg/<id> links."""

import base64
import gzip
import json
import os
import re
import time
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

    m_evals = carlos.post(
        evals["id"],
        "Decouple tick rate from provider latency with `action_delay_ms`. <img src=x onerror=window.__xss=1>",
    )
    m_del_jump = carlos.post(evals["id"], "Will be deleted after preview is cached")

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

    # Bare trailing on its own line (edited), standalone bare, custom link, same-line trailing/block-prefixed, DM, and delete-before-jump
    h_bare = alice.post(feed["id"], f"Control the lag like discussed here?\n{env.url}/#msg/{m_evals['id']}")
    alice.edit(feed["id"], h_bare["id"], f"Control the lag like discussed here? (tuned)\n{env.url}/#msg/{m_evals['id']}")
    h_standalone = alice.post(feed["id"], f"{env.url}/#msg/{m_storage['id']}")
    h_custom = alice.post(feed["id"], f"See the [latency sweep reply](#msg/{m_reply['id']}) for numbers.")
    h_inline = alice.post(feed["id"], f"Three refs: {env.url}/#msg/{m_evals['id']} and {env.url}/#msg/{m_dm['id']}")
    h_block = alice.post(feed["id"], f"- {env.url}/#msg/{m_evals['id']}")
    h_dm = alice.post(feed["id"], f"From our chat:\n{env.url}/#msg/{m_dm['id']}")
    h_del_jump = alice.post(feed["id"], f"Soon deleted:\n{env.url}/#msg/{m_del_jump['id']}")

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
        expected_time = page.evaluate(
            "ts => new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' }).format(new Date(ts * 1000))",
            m_evals["created_at"],
        )
        assert expected_time in umeta, (expected_time, umeta)
        pw.expect(bare_card.locator(".msg-unfurl-body")).to_contain_text("Decouple tick rate")
        pw.expect(bare_card.locator(".msg-unfurl-foot")).to_contain_text("Posted in #evals")
        # Semantics (#15, #21, #25): no role=link on card, NO inert on excerpt, WCAG 2.5.3 label-in-name on jump <a>
        assert bare_card.get_attribute("role") is None and bare_card.get_attribute("tabindex") is None
        assert bare_card.locator(".msg-unfurl-body").get_attribute("inert") is None
        jump_a = bare_card.locator("a.jump")
        pw.expect(jump_a).to_have_text("View message →")
        assert jump_a.get_attribute("href") == f"#msg/{m_evals['id']}"
        assert (jump_a.get_attribute("aria-label") or "").startswith("View message")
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

        # 3. Custom link stays intact + thread reply unfurl with WCAG 2.5.3 aria-label and attachment chip opening #viewer
        cust_msg = page.locator(f'#messages .msg[data-mid="{h_custom["id"]}"]')
        pw.expect(cust_msg.locator(f'.body a[data-internal="msg/{m_reply["id"]}"]')).to_have_text("latency sweep reply")
        reply_card = cust_msg.locator(f'.msg-unfurl[data-unfurl-id="{m_reply["id"]}"][data-unfurl-state="ok"]')
        pw.expect(reply_card).to_be_visible()
        pw.expect(reply_card.locator(".uname")).to_have_text("eval-runner")
        pw.expect(reply_card.locator(".ukind")).to_have_text("agent")
        pw.expect(reply_card.locator(".umeta")).to_contain_text(f"Thread in #arena · #{m_reply['seq']}")
        pw.expect(reply_card.locator(".msg-unfurl-foot")).to_contain_text("Thread reply in #arena")
        pw.expect(reply_card.locator("a.jump")).to_have_text("View in thread →")
        assert (reply_card.locator("a.jump").get_attribute("aria-label") or "").startswith("View in thread")
        pw.expect(reply_card.locator(".msg-unfurl-att-name")).to_have_text("p95-drift.png")
        pw.expect(reply_card).to_have_css("mask-image", "none")
        pw.expect(reply_card.locator(".msg-unfurl-att")).to_have_css("mask-image", "none")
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

        # 6. jumpToUnfurl 404 path (#8): delete cross-channel target after card is cached, then click card -> unavail + notice
        del_card = page.locator(f'#messages .msg[data-mid="{h_del_jump["id"]}"] .msg-unfurl[data-unfurl-id="{m_del_jump["id"]}"]')
        pw.expect(del_card).to_have_attribute("data-unfurl-state", "ok")
        env.op.delete_message(evals["id"], m_del_jump["id"])
        with page.expect_response(lambda r: r.url.endswith(f"/v1/messages/{m_del_jump['id']}") and r.status == 404):
            del_card.locator("a.jump").click()
        pw.expect(del_card).to_have_attribute("data-unfurl-state", "unavail")
        pw.expect(page.locator("#unfurl-notice")).to_contain_text("Message unavailable")

        # 7. Keyboard activation (Enter on focused real <a>) jumps into thread drawer and flashes reply
        reply_card.locator("a.jump").focus()
        page.keyboard.press("Enter")
        pw.expect(page.locator("#ch-title")).to_contain_text("arena")
        pw.expect(page.locator("#panel")).to_be_visible()
        flashed_reply = page.locator(f'#panel-scroll .msg[data-mid="{m_reply["id"]}"]')
        pw.expect(flashed_reply).to_be_visible()
        pw.expect(flashed_reply).to_have_class(re.compile(r"\bflash\b"))

        # 8. Whole-card single click (including on excerpt body #42) jumps to top-level message in #evals and flashes it
        page.goto(f"{env.url}/#feed")
        bare_card2 = page.locator(f'#messages .msg[data-mid="{h_bare["id"]}"] .msg-unfurl[data-unfurl-id="{m_evals["id"]}"][data-unfurl-state="ok"]')
        pw.expect(bare_card2).to_be_visible()
        bare_card2.locator(".msg-unfurl-body").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("evals")
        flashed_msg = page.locator(f'#messages .msg[data-mid="{m_evals["id"]}"]')
        pw.expect(flashed_msg).to_be_visible()
        pw.expect(flashed_msg).to_have_class(re.compile(r"\bflash\b"))
    finally:
        ctx.close()


def test_show_more_scroll_stability_batched_held_and_thread_drawer(env, browser):
    _, alice_tok, alice = env.human("alice")
    src = env.op.create_channel("clamp-src")
    ch = env.op.create_channel("clamp-room")

    short_msg = alice.post(src["id"], "Short one-liner.")
    inview_msg = alice.post(src["id"], "\n".join(f"In-viewport line {i}: expanding inside viewport." for i in range(1, 7)))
    above_msg = alice.post(src["id"], "\n".join(f"Above line {i}: tall content expanding above viewport." for i in range(1, 6)))
    long_lines = "\n\n".join(
        ["Paragraph 1 with link https://example.com/dash and sweep notes."]
        + [f"Paragraph {i}: Detailed latency sweep notes and tick cadence settings." for i in range(2, 9)]
    )
    long_msg = alice.post(src["id"], long_lines)
    dual_msg = alice.post(src["id"], "Dual feed + drawer root target resolved during touch scroll")

    host_above = alice.post(ch["id"], f"Above-viewport hydrated card:\n{env.url}/#msg/{above_msg['id']}")
    mids_upper = [alice.post(ch["id"], f"Upper spacer {i} with enough text to occupy vertical height.").get("id") for i in range(20)]
    host_inview = alice.post(ch["id"], f"In-viewport hydrated card:\n{env.url}/#msg/{inview_msg['id']}")
    for i in range(22):
        alice.post(ch["id"], f"Lower spacer {i} pushing inview card far above initial bottom viewport.")
    host_short = alice.post(ch["id"], f"Short ref:\n{env.url}/#msg/{short_msg['id']}")
    host_long = alice.post(ch["id"], f"Long ref:\n{env.url}/#msg/{long_msg['id']}")
    thread_reply = alice.post(ch["id"], f"Inside thread drawer:\n{env.url}/#msg/{long_msg['id']}", reply_to=host_long["id"])
    for i in range(12):
        alice.post(ch["id"], f"Trailing spacer message {i} to keep mid-feed scrollable.")

    ctx = browser.new_context(viewport={"width": 1280, "height": 700})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_tok) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())

    held = {"inview": [], "above": [], "dual": []}

    def hold_targets(route):
        url = route.request.url
        if url.endswith(f"/v1/messages/{inview_msg['id']}") and not held["inview"]:
            held["inview"].append(route)
            return
        if url.endswith(f"/v1/messages/{above_msg['id']}") and not held["above"]:
            held["above"].append(route)
            return
        if url.endswith(f"/v1/messages/{dual_msg['id']}") and not held["dual"]:
            held["dual"].append(route)
            return
        route.continue_()

    page.route("**/v1/messages/*", hold_targets)
    try:
        page.goto(f"{env.url}/#clamp-room")
        pw.expect(page.locator("#messages")).to_be_visible()

        # 1. Card INSIDE viewport expanding keeps the topmost visible element fixed (#4)
        inview_el = page.locator(f'#messages .msg[data-mid="{host_inview["id"]}"]')
        with page.expect_request(f"**/v1/messages/{inview_msg['id']}"):
            inview_el.scroll_into_view_if_needed()
        pw.expect(inview_el.locator(f'.msg-unfurl[data-unfurl-id="{inview_msg["id"]}"][data-unfurl-state="loading"]')).to_be_visible()
        assert held["inview"]
        top_before = page.evaluate("(mid) => document.querySelector(`#messages .msg[data-mid=\"${mid}\"]`).getBoundingClientRect().top", host_inview["id"])
        held["inview"][0].continue_()
        pw.expect(inview_el.locator(f'.msg-unfurl[data-unfurl-id="{inview_msg["id"]}"][data-unfurl-state="ok"]')).to_be_visible()
        top_after = page.evaluate("(mid) => document.querySelector(`#messages .msg[data-mid=\"${mid}\"]`).getBoundingClientRect().top", host_inview["id"])
        assert abs(top_after - top_before) < 6, f"in-viewport top shifted: {top_before} -> {top_after}"

        # 2. Card STRICTLY ABOVE viewport top expanding keeps the first visible message below it fixed (#4)
        above_el = page.locator(f'#messages .msg[data-mid="{host_above["id"]}"]')
        with page.expect_request(f"**/v1/messages/{above_msg['id']}"):
            above_el.scroll_into_view_if_needed()
        pw.expect(above_el.locator(f'.msg-unfurl[data-unfurl-id="{above_msg["id"]}"][data-unfurl-state="loading"]')).to_be_visible()
        y_below_before = page.evaluate("""([aboveMid, belowMid]) => {
            const sc = document.getElementById('scroll');
            const above = document.querySelector(`#messages .msg[data-mid="${aboveMid}"]`);
            sc.scrollTop = above.offsetTop + above.offsetHeight + 40;
            const ar = above.getBoundingClientRect(), sr = sc.getBoundingClientRect();
            if (ar.bottom > sr.top + 2) throw new Error('above not strictly above viewport');
            return document.querySelector(`#messages .msg[data-mid="${belowMid}"]`).getBoundingClientRect().top;
        }""", [host_above["id"], mids_upper[4]])
        assert held["above"]
        held["above"][0].continue_()
        pw.expect(above_el.locator('.msg-unfurl[data-unfurl-state="ok"]')).to_have_count(1)
        y_below_after = page.evaluate("(mid) => document.querySelector(`#messages .msg[data-mid=\"${mid}\"]`).getBoundingClientRect().top", mids_upper[4])
        assert abs(y_below_after - y_below_before) < 6, f"message below above-viewport card shifted: {y_below_before} -> {y_below_after}"

        # 3. #31 & #34 + #8: Post host_dual ONLY NOW (can never abort during steps 1-2 #29), hold deterministically via touchstart/touchend
        host_dual = alice.post(ch["id"], f"Dual root ref:\n{env.url}/#msg/{dual_msg['id']}")
        alice.post(ch["id"], "Reply on dual root", reply_to=host_dual["id"])
        dual_el = page.locator(f'#messages .msg[data-mid="{host_dual["id"]}"]')
        pw.expect(dual_el.locator(".replies")).to_be_visible()
        with page.expect_request(f"**/v1/messages/{dual_msg['id']}"):
            dual_el.scroll_into_view_if_needed()
        dual_el.locator(".replies").click()
        pw.expect(page.locator("#panel")).to_be_visible()
        feed_dual_card = dual_el.locator(f'.msg-unfurl[data-unfurl-id="{dual_msg["id"]}"]')
        drawer_dual_card = page.locator(f'#panel-scroll .msg[data-mid="{host_dual["id"]}"] .msg-unfurl[data-unfurl-id="{dual_msg["id"]}"]')
        pw.expect(feed_dual_card).to_have_attribute("data-unfurl-state", "loading")
        pw.expect(drawer_dual_card).to_have_attribute("data-unfurl-state", "loading")
        assert held["dual"]
        # Hold scrolling deterministically with a real touchstart event so BOTH copies are buffered in heldUnfurlCards (#8)
        page.evaluate("""() => {
            const sc = document.getElementById('scroll');
            const t = new Touch({ identifier: 1, target: sc, clientX: 200, clientY: 200 });
            sc.dispatchEvent(new TouchEvent('touchstart', { bubbles: true, cancelable: true, touches: [t], targetTouches: [t], changedTouches: [t] }));
        }""")
        with page.expect_event("requestfinished", lambda req: req.url.endswith(f"/v1/messages/{dual_msg['id']}")):
            held["dual"][0].continue_()
        # While touch is held, BOTH cards must still be buffered as loading (proving holdWhileScrolling actually buffered both!)
        pw.expect(feed_dual_card).to_have_attribute("data-unfurl-state", "loading")
        pw.expect(drawer_dual_card).to_have_attribute("data-unfurl-state", "loading")
        # Release touch -> batched flushHeld resolves BOTH feed and drawer copies
        page.evaluate("""() => {
            const sc = document.getElementById('scroll');
            const t = new Touch({ identifier: 1, target: sc, clientX: 200, clientY: 200 });
            sc.dispatchEvent(new TouchEvent('touchend', { bubbles: true, cancelable: true, touches: [], targetTouches: [], changedTouches: [t] }));
        }""")
        pw.expect(feed_dual_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(drawer_dual_card).to_have_attribute("data-unfurl-state", "ok")
        page.locator("#panel-close").click()
        pw.expect(page.locator("#panel")).to_be_hidden()

        # 4. Short unfurl hides Show more
        short_el = page.locator(f'#messages .msg[data-mid="{host_short["id"]}"]')
        short_el.scroll_into_view_if_needed()
        short_card = short_el.locator('.msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(short_card).to_be_visible()
        pw.expect(short_card.locator(".msg-unfurl-more")).to_be_hidden()
        pw.expect(short_card.locator(".msg-unfurl-body")).to_have_css("mask-image", "none")

        # 5. Long unfurl: atomic geometry reads (#29), blank lines collapsed, clamped link pointer-events:none + tabindex=-1,
        #    Show more keeps card head on-screen, Show less keeps toggle under pointer (#4)
        long_el = page.locator(f'#messages .msg[data-mid="{host_long["id"]}"]')
        long_card = long_el.locator('.msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(long_card).to_be_visible()
        more_btn = long_card.locator(".msg-unfurl-more")
        pw.expect(more_btn).to_be_visible()
        pw.expect(more_btn).to_have_text("Show more")
        pw.expect(long_card.locator(".msg-unfurl-body")).to_have_css("mask-image", re.compile("linear-gradient"))
        pw.expect(long_card).to_have_css("mask-image", "none")
        for part in (".msg-unfurl-head", ".msg-unfurl-foot"):
            pw.expect(long_card.locator(part)).to_have_css("mask-image", "none")
        excerpt_link = long_card.locator('.msg-unfurl-body a[href="https://example.com/dash"]')
        pw.expect(excerpt_link).to_have_attribute("tabindex", "-1")
        pw.expect(excerpt_link).to_have_css("pointer-events", "none")

        pre_geom = page.evaluate("""mid => {
            const card = document.querySelector(`#messages .msg[data-mid="${mid}"] .msg-unfurl`);
            card.scrollIntoView({ block: 'center' });
            const btn = card.querySelector('.msg-unfurl-more');
            const body = card.querySelector('.msg-unfurl-body');
            return {
                btnH: btn.getBoundingClientRect().height,
                ctrlId: btn.getAttribute('aria-controls'),
                ctrlCount: document.querySelectorAll('#' + CSS.escape(btn.getAttribute('aria-controls'))).length,
                text: body.innerText,
                bodyH: body.getBoundingClientRect().height,
                cardTop: card.getBoundingClientRect().top,
            };
        }""", host_long["id"])
        assert pre_geom["btnH"] >= 24
        ctrl_id = pre_geom["ctrlId"]
        assert ctrl_id and ctrl_id.startswith("unfurl-body-feed-") and pre_geom["ctrlCount"] == 1
        assert "\n\n" not in pre_geom["text"], f"blank lines were not collapsed: {pre_geom['text']!r}"

        more_btn.click()
        pw.expect(more_btn).to_have_text("Show less")
        pw.expect(long_card.locator(".msg-unfurl-body")).to_have_css("mask-image", "none")
        pw.expect(long_card).to_have_class(re.compile(r"\bexpanded\b"))
        pw.expect(excerpt_link).to_have_css("pointer-events", "auto")
        assert excerpt_link.get_attribute("tabindex") is None
        post_exp = page.evaluate("""mid => {
            const card = document.querySelector(`#messages .msg[data-mid="${mid}"] .msg-unfurl`);
            const body = card.querySelector('.msg-unfurl-body');
            return { cardTop: card.getBoundingClientRect().top, bodyH: body.getBoundingClientRect().height };
        }""", host_long["id"])
        assert post_exp["cardTop"] >= pre_geom["cardTop"] - 6
        assert post_exp["bodyH"] > pre_geom["bodyH"] + 20
        with ctx.expect_page() as popup_info:
            excerpt_link.click()
        popup_info.value.close()
        pw.expect(page.locator("#ch-title")).to_contain_text("clamp-room")

        btn_y_before_collapse = page.evaluate("""mid => {
            const btn = document.querySelector(`#messages .msg[data-mid="${mid}"] .msg-unfurl-more`);
            btn.scrollIntoView({ block: 'center' });
            return btn.getBoundingClientRect().top;
        }""", host_long["id"])
        more_btn.click()
        pw.expect(more_btn).to_have_text("Show more")
        pw.expect(long_card.locator(".msg-unfurl-body")).to_have_css("mask-image", re.compile("linear-gradient"))
        btn_y_after_collapse = page.evaluate(
            """mid => document.querySelector(`#messages .msg[data-mid="${mid}"] .msg-unfurl-more`).getBoundingClientRect().top""",
            host_long["id"],
        )
        assert abs(btn_y_after_collapse - btn_y_before_collapse) < 6
        pw.expect(excerpt_link).to_have_attribute("tabindex", "-1")

        # 6. Thread drawer renders unique body id (unfurl-body-thread-*) with no duplicate IDs (#25)
        long_el.locator(".replies").click()
        drawer_root_card = page.locator(f'#panel-scroll .msg[data-mid="{host_long["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        drawer_reply_card = page.locator(f'#panel-scroll .msg[data-mid="{thread_reply["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(drawer_root_card).to_be_visible()
        pw.expect(drawer_reply_card).to_be_visible()
        drawer_ctrl_id = drawer_root_card.locator(".msg-unfurl-more").get_attribute("aria-controls")
        assert drawer_ctrl_id and drawer_ctrl_id.startswith("unfurl-body-thread-")
        assert drawer_ctrl_id != ctrl_id
        assert page.locator(f"#{ctrl_id}").count() == 1
        assert page.locator(f"#{drawer_ctrl_id}").count() == 1
        drawer_reply_card.locator(".msg-unfurl-more").click()
        pw.expect(drawer_reply_card.locator(".msg-unfurl-more")).to_have_text("Show less")
    finally:
        page.unroute_all(behavior="ignoreErrors")
        ctx.close()


def test_markdown_mode_tables_math_scrollers_dos_security_and_xss(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    src = env.op.create_channel("md-src")
    ch = env.op.create_channel("md-feed")
    dos_src = env.op.create_channel("dos-src")
    dos_host = env.op.create_channel("dos-host")

    table_msg = alice.post(
        src["id"],
        "| Provider | p50_latency_column | p95_latency_column | Throughput_rps | Status_detail |\n"
        "| --- | --- | --- | --- | --- |\n"
        + "\n".join(f"| provider-long-name-{i} | {100 + i}ms | {200 + i}ms | 12345req/s | healthy-ok-status |" for i in range(6)),
    )
    math_msg = alice.post(
        src["id"],
        "$$\n\\begin{aligned}\na &= b + c + d + e + f + g + h + i + j + k \\\\\nd &= e + f \\\\\ng &= h + i \\\\\nj &= k + l\n\\end{aligned}\n$$",
    )
    wide_pre_msg = alice.post(src["id"], "```\n" + "long_unbroken_token_" * 20 + "\n```")
    tall_pre_msg = alice.post(src["id"], "```\n" + "\n".join(f"code line {i}" for i in range(1, 7)) + "\n```")

    h_table = alice.post(ch["id"], f"Markdown newline collapse:\n{env.url}/#msg/{table_msg['id']}")
    h_para = alice.post(ch["id"], f"Markdown paragraph collapse:\n\n{env.url}/#msg/{math_msg['id']}")
    h_wide_pre = alice.post(ch["id"], f"Horizontal pre:\n{env.url}/#msg/{wide_pre_msg['id']}")
    h_tall_pre = alice.post(ch["id"], f"Vertical pre:\n{env.url}/#msg/{tall_pre_msg['id']}")

    # #35, #44 Malformed percent-escapes in storage image & hash link + spread via preview card
    alice.post(dos_src["id"], "DOS-SRC-BEFORE")
    m_bad_storage = alice.post(dos_src["id"], "![chart](/v1/storage/h/%E0) look")
    m_bad_hash = alice.post(dos_src["id"], "progress: [half done](#50%) so far")
    # #45 Path traversal in boardFileId + #46 oversized #msg/<id>
    m_traversal = alice.post(dos_src["id"], "![x](/v1/storage/h/a%2F..%2F..%2F..%2Fchannels%2F1%2Fexport) traversal")
    m_oversized = alice.post(dos_src["id"], f"Oversized link: {env.url}/#msg/9223372036854775808")
    # #36 Linear-time renderPlain on 65,000 '[' AND 16,000 '![' unclosed brackets
    m_brackets = alice.post(dos_src["id"], "[" * 65000)
    m_bang_brackets = alice.post(dos_src["id"], "![" * 16000)
    # #37 Linear-time stripTrailingBare on 3,000 trailing &nbsp; lines after a bare #msg link
    m_nbsp_strip = alice.post(dos_src["id"], f"{env.url}/#msg/{table_msg['id']}" + "\n&nbsp;" * 3000)
    # #39 & #47 Capped preview + O(n) prepareUnfurlContent on thousands of board-file links & super-linear marked input
    m_many_links = alice.post(src["id"], "[x](/v1/storage/h/p) " * 1000 + "![](" * 2000)
    alice.post(dos_src["id"], "DOS-SRC-AFTER")

    alice.post(dos_host["id"], "DOS-HOST-BEFORE")
    h_bad_preview = alice.post(dos_host["id"], f"Linking malformed storage:\n{env.url}/#msg/{m_bad_storage['id']}")
    h_bad_hash_preview = alice.post(dos_host["id"], f"Linking malformed hash:\n{env.url}/#msg/{m_bad_hash['id']}")
    h_many_preview = alice.post(dos_host["id"], f"Linking adversarial markdown:\n{env.url}/#msg/{m_many_links['id']}")
    alice.post(dos_host["id"], "DOS-HOST-AFTER")

    # #1 & #20 XSS payloads (including raw-NUL forged INSIDE an href #8)
    xss_link = "hi https://e.com[x](/v1/a/onmouseover=window.__pwn1=1;window.onerror=alert;throw/1///)"
    xss_img = "hi https://e.com![x](https://a.b/onmouseover=window.__pwn2=1;window.onerror=alert;throw/2///)"
    xss_throw_r1 = ">" * 20000 + " " + xss_link
    xss_zero_click = (
        "![i](/v1/storage/h/p%001%00%002%00) "
        "[;animation:flash 1s;x:](/v1/x/style=) "
        "[z](/v1/x/onanimationstart=window.__pwn=1;window.onerror=alert;throw/1///)"
    )
    xss_nested_href = "[x](https://a.com![y](https://b.com/onmouseover=window.__pwn_hover=1;window.onerror=alert;throw/3///))"
    xss_throw_r2 = ">" * 20000 + " " + xss_zero_click
    xss_raw_nul_href = (
        "![i](/v1/storage/h/p\x001\x00\x002\x00) "
        "[;animation:flash 1s;x:](/v1/x/style=) "
        "[z](/v1/x/onanimationstart=window.__pwn_nul=1;window.onerror=alert;throw/4///)"
    )

    m_xss_card_src = alice.post(src["id"], xss_zero_click)
    h_xss_card = alice.post(ch["id"], f"Card excerpt XSS:\n{env.url}/#msg/{m_xss_card_src['id']}")
    xss_mids = [
        alice.post(ch["id"], payload)["id"]
        for payload in (xss_link, xss_img, xss_throw_r1, xss_zero_click, xss_nested_href, xss_throw_r2, xss_raw_nul_href)
    ]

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
        vp = {"width": 390, "height": 900} if markdown else {"width": 1280, "height": 900}
        ctx, page = _open_page(browser, f"{env.url}/#md-feed", alice_tok, viewport=vp, markdown=markdown)
        dialogs = []
        page_errors = []
        bad_requests = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on("request", lambda r: bad_requests.append(r.url) if ("/export" in r.url or "9223372036854775808" in r.url) else None)
        try:
            xss_host_el = page.locator(f'#messages .msg[data-mid="{h_xss_card["id"]}"]')
            xss_host_el.scroll_into_view_if_needed()
            xss_card = xss_host_el.locator('.msg-unfurl[data-unfurl-state="ok"]')
            pw.expect(xss_card).to_be_visible()

            targets_to_audit = [
                (page.locator(f'#messages .msg[data-mid="{mid}"] .body'), True) for mid in xss_mids
            ] + [(xss_card.locator(".msg-unfurl-body"), False)]
            for loc, hover_links in targets_to_audit:
                loc.scroll_into_view_if_needed()
                pw.expect(loc).to_be_visible()
                audit = loc.evaluate("""e => ({
                    handlers: [...e.querySelectorAll('*')].flatMap(n => [...n.attributes].filter(a => a.name.toLowerCase().startsWith('on')).map(a => a.name)),
                    styled: e.querySelectorAll('[style*="animation"]').length,
                })""")
                assert audit["handlers"] == [], (markdown, audit)
                assert audit["styled"] == 0, (markdown, audit)
                if hover_links and loc.locator("a").count() > 0:
                    loc.locator("a").first.hover(force=True)
            pwn = page.evaluate("() => [window.__pwn, window.__pwn1, window.__pwn2, window.__pwn_hover, window.__pwn_nul]")
            assert all(v is None for v in pwn), (markdown, pwn)
            assert dialogs == [], (markdown, dialogs)

            if markdown:
                # #7, #21, #43: Clamped table/math/pre have overflow-x: hidden + tabindex=-1; expanded have overflow-x: auto & scroll
                t_msg = page.locator(f'#messages .msg[data-mid="{h_table["id"]}"]')
                t_msg.scroll_into_view_if_needed()
                pw.expect(t_msg.locator(".body.md")).to_be_visible()
                pw.expect(t_msg.locator(".body a[data-internal]")).to_have_count(0)
                t_card = t_msg.locator(f'.msg-unfurl[data-unfurl-id="{table_msg["id"]}"][data-unfurl-state="ok"]')
                pw.expect(t_card).to_be_visible()
                pw.expect(t_card.locator(".msg-unfurl-body")).to_have_css("mask-image", re.compile("linear-gradient"))
                assert t_card.locator(".msg-unfurl-body").bounding_box()["height"] <= 70
                pw.expect(t_card.locator(".msg-unfurl-more")).to_be_visible()
                t_table = t_card.locator(".msg-unfurl-body table")
                pw.expect(t_table).to_have_attribute("tabindex", "-1")
                pw.expect(t_table).to_have_css("overflow-x", "hidden")
                t_card.locator(".msg-unfurl-more").click()
                pw.expect(t_card.locator(".msg-unfurl-body")).to_have_css("mask-image", "none")
                assert t_table.get_attribute("tabindex") is None
                pw.expect(t_table).to_have_css("overflow-x", "auto")
                assert t_table.evaluate("el => { el.scrollLeft = 40; return el.scrollLeft; }") > 0

                p_msg = page.locator(f'#messages .msg[data-mid="{h_para["id"]}"]')
                p_msg.scroll_into_view_if_needed()
                pw.expect(p_msg.locator(".body a[data-internal]")).to_have_count(0)
                p_card = p_msg.locator(f'.msg-unfurl[data-unfurl-id="{math_msg["id"]}"][data-unfurl-state="ok"]')
                pw.expect(p_card).to_be_visible()
                assert p_card.locator(".msg-unfurl-body").bounding_box()["height"] <= 70
                pw.expect(p_card.locator(".msg-unfurl-more")).to_be_visible()
                k_disp = p_card.locator(".msg-unfurl-body .katex-display")
                pw.expect(k_disp).to_have_attribute("tabindex", "-1")
                pw.expect(k_disp).to_have_css("overflow-x", "hidden")
                p_card.locator(".msg-unfurl-more").click()
                assert k_disp.get_attribute("tabindex") is None
                pw.expect(k_disp).to_have_css("overflow-x", "auto")

                wp_msg = page.locator(f'#messages .msg[data-mid="{h_wide_pre["id"]}"]')
                wp_msg.scroll_into_view_if_needed()
                wp_card = wp_msg.locator('.msg-unfurl[data-unfurl-state="ok"]')
                pw.expect(wp_card).to_be_visible()
                pw.expect(wp_card.locator(".msg-unfurl-body")).to_have_css("mask-image", "none")
                pw.expect(wp_card.locator(".msg-unfurl-more")).to_be_visible()
                wp_pre = wp_card.locator(".msg-unfurl-body pre")
                pw.expect(wp_pre).to_have_attribute("tabindex", "-1")
                pw.expect(wp_pre).to_have_css("overflow-x", "hidden")
                wp_card.locator(".msg-unfurl-more").click()
                assert wp_pre.get_attribute("tabindex") is None
                pw.expect(wp_pre).to_have_css("overflow-x", "auto")
                assert wp_pre.evaluate("el => { el.scrollLeft = 60; return el.scrollLeft; }") > 0

                tp_msg = page.locator(f'#messages .msg[data-mid="{h_tall_pre["id"]}"]')
                tp_msg.scroll_into_view_if_needed()
                tp_card = tp_msg.locator('.msg-unfurl[data-unfurl-state="ok"]')
                pw.expect(tp_card).to_be_visible()
                pw.expect(tp_card.locator(".msg-unfurl-more")).to_be_visible()
            else:
                pe = page.locator(f'#messages .msg[data-mid="{m_plain_edge["id"]}"] .body')
                pe.scroll_into_view_if_needed()
                text = pe.inner_text()
                assert "\x00" not in text
                assert "See renderPlain" in text
                assert "wiki)" not in text and "wiki" in text
                assert "badge" in text and "0" not in text
                assert "![x](#msg/5)" in text
                assert pe.locator('a[href="https://en.wikipedia.org/wiki/Foo_(bar)"]').count() == 1
                assert pe.locator('a[href="https://example.com"]').count() >= 2
                assert pe.locator('a[href="https://example.org"]').count() == 1

            # #35, #36, #37, #44, #45, #46: Fast render, proper rendering (not raw esc fallback), no traversal/oversized requests
            t0 = time.monotonic()
            page.goto(f"{env.url}/#dos-src")
            pw.expect(page.locator("#messages")).to_contain_text("DOS-SRC-BEFORE")
            pw.expect(page.locator("#messages")).to_contain_text("DOS-SRC-AFTER")
            pw.expect(page.locator(f'#messages .msg[data-mid="{m_brackets["id"]}"]')).to_be_visible()
            pw.expect(page.locator(f'#messages .msg[data-mid="{m_bang_brackets["id"]}"]')).to_be_visible()
            nbsp_msg = page.locator(f'#messages .msg[data-mid="{m_nbsp_strip["id"]}"]')
            pw.expect(nbsp_msg.locator(f'.msg-unfurl[data-unfurl-id="{table_msg["id"]}"]')).to_be_visible()
            assert time.monotonic() - t0 < 2.5

            # #35 & #44: [half done](#50%) renders "half done" cleanly as text (no raw markdown AND no target=_blank broken link)
            bad_hash_body = page.locator(f'#messages .msg[data-mid="{m_bad_hash["id"]}"] .body')
            pw.expect(bad_hash_body).to_contain_text("progress: half done so far")
            assert "[half done](#50%)" not in bad_hash_body.inner_text()
            pw.expect(bad_hash_body.locator("a")).to_have_count(0)
            bad_storage_body = page.locator(f'#messages .msg[data-mid="{m_bad_storage["id"]}"] .body')
            if markdown:
                pw.expect(bad_storage_body.locator('a[href="/v1/storage/h/%E0"]')).to_have_text("chart")
            else:
                pw.expect(bad_storage_body).to_contain_text("look")

            # #45 & #46: traversal rejected (no .board-img, no /export GET); oversized #msg id skipped (no unfurl card, no GET)
            pw.expect(page.locator(f'#messages .msg[data-mid="{m_traversal["id"]}"] .board-img')).to_have_count(0)
            pw.expect(page.locator(f'#messages .msg[data-mid="{m_oversized["id"]}"] .msg-unfurl')).to_have_count(0)
            assert bad_requests == [], (markdown, bad_requests)

            # #35, #39, #47: Host channel with malformed & adversarial previews renders fast with 0 pageerrors
            t1 = time.monotonic()
            page.goto(f"{env.url}/#dos-host")
            pw.expect(page.locator("#messages")).to_contain_text("DOS-HOST-BEFORE")
            pw.expect(page.locator("#messages")).to_contain_text("DOS-HOST-AFTER")
            pw.expect(page.locator(f'#messages .msg[data-mid="{h_bad_preview["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_be_visible()
            pw.expect(page.locator(f'#messages .msg[data-mid="{h_bad_hash_preview["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_be_visible()
            pw.expect(page.locator(f'#messages .msg[data-mid="{h_many_preview["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_be_visible()
            assert time.monotonic() - t1 < 2.5

            # #44: Booting / hashchange on malformed #%E0 throws zero pageerrors
            page.goto(f"{env.url}/#%E0")
            pw.expect(page.locator("#messages")).to_be_visible()
            assert page_errors == [], (markdown, page_errors)
        finally:
            ctx.close()


def test_permission_isolation_observing_revalidation_and_auth_switch(env, browser):
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    _, bob_tok, bob = env.human("bob", display_name="Bob")
    # This permission test navigates public channels without joining them.
    with env.http(bob_tok) as h:
        assert h.put("/me/prefs", json={"hide_unjoined": False}).status_code == 200
    _, guest_tok, guest = env.agent("guest-reader", owner=alice, role="guest")

    pub = env.op.create_channel("shared")
    other_pub = env.op.create_channel("members-only-pub")
    priv = alice.create_channel("top-secret-chan", private=True)
    dm = alice.open_dm(env.op.me()["id"])
    dm_ab = alice.open_dm(bob.identity["id"])
    env.op.add_member(pub["id"], guest.identity["id"])

    priv_att_cached = alice.upload(priv["id"], TINY_PNG, filename="cached-secret.png")
    priv_att_race = alice.upload(priv["id"], TINY_PNG, filename="race-secret.png")
    m_priv = alice.post(priv["id"], "CLASSIFIED_PRIVATE_BODY", attachments=[priv_att_cached["id"]])
    m_pub_embed_cached = alice.post(
        pub["id"],
        f"Public note embedding cached private image:\n![cached-secret.png](/v1/attachments/{priv_att_cached['id']})",
    )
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
    h_other = alice.post(pub["id"], f"Other public [members note](#msg/{m_other_pub['id']})")
    h_uncached = alice.post(
        pub["id"],
        f"{env.url}/#msg/{m_del['id']} {env.url}/#msg/{m_dm['id']} {env.url}/#msg/{m_priv['id']} [uncached missing](#msg/777777)",
    )

    # 1. Bob sees identical zero-leak fallbacks, no alerts, Activity toast offset WITH Aa bar open (#26), and fresh fetch on grant (#3, #2)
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

        page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl.unavail').click()
        page.locator(f'#messages .msg[data-mid="{h_uncached["id"]}"] .body a[data-internal="msg/777777"]').click()
        notice = page.locator("#unfurl-notice")
        pw.expect(notice).to_contain_text("Message unavailable")
        assert notice.bounding_box()["y"] + notice.bounding_box()["height"] <= page.locator("#composer").bounding_box()["y"] + 2

        page.locator("#composer .aa-btn").click()
        pw.expect(page.locator("#composer .fmt-bar")).to_be_visible()
        page.locator("#activity-open").click()
        pw.expect(page.locator("#chat-view")).to_be_hidden()
        assert notice.evaluate("el => getComputedStyle(el).bottom") == "20px"

        with page.expect_response(lambda r: r.url.endswith(f"/v1/messages/{m_priv['id']}") and r.status == 404):
            page.locator('#channels button:has-text("shared")').click()
        pw.expect(page.locator("#chat-view")).to_be_visible()
        assert alerts == []

        # #3: Grant Bob access -> clicking [private note] ALWAYS fetches fresh despite fresh cached unavail
        alice.add_member(priv["id"], bob.identity["id"])
        page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .body a[data-internal="msg/{m_priv["id"]}"]').click()
        pw.expect(page.locator("#ch-title")).to_contain_text("top-secret-chan")
        pw.expect(page.locator(f'#messages .msg[data-mid="{m_priv["id"]}"]')).to_be_visible()

        # #2: Back in #shared, Bob sees resolved card; Alice removes Bob -> channel refresh evicts it
        page.locator('#channels button:has-text("shared")').click()
        pw.expect(page.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_contain_text("CLASSIFIED_PRIVATE_BODY")
        with env.http(alice_tok) as ha:
            assert ha.delete(f"/channels/{priv['id']}/members/{bob.identity['id']}").status_code == 200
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

    # 3. #11, #23, #25 Observing card: eye in footer (aria-hidden svg), WCAG 2.5.3 label-in-name, AND fail-closed for brand-new private channel
    octx, opage = _open_page(browser, f"{env.url}/#shared", env.operator_token)
    try:
        obs_card = opage.locator(f'#messages .msg[data-mid="{h_dm_ab["id"]}"] .msg-unfurl.observing[data-unfurl-state="ok"]')
        pw.expect(obs_card).to_be_visible()
        pw.expect(obs_card.locator(".msg-unfurl-head .uobs")).to_have_count(0)
        pw.expect(obs_card.locator(".msg-unfurl-foot .uobs")).to_contain_text("not a member")
        assert obs_card.locator(".msg-unfurl-foot .uobs svg").get_attribute("aria-hidden") == "true"
        assert (obs_card.locator("a.jump").get_attribute("aria-label") or "").startswith("Open message")
        assert "SALARY_DETAILS_BETWEEN_ALICE_AND_BOB" not in obs_card.inner_text()

        priv_new = alice.create_channel("unlisted-new-priv", private=True)
        m_priv_new = alice.post(priv_new["id"], "FRESH_PRIVATE_SECRET_BODY")
        h_priv_new = alice.post(pub["id"], f"Fresh priv link:\n{env.url}/#msg/{m_priv_new['id']}")
        new_obs_card = opage.locator(f'#messages .msg[data-mid="{h_priv_new["id"]}"] .msg-unfurl.observing[data-unfurl-state="ok"]')
        pw.expect(new_obs_card).to_be_visible()
        assert "FRESH_PRIVATE_SECRET_BODY" not in new_obs_card.inner_text()
    finally:
        octx.close()

    # 4. #8, #9, #10, #24, #29 Real in-page account switch via 401 -> #token-input with HELD HTTP 200 RESPONSES
    sctx, spage = _open_page(browser, f"{env.url}/#shared", alice_tok)
    held_route = []
    held_img = []

    def hold_route_resp(route):
        if not held_route and route.request.headers.get("x-msgboard-token") == alice_tok:
            held_route.append(route)
            return
        route.continue_()

    def hold_race_img_resp(route):
        if not held_img and route.request.headers.get("x-msgboard-token") == alice_tok:
            held_img.append(route)
            return
        route.continue_()

    try:
        pw.expect(spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_contain_text("CLASSIFIED_PRIVATE_BODY")
        cached_img = spage.locator(f'#messages .msg[data-mid="{m_pub_embed_cached["id"]}"] .board-img img')
        pw.expect(cached_img).to_be_visible()
        assert cached_img.evaluate("img => img.complete && img.naturalWidth > 0")

        race_blob_re = re.compile(rf"/v1/attachments/{re.escape(priv_att_race['id'])}$")
        spage.route(f"**/v1/messages/{m_other_pub['id']}", hold_route_resp)
        spage.route(race_blob_re, hold_race_img_resp)
        with spage.expect_request(f"**/v1/messages/{m_other_pub['id']}"):
            spage.locator(f'#messages .msg[data-mid="{h_other["id"]}"] .body a[data-internal="msg/{m_other_pub["id"]}"]').click()
        with spage.expect_request(race_blob_re):
            m_race_live = alice.post(pub["id"], f"Live race:\n![race-secret.png](/v1/attachments/{priv_att_race['id']})")
        pw.expect(spage.locator(f'#messages .msg[data-mid="{m_race_live["id"]}"]')).to_be_visible()
        assert held_route and held_img
        resp_route = held_route[0].fetch()
        resp_img = held_img[0].fetch()
        assert resp_route.status == 200 and resp_img.status == 200

        with env.http(alice_tok) as ha:
            tok_id = ha.get("/me").json()["token"]["id"]
            assert ha.delete(f"/tokens/{tok_id}").status_code == 200
        bob.post(pub["id"], "wake poll after token revocation")
        pw.expect(spage.locator("#token-input")).to_be_visible()
        spage.locator("#token-input").fill(bob_tok)
        spage.locator('#token-form button[type="submit"]').click()
        pw.expect(spage.locator('#channels button:has-text("shared")')).to_be_visible()
        spage.locator('#channels button:has-text("shared")').click()
        pw.expect(spage.locator("#ch-title")).to_contain_text("shared")

        # Fulfill BOTH held 200s and wait for requestfinished (#29), then RE-RENDER #shared so any leaked boardImgs would show (#8, #24)
        with spage.expect_event("requestfinished", lambda req: req.url.endswith(f"/v1/messages/{m_other_pub['id']}")):
            held_route[0].fulfill(response=resp_route)
        with spage.expect_event("requestfinished", lambda req: bool(race_blob_re.search(req.url))):
            held_img[0].fulfill(response=resp_img)
        # Re-render #shared via a real incoming message so boardImgs cache hits would render immediately if #24 failed!
        bob.post(pub["id"], "trigger rerender after held 200 fulfill")
        pw.expect(spage.locator("#messages")).to_contain_text("trigger rerender after held 200 fulfill")
        pw.expect(spage.locator("#ch-title")).to_contain_text("shared")
        pw.expect(spage.locator(f'#messages .msg[data-mid="{h_priv["id"]}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')).to_be_visible()
        bob_cached_msg = spage.locator(f'#messages .msg[data-mid="{m_pub_embed_cached["id"]}"]')
        bob_race_msg = spage.locator(f'#messages .msg[data-mid="{m_race_live["id"]}"]')
        pw.expect(bob_cached_msg).to_be_visible()
        pw.expect(bob_race_msg).to_be_visible()
        pw.expect(bob_cached_msg.locator(".board-img img")).to_have_count(0)
        pw.expect(bob_race_msg.locator(".board-img img")).to_have_count(0)
        assert "CLASSIFIED_PRIVATE_BODY" not in spage.locator("#messages").inner_text()
    finally:
        spage.unroute_all(behavior="ignoreErrors")
        sctx.close()


def test_no_recursion_dedup_cap_concurrency_io_gating_and_retry_focus(env, browser):
    _, alice_tok, alice = env.human("alice")
    src = env.op.create_channel("sources")
    hub = env.op.create_channel("hub")
    other = env.op.create_channel("other-room")

    off_target = alice.post(src["id"], "Off-screen target fetched only on scroll")
    h_offscreen = alice.post(hub["id"], f"Top offscreen card:\n{env.url}/#msg/{off_target['id']}")
    for i in range(30):
        alice.post(hub["id"], f"Tall spacer message {i} pushing offscreen card far above initial viewport.")

    msg_c = alice.post(src["id"], "Leaf message C content")
    msg_b = alice.post(src["id"], f"Middle message B links to [custom label for C](#msg/{msg_c['id']})")
    msg_a = alice.post(hub["id"], f"Top message A links to B:\n{env.url}/#msg/{msg_b['id']}")

    targets = [alice.post(src["id"], f"Target number {i}") for i in range(1, 11)]
    m1, m2, m3, m4 = targets[:4]
    msg_many = alice.post(
        hub["id"],
        f"Check {env.url}/#msg/{m1['id']} and repeat {env.url}/#msg/{m1['id']} plus "
        f"{env.url}/#msg/{m2['id']}, {env.url}/#msg/{m3['id']}, and {env.url}/#msg/{m4['id']}.",
    )
    msg_dup_host = alice.post(hub["id"], f"Also referencing target one:\n{env.url}/#msg/{m1['id']}")
    m_retry_target = targets[4]
    msg_retry_host = alice.post(hub["id"], f"Retry target:\n{env.url}/#msg/{m_retry_target['id']}")
    m_retry_404 = targets[9]
    msg_retry_404_host = alice.post(hub["id"], f"Retry 404 target:\n{env.url}/#msg/{m_retry_404['id']}")
    extra_hosts = [alice.post(hub["id"], f"Batch item {i}:\n{env.url}/#msg/{t['id']}") for i, t in enumerate(targets[5:9], start=5)]

    other_target = alice.post(src["id"], "Other room preview target")
    h_other = alice.post(other["id"], f"Other room link:\n{env.url}/#msg/{other_target['id']}")

    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_tok) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())

    fetched_ids = []
    fail_ids = {str(m_retry_target["id"]), str(m_retry_404["id"])}
    hold_retry_id = {"id": None}
    held_retry = []
    retry_attempts = {"count": 0}
    in_flight = {"cur": 0, "peak": 0}

    def track_and_route(route):
        url = route.request.url
        if route.request.method == "GET" and "/v1/messages/" in url:
            mid = url.rsplit("/v1/messages/", 1)[1].split("?")[0]
            fetched_ids.append(mid)
            if mid == hold_retry_id["id"]:
                held_retry.append(route)
                return
            if mid in fail_ids:
                if mid == str(m_retry_target["id"]):
                    retry_attempts["count"] += 1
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

        # 1. IntersectionObserver off-screen gating (#8): off_target NOT fetched until scrolled into view
        assert str(off_target["id"]) not in fetched_ids
        with page.expect_request(f"**/v1/messages/{off_target['id']}"):
            page.locator(f'#messages .msg[data-mid="{h_offscreen["id"]}"]').scroll_into_view_if_needed()
        pw.expect(page.locator(f'#messages .msg[data-mid="{h_offscreen["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_contain_text("Off-screen target")
        page.locator(f'#messages .msg[data-mid="{msg_retry_host["id"]}"]').scroll_into_view_if_needed()

        # 2. Recursion guard flattened CUSTOM-TEXT link to plain "↪ message" and never fetched C
        pw.expect(card_b.locator(".msg-unfurl")).to_have_count(0)
        pw.expect(card_b.locator(f'.msg-unfurl-body a[data-internal="msg/{msg_c["id"]}"]')).to_have_text("↪ message")
        assert str(msg_c["id"]) not in fetched_ids

        # 3. Deduplication, max-3 cap, concurrent fetch dedup, and concurrency <= 4
        assert many_el.locator(".msg-unfurl").evaluate_all("els => els.map(e => Number(e.dataset.unfurlId))") == [m1["id"], m2["id"], m3["id"]]
        pw.expect(many_el.locator(f'.body a[data-internal="msg/{m4["id"]}"]')).to_have_text("↪ message")
        assert str(m4["id"]) not in fetched_ids
        assert fetched_ids.count(str(m1["id"])) == 1
        assert in_flight["peak"] <= 4

        # 4. #5, #25, #26, #41: 503 error state, settled hover check, Retry in-flight focus + mid-retry feed re-render + 404 focus
        err_card = page.locator(f'#messages .msg[data-mid="{msg_retry_host["id"]}"] .msg-unfurl.error[data-unfurl-state="error"]')
        pw.expect(err_card).to_be_visible()
        pw.expect(err_card).to_contain_text("Couldn’t load preview")
        assert "Deleted or outside your channel access" not in err_card.inner_text()
        pw.expect(err_card.locator("a.jump")).to_have_text("Open message →")
        assert err_card.evaluate("el => getComputedStyle(el).cursor") == "default"
        bg_before = err_card.evaluate("el => getComputedStyle(el).backgroundColor")
        err_card.hover()
        bg_after = err_card.evaluate("el => { el.getAnimations().forEach(a => a.finish()); return getComputedStyle(el).backgroundColor; }")
        assert bg_after == bg_before
        assert retry_attempts["count"] == 1

        # Hold Retry request -> assert aria-busy BEFORE assert held_retry (#29); focus stays on Retry while in flight
        hold_retry_id["id"] = str(m_retry_target["id"])
        retry_btn = err_card.locator(".msg-unfurl-retry")
        retry_btn.focus()
        with page.expect_request(f"**/v1/messages/{m_retry_target['id']}"):
            page.keyboard.press("Enter")
        pw.expect(retry_btn).to_have_attribute("aria-busy", "true")
        assert page.evaluate("() => document.activeElement && document.activeElement.classList.contains('msg-unfurl-retry')")
        assert held_retry

        # #41: Feed re-render mid-retry keeps rebuilt card busy AND applies the resolved 200 result + restores focus!
        alice.post(hub["id"], "Mid-retry feed rerender message")
        pw.expect(page.locator("#messages")).to_contain_text("Mid-retry feed rerender message")
        pw.expect(err_card.locator(".msg-unfurl-retry")).to_have_attribute("aria-busy", "true")
        hold_retry_id["id"] = None
        fail_ids.discard(str(m_retry_target["id"]))
        held_retry.pop(0).continue_()
        ok_retry = page.locator(f'#messages .msg[data-mid="{msg_retry_host["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(ok_retry).to_be_visible()
        pw.expect(ok_retry.locator(".msg-unfurl-body")).to_contain_text("Target number 5")
        assert page.evaluate("() => document.activeElement && document.activeElement.matches('.msg-unfurl a.jump')")

        # Retry returning 404 focuses the unavailable card (tabindex="-1", NOT <body>) (#25)
        err_404_card = page.locator(f'#messages .msg[data-mid="{msg_retry_404_host["id"]}"] .msg-unfurl.error[data-unfurl-state="error"]')
        pw.expect(err_404_card).to_be_visible()
        hold_retry_id["id"] = str(m_retry_404["id"])
        err_404_btn = err_404_card.locator(".msg-unfurl-retry")
        err_404_btn.focus()
        with page.expect_request(f"**/v1/messages/{m_retry_404['id']}"):
            page.keyboard.press("Enter")
        pw.expect(err_404_btn).to_have_attribute("aria-busy", "true")
        assert held_retry
        held_retry.pop(0).fulfill(status=404, headers={"Content-Type": "application/json"}, body='{"error":{"code":"not_found"}}')
        unavail_404 = page.locator(f'#messages .msg[data-mid="{msg_retry_404_host["id"]}"] .msg-unfurl.unavail[data-unfurl-state="unavail"]')
        pw.expect(unavail_404).to_be_visible()
        assert page.evaluate("() => document.activeElement && document.activeElement.classList.contains('unavail') && document.activeElement.tabIndex === -1")
        hold_retry_id["id"] = None

        # 5. #22 Failed background revalidation keeps existing ok card AND honors retryAt backoff
        fail_ids.add(str(msg_b["id"]))
        page.locator('#channels button:has-text("other-room")').click()
        pw.expect(page.locator(f'#messages .msg[data-mid="{h_other["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_be_visible()
        b_count_before = fetched_ids.count(str(msg_b["id"]))
        with page.expect_response(lambda r: r.url.endswith(f"/v1/messages/{msg_b['id']}") and r.status == 503):
            page.locator('#channels button:has-text("hub")').click()
        pw.expect(card_b).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(card_b.locator(".msg-unfurl-body")).to_contain_text("Middle message B")
        alice.post(hub["id"], "Trigger rerender during kept ok retryAt")
        pw.expect(page.locator("#messages")).to_contain_text("Trigger rerender during kept ok retryAt")
        assert fetched_ids.count(str(msg_b["id"])) == b_count_before + 1
    finally:
        page.unroute_all(behavior="ignoreErrors")
        ctx.close()


def test_clock_ttls_retry_after_abort_prune_dblclick_and_jump_anchors(env, browser):
    _, alice_tok, alice = env.human("alice")
    src = env.op.create_channel("clock-src")
    ch = env.op.create_channel("clock-feed")
    jump_ch = env.op.create_channel("clock-jump")
    older_ch = env.op.create_channel("clock-older")
    prune_ch = env.op.create_channel("clock-prune")
    prune_dest = env.op.create_channel("clock-dest")

    m_retry = alice.post(src["id"], "Retry-After recovered body")
    m_unavail = alice.post(src["id"], "Previously unavailable body")
    m_ttl = alice.post(src["id"], "Initial TTL body")
    m_timeout = alice.post(src["id"], "Slow aborted target")
    m_fresh_incoming = alice.post(src["id"], "\n".join(f"Fresh uncached incoming line {i}" for i in range(1, 6)))
    m_jump_above = alice.post(src["id"], "\n".join(f"Tall line {i} expanding inside viewport above jump target." for i in range(1, 7)))
    m_drawer_above = alice.post(src["id"], "\n".join(f"Drawer line {i} expanding inside overflowing thread." for i in range(1, 7)))

    h_retry = alice.post(ch["id"], f"Retry card:\n{env.url}/#msg/{m_retry['id']}")
    h_unavail = alice.post(ch["id"], f"Unavail card:\n{env.url}/#msg/{m_unavail['id']}")
    h_ttl = alice.post(ch["id"], f"TTL card:\n{env.url}/#msg/{m_ttl['id']}")
    h_timeout = alice.post(ch["id"], f"Timeout card:\n{env.url}/#msg/{m_timeout['id']}")

    for i in range(14):
        alice.post(jump_ch["id"], f"Top spacer {i}\nsecond line for scroll height")
    h_jump_above = alice.post(jump_ch["id"], f"Inside-viewport card above jump target:\n{env.url}/#msg/{m_jump_above['id']}")
    m_jump_target = alice.post(jump_ch["id"], "JUMP_TARGET_ANCHOR_MESSAGE")
    for i in range(12):
        alice.post(jump_ch["id"], f"Thread top spacer {i}\nsecond line for drawer overflow", reply_to=m_jump_target["id"])
    h_drawer_above = alice.post(jump_ch["id"], f"Drawer card above reply:\n{env.url}/#msg/{m_drawer_above['id']}", reply_to=m_jump_target["id"])
    m_drawer_target = alice.post(jump_ch["id"], "DRAWER_JUMP_TARGET_REPLY", reply_to=m_jump_target["id"])
    for i in range(14):
        alice.post(jump_ch["id"], f"Thread bottom spacer {i}\nsecond line for drawer overflow", reply_to=m_jump_target["id"])
    for i in range(18):
        alice.post(jump_ch["id"], f"Post-jump spacer {i}\nsecond line for scroll height")
    m_newest = alice.post(jump_ch["id"], "NEWEST_MESSAGE_IN_JUMP_CH")

    # #38: Channel with 65 messages (> 1 page of 50) so jumping to message #20 triggers loadOlder() & renderFeed(false)
    older_msgs = [alice.post(older_ch["id"], f"Older history row {i}\nsecond line") for i in range(65)]
    m_near_top = older_msgs[18]

    h_jump_link = alice.post(ch["id"], f"Jump link:\n{env.url}/#msg/{m_jump_target['id']}")
    h_drawer_link = alice.post(ch["id"], f"Drawer jump link:\n{env.url}/#msg/{m_drawer_target['id']}")
    h_newest_link = alice.post(ch["id"], f"Newest jump link:\n{env.url}/#msg/{m_newest['id']}")
    h_older_link = alice.post(ch["id"], f"Near-top jump link:\n{env.url}/#msg/{m_near_top['id']}")

    prune_targets = [alice.post(src["id"], f"Prune target {i}") for i in range(5)]
    for t in prune_targets:
        alice.post(prune_ch["id"], f"Prune host:\n{env.url}/#msg/{t['id']}")
    dest_target = alice.post(src["id"], "Dest target loaded after queue prune")
    h_dest = alice.post(prune_dest["id"], f"Dest host:\n{env.url}/#msg/{dest_target['id']}")

    ctx = browser.new_context(viewport={"width": 1280, "height": 700})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_tok) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    page.clock.install()

    mode = {
        "retry_503": True,
        "unavail_status": 404,
        "hold_unavail": False,
        "hold_timeout": True,
        "hold_jump_above": True,
        "hold_drawer_above": True,
        "hold_prune": True,
    }
    retry_count = {"n": 0}
    prune_requested = []
    held_unavail = []
    held_timeout = []
    held_jump = []
    held_drawer = []
    held_prune = []
    prune_id_set = {str(t["id"]) for t in prune_targets}

    def clock_routes(route):
        url = route.request.url
        if route.request.method != "GET" or "/v1/messages/" not in url:
            return route.continue_()
        mid = url.rsplit("/v1/messages/", 1)[1].split("?")[0]
        if mid == str(m_retry["id"]):
            retry_count["n"] += 1
            if mode["retry_503"]:
                return route.fulfill(status=503, headers={"Retry-After": "10", "Content-Type": "application/json"}, body='{"error":{"code":"busy"}}')
        if mid == str(m_unavail["id"]):
            if mode["unavail_status"] in (404, 503):
                return route.fulfill(status=mode["unavail_status"], headers={"Content-Type": "application/json"}, body='{"error":{"code":"err"}}')
            if mode["hold_unavail"]:
                held_unavail.append(route)
                return
        if mid == str(m_timeout["id"]) and mode["hold_timeout"]:
            held_timeout.append(route)
            return
        if mid == str(m_jump_above["id"]) and mode["hold_jump_above"]:
            held_jump.append(route)
            return
        if mid == str(m_drawer_above["id"]) and mode["hold_drawer_above"]:
            held_drawer.append(route)
            return
        if mid in prune_id_set and mode["hold_prune"]:
            prune_requested.append(mid)
            held_prune.append(route)
            return
        return route.continue_()

    page.route("**/v1/messages/*", clock_routes)
    try:
        page.goto(f"{env.url}/#clock-feed")
        pw.expect(page.locator("#messages")).to_be_visible()
        retry_card = page.locator(f'#messages .msg[data-mid="{h_retry["id"]}"] .msg-unfurl')
        unavail_card = page.locator(f'#messages .msg[data-mid="{h_unavail["id"]}"] .msg-unfurl')
        ttl_card = page.locator(f'#messages .msg[data-mid="{h_ttl["id"]}"] .msg-unfurl')
        timeout_card = page.locator(f'#messages .msg[data-mid="{h_timeout["id"]}"] .msg-unfurl')
        pw.expect(retry_card).to_have_attribute("data-unfurl-state", "error")
        pw.expect(unavail_card).to_have_attribute("data-unfurl-state", "unavail")
        pw.expect(ttl_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(timeout_card).to_have_attribute("data-unfurl-state", "loading")
        assert held_timeout

        # 0. #33 & #42: Double-clicking excerpt body OR card head selects text and NEVER navigates even after 400ms!
        ttl_card.locator(".msg-unfurl-body").dblclick(position={"x": 12, "y": 8})
        page.clock.run_for(400)
        pw.expect(page.locator("#ch-title")).to_contain_text("clock-feed")
        assert page.evaluate("() => window.getSelection().toString().trim().length > 0")
        page.evaluate("() => window.getSelection().removeAllRanges()")
        ttl_card.locator(".msg-unfurl-head .uname").dblclick()
        page.clock.run_for(400)
        pw.expect(page.locator("#ch-title")).to_contain_text("clock-feed")
        page.evaluate("() => window.getSelection().removeAllRanges()")

        # 1. Retry-After: 10s honored (#8) AND 10s AbortController timeout flips hung card to error (#8, #22)
        mode["retry_503"] = False
        page.clock.run_for(5_000)
        alice.post(ch["id"], "trigger rerender at 5s")
        pw.expect(page.locator("#messages")).to_contain_text("trigger rerender at 5s")
        assert retry_count["n"] == 1
        pw.expect(timeout_card).to_have_attribute("data-unfurl-state", "loading")

        mode["hold_timeout"] = False
        page.clock.run_for(6_000)
        pw.expect(timeout_card).to_have_attribute("data-unfurl-state", "error")
        with page.expect_request(f"**/v1/messages/{m_retry['id']}"):
            alice.post(ch["id"], "trigger rerender at 11s")
        pw.expect(retry_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(retry_card.locator(".msg-unfurl-body")).to_contain_text("Retry-After recovered body")

        # 2. #22 + #4 + #8: 30s unavail TTL — transient 503 keeps unavail, then 200 resolves without .loading bounce
        mode["unavail_status"] = 503
        page.clock.run_for(20_000)
        with page.expect_response(lambda r: r.url.endswith(f"/v1/messages/{m_unavail['id']}") and r.status == 503):
            alice.post(ch["id"], "trigger unavail 503 revalidation at 31s")
        pw.expect(unavail_card).to_have_attribute("data-unfurl-state", "unavail")
        mode["unavail_status"] = 200
        mode["hold_unavail"] = True
        page.clock.run_for(3_000)
        with page.expect_request(f"**/v1/messages/{m_unavail['id']}"):
            alice.post(ch["id"], "trigger unavail 200 revalidation")
        pw.expect(unavail_card).to_have_attribute("data-unfurl-state", "unavail")
        assert held_unavail
        held_unavail[0].continue_()
        pw.expect(unavail_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(unavail_card.locator(".msg-unfurl-body")).to_contain_text("Previously unavailable body")

        # 3. 60s ok TTL (#8): edit cross-channel target, advance past 60s, re-render refreshes without channel switch
        alice.edit(src["id"], m_ttl["id"], "Updated after 60s TTL")
        page.clock.run_for(30_000)
        with page.expect_request(f"**/v1/messages/{m_ttl['id']}"):
            alice.post(ch["id"], "trigger ok TTL revalidation")
        pw.expect(ttl_card.locator(".msg-unfurl-body")).to_contain_text("Updated after 60s TTL")

        # 4. Toast clearing (#8): missing routeHash -> visible, then after 3.5s hidden AND empty textContent
        page.evaluate("() => { location.hash = '#msg/999991'; }")
        notice = page.locator("#unfurl-notice")
        pw.expect(notice).to_contain_text("Message unavailable")
        page.clock.run_for(3_500)
        pw.expect(notice).to_be_hidden()
        assert notice.evaluate("el => el.textContent") == ""

        # 5. #32 + #8 Jump anchoring with growing card INSIDE viewport above target + click inside .scroll does NOT clear it
        jump_card = page.locator(f'#messages .msg[data-mid="{h_jump_link["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(jump_card).to_be_visible()
        with page.expect_request(f"**/v1/messages/{m_jump_above['id']}"):
            jump_card.locator("a.jump").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("clock-jump")
        target_el = page.locator(f'#messages .msg[data-mid="{m_jump_target["id"]}"]')
        above_card_el = page.locator(f'#messages .msg[data-mid="{h_jump_above["id"]}"] .msg-unfurl')
        pw.expect(target_el).to_be_visible()
        pw.expect(target_el).to_have_class(re.compile(r"\bflash\b"))
        assert above_card_el.bounding_box()["y"] >= page.locator("#scroll").bounding_box()["y"]
        page.clock.run_for(3_000)
        pw.expect(target_el).not_to_have_class(re.compile(r"\bflash\b"))
        # Click the message text: the row's centre may land on the Replies/Summary widget.
        target_el.locator(".body").click()
        y_before = target_el.bounding_box()["y"]
        assert held_jump
        held_jump[0].continue_()
        pw.expect(above_card_el).to_have_attribute("data-unfurl-state", "ok")
        y_after = target_el.bounding_box()["y"]
        assert abs(y_after - y_before) < 6, f"jump target moved with in-viewport card above it: {y_before} -> {y_after}"

        # 6. #32 + #8 Jump into overflowing thread drawer keeps reply anchored when drawer card resolves
        page.locator('#channels button:has-text("clock-feed")').click()
        drawer_jump_card = page.locator(f'#messages .msg[data-mid="{h_drawer_link["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(drawer_jump_card).to_be_visible()
        with page.expect_request(f"**/v1/messages/{m_drawer_above['id']}"):
            drawer_jump_card.locator("a.jump").click()
        pw.expect(page.locator("#panel")).to_be_visible()
        drawer_target = page.locator(f'#panel-scroll .msg[data-mid="{m_drawer_target["id"]}"]')
        drawer_above_card = page.locator(f'#panel-scroll .msg[data-mid="{h_drawer_above["id"]}"] .msg-unfurl')
        pw.expect(drawer_target).to_be_visible()
        assert page.evaluate("() => { const p = document.getElementById('panel-scroll'); return p.scrollHeight > p.clientHeight + 80; }")
        assert drawer_above_card.bounding_box()["y"] >= page.locator("#panel-scroll").bounding_box()["y"]
        dy_before = drawer_target.bounding_box()["y"]
        assert held_drawer
        held_drawer[0].continue_()
        pw.expect(drawer_above_card).to_have_attribute("data-unfurl-state", "ok")
        dy_after = drawer_target.bounding_box()["y"]
        assert abs(dy_after - dy_before) < 6, f"drawer jump reply moved: {dy_before} -> {dy_after}"
        page.locator("#panel-close").click()

        # 7. #32 + #8 Jumping to newest message + incoming message with FRESH uncached preview stays pinned to bottom
        page.locator('#channels button:has-text("clock-feed")').click()
        newest_jump_card = page.locator(f'#messages .msg[data-mid="{h_newest_link["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(newest_jump_card).to_be_visible()
        newest_jump_card.locator("a.jump").click()
        pw.expect(page.locator(f'#messages .msg[data-mid="{m_newest["id"]}"]')).to_be_visible()
        with page.expect_request(f"**/v1/messages/{m_fresh_incoming['id']}"):
            incoming_host = alice.post(jump_ch["id"], f"Incoming with fresh preview:\n{env.url}/#msg/{m_fresh_incoming['id']}")
        pw.expect(page.locator(f'#messages .msg[data-mid="{incoming_host["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_be_visible()
        pw.expect(page.locator("#new-below")).to_be_hidden()
        dist_from_bottom = page.evaluate("() => { const sc = document.getElementById('scroll'); return sc.scrollHeight - sc.scrollTop - sc.clientHeight; }")
        assert dist_from_bottom < 10, f"feed drifted away from bottom after newest jump: {dist_from_bottom}"

        # 8. #38 Jump near top of loaded history triggering loadOlder() keeps target anchored across innerHTML rebuild
        page.locator('#channels button:has-text("clock-feed")').click()
        older_jump_card = page.locator(f'#messages .msg[data-mid="{h_older_link["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(older_jump_card).to_be_visible()
        older_jump_card.locator("a.jump").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("clock-older")
        near_top_el = page.locator(f'#messages .msg[data-mid="{m_near_top["id"]}"]')
        pw.expect(near_top_el).to_be_visible()
        # Verify an edit above near_top_el (triggering renderFeed(false) innerHTML rebuild while jumpAnchor active) keeps near_top_el fixed (#38)
        nt_y_before = near_top_el.bounding_box()["y"]
        alice.edit(older_ch["id"], older_msgs[15]["id"], "Expanded edit above jump target\nline 2\nline 3\nline 4\nline 5")
        pw.expect(page.locator(f'#messages .msg[data-mid="{older_msgs[15]["id"]}"]')).to_contain_text("line 5")
        nt_y_after = near_top_el.bounding_box()["y"]
        assert abs(nt_y_after - nt_y_before) < 6, f"jump target drifted across renderFeed rebuild: {nt_y_before} -> {nt_y_after}"

        # 9. #8 + #22 + #40 Queue microtask/LIFO order + prune on openChannel: 5 cards fill 4 slots newest-first (4,3,2,1), 0 stays queued and is pruned
        with page.expect_request(f"**/v1/messages/{prune_targets[1]['id']}"):
            page.locator('#channels button:has-text("clock-prune")').click()
        pw.expect(page.locator('#messages .msg-unfurl[data-unfurl-state="loading"]')).to_have_count(5)
        assert len(prune_requested) == 4, f"expected 4 active slots and 1 queued, got {len(prune_requested)}: {prune_requested}"
        assert prune_requested[0] == str(prune_targets[4]["id"]), f"expected newest-first viewport order, got {prune_requested}"
        assert str(prune_targets[0]["id"]) not in prune_requested
        page.locator('#channels button:has-text("clock-dest")').click()
        for r in held_prune:
            r.abort()
        pw.expect(page.locator(f'#messages .msg[data-mid="{h_dest["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')).to_contain_text("Dest target loaded")
        assert len(prune_requested) == 4, f"pruned 5th task leaked after channel switch: {prune_requested}"
    finally:
        page.unroute_all(behavior="ignoreErrors")
        ctx.close()


def test_live_edits_channel_rename_avatar_remember_evict_and_deletes(env, browser):
    _, alice_tok, alice = env.human("alice", role="admin", display_name="Alice")
    # Keep unjoined source channels available for the cache-reconciliation navigation.
    with env.http(alice_tok) as h:
        assert h.put("/me/prefs", json={"hide_unjoined": False}).status_code == 200
    _, bob_tok, bob = env.human("bob", display_name="Bob Before")
    src = env.op.create_channel("edit-src")
    ephem = env.op.create_channel("ephem-src")
    ch = env.op.create_channel("live-updates")

    same_target = alice.post(ch["id"], "Original same-channel text")
    reply_target = alice.post(ch["id"], "Original thread-reply text", reply_to=same_target["id"])
    cross_target = bob.post(src["id"], "Original cross-channel text")
    ephem_target = alice.post(ephem["id"], "Ephemeral channel message")

    host_same = alice.post(ch["id"], f"Same channel:\n{env.url}/#msg/{same_target['id']}")
    host_reply = alice.post(ch["id"], f"Closed thread reply:\n{env.url}/#msg/{reply_target['id']}")
    host_cross = alice.post(ch["id"], f"Cross channel {env.url}/#msg/{cross_target['id']} inline ref")
    host_ephem = alice.post(ch["id"], f"Ephemeral ref:\n{env.url}/#msg/{ephem_target['id']}")

    # Use page.clock to drive real 10s channel poll & 30s presence poll without calling private JS functions (#29)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_tok) + ")")
    page = ctx.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    page.clock.install()
    dialog_prompt = {"value": None}

    def handle_dialog(d):
        if d.type == "prompt" and dialog_prompt["value"] is not None:
            d.accept(dialog_prompt["value"])
        else:
            d.accept()

    page.on("dialog", handle_dialog)
    block_cross = {"on": False}
    block_ephem = {"on": False}

    def intercept_revalidation(route):
        url = route.request.url
        if block_cross["on"] and url.endswith(f"/v1/messages/{cross_target['id']}"):
            return route.fulfill(status=503, headers={"Content-Type": "application/json"}, body='{"error":{"code":"blocked"}}')
        if block_ephem["on"] and url.endswith(f"/v1/messages/{ephem_target['id']}"):
            return route.fulfill(status=503, headers={"Content-Type": "application/json"}, body='{"error":{"code":"blocked"}}')
        return route.continue_()

    page.route("**/v1/messages/*", intercept_revalidation)
    try:
        page.goto(f"{env.url}/#live-updates")
        pw.expect(page.locator("#messages")).to_be_visible()
        same_card = page.locator(f'#messages .msg[data-mid="{host_same["id"]}"] .msg-unfurl[data-unfurl-id="{same_target["id"]}"]')
        reply_card = page.locator(f'#messages .msg[data-mid="{host_reply["id"]}"] .msg-unfurl[data-unfurl-id="{reply_target["id"]}"]')
        cross_msg = page.locator(f'#messages .msg[data-mid="{host_cross["id"]}"]')
        cross_card = cross_msg.locator(f'.msg-unfurl[data-unfurl-id="{cross_target["id"]}"]')
        ephem_card = page.locator(f'#messages .msg[data-mid="{host_ephem["id"]}"] .msg-unfurl[data-unfurl-id="{ephem_target["id"]}"]')
        pw.expect(same_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(reply_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(cross_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(ephem_card).to_have_attribute("data-unfurl-state", "ok")
        pw.expect(cross_card.locator(".uname")).to_have_text("Bob Before")
        pw.expect(cross_msg.locator(f'.body a[data-internal="msg/{cross_target["id"]}"]')).to_have_text(f"↪ #edit-src #{cross_target['seq']}")

        # 1. Same-channel edit (top-level via state.byId AND closed thread reply via unfurlCache branch of applyEdit)
        alice.edit(ch["id"], same_target["id"], "Updated same-channel text")
        alice.edit(ch["id"], reply_target["id"], "Updated thread-reply text")
        pw.expect(same_card.locator(".msg-unfurl-body")).to_contain_text("Updated same-channel text")
        pw.expect(reply_card.locator(".msg-unfurl-body")).to_contain_text("Updated thread-reply text")

        # 2. #8 + #27 + #29: Block revalidation GETs (503!), drive real 10s channel poll & 30s presence poll via page.clock
        block_cross["on"] = True
        with env.http(alice_tok) as ha:
            assert ha.patch(f"/channels/{src['id']}", json={"name": "renamed-src"}).status_code == 200
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/v1/channels")):
            page.clock.run_for(10_000)
        pw.expect(cross_card.locator(".umeta")).to_contain_text("#renamed-src")
        pw.expect(cross_card.locator(".msg-unfurl-foot")).to_contain_text("Posted in #renamed-src")
        pw.expect(cross_msg.locator(f'.body a[data-internal="msg/{cross_target["id"]}"]')).to_have_text(f"↪ #renamed-src #{cross_target['seq']}")

        # Live identity deactivation/reactivation via real 30s presence interval (revalidation GET is STILL 503!)
        env.op.update_identity(bob.identity["id"], disabled=True)
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/v1/principals")):
            page.clock.run_for(30_000)
        pw.expect(cross_card.locator(".uname")).to_have_text("Bob Before (deactivated)")
        env.op.update_identity(bob.identity["id"], disabled=False)
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/v1/principals")):
            page.clock.run_for(30_000)
        pw.expect(cross_card.locator(".uname")).to_have_text("Bob Before")

        # Edit cross_target + rename Bob + set Bob's avatar, then visit #renamed-src so remember() refreshes unfurlCache (revalidation GET STILL 503!)
        bob.edit(src["id"], cross_target["id"], "Updated cross-channel text")
        with env.http(bob_tok) as hb:
            assert hb.patch(f"/principals/{bob.identity['id']}", json={"display_name": "Bob After"}).status_code == 200
        bob.set_avatar(TINY_PNG)
        page.locator('#channels button:has-text("renamed-src")').click()
        pw.expect(page.locator(f'#messages .msg[data-mid="{cross_target["id"]}"]')).to_contain_text("Updated cross-channel text")
        page.locator('#channels button:has-text("live-updates")').click()
        pw.expect(cross_card.locator(".msg-unfurl-body")).to_contain_text("Updated cross-channel text")
        pw.expect(cross_card.locator(".uname")).to_have_text("Bob After")
        pw.expect(cross_card.locator(".avatar img")).to_be_visible()

        # 3. #8 evictChannelUnfurls: block ephem_target GETs with 503, delete #ephem-src via UI -> must NOT stay ok
        block_ephem["on"] = True
        page.locator('#channels button:has-text("ephem-src")').click()
        pw.expect(page.locator("#ch-title")).to_contain_text("ephem-src")
        dialog_prompt["value"] = "ephem-src"
        page.locator("#ch-info").click()
        page.locator("#info-delete").click()
        dialog_prompt["value"] = None
        pw.expect(page.locator('#channels button:has-text("ephem-src")')).to_have_count(0)
        page.locator('#channels button:has-text("live-updates")').click()
        pw.expect(ephem_card).not_to_have_attribute("data-unfurl-state", "ok")
        assert "Ephemeral channel message" not in page.locator("#messages").inner_text()
        block_ephem["on"] = False

        # 4. Deleting same-channel target immediately flips unfurl to unavailable fallback
        target_el = page.locator(f'#messages .msg[data-mid="{same_target["id"]}"]')
        target_el.hover()
        target_el.locator("[data-more]").click()
        target_el.locator(f'[data-delete-msg="{same_target["id"]}"]').click()
        pw.expect(same_card).to_have_attribute("data-unfurl-state", "unavail")
        pw.expect(same_card).to_contain_text("Message unavailable")
    finally:
        page.unroute_all(behavior="ignoreErrors")
        ctx.close()


def test_overflow_and_dark_theme(env, browser):
    long_name = "AlexandriaVeryLongUnbrokenDisplayNameForMobileOverflowTesting2026"
    long_chan = "infrastructure_latency_regression_investigation_q4_2026_longname"
    _, alice_tok, alice = env.human("alice", display_name="Alice")
    _, _, carlos = env.human("carlos", display_name=long_name)
    src = env.op.create_channel(long_chan)
    ch = env.op.create_channel("visual")
    target = carlos.post(src["id"], "\n".join(
        f"Line {i}: checking light, dark, and long unbroken names with `inline_code`." for i in range(6)
    ))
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
            pw.expect(card.locator(".msg-unfurl-body")).to_have_css("mask-image", re.compile("linear-gradient"))
            page.emulate_media(forced_colors="active")
            pw.expect(card.locator(".msg-unfurl-body")).to_have_css("mask-image", "none")
            page.emulate_media(forced_colors="none")
            pw.expect(card.locator(".msg-unfurl-body")).to_have_css("mask-image", re.compile("linear-gradient"))
            overflow = page.evaluate("""() => {
                const sc = document.getElementById('scroll');
                return { scrollW: sc.scrollWidth, clientW: sc.clientWidth, docW: document.documentElement.scrollWidth, winW: window.innerWidth };
            }""")
            assert overflow["scrollW"] <= overflow["clientW"] + 1, (scheme, vp, overflow)
            assert overflow["docW"] <= overflow["winW"] + 1, (scheme, vp, overflow)
            if vp["width"] == 1280:
                colors[scheme] = card.evaluate("el => ({ border: getComputedStyle(el).borderLeftColor, bg: getComputedStyle(document.body).backgroundColor })")
                page.locator(f'#messages .msg[data-mid="{host["id"]}"] .replies').click()
                pw.expect(page.locator('#panel-scroll .msg-unfurl[data-unfurl-state="ok"]')).to_have_count(2)
                drawer_ov = page.evaluate("() => { const p = document.getElementById('panel-scroll'); return { s: p.scrollWidth, c: p.clientWidth }; }")
                assert drawer_ov["s"] <= drawer_ov["c"] + 1, drawer_ov
        finally:
            ctx.close()
    assert colors["light"]["bg"] != colors["dark"]["bg"]
    assert colors["light"]["border"] != colors["dark"]["border"]

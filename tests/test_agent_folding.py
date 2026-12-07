"""Agent reply runs fold in the real thread UI; history and message actions stay intact."""

import json
import os
import re

import pytest

from .test_file_previews import _serve_pinned_cdn

pw = pytest.importorskip("playwright.sync_api")


def test_agent_runs_keyboard_links_live_updates_and_message_actions(env, tmp_path):
    _, token, sam = env.human("sam", role="admin", display_name="Sam")
    _, _, ana = env.human("ana", display_name="Ana")
    _, _, builder = env.agent("builder", owner=sam, display_name="Builder <A>")
    _, _, reviewer = env.agent("reviewer", owner=sam, display_name="Reviewer")
    _, _, service = env.agent("service", owner=sam, identity_type="system")
    channel = sam.create_channel("folding")
    cid = channel["id"]
    for person in [ana, builder, reviewer, service]:
        sam.add_member(cid, person.me()["id"])
    root = builder.post(cid, "The agent root always stays visible")
    a1 = builder.post(cid, "First agent reply", reply_to=root["id"])
    a2 = reviewer.post(cid, "Latest result <b>literal</b>", reply_to=root["id"])
    question = reviewer.post(cid, "@sam should I ship to prod? Waiting for your answer", reply_to=root["id"])
    other = builder.post(cid, "@ana please check the follow-up", reply_to=root["id"])
    after_question = reviewer.post(cid, "Running the nightly checks meanwhile", reply_to=root["id"])
    h1 = sam.post(cid, "Keep the human request visible", reply_to=root["id"])
    h2 = ana.post(cid, "A human separates the runs", reply_to=root["id"])
    solo = builder.post(cid, "An isolated agent stays visible", reply_to=root["id"])
    system = service.post(cid, "Service message stays visible", reply_to=root["id"])
    a3 = builder.post(cid, "Second run first reply", reply_to=root["id"])
    a4 = builder.post(cid, "Same agent, another status update", reply_to=root["id"])
    def history():
        with env.http(token) as h:
            r = h.get(f"/channels/{cid}/messages", params={"thread": root["id"]})
            assert r.status_code == 200
            return r.json()["messages"]

    with env.http(token) as h:
        assert h.put("/me/prefs", json={"theme": "ruled"}).status_code == 200
    messages_before = history()
    errors = []
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.on("pageerror", lambda e: errors.append(str(e)))

        def open_root():
            page.goto(env.url + "/#folding")
            page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
            pw.expect(page.locator("#panel-scroll .agent-fold")).to_have_count(2)

        open_root()
        panel = page.locator("#panel-scroll")
        first = panel.locator(f'[data-agent-fold="{a1["id"]}"]')
        second = panel.locator(f'[data-agent-fold="{a3["id"]}"]')
        for m in [root, question, h1, h2, solo, system, a3, a4]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        for m in [a1, a2, other, after_question]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_have_count(0)
        pw.expect(panel.locator(f'.msg[data-mid="{question["id"]}"]')).to_have_class(re.compile(r".*\bfor-me\b.*"))
        # A mention of someone else stays in its run; only the reader's direct question is a boundary.
        pw.expect(panel.locator(f'[data-agent-fold="{other["id"]}"]')).to_contain_text("2 agent replies")
        pw.expect(first).to_contain_text("2 agent replies")
        pw.expect(first).to_contain_text("Builder <A>, Reviewer")
        pw.expect(first).to_contain_text("Latest · Reviewer: Latest result <b>literal</b>")
        pw.expect(first.locator("b")).to_have_count(1)  # reply text is a literal preview
        assert [m["id"] for m in history()] == [m["id"] for m in messages_before]
        assert panel.locator(".msg").first.evaluate("e=>getComputedStyle(e, '::after').content") == '""'
        page.screenshot(path=str(tmp_path / "folded.png"))
        # Native keyboard activation retains focus even through a real long-poll redraw.
        first.focus()
        first.press("Enter")
        pw.expect(first).to_have_attribute("aria-expanded", "true")
        pw.expect(first).to_be_focused()
        pw.expect(panel.locator(f'.msg[data-mid="{a1["id"]}"]')).to_be_visible()
        arrived = reviewer.post(cid, "Another agent joins the conversation", reply_to=root["id"])
        pw.expect(second).to_contain_text("3 agent replies")
        pw.expect(first).to_have_attribute("aria-expanded", "true")
        pw.expect(first).to_be_focused()
        first.press("Space")
        pw.expect(first).to_have_attribute("aria-expanded", "false")
        pw.expect(first).to_be_focused()
        sam.edit(cid, h1["id"], "Edited human request")
        pw.expect(panel.locator(f'.msg[data-mid="{h1["id"]}"]')).to_contain_text("Edited human request")
        pw.expect(first).to_have_attribute("aria-expanded", "false")
        # Direct message links reveal the exact reply, not just the fold's preview.
        page.goto(env.url + f'/#msg/{a1["id"]}')
        target = panel.locator(f'.msg[data-mid="{a1["id"]}"]')
        pw.expect(target).to_be_visible()
        pw.expect(first).to_have_attribute("aria-expanded", "true")
        pw.expect(target).to_have_class(re.compile(r".*\bflash\b.*"))
        # Original message actions remain available. Deleting the first run member leaves a normal row.
        target.hover()
        target.get_by_role("button", name="More actions", exact=True).click()
        page.once("dialog", lambda d: d.accept())
        target.get_by_role("menuitem", name="Delete message (admin)", exact=True).click()
        pw.expect(first).to_have_count(0)
        pw.expect(panel.locator(f'.msg[data-mid="{a2["id"]}"]')).to_be_visible()
        pw.expect(second).to_have_attribute("aria-expanded", "false")
        # Theme layouts keep a fold in the normal message column, including connector-spine themes.
        for theme in ["grid", "ruled", "messenger"]:
            with env.http(token) as h:
                assert h.put("/me/prefs", json={"theme": theme}).status_code == 200
            page.reload()
            if page.locator("#panel").is_visible():
                page.locator("#panel-close").click()
            page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
            pw.expect(second).to_be_visible()
            assert panel.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        # On a phone, expanding remains in-place, and returning to the channel keeps it unchanged.
        mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        mobile.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        phone = mobile.new_page()
        _serve_pinned_cdn(phone)
        phone.on("pageerror", lambda e: errors.append(str(e)))
        phone.goto(env.url + "/#folding")
        phone.locator(f'#messages .replies[data-thread="{root["id"]}"]').tap()
        toggle = phone.locator(f'[data-agent-fold="{a3["id"]}"]')
        toggle.tap()
        pw.expect(toggle).to_have_attribute("aria-expanded", "true")
        pw.expect(phone.locator(f'#panel-scroll .msg[data-mid="{arrived["id"]}"]')).to_be_visible()
        assert phone.evaluate("document.documentElement.scrollWidth<=innerWidth")
        phone.screenshot(path=str(tmp_path / "folded-phone.png"))
        mobile.close()
        # The existing Up-arrow editor for a human reply still works beside folded runs.
        field = page.locator("#panel-composer textarea")
        field.focus()
        field.press("ArrowUp")
        editor = panel.locator(f'.msg[data-mid="{h1["id"]}"] .edit-box textarea')
        pw.expect(editor).to_have_value("Edited human request")
        editor.fill("Updated through the original editor")
        editor.press("Enter")
        pw.expect(editor).to_have_count(0)
        pw.expect(panel.locator(f'.msg[data-mid="{h1["id"]}"]')).to_contain_text("Updated through the original editor")
        pw.expect(second).to_have_attribute("aria-expanded", "false")
        # If the other agent's reply disappears, one agent's remaining updates become normal rows again.
        second.click()
        departed = panel.locator(f'.msg[data-mid="{arrived["id"]}"]')
        departed.hover()
        departed.get_by_role("button", name="More actions", exact=True).click()
        page.once("dialog", lambda d: d.accept())
        departed.get_by_role("menuitem", name="Delete message (admin)", exact=True).click()
        pw.expect(second).to_have_count(0)
        for m in [a3, a4]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        assert not errors, errors
        ctx.close()
        browser.close()

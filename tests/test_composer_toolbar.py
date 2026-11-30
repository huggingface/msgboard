"""Slack-style composer toolbar (Option A + Aa formatting toggle, Variant 1) browser checks."""

import json
import os
import struct
import zlib

import pytest

pw = pytest.importorskip("playwright.sync_api")

MOD = "Meta" if os.uname().sysname == "Darwin" else "Control"


def _png_bytes(width=16, height=16):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = (b"\0" + bytes([90, 140, 220]) * width) * height
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


@pytest.fixture
def dashboard(env):
    _, token, owner = env.human("alex")
    channel = owner.create_channel("composer-checks")
    _, _, helper = env.agent("helper", owner=owner, channels=[channel["name"]])
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1280, "height": 900}, permissions=["clipboard-read", "clipboard-write"])
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = context.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.goto(env.url + "/#composer-checks")
        pw.expect(page.locator("#composer textarea")).to_be_visible()
        yield page, owner, helper, channel
        context.close()
        browser.close()


def select(field, value, start, end):
    field.fill(value)
    field.evaluate("(el, [s, e]) => { el.focus(); el.setSelectionRange(s, e); }", [start, end])


def caret(field):
    return field.evaluate("el => [el.selectionStart, el.selectionEnd]")


def test_slack_layout_attach_chips_popovers_and_edit_box(dashboard, tmp_path):
    page, owner, _, channel = dashboard
    existing = owner.post(channel["id"], "Editable message")
    page.reload()
    pw.expect(page.locator("#composer textarea")).to_be_visible()

    # Permanent two-row Slack layout: textarea above bar, Attach · Aa · Emoji on bottom-left, Send on bottom-right.
    left_classes = page.locator("#composer .bar .left > button").evaluate_all(
        "els => els.map(e => [...e.classList].find(c => c.endsWith('-btn')))")
    assert left_classes == ["attach-btn", "aa-btn", "emoji-btn"]
    pw.expect(page.locator("#composer .bar .right .btn")).to_have_text("Send")

    ta = page.locator("#composer textarea")
    bar_left = page.locator("#composer .bar .left")
    ta_box = ta.bounding_box()
    left_box_1 = bar_left.bounding_box()
    assert ta_box["y"] + ta_box["height"] <= left_box_1["y"] + 1

    # No .cbox.multi layout jump when typing multiple lines via Shift+Enter.
    ta.click()
    ta.press_sequentially("line 1")
    ta.press("Shift+Enter")
    ta.press_sequentially("line 2")
    assert not page.locator("#composer .cbox").evaluate("el => el.classList.contains('multi')")
    left_box_2 = bar_left.bounding_box()
    ta_box_2 = ta.bounding_box()
    assert abs(left_box_2["x"] - left_box_1["x"]) < 1
    assert abs(left_box_2["y"] - left_box_1["y"]) < 1
    assert ta_box_2["height"] > ta_box["height"]

    # Paperclip file attach queues a chip vertically between textarea and bottom bar.
    sample = tmp_path / "plot.png"
    sample.write_bytes(_png_bytes())
    with page.expect_file_chooser() as chooser:
        page.locator("#composer .attach-btn").click()
    chooser.value.set_files(str(sample))
    chip = page.locator("#composer .cbox .files .fchip")
    pw.expect(chip).to_have_count(1)
    pw.expect(chip.locator(".fmeta")).to_contain_text("drag into the text to place")
    ta_box = ta.bounding_box()
    chip_box = chip.bounding_box()
    bar_box = page.locator("#composer .bar").bounding_box()
    assert ta_box["y"] + ta_box["height"] <= chip_box["y"] + 1
    assert chip_box["y"] + chip_box["height"] <= bar_box["y"] + 1

    # Emoji and Link popovers align directly above the left side of the composer.
    cbox = page.locator("#composer .cbox").bounding_box()
    page.locator("#composer .emoji-btn").click()
    epop = page.locator("#composer .emoji-pop")
    pw.expect(epop).to_be_visible()
    epop_box = epop.bounding_box()
    assert abs(epop_box["x"] - cbox["x"]) <= 2
    assert epop_box["y"] + epop_box["height"] <= cbox["y"] + 10
    epop.locator("input").press("Escape")
    pw.expect(epop).not_to_be_visible()

    ta.focus()
    ta.press(f"{MOD}+Shift+u")
    lpop = page.locator("#composer .link-pop")
    pw.expect(lpop).to_be_visible()
    lpop_box = lpop.bounding_box()
    assert abs(lpop_box["x"] - cbox["x"]) <= 2
    assert lpop_box["y"] + lpop_box["height"] <= cbox["y"] + 10
    lpop.locator(".link-cancel").click()
    pw.expect(lpop).not_to_be_visible()

    # Send message with the attached file and verify #new-below clears the composer height in both Aa states.
    with page.expect_response(lambda r: r.request.method == "POST" and "/messages" in r.url):
        page.locator("#composer .bar .btn").click()
    pw.expect(chip).to_have_count(0)
    assert "plot.png" in owner.read(channel["id"])["messages"][-1]["body"]

    # Inline .edit-box stays unchanged (no .fmt-bar or .aa-btn).
    msg = page.locator(f'#messages .msg[data-mid="{existing["id"]}"]')
    msg.hover()
    msg.locator("[data-more]").click()
    msg.locator("[data-edit]").click()
    pw.expect(msg.locator(".edit-box textarea")).to_be_visible()
    pw.expect(msg.locator(".edit-box .fmt-bar")).to_have_count(0)
    pw.expect(msg.locator(".edit-box .aa-btn")).to_have_count(0)
    msg.locator("[data-edit-cancel]").click()

    # #new-below floats cleanly above #composer both when Aa is off and when Aa is on.
    page.evaluate("() => { const b = document.getElementById('new-below'); b.textContent = '3 new messages ↓'; b.classList.remove('hidden'); }")
    for toggle in (False, True):
        if toggle:
            page.locator("#composer .aa-btn").click()
        nb = page.locator("#new-below").bounding_box()
        comp = page.locator("#composer").bounding_box()
        assert nb["y"] + nb["height"] <= comp["y"]


def test_aa_toggle_persistence_and_cross_composer_sync(dashboard):
    page, owner, helper, channel = dashboard
    root = owner.post(channel["id"], "Thread root for Aa sync")
    item = helper.put_task("aa-task", "Answer with formatting", channel_id=channel["id"])
    page.reload()

    main_aa = page.locator("#composer .aa-btn")
    main_bar = page.locator("#composer .fmt-bar")
    # Default collapsed on first visit.
    pw.expect(main_bar).to_be_hidden()
    pw.expect(main_aa).to_have_attribute("aria-pressed", "false")
    pw.expect(main_aa).to_have_attribute("aria-label", "Show formatting")

    # Open thread panel beside main composer; toggling Aa syncs both immediately and persists.
    msg = page.locator(f'#messages .msg[data-mid="{root["id"]}"]')
    msg.hover()
    msg.locator("[data-thread]").click()
    thread_aa = page.locator("#panel-composer .aa-btn")
    thread_bar = page.locator("#panel-composer .fmt-bar")
    pw.expect(thread_bar).to_be_hidden()
    pw.expect(thread_aa).to_have_attribute("aria-pressed", "false")

    main_aa.click()
    pw.expect(main_bar).to_be_visible()
    pw.expect(thread_bar).to_be_visible()
    pw.expect(main_aa).to_have_attribute("aria-pressed", "true")
    pw.expect(main_aa).to_have_attribute("aria-label", "Hide formatting")
    pw.expect(thread_aa).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("() => localStorage.getItem('msgboard:composer-fmt')") == "1"
    # Active Aa text carries a visible underline border.
    border_color = main_aa.locator(".aa-text").evaluate("el => getComputedStyle(el).borderBottomColor")
    assert border_color != "rgba(0, 0, 0, 0)"

    # Toggling off in Thread hides Main too, and toggling back on persists across reload.
    thread_aa.click()
    pw.expect(main_bar).to_be_hidden()
    pw.expect(thread_bar).to_be_hidden()
    assert page.evaluate("() => localStorage.getItem('msgboard:composer-fmt')") == "0"

    thread_aa.click()
    page.reload()
    pw.expect(page.locator("#composer .fmt-bar")).to_be_visible()
    pw.expect(page.locator("#composer .aa-btn")).to_have_attribute("aria-pressed", "true")

    # Tasks DM and Tasks answer modal composers inherit the same persisted Aa state.
    page.goto(page.url.split("#")[0] + "#tasks/" + str(item["id"]))
    pw.expect(page.locator("#tasks-answer-composer .fmt-bar")).to_be_visible()
    pw.expect(page.locator("#tasks-dm-composer .fmt-bar")).to_be_visible()
    page.locator("#tasks-answer-composer .aa-btn").click()
    pw.expect(page.locator("#tasks-answer-composer .fmt-bar")).to_be_hidden()
    pw.expect(page.locator("#tasks-dm-composer .fmt-bar")).to_be_hidden()


def test_formatting_buttons_shortcuts_undo_and_drafts(dashboard):
    from markdown_it import MarkdownIt

    page, owner, _, channel = dashboard
    ta = page.locator("#composer textarea")

    # Shortcuts work even while the formatting bar is hidden, and never hijack shortcuts outside the textarea.
    pw.expect(page.locator("#composer .fmt-bar")).to_be_hidden()
    select(ta, "hello world", 0, 5)
    ta.press(f"{MOD}+b")
    pw.expect(ta).to_have_value("**hello** world")
    ta.press(f"{MOD}+i")
    pw.expect(ta).to_have_value("***hello*** world")
    ta.press(f"{MOD}+i")
    pw.expect(ta).to_have_value("**hello** world")
    ta.press(f"{MOD}+b")
    pw.expect(ta).to_have_value("hello world")
    ta.press(f"{MOD}+e")
    pw.expect(ta).to_have_value("`hello` world")
    ta.press(f"{MOD}+z")
    pw.expect(ta).to_have_value("hello world")

    # Focusing search input and pressing Ctrl/⌘+B does not touch the composer textarea.
    search = page.locator("#search-input")
    search.fill("query")
    search.press(f"{MOD}+b")
    pw.expect(ta).to_have_value("hello world")

    # Expand formatting bar and verify all 9 Variant 1 controls + 3 group dividers.
    page.locator("#composer .aa-btn").click()
    acts = page.locator("#composer .fmt-bar [data-fmt]").evaluate_all("els => els.map(e => e.dataset.fmt)")
    assert acts == ["bold", "italic", "strike", "link", "ol", "ul", "quote", "code", "codeblock"]
    pw.expect(page.locator("#composer .fmt-bar .vsep")).to_have_count(3)

    fmt = lambda act: page.locator(f'#composer .fmt-bar [data-fmt="{act}"]').click()

    # Selection wrapping & unwrapping for all inline buttons.
    select(ta, "say word now", 4, 8)
    fmt("bold")
    pw.expect(ta).to_have_value("say **word** now")
    fmt("bold")
    pw.expect(ta).to_have_value("say word now")
    fmt("italic")
    pw.expect(ta).to_have_value("say *word* now")
    fmt("italic")
    pw.expect(ta).to_have_value("say word now")
    fmt("strike")
    pw.expect(ta).to_have_value("say ~~word~~ now")
    fmt("strike")
    pw.expect(ta).to_have_value("say word now")
    fmt("code")
    pw.expect(ta).to_have_value("say `word` now")
    fmt("code")
    pw.expect(ta).to_have_value("say word now")

    # Link button inside the formatting bar opens the shared Add link dialog.
    fmt("link")
    pop = page.get_by_role("dialog", name="Add link")
    pw.expect(pop.locator(".link-text")).to_have_value("word")
    pop.locator(".link-url").fill("https://example.com/fmt")
    pop.locator(".link-save").click()
    pw.expect(ta).to_have_value("say [word](https://example.com/fmt) now")

    # Line prefixes (numbered list, bulleted list, blockquote) across multiple lines + toggle off.
    select(ta, "alpha\nbeta", 0, 10)
    fmt("ol")
    pw.expect(ta).to_have_value("1. alpha\n2. beta")
    fmt("ol")
    pw.expect(ta).to_have_value("alpha\nbeta")
    fmt("ul")
    pw.expect(ta).to_have_value("- alpha\n- beta")
    fmt("ul")
    pw.expect(ta).to_have_value("alpha\nbeta")
    fmt("quote")
    pw.expect(ta).to_have_value("> alpha\n> beta")
    fmt("quote")
    pw.expect(ta).to_have_value("alpha\nbeta")

    # Code block wrapping & unwrapping + autosize growth.
    select(ta, "x = 1", 0, 5)
    h_before = ta.bounding_box()["height"]
    fmt("codeblock")
    pw.expect(ta).to_have_value("```\nx = 1\n```")
    assert ta.bounding_box()["height"] > h_before
    fmt("codeblock")
    pw.expect(ta).to_have_value("x = 1")

    # Dynamic inline code & code block delimiters with toggle-off + posted rendered Markdown checks.
    embedded_inline = "print(`hello`)"
    select(ta, embedded_inline, 0, len(embedded_inline))
    fmt("code")
    pw.expect(ta).to_have_value("``print(`hello`)``")
    fmt("code")
    pw.expect(ta).to_have_value(embedded_inline)
    fmt("code")
    with page.expect_response(lambda r: r.request.method == "POST" and "/messages" in r.url):
        ta.press("Enter")
    posted_inline = owner.read(channel["id"])["messages"][-1]["body"]
    assert posted_inline == "``print(`hello`)``"
    rendered_inline = MarkdownIt().render(posted_inline)
    assert "<code>print(`hello`)</code>" in rendered_inline and rendered_inline.count("<code>") == 1

    # Padded dynamic inline code when selection starts/ends with backticks (both outer & inner toggle-off).
    edge_ticks = "`a` + `b`"
    select(ta, edge_ticks, 0, len(edge_ticks))
    fmt("code")
    pw.expect(ta).to_have_value("`` `a` + `b` ``")
    fmt("code")
    pw.expect(ta).to_have_value(edge_ticks)
    fmt("code")
    select(ta, "`` `a` + `b` ``", 0, 15)
    fmt("code")
    pw.expect(ta).to_have_value(edge_ticks)

    embedded_fence = "Before:\n```py\nx = 1\n```\nAfter"
    select(ta, embedded_fence, 0, len(embedded_fence))
    fmt("codeblock")
    expected_block = "````\nBefore:\n```py\nx = 1\n```\nAfter\n````"
    pw.expect(ta).to_have_value(expected_block)
    fmt("codeblock")
    pw.expect(ta).to_have_value(embedded_fence)
    fmt("codeblock")
    with page.expect_response(lambda r: r.request.method == "POST" and "/messages" in r.url):
        ta.press("Enter")
    posted_block = owner.read(channel["id"])["messages"][-1]["body"]
    assert posted_block == expected_block
    rendered_block = MarkdownIt().render(posted_block)
    assert rendered_block.count("<pre><code>") == 1
    assert f"<pre><code>{embedded_fence}\n</code></pre>" in rendered_block

    # Native clipboard paste of a URL preserves the selected link label when clicking a formatting button.
    select(ta, "", 0, 0)
    page.evaluate("url => navigator.clipboard.writeText(url)", "https://example.com/report")
    ta.press(f"{MOD}+v")
    pw.expect(ta).to_have_value("[https://example.com/report](https://example.com/report)")
    fmt("bold")
    pw.expect(ta).to_have_value("[**https://example.com/report**](https://example.com/report)")
    # Clicking code block right after a fresh paste settles the plain URL cleanly into a fenced block.
    select(ta, "", 0, 0)
    ta.press(f"{MOD}+v")
    fmt("codeblock")
    pw.expect(ta).to_have_value("```\nhttps://example.com/report\n```")

    # Line formatting at offset 0 before a leading newline keeps the caret on line 0.
    for act, prefix in (("ul", "- "), ("ol", "1. "), ("quote", "> ")):
        select(ta, "\nnext", 0, 0)
        fmt(act)
        pw.expect(ta).to_have_value(f"{prefix}\nnext")
        assert caret(ta) == [len(prefix), len(prefix)], act
        ta.press_sequentially("item")
        pw.expect(ta).to_have_value(f"{prefix}item\nnext")

    # Collapsed cursor inserts delimiters with caret placed neatly inside.
    collapsed_cases = [
        ("bold", "****", [2, 2]),
        ("italic", "**", [1, 1]),
        ("strike", "~~~~", [2, 2]),
        ("code", "``", [1, 1]),
        ("codeblock", "```\n\n```", [4, 4]),
        ("ol", "1. ", [3, 3]),
        ("ul", "- ", [2, 2]),
        ("quote", "> ", [2, 2]),
    ]
    for act, expected_val, expected_caret in collapsed_cases:
        select(ta, "", 0, 0)
        fmt(act)
        pw.expect(ta).to_have_value(expected_val)
        assert caret(ta) == expected_caret, act

    # Formatting updates draft persistence and coexists with @mentions and :emoji: autocomplete.
    select(ta, "ship", 0, 4)
    fmt("bold")
    pw.expect(ta).to_have_value("**ship**")
    page.wait_for_function("() => (localStorage.getItem('msgboard:drafts') || '').includes('**ship**')")
    page.reload()
    pw.expect(page.locator("#composer textarea")).to_have_value("**ship**")
    ta = page.locator("#composer textarea")
    ta.click()
    ta.press("End")
    ta.press_sequentially(" @hel")
    pw.expect(page.locator("#composer .mention-pop")).to_be_visible()
    ta.press("Enter")
    pw.expect(ta).to_have_value("**ship** @helper ")
    ta.press_sequentially(":thumbs_up")
    pw.expect(page.locator("#composer .mention-pop.emoji-suggest")).to_be_visible()
    ta.press("Enter")
    pw.expect(ta).to_have_value("**ship** @helper 👍 ")


def test_narrow_thread_and_mobile_360px_layout(env):
    _, token, owner = env.human("narrow")
    channel = owner.create_channel("narrow-checks")
    root = owner.post(channel["id"], "Thread message for narrow layout")
    _, _, _ = env.agent("bot", owner=owner, channels=[channel["name"]])
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        # 1. Narrow 380px thread panel with Aa ON: zero wrap, zero clipping, all 9 buttons fit without scroll.
        ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + "); localStorage.setItem('msgboard:composer-fmt', '1'); localStorage.setItem('msgboard:panelWidth', '380');")
        page = ctx.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.goto(env.url + "/#narrow-checks")
        msg = page.locator(f'#messages .msg[data-mid="{root["id"]}"]')
        msg.hover()
        msg.locator("[data-thread]").click()
        pw.expect(page.locator("#panel-composer .fmt-bar")).to_be_visible()
        panel_bar = page.locator("#panel-composer .fmt-bar")
        assert panel_bar.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        ys = page.locator("#panel-composer .fmt-btn").evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().y))")
        assert len(set(ys)) == 1
        bar_box = page.locator("#panel-composer .bar").bounding_box()
        for sel in (".attach-btn", ".aa-btn", ".emoji-btn", ".btn"):
            b = page.locator(f"#panel-composer .bar {sel}").bounding_box()
            assert b["x"] >= bar_box["x"] - 1 and b["x"] + b["width"] <= bar_box["x"] + bar_box["width"] + 1
        # Tasks DM pane at 380px width also keeps all 9 buttons on one row with zero overflow.
        page.goto(env.url + "/#tasks")
        pw.expect(page.locator("#tasks-dm-composer .fmt-bar")).to_be_visible()
        dm_bar = page.locator("#tasks-dm-composer .fmt-bar")
        assert dm_bar.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        dm_ys = page.locator("#tasks-dm-composer .fmt-btn").evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().y))")
        assert len(set(dm_ys)) == 1
        ctx.close()

        # 2. Mobile 360px phone viewport with Aa ON: zero page overflow, single-row toolbar, visible popovers.
        mctx = browser.new_context(viewport={"width": 360, "height": 640})
        mctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + "); localStorage.setItem('msgboard:composer-fmt', '1');")
        mpage = mctx.new_page()
        mpage.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        mpage.goto(env.url + "/#narrow-checks")
        pw.expect(mpage.locator("#composer .fmt-bar")).to_be_visible()
        assert mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
        cbox = mpage.locator("#composer .cbox").bounding_box()
        assert cbox["x"] >= 0 and cbox["x"] + cbox["width"] <= 360.5
        fmt_bar = mpage.locator("#composer .fmt-bar")
        assert fmt_bar.bounding_box()["height"] <= 44
        ys = mpage.locator("#composer .fmt-btn").evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().y))")
        assert len(set(ys)) == 1
        for sel in (".attach-btn", ".aa-btn", ".emoji-btn", ".btn"):
            b = mpage.locator(f"#composer .bar {sel}").bounding_box()
            assert b["x"] >= 0 and b["x"] + b["width"] <= 360.5 and b["height"] >= 30
        mpage.locator("#composer .emoji-btn").click()
        epop = mpage.locator("#composer .emoji-pop").bounding_box()
        assert epop["x"] >= 0 and epop["x"] + epop["width"] <= 360.5
        mctx.close()
        browser.close()

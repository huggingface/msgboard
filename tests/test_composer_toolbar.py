"""The composer's buttons and the formatting bar behind Aa (browser tests)."""

import pytest

from .conftest import caret, open_browser, png, select_text

pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def dashboard(env):
    _, token, owner = env.human("alex")
    channel = owner.create_channel("composer-checks")
    _, _, helper = env.agent("helper", owner=owner, channels=[channel["name"]])
    with open_browser(env) as open_page:
        page = open_page(token, "/#composer-checks", permissions=["clipboard-read", "clipboard-write"])
        pw.expect(page.locator("#composer textarea")).to_be_visible()
        yield page, owner, helper, channel


def test_layout_attach_chips_popovers_and_edit_box(dashboard, tmp_path):
    page, owner, _, channel = dashboard
    existing = owner.post(channel["id"], "Editable message")
    page.reload()
    pw.expect(page.locator("#composer textarea")).to_be_visible()

    # The text sits above the buttons, on a row of its own.
    ta = page.locator("#composer textarea")
    bar_left = page.locator("#composer .bar .left")
    ta_box = ta.bounding_box()
    left_box_1 = bar_left.bounding_box()
    assert ta_box["y"] + ta_box["height"] <= left_box_1["y"] + 1

    # A second line makes the box taller and leaves the buttons where they are.
    ta.click()
    ta.press_sequentially("line 1")
    ta.press("Shift+Enter")
    ta.press_sequentially("line 2")
    left_box_2 = bar_left.bounding_box()
    ta_box_2 = ta.bounding_box()
    assert abs(left_box_2["x"] - left_box_1["x"]) < 1
    assert abs(left_box_2["y"] - left_box_1["y"]) < 1
    assert ta_box_2["height"] > ta_box["height"]

    # Paperclip file attach queues a chip vertically between textarea and bottom bar.
    sample = tmp_path / "plot.png"
    sample.write_bytes(png())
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

    # Emoji and Link popovers open above the composer.
    cbox = page.locator("#composer .cbox").bounding_box()
    page.locator("#composer .emoji-btn").click()
    epop = page.locator("#composer .emoji-pop")
    pw.expect(epop).to_be_visible()
    epop_box = epop.bounding_box()
    assert epop_box["y"] + epop_box["height"] <= cbox["y"] + 10
    epop.locator("input").press("Escape")
    pw.expect(epop).not_to_be_visible()

    ta.focus()
    ta.press("ControlOrMeta+Shift+u")
    lpop = page.locator("#composer .link-pop")
    pw.expect(lpop).to_be_visible()
    lpop_box = lpop.bounding_box()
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


def test_aa_toggle_is_remembered_per_composer(dashboard):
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

    # Open thread panel beside main composer; toggling Aa changes only its own box and persists.
    msg = page.locator(f'#messages .msg[data-mid="{root["id"]}"]')
    msg.hover()
    msg.locator("[data-thread]").click()
    thread_aa = page.locator("#panel-composer .aa-btn")
    thread_bar = page.locator("#panel-composer .fmt-bar")
    pw.expect(thread_bar).to_be_hidden()
    pw.expect(thread_aa).to_have_attribute("aria-pressed", "false")

    main_aa.click()
    pw.expect(main_bar).to_be_visible()
    pw.expect(thread_bar).to_be_hidden()
    pw.expect(main_aa).to_have_attribute("aria-pressed", "true")
    pw.expect(main_aa).to_have_attribute("aria-label", "Hide formatting")
    pw.expect(thread_aa).to_have_attribute("aria-pressed", "false")
    assert page.evaluate("() => localStorage.getItem('msgboard:composer-fmt')") == "1"
    # The thread's own toggle leaves Main alone, and each choice survives a reload.
    thread_aa.click()
    pw.expect(thread_bar).to_be_visible()
    main_aa.click()
    pw.expect(main_bar).to_be_hidden()
    pw.expect(thread_bar).to_be_visible()
    page.reload()
    pw.expect(main_bar).to_be_hidden()
    msg.hover()
    msg.locator("[data-thread]").click()
    pw.expect(thread_bar).to_be_visible()

    # Tasks DM and Tasks answer modal composers each have their own Aa state too.
    page.goto(page.url.split("#")[0] + "#tasks/" + str(item["id"]))
    pw.expect(page.locator("#tasks-answer-composer .fmt-bar")).to_be_hidden()
    page.locator("#tasks-answer-composer .aa-btn").click()
    pw.expect(page.locator("#tasks-answer-composer .fmt-bar")).to_be_visible()
    pw.expect(page.locator("#tasks-dm-composer .fmt-bar")).to_be_hidden()


def test_formatting_buttons_shortcuts_undo_and_drafts(dashboard):
    from markdown_it import MarkdownIt

    page, owner, _, channel = dashboard
    ta = page.locator("#composer textarea")

    # Shortcuts work even while the formatting bar is hidden, and never hijack shortcuts outside the textarea.
    pw.expect(page.locator("#composer .fmt-bar")).to_be_hidden()
    select_text(ta, "hello world", 0, 5)
    ta.press("ControlOrMeta+b")
    pw.expect(ta).to_have_value("**hello** world")
    ta.press("ControlOrMeta+i")
    pw.expect(ta).to_have_value("***hello*** world")
    ta.press("ControlOrMeta+i")
    pw.expect(ta).to_have_value("**hello** world")
    ta.press("ControlOrMeta+b")
    pw.expect(ta).to_have_value("hello world")
    ta.press("ControlOrMeta+e")
    pw.expect(ta).to_have_value("`hello` world")
    ta.press("ControlOrMeta+z")
    pw.expect(ta).to_have_value("hello world")

    # Focusing search input and pressing Ctrl/⌘+B does not touch the composer textarea.
    search = page.locator("#search-input")
    search.fill("query")
    search.press("ControlOrMeta+b")
    pw.expect(ta).to_have_value("hello world")

    page.locator("#composer .aa-btn").click()
    fmt = lambda act: page.locator(f'#composer .fmt-bar [data-fmt="{act}"]').click()

    # Selection wrapping & unwrapping for all inline buttons.
    select_text(ta, "say word now", 4, 8)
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
    select_text(ta, "alpha\nbeta", 0, 10)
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
    select_text(ta, "x = 1", 0, 5)
    h_before = ta.bounding_box()["height"]
    fmt("codeblock")
    pw.expect(ta).to_have_value("```\nx = 1\n```")
    assert ta.bounding_box()["height"] > h_before
    fmt("codeblock")
    pw.expect(ta).to_have_value("x = 1")

    # Dynamic inline code & code block delimiters with toggle-off + posted rendered Markdown checks.
    embedded_inline = "print(`hello`)"
    select_text(ta, embedded_inline, 0, len(embedded_inline))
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
    select_text(ta, edge_ticks, 0, len(edge_ticks))
    fmt("code")
    pw.expect(ta).to_have_value("`` `a` + `b` ``")
    fmt("code")
    pw.expect(ta).to_have_value(edge_ticks)
    fmt("code")
    select_text(ta, "`` `a` + `b` ``", 0, 15)
    fmt("code")
    pw.expect(ta).to_have_value(edge_ticks)

    embedded_fence = "Before:\n```py\nx = 1\n```\nAfter"
    select_text(ta, embedded_fence, 0, len(embedded_fence))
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

    # Formatting buttons wrap a selected URL cleanly.
    url = "https://example.com/report"
    select_text(ta, url, 0, len(url))
    fmt("bold")
    pw.expect(ta).to_have_value(f"**{url}**")
    fmt("bold")
    pw.expect(ta).to_have_value(url)
    fmt("codeblock")
    pw.expect(ta).to_have_value(f"```\n{url}\n```")

    # Line formatting at offset 0 before a leading newline keeps the caret on line 0.
    for act, prefix in (("ul", "- "), ("ol", "1. "), ("quote", "> ")):
        select_text(ta, "\nnext", 0, 0)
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
        select_text(ta, "", 0, 0)
        fmt(act)
        pw.expect(ta).to_have_value(expected_val)
        assert caret(ta) == expected_caret, act

    # Formatting updates draft persistence and coexists with @mentions and :emoji: autocomplete.
    select_text(ta, "ship", 0, 4)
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
    with open_browser(env) as open_page:
        # 1. Narrow 380px thread panel with Aa ON: zero wrap, zero clipping, every button fits without scroll.
        page = open_page(token, "/#narrow-checks", size=(1280, 800), storage={
            "msgboard:composer-fmt:panel-composer": "1", "msgboard:composer-fmt:tasks-dm-composer": "1",
            "msgboard:panelWidth": "380"})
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
        # Tasks DM pane at 380px width also keeps every button on one row with zero overflow.
        page.goto(env.url + "/#tasks")
        pw.expect(page.locator("#tasks-dm-composer .fmt-bar")).to_be_visible()
        dm_bar = page.locator("#tasks-dm-composer .fmt-bar")
        assert dm_bar.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        dm_ys = page.locator("#tasks-dm-composer .fmt-btn").evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().y))")
        assert len(set(dm_ys)) == 1

        # 2. Mobile 360px phone viewport with Aa ON: zero page overflow, single-row toolbar, visible popovers.
        mpage = open_page(token, "/#narrow-checks", size=(360, 640), storage={"msgboard:composer-fmt": "1"})
        pw.expect(mpage.locator("#composer .fmt-bar")).to_be_visible()
        assert mpage.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
        cbox = mpage.locator("#composer .cbox").bounding_box()
        assert cbox["x"] >= 0 and cbox["x"] + cbox["width"] <= 360.5
        ys = mpage.locator("#composer .fmt-btn").evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().y))")
        assert len(set(ys)) == 1
        for sel in (".attach-btn", ".aa-btn", ".emoji-btn", ".btn"):
            b = mpage.locator(f"#composer .bar {sel}").bounding_box()
            assert b["x"] >= 0 and b["x"] + b["width"] <= 360.5 and b["height"] >= 30
        mpage.locator("#composer .emoji-btn").click()
        epop = mpage.locator("#composer .emoji-pop").bounding_box()
        assert epop["x"] >= 0 and epop["x"] + epop["width"] <= 360.5

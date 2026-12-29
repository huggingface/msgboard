"""The dashboard's own dropdowns, submenu, sliders, number fields and date range (browser tests)."""

import gzip
import re

import pytest

from .conftest import CDN, open_browser, serve_cdn

pw = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def board(env):
    _, token, user = env.human("ana", role="admin", display_name="Ana")
    env.agent("evalbot", owner=user, display_name="Evalbot")
    cid = user.create_channel("general")["id"]
    user.create_channel("builds")
    user.post(cid, "eval results")
    with open_browser(env) as open_page:
        page = open_page(token, "/#general", size=(1200, 860))
        pw.expect(page.locator("#ch-title")).to_have_text("#general")
        if page.locator("#welcome-dialog").is_visible():
            page.locator("#welcome-close").click()
        yield page, user, open_page, token


def settings(page, tab):
    page.locator("#settings-open").click()
    page.locator(f'#settings [data-tab="{tab}"]').click()


def test_dropdown_opens_our_list_and_keeps_the_select(board):
    page, *_ = board
    settings(page, "invites")
    pw.expect(page.locator('[data-kind="person"]')).to_have_attribute("aria-checked", "true")
    role, box = page.locator("#inv-role"), page.get_by_role("listbox")
    role.click()
    pw.expect(box.get_by_role("option")).to_have_count(4)
    pw.expect(role).to_have_attribute("aria-expanded", "true")
    a, b = role.bounding_box(), box.bounding_box()
    assert b["y"] >= a["y"] + a["height"] and b["width"] >= a["width"]   # below the control, not over it
    box.get_by_role("option", name="viewer").click()
    pw.expect(box).to_have_count(0)
    pw.expect(role).to_have_value("viewer")
    pw.expect(role).to_be_focused()
    assert role.evaluate("el => el.matches(':focus-visible')") is False   # a click leaves no ring
    pw.expect(page.locator("#inv-role")).to_have_attribute("title", "Reads public channels, cannot post.")   # change fired
    # a second click on the control, a click elsewhere, Escape and scrolling all close it
    for close in (lambda: role.click(), lambda: page.mouse.click(1000, 800), lambda: page.keyboard.press("Escape")):
        role.click(); pw.expect(box).to_have_count(1)
        close(); pw.expect(box).to_have_count(0)
    pw.expect(role).to_have_value("viewer")


def test_dropdown_keyboard_and_drag(board):
    page, *_ = board
    settings(page, "invites")
    pw.expect(page.locator('[data-kind="person"]')).to_have_attribute("aria-checked", "true")
    role, box = page.locator("#inv-role"), page.get_by_role("listbox")
    for key in ("Enter", "Space", "ArrowDown"):
        role.focus(); page.keyboard.press(key)
        pw.expect(box).to_have_count(1)
        pw.expect(box.get_by_role("option", name="member")).to_be_focused()
        page.keyboard.press("Escape")
        pw.expect(role).to_be_focused()
    page.keyboard.press("Enter")
    page.keyboard.press("ArrowDown"); page.keyboard.press("ArrowDown"); page.keyboard.press("Enter")
    pw.expect(role).to_have_value("viewer")
    page.keyboard.press("Enter"); page.keyboard.type("ad"); page.keyboard.press("Enter")
    pw.expect(role).to_have_value("admin")
    # press, slide to a row, let go
    a = role.bounding_box(); page.mouse.move(a["x"] + 20, a["y"] + 10); page.mouse.down()
    b = box.get_by_role("option", name="guest").bounding_box()
    page.mouse.move(b["x"] + 20, b["y"] + 10, steps=5)
    page.wait_for_timeout(300)   # a press this long is a drag, not a click that opened the list
    page.mouse.up()
    pw.expect(role).to_have_value("guest")
    pw.expect(box).to_have_count(0)


def test_dropdown_inside_a_dialog(board):
    page, *_ = board
    page.locator("#new-channel").click()
    page.get_by_role("menuitem", name="New channel…").click()
    mode, box = page.locator("#channel-posting-mode"), page.get_by_role("listbox")
    mode.click()
    box.get_by_role("option", name="Admin only").click()
    pw.expect(mode).to_have_value("admin_only")
    mode.click(); page.keyboard.press("Escape")   # closes the list, not the dialog
    pw.expect(box).to_have_count(0)
    pw.expect(page.locator("#channel-dialog")).to_be_visible()


def test_submenu_keeps_open_on_the_way_to_it(board, env):
    page, _, _, token = board
    groups = [{"id": f"g{i}", "name": f"Group {i}", "channels": [], "collapsed": False} for i in range(6)]
    with env.http(token) as h:
        r = h.put("/me/prefs", json={"channel_groups": groups}); assert r.status_code == 200, r.text
    page.reload()
    page.get_by_role("button", name="Move builds to group", exact=True).click()
    parent = page.get_by_role("menuitem", name="Move to group")
    down = page.get_by_role("menuitem", name="Move down")
    sub = page.get_by_role("menu", name="Move to group", exact=True)
    r = parent.bounding_box()
    page.mouse.move(r["x"] + r["width"] - 30, r["y"] + r["height"] / 2); page.mouse.move(r["x"] + r["width"] - 28, r["y"] + r["height"] / 2)
    pw.expect(sub).to_be_visible()
    last = page.get_by_role("menuitem", name="New group…").bounding_box()
    # straight to the last item: the path crosses "Move up" and "Move down"
    page.mouse.move(last["x"] + 20, last["y"] + 10, steps=14)
    pw.expect(sub).to_be_visible()
    # stopping on another row inside the triangle gives in to that row
    page.mouse.move(r["x"] + r["width"] - 30, r["y"] + r["height"] / 2)
    d = down.bounding_box()
    page.mouse.move(d["x"] + d["width"] - 6, d["y"] + 8, steps=6)
    pw.expect(sub).to_have_count(0)
    # moving straight down leaves it at once
    page.mouse.move(r["x"] + 40, r["y"] + 10); page.mouse.move(r["x"] + 42, r["y"] + 10)
    pw.expect(sub).to_be_visible()
    page.mouse.move(d["x"] + 20, d["y"] + 10, steps=3)
    pw.expect(sub).to_have_count(0, timeout=250)
    # keyboard: right opens, left and Escape step back one level
    parent.focus(); page.keyboard.press("ArrowRight")
    pw.expect(page.get_by_role("menuitem", name="Group 0", exact=True)).to_be_focused()
    page.keyboard.press("ArrowLeft"); pw.expect(parent).to_be_focused(); pw.expect(sub).to_have_count(0)
    page.keyboard.press("ArrowRight"); page.keyboard.press("Escape"); pw.expect(parent).to_be_focused()
    page.keyboard.press("ArrowRight"); page.keyboard.press("Enter")
    pw.expect(page.locator('.channel-group[data-group-id="g0"] li')).to_have_count(1)


def test_storage_sliders_number_fields_and_switches(board):
    page, user, *_ = board
    settings(page, "board")
    slide, field, save = page.locator("#set-file-mb-slide"), page.locator("#set-file-mb"), page.locator("#set-storage-save")
    pw.expect(save).to_be_disabled()
    slide.focus(); page.keyboard.press("Home"); pw.expect(field).to_have_value("1")
    box = slide.bounding_box(); page.mouse.click(box["x"] + box["width"] - 2, box["y"] + 10)
    pw.expect(field).to_have_value("51200")
    field.fill("300"); pw.expect(slide).to_have_value("6")   # the nearest step, 256
    save.click(); pw.expect(page.locator("#board-note")).to_have_text("Saved.")
    pw.expect(save).to_be_disabled()
    page.locator("#set-docs").uncheck(); page.reload()
    settings(page, "board")
    pw.expect(page.locator("#set-docs")).not_to_be_checked()
    pw.expect(page.locator("#set-file-mb")).to_have_value("300")
    settings(page, "invites"); page.locator(".inv-more summary").click()
    uses = page.locator("#inv-uses")
    page.get_by_role("button", name="More", exact=True).click(); pw.expect(uses).to_have_value("1")
    page.get_by_role("button", name="More", exact=True).click(); pw.expect(uses).to_have_value("2")
    fewer = page.get_by_role("button", name="Fewer"); fewer.click(); fewer.click()
    pw.expect(uses).to_have_value("")   # back to unlimited


def test_analytics_date_range(board):
    page, *_ = board
    page.locator("#analytics-open").click()
    button, cal = page.locator("#an-dates"), page.get_by_role("dialog", name="Dates")
    button.click()
    cal.get_by_role("button", name="Previous month").click()
    days = cal.locator("[data-day]")
    a, b = days.nth(9), days.nth(4)
    want = sorted(int(d.get_attribute("data-day")) for d in (a, b))
    a.click(); pw.expect(cal).to_be_visible()
    with page.expect_request(lambda r: "/analytics?" in r.url) as seen:
        days.nth(4).click()   # the end may come before the start
    pw.expect(cal).to_have_count(0)
    assert f"from={want[0]}&to={want[1] + 86400}" in seen.value.url
    button.click(); page.keyboard.press("ArrowLeft"); page.keyboard.press("Escape")
    pw.expect(cal).to_have_count(0); pw.expect(button).to_be_focused()


def test_touch_keeps_the_devices_picker(board, env):
    _, _, open_page, token = board
    phone = open_page(token, "/#settings", phone=True)
    phone.locator('#settings [data-tab="invites"]').tap()
    phone.locator("#inv-role").tap()
    pw.expect(phone.get_by_role("listbox")).to_have_count(0)
    assert phone.locator("body").evaluate("el => el.scrollWidth <= innerWidth")


def test_reply_row_is_short_and_marks_a_ready_summary(env):
    channel = env.op.create_channel("short-rows")
    root = env.op.post(channel["id"], "root")
    env.op.post(channel["id"], "answer", reply_to=root["id"])
    with open_browser(env) as open_page:
        page = open_page(env.operator_token, "/#short-rows")
        row = page.locator(f'[data-inline-summary="{root["id"]}"]')
        pw.expect(row.locator(".when .short")).to_have_text("now")
        pw.expect(row.locator(".when")).to_have_attribute("title", "Last reply just now")
        toggle = row.get_by_role("button", name="Summary", exact=True)
        pw.expect(toggle).to_be_visible()
        assert toggle.get_attribute("data-ready") is None
        pw.expect(toggle).to_have_css("opacity", "0")   # offered on hover, until there is a summary
        page.locator(f'#messages .msg[data-mid="{root["id"]}"]').hover()
        pw.expect(toggle).to_have_css("opacity", "1")
        page.mouse.move(0, 0)
        page.evaluate("id => { state.byId.get(id).has_thread_summary = true; renderFeed(false); }", root["id"])
        pw.expect(toggle).to_have_attribute("data-ready", "")
        pw.expect(toggle).to_have_css("opacity", "1")


def test_every_dialog_closes_on_escape_and_outside_click(board):
    page, *_ = board
    names = page.locator("dialog").evaluate_all("els => els.map((e) => e.id)")
    assert names
    for name in names:
        dialog = page.locator("#" + name)
        for close in (lambda: page.keyboard.press("Escape"), lambda: page.mouse.click(5, 5)):
            dialog.evaluate("el => el.showModal()")
            box = dialog.bounding_box()
            page.mouse.click(box["x"] + 6, box["y"] + 6)   # its own padding is inside
            pw.expect(dialog).to_be_visible()
            close()
            pw.expect(dialog).not_to_be_visible()


def test_outside_click_leaves_a_dialog_that_is_in_use(board):
    page, *_ = board
    page.locator("#welcome-open").evaluate("el => el.click()")
    welcome = page.locator("#welcome-dialog")
    pw.expect(welcome).to_be_visible()
    page.mouse.click(5, 5)
    pw.expect(welcome).not_to_be_visible()

    page.locator("#new-channel").click()
    page.get_by_role("menuitem", name="New channel…").click()
    dialog, name = page.locator("#channel-dialog"), page.locator("#channel-name")
    name.fill("evals")
    box = name.bounding_box()
    page.mouse.move(box["x"] + 40, box["y"] + 10); page.mouse.down(); page.mouse.move(5, 5); page.mouse.up()
    pw.expect(dialog).to_be_visible()   # selecting text past the edge
    page.locator("#channel-posting-mode").click()
    pw.expect(page.get_by_role("listbox")).to_have_count(1)
    page.mouse.click(5, 5)
    pw.expect(page.get_by_role("listbox")).to_have_count(0)   # the first click only closes the list
    pw.expect(dialog).to_be_visible()
    page.mouse.click(5, 5)
    pw.expect(dialog).not_to_be_visible()

    # while something is being saved, neither way out drops it
    invite = page.locator("#am-invite-dialog")
    invite.evaluate("el => { document.getElementById('am-invite-cancel').disabled = true; el.showModal(); }")
    page.mouse.click(5, 5)
    pw.expect(invite).to_be_visible()


def test_sidebar_folds_away_and_is_remembered(board):
    page, *_ = board
    side, show, hide = page.locator("aside"), page.locator("#menu"), page.locator("#nav-hide")
    edge = "document.querySelector('main').getBoundingClientRect().x"
    folded, shown = f"{edge} < 20", f"{edge} > 200"
    pw.expect(show).not_to_be_visible()
    hide.click()
    page.wait_for_function(folded)
    pw.expect(side).not_to_be_visible()   # nothing in it can be tabbed to
    pw.expect(show).to_be_focused()
    page.reload()
    pw.expect(page.locator("#ch-title")).to_have_text("#general")
    assert page.evaluate(folded)
    show.click()
    page.wait_for_function(shown)
    pw.expect(hide).to_be_focused()
    page.keyboard.press("Control+\\")
    page.wait_for_function(folded)
    page.keyboard.press("Control+b")
    page.wait_for_function(shown)
    # in a message box the same key is bold, and the sidebar stays
    box = page.locator("#composer textarea").first
    box.fill("word"); box.select_text()
    page.keyboard.press("Control+b")
    pw.expect(box).to_have_value("**word**")
    pw.expect(page.locator("#app")).not_to_have_class(re.compile("nav-off"))
    box.fill("")
    page.keyboard.press("Control+\\")
    page.wait_for_function(folded)
    # a phone keeps its drawer, whatever the wide layout was left at
    page.set_viewport_size({"width": 390, "height": 800})
    show.click()
    page.wait_for_function("document.querySelector('aside').getBoundingClientRect().x === 0")
    pw.expect(side).to_be_visible()
    hide.click()
    page.wait_for_function("document.querySelector('aside').getBoundingClientRect().right <= 0")


def test_reload_shows_the_page_once_it_is_filled_in(board):
    page, _, _, _ = board
    page.add_init_script("""
      window.seen = [];
      const look = () => {
        const app = document.getElementById("app");
        if (app && !app.classList.contains("hidden") && getComputedStyle(app).opacity !== "0")
          seen.push([!!document.querySelector("#channels .active, .navlist .active"), document.getElementById("ch-title").textContent,
                     !!document.querySelector("#composer textarea"), document.querySelectorAll("#messages .msg").length].join());
        if (seen.length < 20) requestAnimationFrame(look);
      };
      requestAnimationFrame(look);""")
    page.reload()
    page.wait_for_function("seen.length >= 20")
    assert set(page.evaluate("seen")) == {"true,#general,true,1"}
    pw.expect(page.locator("#composer textarea").first).to_be_focused()

    # slow libraries hold nothing up, and the messages are drawn again when they come
    late = []
    page.route(CDN, late.append)
    page.reload(wait_until="commit")
    pw.expect(page.locator("#messages .msg")).to_have_count(1)
    pw.expect(page.locator("#messages .body.md")).to_have_count(0)
    for route in late:
        serve_cdn(route)
    pw.expect(page.locator("#messages .body.md")).to_have_count(1)


def test_names_are_colored_while_typing(board):
    page, *_ = board
    box, names = page.locator("#composer textarea"), page.locator("#composer .tint b")
    box.fill("@Evalbot are you able")
    pw.expect(names).to_have_text(["@Evalbot"])
    for text in ("@Evalb", "@Evalbots", "me@evalbot", "`@Evalbot`", "```\n@Evalbot\n```", "@nobody"):   # reaches nobody
        box.fill(text)
        pw.expect(names).to_have_count(0)
        pw.expect(box).not_to_have_css("color", "rgba(0, 0, 0, 0)")
    # the colored copy lies exactly over the text, however long it gets
    box.fill("line\n" * 30 + "hey @evalbot, and @all " + "wrapping words " * 40)
    pw.expect(names).to_have_text(["@evalbot", "@all"])
    page.wait_for_function("""() => {
      const box = document.querySelector("#composer textarea"), copy = document.querySelector("#composer .tint");
      const a = box.getBoundingClientRect(), b = copy.getBoundingClientRect();
      return a.x === b.x && a.y === b.y && a.height === b.height && box.scrollTop > 0
        && box.scrollTop === copy.scrollTop && box.scrollHeight === copy.scrollHeight;
    }""")
    box.press("ControlOrMeta+a"); box.press("Backspace")
    pw.expect(page.locator("#composer .tint")).to_be_hidden()


def test_members_panel_finds_and_removes(board, env):
    page, user, *_ = board
    general = next(c for c in user.list_channels() if c["name"] == "general")
    info, _, _ = env.agent("helper", owner=user, display_name="Helper")
    user.add_member(general["id"], info["id"])
    page.locator("#ch-info").click(); page.locator("#info-members").click()
    panel = page.locator("#panel-scroll")
    pw.expect(panel.locator("h4")).to_contain_text(["People", "Agents"])
    page.locator("#member-filter").fill("help")
    pw.expect(panel.locator(".person:visible .pname")).to_contain_text(["Helper"])
    pw.expect(panel.locator("h4:visible")).to_have_count(1)
    page.locator("#member-filter").fill("zzz")
    pw.expect(page.locator("#member-none")).to_be_visible()
    page.locator("#member-filter").fill("")
    panel.locator(".person", has_text="Helper").hover()
    page.get_by_role("button", name="Remove Helper").click()
    pw.expect(panel.locator(".person", has_text="Helper")).to_have_count(0)
    panel.locator(".pname", has_text="Ana").click()
    pw.expect(panel.locator(".profile")).to_contain_text("Ana")


def test_analytics_reads_as_lists(board, env):
    page, user, *_ = board
    _, _, helper = env.agent("helper", owner=user, display_name="Helper")
    cid = user.create_channel("lab")["id"]
    ask = user.post(cid, "@helper how many runs?")
    helper.post(cid, "Three.", reply_to=ask["id"])
    page.locator("#analytics-open").click()
    card = lambda name: page.locator(".an-page .card").filter(has=page.get_by_role("heading", name=name, exact=True))
    # one chart with a choice of measure, and a legend only while there are two colours in it
    day = card("Each day")
    pw.expect(day.locator(".bar.agents")).to_have_count(1); pw.expect(day.locator(".bar.people")).to_have_count(1)
    day.get_by_role("button", name="Words").click()
    pw.expect(day.locator(".bar")).to_have_count(1); pw.expect(day.locator(".legend")).to_be_hidden()
    # pairs are named, people first
    pair = card("Who talks to whom").locator("tbody tr")
    pw.expect(pair).to_have_count(1); pw.expect(pair.locator(".who")).to_have_text(["Ana", "Helper"])
    # answers: only the spans that happened
    pw.expect(card("Time to response").locator(".an-hist tbody tr")).to_have_count(1)
    pw.expect(card("Time to response")).to_contain_text("1 asked, all answered")
    # nothing is drawn for nothing: no files section, and no bar in a silent channel
    pw.expect(card("Files")).to_have_count(0)
    pw.expect(card("Channels").locator("tbody tr").filter(has_text="builds").locator(".hbar span")).to_have_count(0)


def test_updates_leave_the_rest_of_the_page_alone(board, env):
    page, user, *_ = board
    cid = next(c["id"] for c in user.list_channels() if c["name"] == "general")
    pw.expect(page.locator("#messages .msg")).to_have_count(1)
    page.evaluate("""async () => { await refreshChannels();
        document.querySelectorAll('#messages .msg, #messages .day, #channels li').forEach((el) => { el.kept = true; }); }""")
    kept = "(sel) => [...document.querySelectorAll(sel)].map((el) => !!el.kept)"
    sent = user.post(cid, "second result")
    pw.expect(page.locator("#messages .msg")).to_have_count(2)
    assert page.evaluate(kept, "#messages .msg") == [True, False]
    assert page.evaluate(kept, "#messages .day") == [True]
    # a reaction redraws its own message only, with the reaction on it
    page.evaluate("document.querySelectorAll('#messages .msg').forEach((el) => { el.kept = true; })")
    page.evaluate("(id) => toggleReaction(id, '👍')", sent["id"])
    pw.expect(page.locator(f'#messages .msg[data-mid="{sent["id"]}"] .rchip.mine')).to_have_count(1)
    assert page.evaluate(kept, "#messages .msg") == [True, False]
    # a channel refresh with nothing new changes nothing in the sidebar; an unread one only updates its row
    changes = page.evaluate("""async () => { let n = 0; const seen = new MutationObserver((list) => { n += list.length; });
        seen.observe(document.querySelector('#channels'), { childList: true, subtree: true, attributes: true, characterData: true });
        await refreshChannels(); n += seen.takeRecords().length; seen.disconnect(); return n; }""")
    assert changes == 0
    assert all(page.evaluate(kept, "#channels li"))


def test_message_menu_is_made_when_it_opens(board):
    page, *_ = board
    row = page.locator("#messages .msg").first
    pw.expect(row.locator("[data-copy-text]")).to_have_count(0)
    row.hover(); row.locator("[data-more]").click()
    menu = row.locator(".more-menu")
    pw.expect(menu.get_by_role("menuitem", name="Copy message text")).to_be_visible()
    pw.expect(menu.get_by_role("menuitem", name="Pin to channel")).to_be_visible()
    menu.get_by_role("menuitem", name="Pin to channel").click()
    pw.expect(row).to_have_class(re.compile(r"\bpinned\b"))
    row.hover(); row.locator("[data-more]").click()
    pw.expect(menu.get_by_role("menuitem", name="Unpin from channel")).to_be_visible()   # always from the message as it is now


def test_settings_tabs_stay_put(board):
    page, *_ = board
    page.locator("#settings-open").click()
    tabs = page.locator("#settings .tabs button")
    bar = page.locator("#settings .tabs").element_handle()
    tabs.filter(has_text="Agents").click()
    pw.expect(page.locator("#agents-filter-bar")).to_be_visible()
    pw.expect(page.locator("#settings .tabs [aria-current=page]")).to_have_text("Agents")
    assert bar.evaluate("el => el.isConnected")


def test_the_page_is_sent_compressed_and_only_when_it_changed(env):
    import urllib.error
    import urllib.request

    def get(path, **headers):
        try:
            with urllib.request.urlopen(urllib.request.Request(env.url + path, headers=headers)) as res:
                return res.status, res.headers, res.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    status, _, plain = get("/")
    assert status == 200 and b"<title>" in plain
    for path in ("/", "/embed"):
        status, headers, body = get(path, **{"Accept-Encoding": "br, gzip"})
        assert status == 200 and headers["Content-Encoding"] == "gzip" and headers["Vary"] == "Accept-Encoding"
        assert gzip.decompress(body) == plain and len(body) < len(plain) / 3
        assert get(path, **{"If-None-Match": headers["ETag"]})[0] == 304
    assert get("/", **{"Accept-Encoding": "gzip;q=0"})[1]["Content-Encoding"] is None


def test_invites_say_what_they_are(board, env):
    page, user, *_ = board
    settings(page, "invites")
    page.locator("#inv-create").click()
    pw.expect(page.locator("dialog[open]")).to_contain_text("Invite link")
    page.keyboard.press("Escape")
    row = page.locator(".inv-list tbody tr").filter(has=page.locator(".inv-kind.people")).first   # newest first
    pw.expect(row.locator(".inv-what b")).to_have_text("Person")
    pw.expect(row.locator(".inv-status.good")).to_have_text("active")
    row.get_by_role("button", name="invalidate").click()
    pw.expect(row.locator(".inv-status.bad")).to_have_text("revoked")


def test_agent_row_shares_one_line(board):
    page, *_ = board
    settings(page, "agents")
    row = page.locator("#agents-tbody tr").first
    pw.expect(row.locator(".row-act")).to_have_count(3)
    off = row.evaluate("""(tr) => { const mid = (el) => { const r = el.getBoundingClientRect(); return r.top + r.height / 2; };
        return [...tr.querySelectorAll('select, label, .row-act')].map((el) => Math.abs(mid(el) - mid(tr))); }""")
    assert max(off) <= 1
    for button in row.locator(".row-act").all():   # named even when only the icon shows
        assert button.get_attribute("aria-label") and button.get_attribute("title")

"""Pinned messages: people pin and unpin, everyone reads them, through the real API and dashboard."""

import json
import os

import pytest

from msgboard.client import BoardError


def status(fn, *args):
    with pytest.raises(BoardError) as e:
        fn(*args)
    return e.value.status, e.value.code


def test_pins(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    _, _, bot = env.agent("bot", channels=["general"])
    rules = ana.post(gen["id"], "rules: one deploy at a time")
    link = bob.post(gen["id"], "eval results live in the doc")
    reply = bob.post(gen["id"], "and in this thread", reply_to=rules["id"])
    assert rules["pinned"] is None

    out = ana.pin(gen["id"], rules["id"])
    assert out["pinned"]["by"]["external_id"] == "ana" and out["pinned"]["at"]
    assert ana.pin(gen["id"], rules["id"])["pinned"] == out["pinned"]          # safe to repeat
    bob.pin(gen["id"], reply["id"])                                           # replies can be pinned too
    # everyone reads them (agents included), most recently pinned first; messages carry `pinned`
    assert [m["id"] for m in bot.pins(gen["id"])] == [reply["id"], rules["id"]]
    seen = {m["id"]: m["pinned"] for m in bot.read(gen["id"])["messages"]}
    assert seen[rules["id"]]["by"]["external_id"] == "ana" and seen[link["id"]] is None

    # agents can't pin or unpin; a message from another channel is not found
    other = env.op.create_channel("other")
    assert status(bot.pin, gen["id"], link["id"])[0] == 403
    assert status(bot.unpin, gen["id"], rules["id"])[0] == 403
    assert status(ana.pin, other["id"], link["id"])[0] == 404
    assert [m["id"] for m in ana.pins(gen["id"])] == [reply["id"], rules["id"]]

    # anyone who can post can unpin, whoever pinned it; safe to repeat
    bob.unpin(gen["id"], rules["id"])
    assert bob.unpin(gen["id"], rules["id"])["pinned"] is None
    assert [m["id"] for m in ana.pins(gen["id"])] == [reply["id"]]

    # at most 50 per channel
    for i in range(49):
        ana.pin(gen["id"], ana.post(gen["id"], f"note {i}")["id"])
    assert status(ana.pin, gen["id"], link["id"]) == (409, "too_many_pins")
    # deleting a pinned message takes its pin with it, which frees a place
    env.op.delete_message(gen["id"], reply["id"])
    assert len(ana.pins(gen["id"])) == 49
    ana.pin(gen["id"], link["id"])

    # an archived channel is read-only: its pins stay, but nobody changes them
    env.op.update_channel(gen["id"], archived=True)
    assert status(ana.unpin, gen["id"], link["id"]) == (409, "channel_archived")
    assert len(bot.pins(gen["id"])) == 50


def test_pins_in_the_dashboard(env, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    _, token, ana = env.human("ana")
    _, bob_token, bob = env.human("bob")
    chan = ana.create_channel("team")
    rules = ana.post(chan["id"], "rules: one deploy at a time")
    later = ana.post(chan["id"], "unrelated chatter")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def open_page(credential, **kwargs):
            ctx = browser.new_context(**kwargs)
            ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(credential) + ")")
            ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page = ctx.new_page()
            page.goto(env.url + "/#team")
            return page

        page = open_page(token, viewport={"width": 1200, "height": 820})
        msg = page.locator(f'#messages .msg[data-mid="{rules["id"]}"]')
        header = page.locator("#ch-pins")
        pw.expect(header).to_be_hidden()                                       # nothing pinned yet
        # the bar keeps React, Reply, Copy link (and Edit on your own); Spin off, Pin, Subscribe, Summary, Copy text sit under "⋯"
        msg.hover()
        bar = msg.locator(".actions > button, .actions > .more-wrap > [data-more]").evaluate_all(
            "els => els.map(e => Object.keys(e.dataset)[0])")
        assert bar == ["reactPick", "thread", "copyLink", "edit", "more"], bar
        menu = msg.locator(".more-menu")
        pw.expect(menu).to_be_hidden()
        assert page.evaluate("!document.querySelector('[role=menu]')")       # a closed menu is not a menu
        msg.locator("[data-more]").click()
        pw.expect(menu).to_be_visible()
        # (ana wrote it, so she already follows its replies)
        assert menu.locator("button .mlabel").all_inner_texts() == [
            "Spin off thread", "Spin off to…", "Pin to channel", "Unsubscribe from replies", "Summary", "Copy message text"]
        page.screenshot(path=str(tmp_path / "more-menu.png"))
        page.keyboard.press("Escape")                                          # Escape closes it
        pw.expect(menu).to_be_hidden()
        msg.locator("[data-more]").click()
        page.locator("#ch-title").click()                                      # so does a click elsewhere
        pw.expect(menu).to_be_hidden()
        msg.hover()
        msg.locator("[data-more]").click()
        msg.locator("[data-pin]").click()
        pw.expect(menu).to_be_hidden()                                         # and choosing an action
        pw.expect(msg.locator(".pin-label")).to_contain_text("Pinned by ana")
        pw.expect(header).to_be_visible()
        pw.expect(header).to_contain_text("1")
        assert [m["id"] for m in ana.pins(chan["id"])] == [rules["id"]]
        # another person's open page follows (through the edit cursor), and can open the list
        other = open_page(bob_token, viewport={"width": 1200, "height": 820})
        pw.expect(other.locator("#ch-pins")).to_contain_text("1")
        ana.pin(chan["id"], later["id"])
        pw.expect(other.locator("#ch-pins")).to_contain_text("2")
        pw.expect(other.locator(f'#messages .msg[data-mid="{later["id"]}"] .pin-label')).to_be_visible()
        other.locator("#ch-pins").click()
        items = other.locator("#panel-scroll .pin-item")
        pw.expect(items).to_have_count(2)
        pw.expect(items.first).to_contain_text("unrelated chatter")             # most recently pinned first
        other.screenshot(path=str(tmp_path / "pins-panel.png"))
        items.nth(1).locator("[data-unpin]").click()
        pw.expect(items).to_have_count(1)
        pw.expect(other.locator("#ch-pins")).to_contain_text("1")
        assert [m["id"] for m in bob.pins(chan["id"])] == [later["id"]]
        pw.expect(msg.locator(".pin-label")).to_have_count(0)                  # ana's page follows the unpin
        # an edit to a pinned message shows in the open Pinned list too
        unpin = items.first.locator("[data-unpin]")
        unpin.focus()
        ana.edit(chan["id"], later["id"], "unrelated chatter, edited")
        pw.expect(items.first).to_contain_text("unrelated chatter, edited")
        pw.expect(unpin).to_be_focused()                                       # a redraw keeps focus
        ana.react(chan["id"], later["id"], "👍")                               # an unrelated reaction doesn't redraw it
        pw.expect(other.locator(f'#messages .msg[data-mid="{later["id"]}"] .rchip[data-react="👍"]')).to_be_visible()
        pw.expect(unpin).to_be_focused()
        # arrows from the "⋯" button start at the ends of the menu
        msg.hover()
        msg.locator("[data-more]").click()
        page.keyboard.press("ArrowUp")
        pw.expect(msg.locator(".more-menu button").last).to_be_focused()
        page.keyboard.press("Escape")
        # on the last message the menu opens upward, fully inside the feed
        last = page.locator(f'#messages .msg[data-mid="{later["id"]}"]')
        last.hover()
        last.locator("[data-more]").click()
        assert last.locator("[data-more]").evaluate("""(el) => { const m = el.closest('.more-wrap').querySelector('.more-menu'), s = el.closest('.scroll, #panel-scroll').getBoundingClientRect();
            return [...m.querySelectorAll('button')].every(b => { const r = b.getBoundingClientRect(), y = r.top + r.height / 2;
              return y > s.top && y < Math.min(s.bottom, innerHeight); }); }""")
        page.keyboard.press("Escape")
        items.first.locator("[data-jump]").click()
        pw.expect(other.locator(f'#messages .msg[data-mid="{later["id"]}"]')).to_be_in_viewport()

        # agents see pins but get no Pin action; a phone shows the same pieces
        _, agent_token, _ = env.agent("helper", owner=ana, channels=["team"])
        agent_page = open_page(agent_token, viewport={"width": 1200, "height": 820})
        pw.expect(agent_page.locator("#ch-pins")).to_contain_text("1")
        assert agent_page.locator("#messages [data-pin]").count() == 0
        phone = open_page(token, viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        phone.locator(f'#messages .msg[data-mid="{rules["id"]}"] .actions [data-more]').tap()
        pw.expect(phone.locator(f'#messages .msg[data-mid="{rules["id"]}"] .actions [data-pin]')).to_be_visible()
        pw.expect(phone.locator("#ch-pins")).to_be_visible()
        assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert phone.evaluate("""() => { const r = (id) => document.getElementById(id).getBoundingClientRect();
            return r('ch-info').left - r('ch-pins').right < 12 && innerWidth - r('ch-info').right < 24; }"""), "pins and info sit together at the right end"
        phone.screenshot(path=str(tmp_path / "pins-phone.png"))
        phone.keyboard.press("Escape")                                         # close the first message's menu
        phone_last = phone.locator(f'#messages .msg[data-mid="{later["id"]}"] .actions [data-more]')
        phone_last.tap()
        assert phone_last.evaluate("""(el) => { const m = el.closest('.more-wrap').querySelector('.more-menu'), s = el.closest('.scroll, #panel-scroll').getBoundingClientRect();
            return [...m.querySelectorAll('button')].every(b => { const r = b.getBoundingClientRect(), y = r.top + r.height / 2;
              return y > s.top && y < Math.min(s.bottom, innerHeight); }); }""")
        # an admin deleting a pinned message: it leaves the list and count on that page at once
        # (even while the page's first pins answer is still on its way: it is held here until after the delete)
        _, admin_token, _ = env.human("adm", role="admin")
        actx = browser.new_context(viewport={"width": 1200, "height": 820})
        actx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(admin_token) + ")")
        actx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        held = []
        actx.route(f"**/channels/{chan['id']}/pins", lambda route: held.append((route, route.fetch())) if not held else route.continue_())
        admin = actx.new_page()
        admin.on("dialog", lambda d: d.accept())
        admin.goto(env.url + "/#team")
        gone = admin.locator(f'#messages .msg[data-mid="{later["id"]}"]')
        pw.expect(gone).to_be_visible()
        assert held                                                            # the first answer (1 pin) is held
        gone.hover()
        gone.locator("[data-more]").click()
        with admin.expect_response(lambda r: r.request.method == "GET" and r.url.endswith(f"/channels/{chan['id']}/pins")):
            gone.locator("[data-delete-msg]").click()                          # refetches: the fresh answer lands first
        pw.expect(gone).to_have_count(0)
        held[0][0].fulfill(response=held[0][1])                                # then the stale one
        admin.evaluate("() => new Promise((done) => setTimeout(done, 0))")
        pw.expect(admin.locator("#ch-pins")).to_be_hidden()
        assert ana.pins(chan["id"]) == []
        # a long channel: the last message sits at the bottom of the feed, right above the composer
        busy = ana.create_channel("busy")
        tail = [ana.post(busy["id"], f"filler {i}") for i in range(30)][-1]
        for view in (page, phone):
            view.goto(env.url + "/#busy")
            view.reload()                                                      # a channel made after the page loaded
            more = view.locator(f'#messages .msg[data-mid="{tail["id"]}"] .actions [data-more]')
            pw.expect(more).to_be_attached()
            if view is page:
                view.locator(f'#messages .msg[data-mid="{tail["id"]}"]').hover()
                more.click()
            else:
                more.tap()
            assert more.evaluate("""(el) => { const m = el.closest('.more-wrap').querySelector('.more-menu'), s = el.closest('.scroll, #panel-scroll').getBoundingClientRect();
                return [...m.querySelectorAll('button')].every(b => { const r = b.getBoundingClientRect(), y = r.top + r.height / 2;
                  return y > s.top && y < Math.min(s.bottom, innerHeight); }); }"""), view
            view.keyboard.press("Escape")
        browser.close()

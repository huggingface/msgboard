"""Every theme keeps a readable thread on a touch phone, and the Cards reaction list and close button fit Cards."""

import json
import os
import re

import pytest

pw = pytest.importorskip("playwright.sync_api")

THEMES = ["", "swiss", "ledger", "terminal", "messenger", "paper", "grid", "ruled", "cards"]


def test_phone_threads_and_cards_popovers(env):
    _, token, alex = env.human("alex")
    channel = alex.create_channel("phones")
    _, _, bea = env.human("bea")
    alex.add_member(channel["id"], bea.me()["id"])
    root = alex.post(channel["id"], "A root message long enough to wrap onto a second line on a phone screen.")
    bea.post(channel["id"], "a reply that should be readable", reply_to=root["id"])
    for c in (alex, bea):
        c._request("PUT", f"/channels/{channel['id']}/messages/{root['id']}/reactions/%E2%9D%A4%EF%B8%8F")
    http = env.http(token)

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def page_for(**kw):
            context = browser.new_context(**kw)
            context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            page = context.new_page()
            page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page.goto(env.url + "/#phones")
            pw.expect(page.locator("#messages .msg")).to_have_count(1)
            return context, page

        for theme in THEMES:
            assert http.put("/me/prefs", json={"theme": theme or None}).status_code == 200
            context, page = page_for(viewport={"width": 390, "height": 760}, is_mobile=True, has_touch=True)
            page.locator("#messages .replies").click()
            pw.expect(page.locator("#panel .msg")).to_have_count(2)
            # the text keeps its column: no theme lets the touch bar or a generic phone rule squeeze it
            for sel, least in [("#messages .msg .body", 250), ("#panel .msg.mine .body", 250), ("#panel .msg:not(.mine) .body", 120)]:
                box = page.locator(sel).bounding_box()
                assert box["width"] > least, (theme, sel, box)
            if theme == "cards":   # the thread is a rounded sheet inset from the screen; × stays on it
                panel, close = page.locator("#panel").bounding_box(), page.locator("#panel-close").bounding_box()
                assert close["x"] + close["width"] <= panel["x"] + panel["width"] - 4, (close, panel)
            context.close()

        # Cards: the who-reacted list is its own rounded card, so the chip doesn't grow a square tab into it
        context, page = page_for(viewport={"width": 1100, "height": 700})
        chip = page.locator("#messages .rchip[data-react]")
        chip.hover()
        pw.expect(page.locator(".who-pop")).to_be_visible()
        pw.expect(chip).to_have_class(re.compile("who-open"))
        assert page.evaluate("getComputedStyle(document.querySelector('.rchip.who-open'), '::after').display") == "none"
        assert page.evaluate("getComputedStyle(document.querySelector('.rchip.who-open')).borderBottomStyle") == "solid"
        assert page.evaluate("getComputedStyle(document.querySelector('.rchip.who-open')).borderBottomColor") == \
            page.evaluate("getComputedStyle(document.querySelector('.rchip.who-open')).borderTopColor")
        context.close()

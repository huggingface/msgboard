"""Reading themes: a personal preference that restyles the board and has a selectable primary colour."""

import json
import os
import re

import pytest
from .conftest import settings_tab

pw = pytest.importorskip("playwright.sync_api")


def test_themes_restyle_the_board_and_follow_the_account(env):
    _, token, alex = env.human("alex")
    channel = alex.create_channel("theme-checks")
    _, _, helper = env.agent("helper", owner=alex, channels=[channel["name"]])
    root = alex.post(channel["id"], "can you check [the docs](https://example.com) for @helper?")
    helper.post(channel["id"], "**Yes.** Here is the answer.", reply_to=root["id"])
    alex.post(channel["id"], "thanks", reply_to=root["id"])
    _, _, bea = env.human("bea")
    alex.add_member(channel["id"], bea.me()["id"])
    bea.post(channel["id"], "same question here", reply_to=root["id"])
    helper.post(channel["id"], "Daily summary: nothing else is open.")
    http = env.http(token)

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light")
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = context.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        html = page.locator("html")

        def open_thread():
            page.goto(env.url + "/#theme-checks")
            pw.expect(page.locator("#messages .msg.k-person")).to_have_count(1)   # every row carries its sender kind
            page.locator("#messages .replies").click()
            pw.expect(page.locator("#panel .msg.k-agent")).to_have_count(1)

        def pick(theme_id):
            page.goto(env.url + "/#settings")
            settings_tab(page, "appearance")
            with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                page.locator(f'#theme-picks [data-theme-pick="{theme_id}"]').click()

        def box(selector):
            return page.locator(selector).first.bounding_box()

        # the standard look: no theme, no colour row, and the primary colour is not offered
        page.goto(env.url + "/#settings")
        settings_tab(page, "appearance")
        pw.expect(page.locator("#theme-picks [data-theme-pick]")).to_have_count(9)
        pw.expect(page.locator('#theme-picks [data-theme-pick=""]')).to_have_attribute("aria-checked", "true")
        pw.expect(page.locator("#theme-color-row")).to_be_hidden()
        assert html.get_attribute("data-theme") is None

        # Swiss: larger text on a capped line, links in the primary colour (ink by default)
        pick("swiss")
        pw.expect(html).to_have_attribute("data-theme", "swiss")
        pw.expect(html).to_have_attribute("data-accent", "ink")
        pw.expect(page.locator('#theme-colors [data-theme-color="ink"]')).to_have_attribute("aria-checked", "true")
        assert http.get("/me").json()["prefs"] == {"theme": "swiss"}
        open_thread()
        pw.expect(page.locator("#messages .msg .body").first).to_have_css("font-size", "14.5px")
        full = box("#messages .msg .body")["width"]                  # by default the text uses the full width
        pw.expect(page.locator("#messages .msg .body a").first).to_have_css("color", "rgb(20, 20, 19)")

        # "Limit line length" caps the text column, and the hover bar sits at the end of that column
        page.goto(env.url + "/#settings")
        settings_tab(page, "appearance")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#line-limit").check()
        pw.expect(html).to_have_attribute("data-line-limit", "")
        assert http.get("/me").json()["prefs"] == {"theme": "swiss", "line_limit": True}
        page.goto(env.url + "/#theme-checks")
        row = page.locator("#messages .msg").first
        pw.expect(row).to_be_visible()
        page.set_viewport_size({"width": 1800, "height": 900})                 # room to spare beside the column
        text = row.locator("> .content").bounding_box()
        assert text["width"] < full and text["width"] < 900, text
        row.hover()
        bar = row.locator("> .actions")
        pw.expect(bar).to_have_css("opacity", "1")
        assert abs(bar.bounding_box()["x"] + bar.bounding_box()["width"] - (text["x"] + text["width"])) < 2
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(env.url + "/#settings")
        settings_tab(page, "appearance")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#line-limit").uncheck()
        assert html.get_attribute("data-line-limit") is None
        assert http.get("/me").json()["prefs"] == {"theme": "swiss"}

        # a colour is kept per theme; picking a theme's default colour clears it again
        page.goto(env.url + "/#settings")
        settings_tab(page, "appearance")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator('#theme-colors [data-theme-color="rust"]').click()
        pw.expect(html).to_have_attribute("data-accent", "rust")
        assert http.get("/me").json()["prefs"] == {"theme": "swiss", "theme_colors": {"swiss": "rust"}}
        open_thread()
        pw.expect(page.locator("#messages .msg .body a").first).to_have_css("color", "rgb(180, 68, 26)")

        # Ledger: who and when sit in a margin to the left of the text
        pick("ledger")
        pw.expect(html).to_have_attribute("data-accent", "ink")       # its own default, not Swiss's rust
        open_thread()
        head, body = box("#messages .msg .head"), box("#messages .msg .body")
        assert head["x"] + head["width"] <= body["x"] and abs(head["y"] - body["y"]) < 12

        # Terminal: dark and monospaced, without pictures, whatever the system colour scheme
        pick("terminal")
        open_thread()
        pw.expect(page.locator("#messages .msg > .avatar").first).to_be_hidden()
        pw.expect(page.locator("body")).to_have_css("background-color", "rgb(14, 17, 16)")
        assert "mono" in page.locator("#messages .msg .body").first.evaluate("e => getComputedStyle(e).fontFamily").lower()

        # the faces the next themes use come from the board itself
        for name, status in (("newsreader-latin.woff2", 200), ("geist-latin.woff2", 200), ("dashboard.html", 404)):
            assert page.request.get(f"{env.url}/fonts/{name}").status == status

        # and so does what a browser needs to install the dashboard as an app: a manifest with icons of the stated sizes
        manifest = page.request.get(f"{env.url}/" + page.locator('link[rel="manifest"]').get_attribute("href"))
        assert manifest.headers["content-type"] == "application/manifest+json"
        assert manifest.json()["display"] == "standalone" and len(manifest.json()["icons"]) == 2
        for icon in manifest.json()["icons"]:
            width = page.evaluate("async (src) => { const i = new Image(); i.src = src; await i.decode(); return i.naturalWidth; }",
                                  icon["src"])
            assert icon["sizes"] == f"{width}x{width}"
        for name in ("64.png", "0192.png", "not-an-icon.png"):
            assert page.request.get(f"{env.url}/icons/{name}").status == 404

        # Paper: warm paper and a Newsreader serif masthead, the time in a left column, small inline avatars
        pick("paper")
        pw.expect(html).to_have_attribute("data-theme", "paper")
        pw.expect(html).to_have_attribute("data-accent", "rust")
        open_thread()
        pw.expect(page.locator("body")).to_have_css("background-color", "rgb(247, 244, 238)")
        assert page.locator(".brand b").evaluate("e => getComputedStyle(e).fontFamily").lstrip("\"'").lower().startswith("newsreader")
        av, who, when = box("#messages .msg.first > .avatar"), box("#messages .msg .head .name"), box("#messages .msg .head .time")
        assert 16 <= av["width"] <= 22 and av["x"] + av["width"] <= who["x"] and abs(av["y"] - who["y"]) < 10
        assert when["x"] + when["width"] <= av["x"] and abs(when["y"] - who["y"]) < 10
        pw.expect(page.locator("#messages .msg .head .label").first).to_be_hidden()
        pw.expect(page.locator("#messages .msg.open-thread .replies")).to_have_css("border-top-color", "rgb(180, 68, 26)")
        pw.expect(page.locator("#messages .msg.open-thread .reply-summary-widget")).to_have_css("border-top-color", "rgb(180, 68, 26)")
        pw.expect(page.locator("#messages .msg.open-thread .replies .faces .avatar").first).to_be_visible()

        # Grid: hard black seams, a time spine, the open thread in a frame
        pick("grid")
        pw.expect(html).to_have_attribute("data-theme", "grid")
        pw.expect(html).to_have_attribute("data-accent", "green")
        open_thread()
        pw.expect(page.locator("body")).to_have_css("background-color", "rgb(245, 247, 245)")
        pw.expect(page.locator("aside .brand")).to_have_css("background-color", "rgb(18, 21, 19)")
        pw.expect(page.locator("aside")).to_have_css("border-right-color", "rgb(18, 21, 19)")
        av, who = box("#messages .msg > .avatar"), box("#messages .msg .head .name")
        assert 16 <= av["width"] <= 22 and av["x"] + av["width"] <= who["x"] and abs(av["y"] - who["y"]) < 6
        pw.expect(page.locator("#messages .msg .head .label").first).to_be_hidden()
        stamp, body = box("#messages .msg .head-meta"), box("#messages .msg .body")
        assert stamp["x"] + stamp["width"] <= body["x"] and abs(stamp["y"] - who["y"]) < 6 and abs(av["x"] - body["x"]) < 2
        pw.expect(page.locator("#messages .msg.open-thread")).to_have_css("box-shadow", "rgb(215, 222, 215) 4px 4px 0px 0px")
        page.locator("#composer textarea").focus()                      # the seam is ink already, so focus doubles the frame
        pw.expect(page.locator("#composer .cbox")).to_have_css("box-shadow", "rgb(18, 21, 19) 0px 0px 0px 1px")

        # Ruled: flat white, one heavy rule under every header and above every foot
        pick("ruled")
        pw.expect(html).to_have_attribute("data-theme", "ruled")
        pw.expect(html).to_have_attribute("data-accent", "rust")
        open_thread()
        pw.expect(page.locator("body")).to_have_css("background-color", "rgb(253, 253, 251)")
        pw.expect(page.locator("aside")).to_have_css("background-color", "rgb(253, 253, 251)")
        for sel, prop in ((".brand", "border-bottom-color"), ("main .topbar", "border-bottom-color"), ("#panel .topbar", "border-bottom-color"), (".me", "border-top-color"), ("#composer", "border-top-color"), ("#panel-composer", "border-top-color")):
            pw.expect(page.locator(sel)).to_have_css(prop, "rgb(18, 18, 17)")
        assert len({round(box(sel)["y"] + box(sel)["height"], 1) for sel in (".brand", "main .topbar", "#panel .topbar")}) == 1
        assert len({round(box(sel)["y"], 1) for sel in (".me", "#composer", "#panel-composer")}) == 1
        page.locator("#composer textarea").focus()                      # the composer has no box, so focus rules the text
        pw.expect(page.locator("#composer textarea")).not_to_have_css("box-shadow", "none")

        # Cards: three sheets on a grey ground, every post a card
        pick("cards")
        pw.expect(html).to_have_attribute("data-theme", "cards")
        pw.expect(html).to_have_attribute("data-accent", "ink")
        open_thread()
        pw.expect(page.locator("#app")).to_have_css("background-color", "rgb(233, 233, 230)")
        assert page.locator("body").evaluate("e => getComputedStyle(e).fontFamily").lower().startswith(('"geist"', "geist"))
        pw.expect(page.locator("#messages > .msg").first).to_have_css("background-color", "rgb(255, 255, 255)")
        pw.expect(page.locator("#messages > .msg").first).to_have_css("border-radius", "5px")
        pw.expect(page.locator("#messages > .msg .head .label").first).to_be_hidden()
        open_card = page.locator("#messages > .msg.open-thread")
        pw.expect(open_card).to_have_css("border-top-width", "2px")
        pw.expect(open_card).to_have_css("border-top-color", "rgb(228, 245, 58)")
        pw.expect(open_card.locator(".reply-summary-header")).not_to_have_css("background-color", "rgb(228, 245, 58)")
        assert open_card.locator(".replies").evaluate("e => getComputedStyle(e, '::after').content") == "none"
        assert open_card.evaluate("e => getComputedStyle(e, '::before').content") != "none"
        assert open_card.locator("> .content").evaluate("e => getComputedStyle(e, '::after').content") != "none"
        # Stack layers start cleanly below the 2px highlight border + 1px outer hairline (no cutoff).
        before_top = open_card.evaluate("e => parseFloat(getComputedStyle(e, '::before').top)")
        card_inner_h = open_card.evaluate("e => e.clientHeight")
        assert before_top >= card_inner_h + 2.5
        # Opening the first of two consecutive grouped posts keeps all four 2px highlight edges intact.
        g1 = helper.post(channel["id"], "First grouped root")
        g2 = helper.post(channel["id"], "Second grouped root")
        page.goto(env.url + "/#theme-checks")
        g1_el = page.locator(f'#messages > .msg[data-mid="{g1["id"]}"]')
        g1_el.hover()
        g1_el.locator(f'[data-thread="{g1["id"]}"]').click()
        pw.expect(g1_el).to_have_css("border-top-width", "2px")
        pw.expect(g1_el).to_have_css("border-bottom-width", "2px")
        pw.expect(g1_el).to_have_css("border-left-width", "2px")
        pw.expect(g1_el).to_have_css("border-right-width", "2px")
        assert g1_el.evaluate("e => getComputedStyle(e).boxShadow") != "none"
        # At 900px (overlay panel), the feed does not reserve the 26px arrow gutter and hides the arrow.
        page.set_viewport_size({"width": 900, "height": 900})
        pw.expect(page.locator("#messages")).to_have_css("padding-right", "2px")
        assert g1_el.locator("> .content").evaluate("e => getComputedStyle(e, '::after').content") == "none"
        page.set_viewport_size({"width": 1440, "height": 900})
        # Switching the panel to Pinned clears open-thread highlight and thread arrow.
        alex.pin(channel["id"], root["id"])
        page.goto(env.url + "/#theme-checks")
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pw.expect(page.locator("#app")).to_have_class(re.compile("with-thread-panel"))
        page.locator("#ch-pins").click()
        pw.expect(page.locator("#app")).not_to_have_class(re.compile("with-thread-panel"))
        pw.expect(page.locator("#messages > .msg.open-thread")).to_have_count(0)
        # Sidebar brand settings button sits flush on the right, leaving the title left-aligned.
        brand_box = box("aside .brand")
        title_box = box("aside .brand b")
        settings_box = box("#settings-open")
        assert title_box["x"] + title_box["width"] < settings_box["x"]
        assert (brand_box["x"] + brand_box["width"]) - (settings_box["x"] + settings_box["width"]) <= 20
        assert abs((box("aside")["x"] + box("aside")["width"] - 1) - (box("aside .side-head")["x"] + box("aside .side-head")["width"])) <= 1

        # Messenger: bubbles, the same in a channel and a thread. Your own messages sit on the right in the primary
        # colour; another person is on the left in a tint of it; an agent is on the left in grey.
        pick("messenger")
        open_thread()
        mine, other, agent = (box(f"#panel .msg{kind} > .content") for kind in (".mine:not(:first-child)", ".k-person:not(.mine)", ".k-agent"))
        assert mine["x"] + mine["width"] > agent["x"] + agent["width"] - 1 and mine["x"] > agent["x"]
        assert abs(other["x"] - agent["x"]) < 1                           # other people stay on the agents' side
        colour = lambda sel: page.locator(sel).first.evaluate("e => getComputedStyle(e).backgroundColor")
        assert colour("#panel .msg.mine > .content") == colour("#messages .msg.mine > .content") == "rgb(23, 105, 79)"
        assert len({colour("#panel .msg.mine > .content"), colour("#panel .msg.k-person:not(.mine) > .content"),
                    colour("#panel .msg.k-agent > .content")}) == 3
        assert box("#messages .msg.mine > .avatar")["x"] > box("#messages .msg.mine > .content")["x"]   # right in the channel too
        # the hover bar is rounded and sits on the bubble's top-right corner, for your own messages as well
        for scope in ("#messages", "#panel"):
            for kind, side in ((".mine", "right"), (".k-agent", "right")):
                row = page.locator(f"{scope} .msg{kind}").last
                row.hover()
                bar, bubble = row.locator("> .actions"), row.locator("> .content").bounding_box()
                pw.expect(bar).to_have_css("opacity", "1")
                pw.expect(bar).to_have_css("border-radius", "999px")
                bar = bar.bounding_box()
                assert bar["y"] < bubble["y"] < bar["y"] + bar["height"], (scope, kind)
                if side == "left":
                    assert abs(bar["x"] - bubble["x"] - 10) < 2, (scope, kind)
                else:
                    assert abs(bubble["x"] + bubble["width"] - (bar["x"] + bar["width"]) - 10) < 2, (scope, kind)

        # on a touch screen the rounded bar sits under the bubble and half overlaps its foot, without covering text
        phone = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, color_scheme="light")
        phone.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        tap = phone.new_page()
        tap.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        tap.goto(env.url + "/#theme-checks")
        for kind in (".mine", ".k-agent"):
            row = tap.locator(f"#messages .msg{kind}").last
            pw.expect(row.locator("> .actions")).to_have_css("border-radius", "999px")
            bar, bubble = row.locator("> .actions").bounding_box(), row.locator("> .content").bounding_box()
            foot = bubble["y"] + bubble["height"]
            assert abs(bar["y"] + bar["height"] / 2 - foot) < 2, kind                 # its middle on the bubble's edge
            body = row.locator("> .content .body").bounding_box()
            assert body["y"] + body["height"] <= bar["y"], kind
        phone.close()

        # the theme follows the account, and a reload paints it before the board has loaded
        assert http.get("/me").json()["prefs"] == {"theme": "messenger", "theme_colors": {"swiss": "rust"}}
        page.route("**/v1/me", lambda route: route.abort())
        page.goto(env.url + "/#theme-checks")
        pw.expect(html).to_have_attribute("data-theme", "messenger")
        page.unroute("**/v1/me")

        # a save the board rejects puts the saved theme back, on the page and in the settings
        page.goto(env.url + "/#settings")
        settings_tab(page, "appearance")
        page.route("**/v1/me/prefs", lambda route: route.fulfill(status=500, content_type="application/json",
                                                                 body='{"error": {"code": "internal", "message": "down"}}'))
        with page.expect_event("dialog") as failed:
            page.locator('#theme-picks [data-theme-pick="terminal"]').click()
        assert failed.value.message.startswith("Could not save the theme")
        failed.value.accept()
        pw.expect(html).to_have_attribute("data-theme", "messenger")
        pw.expect(page.locator('#theme-picks [data-theme-pick="messenger"]')).to_have_attribute("aria-checked", "true")
        assert page.evaluate("localStorage.getItem('msgboard:theme')") == "messenger"
        page.unroute("**/v1/me/prefs")

        # back to the standard look
        pick("")
        assert html.get_attribute("data-theme") is None and html.get_attribute("data-accent") is None
        pw.expect(page.locator("#theme-color-row")).to_be_hidden()
        assert http.get("/me").json()["prefs"] == {"theme_colors": {"swiss": "rust"}}
        open_thread()
        pw.expect(page.locator("#messages .msg .body").first).to_have_css("font-size", "13.5px")
        context.close()
        browser.close()

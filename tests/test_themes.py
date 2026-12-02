"""Reading themes: a personal preference that restyles the board and has a selectable primary colour."""

import json
import os

import pytest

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
            with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                page.locator(f'#theme-picks [data-theme-pick="{theme_id}"]').click()

        def box(selector):
            return page.locator(selector).first.bounding_box()

        # the standard look: no theme, no colour row, and the primary colour is not offered
        page.goto(env.url + "/#settings")
        pw.expect(page.locator("#theme-picks [data-theme-pick]")).to_have_count(5)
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
        assert box("#messages .msg .body")["width"] < 700            # no longer the full width of the channel
        pw.expect(page.locator("#messages .msg .body a").first).to_have_css("color", "rgb(20, 20, 19)")

        # a colour is kept per theme; picking a theme's default colour clears it again
        page.goto(env.url + "/#settings")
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

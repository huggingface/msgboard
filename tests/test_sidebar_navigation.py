"""Conversation selection keeps the sidebar's native pointer and scroll anchors."""

import json
import os

import pytest

from tests.test_avatars import png

pw = pytest.importorskip("playwright.sync_api")


def test_sidebar_refresh_preserves_a_dm_click_and_scroll_position(env):
    _, token, sam = env.human("sam")
    human, _, alex = env.human("alex", display_name="Alex")
    alex.set_avatar(png(90))
    human_dm = sam.open_dm(human["id"])
    for i in range(16):
        sam.create_channel(f"channel-{i:02}")
    agents = [env.agent(f"helper-{i}", owner=sam) for i in range(9)]
    dms = [sam.open_dm(a[0]["id"]) for a in agents]
    for i in (1, 2):
        agents[i][2].post(dms[i]["id"], f"Conversation {i}")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1280, "height": 850})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = context.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(f'/channels/{dms[1]["id"]}/read')):
            page.goto(env.url + "/#" + dms[1]["name"])
        pw.expect(page.locator("#messages")).to_contain_text("Conversation 1")
        sidebar = page.locator(".nav-scroll")
        sidebar.evaluate("e => e.scrollTop = e.scrollHeight")
        held = []

        def hold_refresh(route):
            if not held:
                held.append(route)
            else:
                route.continue_()

        page.route("**/v1/channels", hold_refresh)
        # Wait for the app's actual periodic read; no private render/refresh calls.
        with page.expect_request(lambda r: r.method == "GET" and r.url.endswith("/v1/channels"), timeout=15000):
            pass
        target = page.locator(f'#dms [data-side-key="dm-{dms[2]["id"]}"]')
        box = target.bounding_box()
        top = sidebar.evaluate("e => e.scrollTop")
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        # A real count change proves that the held response was rendered before mouseup.
        agents[8][2].post(dms[8]["id"], "New sidebar count")
        response = held[0].fetch()
        held[0].fulfill(response=response)
        pw.expect(page.locator(f'#dms li[data-cid="{dms[8]["id"]}"] .count')).to_have_text("1")
        assert abs(sidebar.evaluate("e => e.scrollTop") - top) < 0.5
        page.mouse.up()
        pw.expect(page.locator("#ch-title")).to_contain_text("helper-2")
        pw.expect(page.locator("#messages")).to_contain_text("Conversation 2")
        assert abs(sidebar.evaluate("e => e.scrollTop") - top) < 0.5

        title = page.locator("#ch-title")
        panel = page.locator("#panel")

        title.get_by_text("helper-2", exact=True).click()
        pw.expect(panel.get_by_role("heading", name="helper-2", exact=True)).to_be_visible()
        panel.get_by_role("button", name="Close", exact=True).click()

        page.locator(f'#dms [data-side-key="dm-{human_dm["id"]}"]').click()
        pw.expect(panel).to_be_hidden()
        alex_profile = title.get_by_role("button", name="Open profile for Alex")
        picture = alex_profile.locator("img")
        pw.expect(picture).to_have_js_property("naturalWidth", 1)
        picture.click()
        pw.expect(panel.get_by_role("heading", name="Alex", exact=True)).to_be_visible()
        panel.get_by_role("button", name="Close", exact=True).click()

        page.locator("#activity-open").click()
        pw.expect(title).to_have_text("Activity")
        pw.expect(title.get_by_role("button")).to_have_count(0)
        target.click()
        agent_profile = title.get_by_role("button", name="Open profile for helper-2")
        page.locator("main > .topbar .info-btn:visible").first.focus()
        page.keyboard.press("Shift+Tab")
        pw.expect(agent_profile).to_be_focused()
        pw.expect(agent_profile).not_to_have_css("outline-style", "none")
        page.keyboard.press("Space")
        pw.expect(panel.get_by_role("heading", name="helper-2", exact=True)).to_be_visible()
        panel.get_by_role("button", name="Close", exact=True).click()

        sidebar.get_by_text("channel-00", exact=True).click()
        pw.expect(title).to_have_text("#channel-00")
        pw.expect(title.get_by_role("button")).to_have_count(0)
        title.click()
        pw.expect(panel).to_be_hidden()
        browser.close()

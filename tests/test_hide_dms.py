"""Slack-style hiding of Direct Messages exercised in desktop and touch browsers."""

import json
import os
import re

import pytest


def test_hide_dms_desktop_undo_unread_poll_reopen_and_tasks(env):
    pw = pytest.importorskip("playwright.sync_api")
    _, token, alice = env.human("alice", role="admin")
    bob_info, _, bob = env.human("bob")
    alpha_info, _, alpha = env.agent("alpha-helper", owner=alice)
    long_info, _, long_agent = env.agent("long-agent-name-unread-check", owner=alice)
    terra_info, _, terra = env.agent("terra-tasker", owner=alice)
    alice.create_channel("general")
    dm_alpha = alice.open_dm(alpha_info["id"])
    dm_long = alice.open_dm(long_info["id"])
    dm_terra = alice.open_dm(terra_info["id"])
    dm_bob = alice.open_dm(bob_info["id"])

    alpha.post(dm_alpha["id"], "alpha history kept intact")
    long_agent.post(dm_long["id"], "first unread ping")
    long_agent.post(dm_long["id"], "second unread ping")
    terra.post(dm_terra["id"], "terra task panel history")
    bob.post(dm_bob["id"], "bob xylophone searchable phrase")
    alice.mark_read(dm_alpha["id"], 1)
    alice.mark_read(dm_terra["id"], 1)
    alice.mark_read(dm_bob["id"], 1)

    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1280, "height": 850})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        context.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(env.url + "/#general")
        pw.expect(page.locator("#ch-title")).to_have_text("#general")
        pw.expect(page.locator("#dms li.dm-row")).to_have_count(4)

        def dm_row(cid):
            return page.locator(f'#dms li.dm-row[data-cid="{cid}"]')

        def hide_via_hover(cid):
            row = dm_row(cid)
            row.hover()
            btn = row.locator("button.dm-hide")
            pw.expect(btn).to_have_css("opacity", re.compile(r"^(1|0\.72)$"))
            with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                btn.click()

        # 1. Hovering or keyboard-focusing an unread DM swaps the unread count for x without shifting the label.
        long_row = dm_row(dm_long["id"])
        pw.expect(long_row.locator(".count")).to_have_text("2")
        before_box = long_row.locator(".name").bounding_box()
        long_row.locator("button.dm-link").focus()
        pw.expect(long_row.locator(".count")).to_have_css("opacity", "0")
        pw.expect(long_row.locator("button.dm-hide")).to_have_css("opacity", "1")
        page.locator("#search-input").focus()
        pw.expect(long_row.locator(".count")).to_have_css("opacity", "1")
        long_row.hover()
        pw.expect(long_row.locator(".count")).to_have_css("opacity", "0")
        pw.expect(long_row.locator("button.dm-hide")).to_have_css("opacity", "1")
        after_box = long_row.locator(".name").bounding_box()
        assert abs(after_box["x"] - before_box["x"]) < 0.5
        assert abs(after_box["width"] - before_box["width"]) < 0.5

        # 2. Hiding an unread DM keeps it unread and hidden across polls until a newer message arrives.
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            long_row.locator("button.dm-hide").click()
        pw.expect(long_row).to_have_count(0)
        pw.expect(page.locator("#dm-undo")).to_be_visible()
        pw.expect(page.locator("#dm-undo-text")).to_have_text("Hid long-agent-name-unread-check")
        server_long = next(c for c in alice.list_channels() if c["id"] == dm_long["id"])
        assert server_long["hidden"] is True and server_long["unread"] == 2

        # Undo restores the DM with its unread count intact while staying on #general.
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#dm-undo-btn").click()
        pw.expect(page.locator("#dm-undo")).to_be_hidden()
        pw.expect(long_row).to_be_visible()
        pw.expect(long_row.locator(".count")).to_have_text("2")
        pw.expect(page.locator("#ch-title")).to_have_text("#general")

        # Hide unread DM again, verify a live poll keeps it hidden, then a newer message unhides it on poll.
        hide_via_hover(dm_long["id"])
        pw.expect(long_row).to_have_count(0)
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/channels"), timeout=15000):
            pass
        pw.expect(long_row).to_have_count(0)
        long_agent.post(dm_long["id"], "newer message unhides me")
        pw.expect(long_row).to_be_visible(timeout=15000)
        pw.expect(long_row.locator(".count")).to_have_text("3")

        # 3. Hiding the currently active DM navigates cleanly (next visible DM -> previous -> first channel).
        dm_row(dm_terra["id"]).locator("button.dm-link").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("terra-tasker")
        pw.expect(dm_row(dm_terra["id"])).to_have_class(re.compile(r"\bis-active\b"))
        hide_via_hover(dm_terra["id"])
        pw.expect(dm_row(dm_terra["id"])).to_have_count(0)
        pw.expect(page.locator("#ch-title")).to_contain_text("bob")  # next visible DM

        # Undo restores and re-selects the active DM.
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#dm-undo-btn").click()
        pw.expect(dm_row(dm_terra["id"])).to_have_class(re.compile(r"\bis-active\b"))
        pw.expect(page.locator("#ch-title")).to_contain_text("terra-tasker")

        # Hiding the last visible DM while active falls back to the previous visible DM.
        dm_row(dm_bob["id"]).locator("button.dm-link").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("bob")
        hide_via_hover(dm_bob["id"])
        pw.expect(dm_row(dm_bob["id"])).to_have_count(0)
        pw.expect(page.locator("#ch-title")).to_contain_text("terra-tasker")

        # Hiding all remaining DMs while active falls back to the first visible channel (#general).
        hide_via_hover(dm_alpha["id"])
        hide_via_hover(dm_long["id"])
        hide_via_hover(dm_terra["id"])
        pw.expect(page.locator("#dms li.dm-row")).to_have_count(0)
        pw.expect(page.locator("#dms")).to_contain_text("All DMs hidden")
        pw.expect(page.locator("#ch-title")).to_have_text("#general")

        # 4. Critical: opening the Tasks tab and selecting a hidden agent must NOT unhide its DM in the sidebar.
        page.locator("#tasks-open").click()
        pw.expect(page.locator("#tasks-dm-agent")).to_be_visible()
        page.locator("#tasks-dm-agent").select_option(str(terra_info["id"]))
        pw.expect(page.locator("#tasks-dm-messages")).to_contain_text("terra task panel history")
        pw.expect(dm_row(dm_terra["id"])).to_have_count(0)
        assert dm_terra["id"] in alice.me()["prefs"].get("hidden_dms", [])
        assert next(c for c in alice.list_channels() if c["id"] == dm_terra["id"])["hidden"] is True

        # Sending a message in the Tasks tab DOES auto-unhide that agent's DM in the main sidebar.
        page.locator("#tasks-dm-composer textarea").fill("follow up from tasks tab")
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(f"/channels/{dm_terra['id']}/messages")):
            page.locator("#tasks-dm-composer .btn").click()
        pw.expect(dm_row(dm_terra["id"])).to_be_visible()
        assert dm_terra["id"] not in alice.me()["prefs"].get("hidden_dms", [])

        # 5. Re-open hidden DMs via Direct messages + (with hidden badge), Profile, Search, and Activity.
        page.locator("#new-dm").click()
        pw.expect(page.locator("#pick-dialog")).to_be_visible()
        alpha_pick = page.locator(f'#pick-list .person[data-pick="{alpha_info["id"]}"]')
        pw.expect(alpha_pick.locator(".tag-pill")).to_have_text("hidden")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            alpha_pick.click()
        pw.expect(dm_row(dm_alpha["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("alpha history kept intact")

        # Re-open hidden DM with bob via Search.
        page.locator("#search-input").fill("xylophone")
        page.locator("#search-input").press("Enter")
        pw.expect(page.locator("#search-results .sres")).to_contain_text("bob xylophone searchable phrase")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#search-results .sres").first.click()
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("bob xylophone searchable phrase")

        # Hide bob again, then re-open via bob's Profile "Message" button.
        hide_via_hover(dm_bob["id"])
        pw.expect(dm_row(dm_bob["id"])).to_have_count(0)
        page.locator("#search-input").fill("bob")
        pw.expect(page.locator('.quick-pop .qrow.person')).to_be_visible()
        page.locator('.quick-pop .qrow.person').first.click()
        pw.expect(page.locator("#dm-start")).to_be_visible()
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#dm-start").click()
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("bob xylophone searchable phrase")

        # Hide bob again, then re-open via Activity.
        hide_via_hover(dm_bob["id"])
        pw.expect(dm_row(dm_bob["id"])).to_have_count(0)
        page.locator("#activity-open").click()
        act_row = page.locator("#activity .act", has_text="bob xylophone searchable phrase")
        pw.expect(act_row).to_be_visible()
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            act_row.click()
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("bob xylophone searchable phrase")

        # Save failure rolls back the hidden DM and clears the undo bar.
        page.route("**/v1/me/prefs", lambda route: route.fulfill(
            status=503, content_type="application/json",
            body=json.dumps({"error": {"code": "unavailable", "message": "Try again"}})))
        page.once("dialog", lambda dialog: dialog.accept())
        hide_via_hover(dm_bob["id"])
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#dm-undo")).to_be_hidden()
        page.unroute("**/v1/me/prefs")

        # Hidden state persists cleanly across reload (dm_long is still hidden).
        page.reload()
        pw.expect(dm_row(dm_long["id"])).to_have_count(0)
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        assert errors == []
        browser.close()


def test_hide_dm_mobile_info_popover_and_empty_state(env):
    pw = pytest.importorskip("playwright.sync_api")
    _, _, host = env.human("host")
    _, guest_token, guest = env.human("guest-user", role="guest")
    dm = host.open_dm(guest.me()["id"])
    host.post(dm["id"], "welcome direct message")

    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(guest_token) + ")")
        context.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(env.url + "/")
        pw.expect(page.locator("#ch-title")).to_contain_text("host")
        pw.expect(page.locator("#messages")).to_contain_text("welcome direct message")

        # Touch devices hide DMs cleanly from the DM header info (i) popover.
        page.locator("#ch-info").tap()
        hide_btn = page.locator("#info-hide-dm")
        pw.expect(hide_btn).to_be_visible()
        pw.expect(hide_btn).to_have_text("Hide from sidebar")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            hide_btn.tap()

        # With no other visible DMs or channels, the main area moves cleanly to empty state.
        pw.expect(page.locator(".info-pop")).to_have_count(0)
        pw.expect(page.locator("#ch-info")).to_be_hidden()
        pw.expect(page.locator("#messages")).to_contain_text("No channels you can read yet.")
        page.locator("#menu").tap()
        pw.expect(page.locator("#dms li.dm-row")).to_have_count(0)
        pw.expect(page.locator("#dms")).to_contain_text("All DMs hidden")
        pw.expect(page.locator("#dm-undo")).to_be_visible()
        assert page.locator("body").evaluate("el => el.scrollWidth <= innerWidth")
        assert errors == []
        browser.close()

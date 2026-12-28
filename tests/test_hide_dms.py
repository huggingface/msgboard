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
    general = alice.create_channel("general")
    dm_alpha = alice.open_dm(alpha_info["id"])
    dm_long = alice.open_dm(long_info["id"])
    dm_terra = alice.open_dm(terra_info["id"])
    dm_bob = alice.open_dm(bob_info["id"])

    att = alice.upload(general["id"], b"hello file", filename="note.txt", content_type="text/plain")
    alice.post(general["id"], "shared file", attachments=[att["id"]])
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
        pw.expect(page.locator("#messages")).to_contain_text("shared file")
        pw.expect(page.locator("#dms li.dm-row")).to_have_count(4)

        def dm_row(cid, target=page):
            return target.locator(f'#dms li.dm-row[data-cid="{cid}"]')

        def trigger_refresh(target=page):
            with target.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/channels")):
                target.evaluate("refreshChannels()")

        def hide_via_hover(cid, target=page):
            row = dm_row(cid, target)
            row.hover()
            btn = row.locator("button.dm-hide")
            pw.expect(btn).to_have_css("opacity", re.compile(r"^(1|0\.72)$"))
            with target.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(f"/dms/{cid}/hidden")):
                btn.click()

        # 1. Hovering or keyboard-focusing an unread DM swaps the count for x without shifting the label,
        # and keyboard focus keeps a visible outline without opacity blink transitions.
        long_row = dm_row(dm_long["id"])
        pw.expect(long_row.locator(".count")).to_have_text("2")
        pw.expect(long_row.locator(".name")).to_be_visible()
        before_box = long_row.locator(".name").bounding_box()
        long_row.locator("button.dm-link").focus()
        pw.expect(long_row.locator(".count")).to_have_css("opacity", "0")
        pw.expect(long_row.locator("button.dm-hide")).to_have_css("opacity", "1")
        page.keyboard.press("Tab")
        pw.expect(long_row.locator("button.dm-hide")).to_be_focused()
        pw.expect(long_row.locator("button.dm-hide")).not_to_have_css("outline-style", "none")
        pw.expect(long_row.locator("button.dm-hide")).to_have_css("transition-duration", "0s")
        page.locator("#search-input").focus()
        pw.expect(long_row.locator(".count")).to_have_css("opacity", "1")
        long_row.hover()
        pw.expect(long_row.locator(".count")).to_have_css("opacity", "0")
        pw.expect(long_row.locator("button.dm-hide")).to_have_css("opacity", "1")
        after_box = long_row.locator(".name").bounding_box()
        assert abs(after_box["x"] - before_box["x"]) < 0.5
        assert abs(after_box["width"] - before_box["width"]) < 0.5

        # 2. Hiding via keyboard moves focus to Undo, pauses the timer while focused, and Undo focuses the restored row.
        alpha_row = dm_row(dm_alpha["id"])
        alpha_row.locator("button.dm-link").focus()
        page.keyboard.press("Tab")
        pw.expect(alpha_row.locator("button.dm-hide")).to_be_focused()
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(f"/dms/{dm_alpha['id']}/hidden")):
            page.keyboard.press("Enter")
        pw.expect(page.locator("#dm-undo-btn")).to_be_focused()
        assert page.evaluate("dmUndoTimer === null")  # paused while Undo bar holds focus
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm_alpha['id']}/hidden")):
            page.keyboard.press("Enter")
        pw.expect(page.locator("#dm-undo")).to_be_hidden()
        pw.expect(alpha_row.locator("button.dm-link")).to_be_focused()

        # 3. Hiding an unread DM keeps it unread and hidden across polls until a newer message arrives.
        hide_via_hover(dm_long["id"])
        pw.expect(long_row).to_have_count(0)
        pw.expect(page.locator("#dm-undo")).to_be_visible()
        pw.expect(page.locator("#dm-undo-text")).to_have_text("Hid long-agent-name-unread-check")
        server_long = next(c for c in alice.list_channels() if c["id"] == dm_long["id"])
        assert server_long["hidden"] is True and server_long["unread"] == 2
        trigger_refresh()
        pw.expect(long_row).to_have_count(0)

        # Auto-unhide on a newer message + stale-tab race A: hiding another DM before polling never re-hides dm_long.
        long_agent.post(dm_long["id"], "newer message unhides me")
        hide_via_hover(dm_alpha["id"])
        pw.expect(long_row).to_be_visible()
        pw.expect(alpha_row).to_have_count(0)
        assert alice.me()["prefs"].get("hidden_dms") == [dm_alpha["id"]]
        trigger_refresh()
        pw.expect(long_row.locator(".count")).to_have_text("3")

        # Two-tab race B: tab 2 independently hides dm_bob before polling without losing tab 1's hide of dm_alpha.
        page2 = context.new_page()
        page2.on("pageerror", lambda error: errors.append(str(error)))
        page2.goto(env.url + "/#general")
        pw.expect(dm_row(dm_bob["id"], page2)).to_be_visible()
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm_alpha['id']}/hidden")):
            page.locator("#dm-undo-btn").click()
        pw.expect(alpha_row).to_be_visible()
        # Both tabs start with neither hidden; tab 1 hides alpha, then stale tab 2 hides bob.
        trigger_refresh(page2)
        hide_via_hover(dm_alpha["id"], page)
        hide_via_hover(dm_bob["id"], page2)
        assert set(alice.me()["prefs"].get("hidden_dms", [])) == {dm_alpha["id"], dm_bob["id"]}
        page2.close()
        trigger_refresh()
        pw.expect(dm_row(dm_alpha["id"])).to_have_count(0)
        pw.expect(dm_row(dm_bob["id"])).to_have_count(0)

        # 4. Explicit-only unhiding (#2) & re-hiding an already-hidden open DM (#6):
        # Reloading at a hash naming a hidden DM runs boot() and opens it via isCur without unhiding it on the server.
        page.goto(env.url + "/?r=1#" + dm_alpha["name"])
        pw.expect(page.locator("#ch-title")).to_contain_text("alpha-helper")
        pw.expect(dm_row(dm_alpha["id"])).to_have_class(re.compile(r"\bis-active\b"))
        assert dm_alpha["id"] in alice.me()["prefs"].get("hidden_dms", [])
        # Re-hiding that open DM navigates to the next visible DM (dm_long), not #general.
        hide_via_hover(dm_alpha["id"])
        pw.expect(dm_row(dm_alpha["id"])).to_have_count(0)
        pw.expect(page.locator("#ch-title")).to_contain_text("long-agent-name-unread-check")
        # Opening a #file/ deep link on boot when stored channel was a hidden DM skips the hidden DM and does not unhide it.
        page.evaluate("(name) => localStorage.setItem('msgboard:channel', name)", dm_bob["name"])
        page.goto(env.url + f"/?r=2#file/{att['id']}")
        pw.expect(page.locator("#viewer")).to_be_visible()
        page.locator("#v-close").click()
        pw.expect(page.locator("#ch-title")).to_have_text("#general")
        assert dm_bob["id"] in alice.me()["prefs"].get("hidden_dms", [])

        # 5. Active DM fallback navigation (next visible DM -> previous -> first channel) + Undo restores & focuses.
        dm_row(dm_long["id"]).locator("button.dm-link").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("long-agent-name-unread-check")
        hide_via_hover(dm_long["id"])
        pw.expect(page.locator("#ch-title")).to_contain_text("terra-tasker")  # next visible DM
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm_long['id']}/hidden")):
            page.locator("#dm-undo-btn").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("long-agent-name-unread-check")
        pw.expect(dm_row(dm_long["id"])).to_have_class(re.compile(r"\bis-active\b"))

        # Hiding the last visible DM while active falls back to the previous visible DM.
        dm_row(dm_terra["id"]).locator("button.dm-link").click()
        pw.expect(page.locator("#ch-title")).to_contain_text("terra-tasker")
        hide_via_hover(dm_terra["id"])
        pw.expect(page.locator("#ch-title")).to_contain_text("long-agent-name-unread-check")

        # Hiding all remaining DMs falls back to #general and shows concise hidden copy.
        hide_via_hover(dm_long["id"])
        pw.expect(page.locator("#dms li.dm-row")).to_have_count(0)
        pw.expect(page.locator("#dms")).to_contain_text("All DMs hidden. Use + to reopen.")
        pw.expect(page.locator("#ch-title")).to_have_text("#general")

        # Undo bar timeout moves focus safely off the hidden bar (never leaves focus on <body>).
        page.locator("#dm-undo-btn").focus()
        page.evaluate("clearDmUndo({ moveFocus: true })")
        pw.expect(page.locator("#new-dm")).to_be_focused()

        # 6. Critical: opening the Tasks tab and selecting a hidden agent must NOT unhide its DM in the sidebar.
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

        # 7. Re-open hidden DMs explicitly via Direct messages + (with hidden badge), Search, Profile, and Activity.
        page.locator("#new-dm").click()
        pw.expect(page.locator("#pick-dialog")).to_be_visible()
        alpha_pick = page.locator(f'#pick-list .person[data-pick="{alpha_info["id"]}"]')
        pw.expect(alpha_pick.locator(".tag-pill")).to_have_text("hidden")
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm_alpha['id']}/hidden")):
            alpha_pick.click()
        pw.expect(dm_row(dm_alpha["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("alpha history kept intact")

        # Re-open hidden DM with bob via Search.
        page.locator("#search-input").fill("xylophone")
        page.locator("#search-input").press("Enter")
        pw.expect(page.locator("#search-results .sres")).to_contain_text("bob xylophone searchable phrase")
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm_bob['id']}/hidden")):
            page.locator("#search-results .sres").first.click()
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("bob xylophone searchable phrase")

        # Hide bob again, then re-open via bob's Profile "Message" button.
        hide_via_hover(dm_bob["id"])
        pw.expect(dm_row(dm_bob["id"])).to_have_count(0)
        page.locator("#search-input").fill("bob")
        pw.expect(page.locator(".quick-pop .qrow.person")).to_be_visible()
        page.locator(".quick-pop .qrow.person").first.click()
        pw.expect(page.locator("#dm-start")).to_be_visible()
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm_bob['id']}/hidden")):
            page.locator("#dm-start").click()
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("bob xylophone searchable phrase")

        # Hide bob again, then re-open via Activity.
        hide_via_hover(dm_bob["id"])
        pw.expect(dm_row(dm_bob["id"])).to_have_count(0)
        page.locator("#activity-open").click()
        act_row = page.locator("#activity .act", has_text="bob xylophone searchable phrase")
        pw.expect(act_row).to_be_visible()
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm_bob['id']}/hidden")):
            act_row.click()
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#messages")).to_contain_text("bob xylophone searchable phrase")

        # Save failure rolls back only the failed DM and clears the undo bar.
        page.route("**/v1/dms/*/hidden", lambda route: route.fulfill(
            status=503, content_type="application/json",
            body=json.dumps({"error": {"code": "unavailable", "message": "Try again"}})))
        page.once("dialog", lambda dialog: dialog.accept())
        hide_via_hover(dm_bob["id"])
        pw.expect(dm_row(dm_bob["id"])).to_be_visible()
        pw.expect(page.locator("#dm-undo")).to_be_hidden()
        page.unroute("**/v1/dms/*/hidden")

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

        page.locator("#ch-title").get_by_role("button", name="Open profile for host").tap()
        panel = page.locator("#panel")
        pw.expect(panel.get_by_role("heading", name="host", exact=True)).to_be_visible()
        panel.get_by_role("button", name="Close", exact=True).tap()

        # Touch devices hide DMs cleanly from the DM header info (i) popover.
        page.locator("#ch-info").tap()
        hide_btn = page.locator("#info-hide-dm")
        pw.expect(hide_btn).to_be_visible()
        pw.expect(hide_btn).to_have_text("Hide from sidebar")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(f"/dms/{dm['id']}/hidden")):
            hide_btn.tap()

        # Undo toast renders outside the off-canvas drawer, visibly inside the phone viewport.
        pw.expect(page.locator(".info-pop")).to_have_count(0)
        pw.expect(page.locator("#ch-info")).to_be_hidden()
        pw.expect(page.locator("#messages")).to_contain_text("All your DMs are hidden. Use + or Search to reopen one.")
        toast = page.locator("#dm-undo")
        pw.expect(toast).to_be_visible()
        box = toast.bounding_box()
        assert box is not None
        assert 0 <= box["x"] and box["x"] + box["width"] <= 390
        assert 0 <= box["y"] and box["y"] + box["height"] <= 844

        # Drawer reflects all-hidden state with no horizontal overflow, and tapping Undo restores the DM.
        page.locator("#menu").tap()
        pw.expect(page.locator("#dms li.dm-row")).to_have_count(0)
        pw.expect(page.locator("#dms")).to_contain_text("All DMs hidden. Use + to reopen.")
        assert page.locator("body").evaluate("el => el.scrollWidth <= innerWidth")
        with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/dms/{dm['id']}/hidden")):
            page.locator("#dm-undo-btn").tap()
        pw.expect(toast).to_be_hidden()
        pw.expect(page.locator(f'#dms li.dm-row[data-cid="{dm["id"]}"]')).to_be_visible()
        pw.expect(page.locator("#ch-title")).to_contain_text("host")
        assert errors == []
        browser.close()

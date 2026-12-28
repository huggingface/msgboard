"""Personal sidebar groups exercised in the real desktop and touch UI."""

import json
import os
import re

import pytest


def test_channel_groups_desktop_touch_order_and_save_failures(env, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    _, token, reader = env.human("person-a")
    _, _, writer = env.human("person-b")
    env.op.create_channel("general")
    channels = [writer.create_channel(name) for name in ("dev-msgboard", "dev-runtime", "papers")]
    cid, runtime, papers = [c["id"] for c in channels]
    secret = writer.create_channel("invisible-channel", private=True)
    dm = reader.open_dm(writer.me()["id"])
    writer.post(cid, "@person-a please check")
    writer.post(runtime, "@person-a a second question")
    # This layout test deliberately includes channels the reader has not joined.
    with env.http(token) as h:
        assert h.put("/me/prefs", json={"hide_unjoined": False}).status_code == 200
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
                                    args=["--host-resolver-rules=MAP msgboard.test 127.0.0.1", "--no-proxy-server"])
        context = browser.new_context(viewport={"width": 1160, "height": 850})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        context.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        # A real LAN-style HTTP origin has no secure-context randomUUID API.
        browser_url = env.url.replace("127.0.0.1", "msgboard.test")
        page.goto(browser_url + "/#general")
        assert page.evaluate("window.isSecureContext") is False
        assert page.evaluate("typeof crypto.randomUUID") == "undefined"
        pw.expect(page.locator("#ch-title")).to_have_text("#general")

        def menu(label):
            page.get_by_role("button", name=label, exact=True).click()

        def create_group(name):
            menu("New channel or group")
            page.get_by_role("menuitem", name="New group…", exact=True).click()
            page.locator("#group-name").fill(name)
            page.locator("#group-save").click()
            pw.expect(page.locator("#group-dialog")).not_to_be_visible()

        def move(name, group):
            menu("Move " + name + " to group")
            with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                page.get_by_role("menuitem", name=group, exact=True).click()

        create_group("Engineering")
        create_group("Research")
        move("dev-msgboard", "Engineering")
        move("dev-runtime", "Engineering")
        move("papers", "Research")
        group = page.locator(".channel-group").filter(has=page.locator(".group-name", has_text="Engineering"))
        pw.expect(group.locator("li[data-cid]")).to_have_count(2)
        # Real HTML drag: between groups, back into a collapsed group, and within a group.
        page.locator(f'li[data-cid="{runtime}"]').drag_to(page.get_by_role("button", name="Research", exact=True))
        pw.expect(group.locator("li[data-cid]")).to_have_count(1)
        page.get_by_role("button", name="Engineering", exact=True).click()
        # Moving with the keyboard must leave focus at the visible destination.
        options = page.get_by_role("button", name="Move dev-runtime to group", exact=True)
        options.focus(); options.press("Enter")
        page.get_by_role("menuitem", name="Engineering", exact=True).press("Enter")
        pw.expect(group.locator(".group-toggle")).to_be_focused()
        page.keyboard.press("Tab")
        pw.expect(group.locator(".group-options")).to_be_focused()
        group.locator(".group-toggle").click()
        move("dev-runtime", "Research")
        group.locator(".group-toggle").click()
        page.locator(f'li[data-cid="{runtime}"]').drag_to(group.locator(".group-toggle"))
        pw.expect(group.locator(".group-toggle")).to_have_attribute("aria-expanded", "false")
        pw.expect(group.locator(".group-toggle .count")).to_have_text("2")
        page.screenshot(path=str(tmp_path / "groups-collapsed.png"))
        group.locator(".group-toggle").click()
        source, target = page.locator(f'li[data-cid="{runtime}"]'), page.locator(f'li[data-cid="{cid}"]')
        source.drag_to(target, target_position={"x": 50, "y": 2})
        pw.expect(group.locator("li[data-cid]").first).to_have_attribute("data-cid", str(runtime))
        page.screenshot(path=str(tmp_path / "groups-desktop.png"))
        # Native dragging also reorders entire groups.
        page.get_by_role("button", name="Research", exact=True).drag_to(group.locator(".group-head"), target_position={"x": 40, "y": 2})
        pw.expect(page.locator(".group-name").first).to_have_text("Research")
        group.locator(".group-head").drag_to(page.locator(".group-head").first, target_position={"x": 40, "y": 2})
        pw.expect(page.locator(".group-name").first).to_have_text("Engineering")
        # Arrow-key menu navigation, group order and escaped names.
        menu("Research group options")
        page.get_by_role("menuitem", name="Rename group…", exact=True).press("Enter")
        page.locator("#group-name").fill("Research <notes>")
        page.locator("#group-save").click()
        pw.expect(page.get_by_role("button", name="Research <notes>", exact=True)).to_be_visible()
        page.get_by_role("button", name="Research <notes> group options", exact=True).click()
        page.get_by_role("menuitem", name="Rename group…", exact=True).press("ArrowDown")
        page.keyboard.press("Enter")  # Move up
        pw.expect(page.locator(".group-name").first).to_have_text("Research <notes>")
        page.reload()
        pw.expect(page.locator(".group-name").first).to_have_text("Research <notes>")
        pw.expect(group.locator("li[data-cid]").first).to_have_attribute("data-cid", str(runtime))
        # Archived channels respect the same sidebar filter inside groups.
        writer.update_channel(papers, archived=True)
        with env.http(token) as h:
            assert h.put("/me/prefs", json={"hide_archived": True}).status_code == 200
        page.reload()
        pw.expect(page.locator(f'#channels li[data-cid="{papers}"]')).to_have_count(0)
        page.locator("#show-archived").check()
        pw.expect(page.locator(f'#channels li[data-cid="{papers}"]')).to_be_visible()
        # Failed writes roll back the visual layout instead of leaving an unsaved group.
        page.route("**/v1/me/prefs", lambda route: route.fulfill(status=503, json={"error": {"code": "unavailable", "message": "Try again"}}))
        page.once("dialog", lambda dialog: dialog.accept())
        group.locator(".group-toggle").click()
        pw.expect(group.locator(".group-toggle")).to_have_attribute("aria-expanded", "true")
        page.unroute("**/v1/me/prefs")
        # A real delayed response cannot erase a newer collapse choice.
        responses = []
        def hold_first(route):
            if not responses:
                # APIRequestContext does not use Chromium's hostname resolver.
                response = route.fetch(url=route.request.url.replace(browser_url, env.url))
                responses.append((route, response))
            else:
                route.continue_()
        page.route("**/v1/me/prefs", hold_first)
        with page.expect_request(lambda r: r.method == "PUT" and r.url.endswith("/me/prefs")):
            group.locator(".group-toggle").click()
        pw.expect(group.locator(".group-toggle")).to_have_attribute("aria-expanded", "false")
        group.locator(".group-toggle").click()
        assert responses
        route, response = responses[0]
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")
                                  and any(g["name"] == "Engineering" and not g["collapsed"]
                                          for g in r.request.post_data_json["channel_groups"])):
            route.fulfill(response=response)
        page.unroute("**/v1/me/prefs")
        pw.expect(group.locator(".group-toggle")).to_have_attribute("aria-expanded", "true")
        page.reload()
        pw.expect(group.locator(".group-toggle")).to_have_attribute("aria-expanded", "true")
        # Only a channel with unread messages offers "Mark as read".
        page.locator("#activity-open").click()
        pw.expect(page.locator("#activity .act.unread")).to_have_count(2)
        row = page.locator(f'#channels li[data-cid="{cid}"]')
        mark_read = page.get_by_role("menuitem", name="Mark as read", exact=True)
        row.click(button="right")
        mark_read.click()
        pw.expect(row.locator(".unread")).to_have_count(0)
        pw.expect(page.locator("#activity .act.unread")).to_have_count(1)
        assert next(c for c in reader.list_channels() if c["id"] == cid)["unread"] == 0
        row.click(button="right")
        pw.expect(page.get_by_role("menuitem", name="New group…", exact=True)).to_be_visible()
        pw.expect(mark_read).to_have_count(0)
        page.keyboard.press("Escape")
        # Touch menu is visible and lets another browser move channels without dragging.
        touch = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        touch.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        touch.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        mobile = touch.new_page()
        mobile.on("pageerror", lambda error: errors.append(str(error)))
        mobile.goto(browser_url + "/#general")
        mobile.locator("#menu").tap()
        options = mobile.get_by_role("button", name="Move papers to group", exact=True)
        pw.expect(options).to_have_css("opacity", "1")
        options.tap()
        mobile.get_by_role("menuitem", name="Engineering", exact=True).tap()
        mobile.screenshot(path=str(tmp_path / "groups-phone.png"))
        engineering = mobile.locator(".channel-group").filter(has=mobile.locator(".group-name", has_text="Engineering"))
        pw.expect(engineering.locator(f'li[data-cid="{papers}"]')).to_be_visible()
        mobile.get_by_role("button", name="Engineering group options", exact=True).tap()
        mobile.once("dialog", lambda dialog: dialog.accept())
        mobile.get_by_role("menuitem", name="Remove group", exact=True).tap()
        pw.expect(mobile.locator(f'#channels-ungrouped li[data-cid="{papers}"]')).to_be_visible()
        assert mobile.locator("body").evaluate("el => el.scrollWidth <= innerWidth")
        # Saved layout cannot expose a hidden channel or pull a DM out of Direct messages.
        prefs = reader.me()["prefs"]
        prefs["channel_groups"][0]["channels"] = [secret["id"], dm["id"]]
        with env.http(token) as h:
            assert h.put("/me/prefs", json={"channel_groups": prefs["channel_groups"]}).status_code == 200
        mobile.reload()
        mobile.locator("#menu").tap()
        pw.expect(mobile.locator(f'#channels li[data-cid="{secret["id"]}"]')).to_have_count(0)
        pw.expect(mobile.locator("#dms li")).to_have_count(1)
        assert secret["id"] not in [c["id"] for c in reader.list_channels()]
        assert not errors
        browser.close()


def test_swipe_opens_and_closes_the_channel_list_on_phones(env, tmp_path):
    """Phones, like Slack: swipe right pulls the channel list in, swipe left puts it away. Short, vertical,
    cancelled swipes, swipes in places that already scroll sideways or edit text, and wide screens change nothing."""
    pw = pytest.importorskip("playwright.sync_api")
    _, token, owner = env.human("person-a")
    chan = owner.create_channel("swipes")
    msg = owner.post(chan["id"], "a message")
    code = owner.post(chan["id"], "```\n" + "wide " * 120 + "\n```")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def open_page(**kwargs):
            ctx = browser.new_context(**kwargs)
            ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page = ctx.new_page()
            page.goto(env.url + "/#swipes")
            pw.expect(page.locator(f'#messages [data-mid="{code["id"]}"]')).to_be_visible()
            return page, ctx.new_cdp_session(page)

        def swipe(cdp, x0, y0, x1, y1, end="touchEnd"):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x0, "y": y0}]})
            for i in range(1, 9):
                cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
                    {"x": x0 + (x1 - x0) * i / 8, "y": y0 + (y1 - y0) * i / 8}]})
            cdp.send("Input.dispatchTouchEvent", {"type": end, "touchPoints": []})

        page, cdp = open_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        app, aside = page.locator("#app"), page.locator("aside")

        def closed():   # not open, and done sliding away (it animates back for .15 s)
            pw.expect(app).not_to_have_class(re.compile(r"\bnav\b"))
            page.wait_for_function("document.querySelector('aside').getBoundingClientRect().right <= 0")
        text = page.locator(f'#messages [data-mid="{msg["id"]}"] .body')
        y = text.bounding_box()["y"] + 5
        swipe(cdp, 40, y, 330, y)
        pw.expect(app).to_have_class(re.compile(r"\bnav\b"))
        page.screenshot(path=str(tmp_path / "swipe-open.png"))
        swipe(cdp, 330, 400, 20, 400)
        closed()
        # nothing happens for: a short move, a mostly vertical one, a cancelled one (on empty space below the
        # messages, since a tap on a message opens its thread)
        for start, stop, end in [((40, 450), (55, 450), "touchEnd"), ((60, 450), (140, 700), "touchEnd"),
                                 ((40, 450), (330, 450), "touchCancel")]:
            swipe(cdp, *start, *stop, end=end)
            closed()
            assert aside.evaluate("a => a.style.transform === '' && a.style.transition === ''"), (start, stop, end)
        # a second finger mid-swipe ends it: the list goes back, with no drag styles left behind
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": 40, "y": 450}]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": 200, "y": 450}]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": 200, "y": 450}, {"x": 250, "y": 600}]})
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        closed()
        assert aside.evaluate("a => a.style.transform === '' && a.style.transition === '' && a.style.boxShadow === ''")
        # nor where sideways already means something: the message box, a wide code block, an open picker
        box = page.locator("#composer textarea").bounding_box()
        swipe(cdp, box["x"] + 20, box["y"] + 10, box["x"] + 300, box["y"] + 10)
        closed()
        pre = page.locator(f'#messages [data-mid="{code["id"]}"] pre')
        pb = pre.bounding_box()
        swipe(cdp, pb["x"] + 20, pb["y"] + 10, pb["x"] + 300, pb["y"] + 10)
        closed()
        page.locator(f'#messages [data-mid="{msg["id"]}"] .actions [data-react-pick]').tap()
        pw.expect(page.locator(".react-pop")).to_be_visible()
        swipe(cdp, 40, 450, 330, 450)
        pw.expect(app).not_to_have_class(re.compile(r"\bnav\b"))
        pw.expect(page.locator("#panel")).to_have_class(re.compile(r"\bhidden\b"))   # no stray taps either
        # a wide screen keeps its sidebar: swipes do nothing there
        wide, wide_cdp = open_page(viewport={"width": 1160, "height": 820}, has_touch=True)
        swipe(wide_cdp, 400, 300, 900, 300)
        pw.expect(wide.locator("#app")).not_to_have_class(re.compile(r"\bnav\b"))
        assert wide.locator("aside").evaluate("a => a.style.transform === ''")
        browser.close()


def test_joined_only_sidebar_and_public_channel_browser(env, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    _, token, sam = env.human("sam")
    _, _, ana = env.human("ana")
    joined = ana.create_channel("design", description="Interface feedback")
    outside = ana.create_channel("research", description="Papers <notes> and experiments")
    named_browse = ana.create_channel("browse", description="A channel whose name matches the browser route")
    archived = ana.create_channel("old-notes")
    secret = ana.create_channel("secret", private=True)
    ana.update_channel(archived["id"], archived=True)
    ana.add_member(joined["id"], sam.me()["id"])
    ana.post(joined["id"], "Design discussion")
    mention = ana.post(outside["id"], "@sam could you check this paper?")
    dm = sam.open_dm(ana.me()["id"])
    groups = [{"id": "work", "name": "Work", "channels": [joined["id"], outside["id"]]},
              {"id": "later", "name": "Later", "channels": [named_browse["id"]]}]
    with env.http(token) as h:
        assert h.put("/me/prefs", json={"channel_groups": groups}).status_code == 200
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def new_page(credential, hash="browse/", **options):
            ctx = browser.new_context(**options)
            ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(credential) + ")")
            ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            tab = ctx.new_page()
            tab.on("pageerror", lambda err: errors.append(str(err)))
            tab.goto(env.url + "/#" + hash)
            return ctx, tab

        ctx, page = new_page(token, "design", viewport={"width": 1100, "height": 800})
        sidebar = page.locator("#channels")
        pw.expect(sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_have_count(0)
        page.locator("#settings-open").click()
        pw.expect(page.locator("#hide-unjoined")).to_be_visible()  # available to non-admins too
        pw.expect(page.locator("#hide-unjoined")).to_be_checked()  # an unset preference defaults on
        with page.expect_response(lambda r: r.url.endswith("/me/prefs") and r.request.method == "PUT"):
            page.locator("#hide-unjoined").uncheck()
        pw.expect(sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_be_visible()
        page.reload()
        pw.expect(page.locator("#hide-unjoined")).not_to_be_checked()  # opt-out survives a reload
        with page.expect_response(lambda r: r.url.endswith("/me/prefs") and r.request.method == "PUT"):
            page.locator("#hide-unjoined").check()
        pw.expect(sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_have_count(0)
        pw.expect(sidebar.locator(f'li[data-cid="{joined["id"]}"]')).to_be_visible()
        pw.expect(page.locator('.channel-group[data-group-id="later"]')).to_have_count(0)
        pw.expect(page.locator(f'#dms li[data-cid="{dm["id"]}"]')).to_be_visible()
        assert ana.me()["prefs"] == {}
        assert mention["id"] in [m["id"] for m in sam.activity()]
        # Failed preference saves restore both the checkbox and the list.
        page.route("**/v1/me/prefs", lambda r: r.fulfill(status=503, json={"error": {"code": "unavailable", "message": "Try again"}}))
        page.once("dialog", lambda d: d.accept())
        page.locator("#hide-unjoined").uncheck()
        pw.expect(page.locator("#hide-unjoined")).to_be_checked()
        pw.expect(sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_have_count(0)
        page.unroute("**/v1/me/prefs")
        page.reload()
        pw.expect(page.locator("#hide-unjoined")).to_be_checked()
        page.screenshot(path=str(tmp_path / "joined-setting.png"))
        page.locator(f'[data-side-key="channel-{joined["id"]}"]').click()
        page.locator("#composer textarea").fill("Unsent design draft")
        page.locator("#browse-open").click()
        pw.expect(page.locator("#ch-title")).to_have_text("Browse channels")
        pw.expect(page.locator(".browse-row")).to_have_count(4)
        pw.expect(page.get_by_role("button", name="Preview #secret", exact=True)).to_have_count(0)
        pw.expect(page.locator(f'[data-browse-row="{archived["id"]}"] .browse-status')).to_have_text("Archived")
        page.locator("#browse-filter").fill("<notes>")
        pw.expect(page.locator(".browse-row")).to_have_count(1)
        pw.expect(page.locator(".browse-preview .desc")).to_have_text("Papers <notes> and experiments")
        page.locator(".browse-preview").press("Enter")
        pw.expect(page.locator("#ch-title")).to_have_text("#research")
        pw.expect(sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_be_visible()
        assert next(c for c in sam.list_channels() if c["id"] == outside["id"])["member"] is False
        page.locator(f'[data-side-key="channel-{joined["id"]}"]').click()
        pw.expect(sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_have_count(0)
        pw.expect(page.locator("#composer textarea")).to_have_value("Unsent design draft")
        # A real stale channel response cannot undo a completed Join.
        held = []
        old_channels = page.request.get(env.url + "/v1/channels", headers={"Authorization": "Bearer " + token})
        assert old_channels.ok
        def hold_old_channels(route):
            if not held:
                held.append((route, old_channels))
            else:
                route.continue_()
        page.route("**/v1/channels", hold_old_channels)
        with page.expect_request(lambda r: r.url.endswith("/v1/channels")):
            page.locator("#browse-open").click()
        assert held
        row = page.locator(f'[data-browse-row="{named_browse["id"]}"]')
        row.get_by_role("button", name="Join #browse", exact=True).focus()
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/v1/channels")):
            row.get_by_role("button", name="Join #browse", exact=True).press("Enter")
        pw.expect(row.locator(".browse-status")).to_have_text("✓ Joined")
        pw.expect(row.get_by_role("button", name="Preview #browse", exact=True)).to_be_focused()
        for route, response in held:
            route.fulfill(response=response)
        page.unroute("**/v1/channels")
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        pw.expect(row.locator(".browse-status")).to_have_text("✓ Joined")
        pw.expect(sidebar.locator(f'li[data-cid="{named_browse["id"]}"]')).to_be_visible()
        # The reserved #browse/ route does not steal a real channel named browse.
        row.get_by_role("button", name="Preview #browse", exact=True).click()
        pw.expect(page.locator("#ch-title")).to_have_text("#browse")
        assert page.url.endswith("#browse")
        # Posting from a preview still uses the existing auto-join behavior.
        page.locator("#browse-open").click()
        page.get_by_role("button", name="Preview #research", exact=True).click()
        page.locator("#composer textarea").fill("Joining through a normal message")
        page.locator("#composer").get_by_role("button", name="Send", exact=True).click()
        pw.expect(page.locator("#composer textarea")).to_have_value("")
        page.locator(f'[data-side-key="channel-{joined["id"]}"]').click()
        pw.expect(sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_be_visible()
        assert sam.me()["prefs"]["channel_groups"][0]["channels"] == groups[0]["channels"]
        # Another device gets the preference; phone browsing and joining use the same controls.
        ana.create_channel("support")
        touch, mobile = new_page(token, viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        pw.expect(mobile.locator("#ch-title")).to_have_text("Browse channels")
        mobile.get_by_role("button", name="Join #support", exact=True).tap()
        pw.expect(mobile.locator('.browse-row').filter(has=mobile.get_by_role("button", name="Preview #support", exact=True)).locator(".browse-status")).to_have_text("✓ Joined")
        mobile.locator("#browse-filter").fill("research")
        pw.expect(mobile.locator(".browse-row")).to_have_count(1)
        mobile.screenshot(path=str(tmp_path / "browse-phone.png"))
        assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth")
        mobile.locator("#menu").tap()
        mobile.locator("#settings-open").tap()
        pw.expect(mobile.locator("#hide-unjoined")).to_be_checked()
        # Even an admin's directory contains public channels only; read-only users get no Join.
        admin, admin_page = new_page(env.op.token)
        pw.expect(admin_page.locator(".browse-row")).to_have_count(5)
        pw.expect(admin_page.get_by_role("button", name="Preview #secret", exact=True)).to_have_count(0)
        # An explicit admin opt-in still reveals observed private channels under the default.
        admin_sidebar = admin_page.locator("#channels")
        pw.expect(admin_sidebar.locator(f'li[data-cid="{secret["id"]}"]')).to_have_count(0)
        admin_page.locator("#settings-open").click()
        pw.expect(admin_page.locator("#hide-unjoined")).to_be_checked()
        with admin_page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/v1/me/prefs")):
            admin_page.locator("#show-private").check()
        pw.expect(admin_sidebar.locator(f'li[data-cid="{secret["id"]}"]')).to_be_visible()
        pw.expect(admin_sidebar.locator(f'li[data-cid="{outside["id"]}"]')).to_have_count(0)
        admin_page.reload()
        pw.expect(admin_sidebar.locator(f'li[data-cid="{secret["id"]}"]')).to_be_visible()
        admin_page.locator("#settings-open").click()
        admin_page.locator("#show-private").uncheck()
        pw.expect(admin_sidebar.locator(f'li[data-cid="{secret["id"]}"]')).to_have_count(0)
        _, viewer_token, _ = env.human("viewer", role="viewer")
        readonly, viewer_page = new_page(viewer_token)
        pw.expect(viewer_page.locator(".browse-row")).to_have_count(5)
        pw.expect(viewer_page.locator("[data-browse-join]")).to_have_count(0)
        assert not errors
        for context in [ctx, touch, admin, readonly]:
            context.close()
        browser.close()


def test_stale_page_keeps_an_agents_move_and_picks_it_up(env):
    """A page loaded before an agent filed a channel neither overwrites that move nor keeps showing the old layout."""
    pw = pytest.importorskip("playwright.sync_api")
    _, token, owner = env.human("person-a")
    _, _, bot = env.agent("filer", owner=owner)
    first, second, third, fourth = (owner.create_channel(name)["id"] for name in ("first", "second", "third", "fourth"))
    with env.http(token) as h:
        assert h.put("/me/prefs", json={"channel_groups": [{"id": "eng", "name": "Engineering", "channels": []},
                                                           {"id": "res", "name": "Research", "channels": []}],
                                        "channel_order": [first, second, third, fourth]}).status_code == 200
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1160, "height": 850})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = ctx.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(env.url + "/#first")
        pw.expect(page.locator("#ch-title")).to_have_text("#first")
        research = page.locator('.channel-group[data-group-id="res"]')
        engineering = page.locator('.channel-group[data-group-id="eng"]')
        bot.move_channel_to_group(first, "res")
        with env.http(token) as h:   # another tab reorders, sending the groups it saw with their revision
            prefs = h.get("/me").json()["prefs"]
            assert h.put("/me/prefs", json={"channel_groups": prefs["channel_groups"], "channel_order": [first, second, fourth, third],
                                            "channel_groups_rev": prefs["channel_groups_rev"]}).status_code == 200
        # The page's save is refused as stale (409), then re-applied on top of both newer saves.
        page.get_by_role("button", name="Move second to group", exact=True).click()
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs") and r.ok):
            page.get_by_role("menuitem", name="Engineering", exact=True).click()
        prefs = owner.me()["prefs"]
        assert {g["id"]: g["channels"] for g in prefs["channel_groups"]} == {"eng": [second], "res": [first]}
        assert prefs["channel_order"] == [first, fourth, third, second]
        pw.expect(research.locator(f'li[data-cid="{first}"]')).to_be_visible()
        pw.expect(engineering.locator(f'li[data-cid="{second}"]')).to_be_visible()
        # Coming back to the tab shows a move made in the meantime, without a reload.
        bot.move_channel_to_group(second, "res")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        pw.expect(research.locator(f'li[data-cid="{second}"]')).to_be_visible()
        assert not errors
        browser.close()

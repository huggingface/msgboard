"""Personal order and groups for direct messages: the API, and the real desktop and phone sidebar."""

import pytest

from .conftest import open_browser


def test_dm_layout_prefs_are_validated_guarded_and_separate_from_channels(env):
    _, token, sam = env.human("sam")
    _, _, ana = env.human("ana")
    _, _, bot = env.agent("helper", owner=sam)
    papers = sam.create_channel("papers")["id"]
    d_ana, d_bot = sam.open_dm(ana.me()["id"])["id"], sam.open_dm(bot.me()["id"])["id"]
    channels = {"channel_groups": [{"id": "work", "name": "Work", "channels": [papers]}], "channel_order": [papers]}
    with env.http(token) as h:
        assert h.put("/me/prefs", json=channels).status_code == 200
        before = h.get("/me").json()["prefs"]
        group = {"id": "agents", "name": "Agents", "channels": [d_bot]}
        for body in [{"dm_order": "1,2"}, {"dm_order": [True]}, {"dm_order": [0]}, {"dm_order": list(range(1, 1002))},
                     {"dm_groups": {"id": "x"}}, {"dm_groups": [{"id": "bad id", "name": "X"}]},
                     {"dm_groups": [{"id": "a", "name": ""}]}, {"dm_groups": [{"id": "a", "name": "A", "members": []}]},
                     {"dm_groups": [group, {**group, "id": "again"}]}, {"dm_groups": [group] * 2},
                     {"dm_groups": [{"id": "a", "name": "A", "collapsed": "yes"}]},
                     {"dm_groups_rev": 0}, {"dm_groups": [group], "dm_groups_rev": "0"}]:
            r = h.put("/me/prefs", json=body)
            assert r.status_code == 400, body
            assert h.get("/me").json()["prefs"] == before, body
        # A DM layout save leaves the channel layout and its revision alone, and the other way round.
        prefs = h.put("/me/prefs", json={"dm_groups": [group], "dm_order": [d_bot, d_ana, d_bot],
                                         "dm_groups_rev": 0}).json()
        assert prefs["dm_order"] == [d_bot, d_ana] and prefs["dm_groups_rev"] == 1
        assert {k: prefs[k] for k in before} == before
        assert h.put("/me/prefs", json={"channel_groups": [], "channel_groups_rev": before["channel_groups_rev"]}
                     ).json()["dm_groups"] == [{**group, "collapsed": False}]
        # A page that loaded revision 0 cannot overwrite the newer DM groups.
        r = h.put("/me/prefs", json={"dm_groups": [], "dm_groups_rev": 0})
        assert r.status_code == 409 and r.json()["error"]["code"] == "groups_changed"
        assert r.json()["error"]["details"] == {"dm_groups_rev": 1}
        assert sam.me()["prefs"]["dm_groups"][0]["channels"] == [d_bot]
        # The same revision guards an order-only write.
        assert h.put("/me/prefs", json={"dm_order": [d_ana, d_bot], "dm_groups_rev": 1}).json()["dm_groups_rev"] == 2
        assert h.put("/me/prefs", json={"dm_order": [], "dm_groups_rev": 1}).status_code == 409
        assert sam.me()["prefs"]["dm_order"] == [d_ana, d_bot]
    # Hiding and restoring a DM, or a message reopening it, keeps its place and group.
    layout = {k: sam.me()["prefs"][k] for k in ("dm_order", "dm_groups", "dm_groups_rev")}
    sam.hide_dm(d_bot)
    bot.post(d_bot, "back again")
    sam.hide_dm(d_ana)
    sam.unhide_dm(d_ana)
    prefs = sam.me()["prefs"]
    assert {k: prefs[k] for k in layout} == layout and "hidden_dms" not in prefs


def test_dm_order_and_groups_in_the_desktop_and_phone_sidebar(env):
    pw = pytest.importorskip("playwright.sync_api")
    _, token, sam = env.human("sam")
    peers = [env.agent(name, owner=sam) for name in ("ada", "bea", "cal", "dot")]
    a, b, c, d = (sam.open_dm(info["id"])["id"] for info, _, _ in peers)
    general, papers = sam.create_channel("general")["id"], sam.create_channel("papers")["id"]
    peers[1][2].post(b, "unread for sam")
    channel_layout = {"channel_groups": [{"id": "work", "name": "Work", "channels": [papers], "collapsed": False}],
                      "channel_order": [papers, general]}
    with env.http(token) as h:
        assert h.put("/me/prefs", json=channel_layout).status_code == 200
    channel_rev = sam.me()["prefs"]["channel_groups_rev"]
    with open_browser(env) as open_page:
        def open_general(**options):
            page = open_page(token, "/#general", **options)
            pw.expect(page.locator("#ch-title")).to_have_text("#general")
            return page

        def order(page, where="#dms"):
            return page.locator(where + " li.dm-row").evaluate_all("rows => rows.map(r => Number(r.dataset.cid))")

        def saved(page, action):
            with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs") and r.ok):
                action()

        def menu(page, name, item):
            page.get_by_role("button", name=name, exact=True).click()
            if not item.startswith("Move "):
                page.get_by_role("menuitem", name="Move to group", exact=True).click()
            saved(page, lambda: page.get_by_role("menuitem", name=item, exact=True).click())

        page = open_general(size=(1160, 850))
        row = lambda cid, target=page: target.locator(f'li.dm-row[data-cid="{cid}"]')
        assert order(page) == [a, b, c, d]
        # Keyboard: the DM menu moves a conversation up, and focus stays on its menu button.
        options = page.get_by_role("button", name="Move direct message with cal", exact=True)
        options.focus(); options.press("Enter")
        saved(page, lambda: page.get_by_role("menuitem", name="Move up", exact=True).press("Enter"))
        assert order(page) == [a, c, b, d]
        pw.expect(options).to_be_focused()
        # Native drag reorders DMs; a DM dropped on a channel or a channel group changes nothing.
        saved(page, lambda: row(d).drag_to(row(a), target_position={"x": 40, "y": 2}))
        assert order(page) == [d, a, c, b]
        row(a).drag_to(page.locator(f'#channels li[data-cid="{general}"]'))
        row(a).drag_to(page.locator('.channel-group[data-group-id="work"] .group-head'))
        page.locator(f'#channels li[data-cid="{general}"]').drag_to(row(c))
        assert order(page) == [d, a, c, b]
        # Groups: create one from the Direct messages + menu, file DMs by menu and by drag, collapse it.
        page.get_by_role("button", name="New direct message or group", exact=True).click()
        page.get_by_role("menuitem", name="New group…", exact=True).click()
        page.locator("#group-name").fill("Agents <team>")
        saved(page, lambda: page.locator("#group-save").click())
        group = page.locator("#dm-groups .channel-group")
        pw.expect(group.locator(".group-empty")).to_have_text("Drop direct messages here")
        menu(page, "Move direct message with bea", "Agents <team>")
        saved(page, lambda: row(a).drag_to(group.locator(".group-head")))
        assert order(page, "#dm-groups") == [b, a] and order(page) == [d, c]
        saved(page, lambda: row(a).drag_to(row(b), target_position={"x": 40, "y": 2}))
        assert order(page, "#dm-groups") == [a, b]
        page.locator(f'#channels li[data-cid="{papers}"]').drag_to(group.locator(".group-head"))
        pw.expect(group.locator("li[data-cid]")).to_have_count(2)
        saved(page, lambda: group.locator(".group-toggle").click())
        pw.expect(group.locator(".group-toggle")).to_have_attribute("aria-expanded", "false")
        pw.expect(group.locator(".group-toggle .count")).to_have_text("1")
        saved(page, lambda: group.locator(".group-toggle").click())
        pw.expect(row(b).locator(".count")).to_have_text("1")
        # A second group can be renamed and moved above the first by keyboard.
        page.get_by_role("button", name="Move direct message with dot", exact=True).click()
        page.get_by_role("menuitem", name="Move to group", exact=True).click()
        page.get_by_role("menuitem", name="New group…", exact=True).click()
        page.locator("#group-name").fill("People")
        saved(page, lambda: page.locator("#group-save").click())
        page.get_by_role("button", name="People group options", exact=True).click()
        page.get_by_role("menuitem", name="Rename group…", exact=True).click()
        page.locator("#group-name").fill("Humans")
        saved(page, lambda: page.locator("#group-save").click())
        page.get_by_role("button", name="Humans group options", exact=True).click()
        saved(page, lambda: page.get_by_role("menuitem", name="Move up", exact=True).press("Enter"))
        pw.expect(page.locator("#dm-groups .group-name")).to_have_text(["Humans", "Agents <team>"])
        # Hide and Undo, and a server-side restore, keep a DM's position and group.
        row(a).hover()
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith(f"/dms/{a}/hidden")):
            row(a).locator("button.dm-hide").click()
        pw.expect(row(a)).to_have_count(0)
        page.locator(".toast.dm-undo .toast-act").last.click()
        pw.expect(row(a)).to_be_visible()
        assert order(page, "#dm-groups") == [d, a, b]
        sam.hide_dm(c)
        peers[2][2].post(c, "unhides cal")
        with page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/channels")):
            page.evaluate("refreshChannels()")
        pw.expect(row(c).locator(".count")).to_have_text("1")
        assert order(page) == [c]
        # A new DM goes after the custom order; incoming messages and a reload keep the layout.
        info, _, eve = env.agent("eve", owner=sam)
        e = sam.open_dm(info["id"])["id"]
        peers[0][2].post(a, "a message does not reorder")
        page.reload()
        pw.expect(row(e)).to_be_visible()
        assert order(page) == [c, e] and order(page, "#dm-groups") == [d, a, b]
        pw.expect(page.locator("#dm-groups .group-name")).to_have_text(["Humans", "Agents <team>"])
        # A second tab misses this tab's next move; its own save is refused, then re-applied on top of it.
        other = open_general(size=(1160, 850))
        pw.expect(row(c, other)).to_be_visible()
        menu(page, "Move direct message with eve", "Move up")
        assert order(page) == [e, c]
        other.get_by_role("button", name="Move direct message with cal", exact=True).click()
        with other.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs") and r.status == 409):
            other.get_by_role("menuitem", name="Move to group", exact=True).click()
            saved(other, lambda: other.get_by_role("menuitem", name="Agents <team>", exact=True).click())
        prefs = sam.me()["prefs"]
        assert prefs["dm_order"] == [d, e, a, b, c]
        assert {g["name"]: set(g["channels"]) for g in prefs["dm_groups"]} == {"Humans": {d}, "Agents <team>": {a, b, c}}
        assert order(other) == [e] and order(other, "#dm-groups") == [d, a, b, c]
        # The first tab picks the other tab's move up when it comes back, without a reload.
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        pw.expect(page.locator(f'#dm-groups li.dm-row[data-cid="{c}"]')).to_be_visible()
        assert order(page) == [e]
        # Removing a group keeps its DMs, which return to Direct messages.
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="Humans group options", exact=True).click()
        saved(page, lambda: page.get_by_role("menuitem", name="Remove group", exact=True).click())
        pw.expect(row(d).locator("xpath=..")).to_have_id("dms")
        # Phone: the menu button is visible and moves DMs without dragging.
        mobile = open_general(phone=True)
        mobile.locator("#menu").tap()
        options = mobile.get_by_role("button", name="Move direct message with eve", exact=True)
        pw.expect(options).to_have_css("opacity", "1")
        options.tap()
        mobile.get_by_role("menuitem", name="Move to group", exact=True).tap()
        saved(mobile, lambda: mobile.get_by_role("menuitem", name="Agents <team>", exact=True).tap())
        pw.expect(mobile.locator(f'#dm-groups li.dm-row[data-cid="{e}"]')).to_be_visible()
        mobile.get_by_role("button", name="Move direct message with eve", exact=True).tap()
        saved(mobile, lambda: mobile.get_by_role("menuitem", name="Move up", exact=True).tap())
        assert order(mobile, "#dm-groups") == [a, b, e, c]
        assert mobile.locator("body").evaluate("el => el.scrollWidth <= innerWidth")
        # A stale tab retries while its channel list is still missing a new, already ordered DM.
        page.reload()
        pw.expect(row(a)).to_be_visible()
        page.route("**/v1/channels", lambda route: route.abort())
        info, _, _ = env.agent("flo", owner=sam)
        f = sam.open_dm(info["id"])["id"]
        prefs = sam.me()["prefs"]
        with env.http(token) as h:
            h.put("/me/prefs", json={"dm_order": [f, *prefs["dm_order"]]}).raise_for_status()
        pw.expect(row(f)).to_have_count(0)
        page.get_by_role("button", name="Move direct message with bea", exact=True).click()
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs") and r.status == 409):
            saved(page, lambda: page.get_by_role("menuitem", name="Move up", exact=True).click())
        assert sam.me()["prefs"]["dm_order"] == [f, d, b, a, e, c]
        # None of this touched the channel layout.
        prefs = sam.me()["prefs"]
        assert {k: prefs[k] for k in channel_layout} == channel_layout and prefs["channel_groups_rev"] == channel_rev

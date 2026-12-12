"""The approved Threads page reuses original posts and the normal side-pane composer."""

import json
import os

import pytest

from .test_file_previews import _serve_pinned_cdn

pw = pytest.importorskip("playwright.sync_api")


def test_saved_threads_original_messages_side_pane_and_cross_channel_actions(env, tmp_path):
    _, token, ana = env.human("ana", display_name="Ana")
    _, _, bob = env.human("bob", display_name="Bob")
    alpha = bob.create_channel("alpha")
    zulu = bob.create_channel("zulu")
    a = bob.post(alpha["id"], "**First original post**, with `code`.")
    z = bob.post(zulu["id"], "Second original post")
    own = ana.post(alpha["id"], "My original post without replies")
    bob.post(alpha["id"], "Alpha reply", reply_to=a["id"])
    bob.post(zulu["id"], "Zulu reply", reply_to=z["id"])
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(env.url + "/#alpha")
        pin = page.locator("#panel-pin-thread")
        bell = page.locator("#panel-subscribe")
        for channel, root in [("alpha", a), ("zulu", z), ("alpha", own)]:
            if page.locator("#panel").is_visible():
                page.locator("#panel-close").click()
            page.goto(env.url + "/#" + channel)
            post = page.locator(f'#messages .msg[data-mid="{root["id"]}"]')
            post.hover()
            post.locator(f'[data-thread="{root["id"]}"]').first.click()
            pw.expect(pin).to_be_enabled()
            before = bell.get_attribute("aria-pressed")
            assert pin.bounding_box()["width"] == bell.bounding_box()["width"] == 27
            pin.click()
            pw.expect(pin).to_have_attribute("aria-pressed", "true")
            pw.expect(bell).to_have_attribute("aria-pressed", before)
        page.locator("#panel-close").click()
        page.locator("#threads-open").click()
        pw.expect(page).to_have_url(env.url + "/#threads/")
        roots = page.locator("#messages .msg")
        pw.expect(roots).to_have_count(3)
        pw.expect(page.locator("#messages .threads-unpin")).to_have_count(3)
        assert page.locator(".threads-item").evaluate_all("items=>items.every(e=>getComputedStyle(e).borderBottomWidth==='1px')")
        pw.expect(page.locator(f'#messages [data-mid="{a["id"]}"] strong')).to_have_text("First original post")
        assert [int(i) for i in roots.evaluate_all("rows=>rows.map(r=>r.dataset.mid)")] == [z["id"], a["id"], own["id"]]
        active_sort = page.locator('[data-threads-sort="recent"]')
        for scheme in ["light", "dark"]:
            page.emulate_media(color_scheme=scheme)
            assert active_sort.evaluate("e=>getComputedStyle(e).color!==getComputedStyle(e).backgroundColor"), "Active sort label must remain readable"
        page.emulate_media(color_scheme="light")
        page.locator('[data-threads-sort="channel"]').click()
        assert page.locator(".threads-group").all_text_contents() == ["alpha", "zulu"]
        page.screenshot(path=str(tmp_path / "threads-channel.png"))
        page.locator('[data-threads-sort="recent"]').click()
        # An unchanged account refresh must retain open actions and actual keyboard focus.
        row = page.locator(f'#messages .msg[data-mid="{a["id"]}"]')
        row.hover()
        row.get_by_role("button", name="More actions", exact=True).click()
        action = row.get_by_role("menuitem", name="Copy message text", exact=True)
        action.focus()
        with page.expect_response(lambda r: '/v1/me/threads?limit=100' in r.url):
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        # Both requests run on the same connection; the next browser turn follows the refresh.
        with page.expect_response(lambda r: r.url.endswith('/v1/me')):
            page.evaluate("fetch('v1/me',{headers:{Authorization:'Bearer '+localStorage.getItem('msgboard:token')}})")
        pw.expect(action).to_be_visible()
        pw.expect(action).to_be_focused()
        action.press("Escape")

        def open_thread(root):
            page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
            pw.expect(page.locator(f'#panel-scroll .msg[data-mid="{root["id"]}"]')).to_be_visible()
            pw.expect(page.locator("#messages .open-thread")).to_have_attribute("data-mid", str(root["id"]))

        open_thread(a)
        pw.expect(roots).to_have_count(3)
        field = page.locator("#panel-composer textarea")
        field.fill("Alpha draft")
        open_thread(z)
        pw.expect(field).to_have_value("")
        field.fill("Zulu draft")
        open_thread(a)
        pw.expect(field).to_have_value("Alpha draft")
        field.fill("Reply sent from Threads")
        field.press("Enter")
        pw.expect(page.locator("#panel-scroll")).to_contain_text("Reply sent from Threads")
        sent = ana.read(alpha["id"])["messages"][-1]
        assert sent["body"] == "Reply sent from Threads" and sent["reply_to"] == a["id"]
        assert all(m["body"] != "Reply sent from Threads" for m in ana.read(zulu["id"])["messages"])
        # Actions on the other channel's saved root must not use the open panel's channel.
        second = page.locator(f'#messages .msg[data-mid="{z["id"]}"]')
        second.hover()
        second.get_by_role("button", name="Add reaction", exact=True).click()
        page.locator('.react-pop [data-e="👍"]').first.click()
        pw.expect(second.locator('[data-react="👍"]')).to_have_attribute("aria-pressed", "true")
        assert ana.read(zulu["id"])["messages"][0]["reactions"][0]["emoji"] == "👍"
        open_thread(z)
        first_own = page.locator(f'#messages .msg[data-mid="{own["id"]}"]')
        first_own.hover()
        first_own.get_by_role("button", name="Edit message", exact=True).click()
        editor = first_own.locator("textarea")
        editor.fill("Edited in the other channel")
        editor.press("Enter")
        pw.expect(first_own).to_contain_text("Edited in the other channel")
        assert ana.read(alpha["id"])["messages"][1]["body"] == "Edited in the other channel"
        page.screenshot(path=str(tmp_path / "threads-selected.png"))
        # The overview removes its own selected item without closing the conversation or touching the bell/draft.
        open_thread(a)
        field.fill("Keep this draft while unpinning")
        subscribed = bell.get_attribute("aria-pressed")
        overview_unpin = page.locator(f'.threads-unpin[data-personal-thread-pin="{a["id"]}"]')
        overview_unpin.focus()
        overview_unpin.press("Enter")
        pw.expect(roots).to_have_count(2)
        pw.expect(page.locator(f'#panel-scroll .msg[data-mid="{a["id"]}"]')).to_be_visible()
        pw.expect(field).to_have_value("Keep this draft while unpinning")
        pw.expect(pin).to_have_attribute("aria-pressed", "false")
        pw.expect(bell).to_have_attribute("aria-pressed", subscribed)
        pw.expect(page.locator(".threads-unpin").first).to_be_focused()
        assert not ana.thread_subscription(alpha["id"], a["id"])["pinned"]
        pin.click()
        pw.expect(roots).to_have_count(3)
        # Unpinning the other channel must use that item's channel, and keep this pane and its draft.
        page.locator(f'.threads-unpin[data-personal-thread-pin="{z["id"]}"]').click()
        pw.expect(roots).to_have_count(2)
        pw.expect(field).to_have_value("Keep this draft while unpinning")
        assert not ana.thread_subscription(zulu["id"], z["id"])["pinned"]
        ana.pin_thread(zulu["id"], z["id"])
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        pw.expect(roots).to_have_count(3)
        page.locator("#panel-close").click()
        pw.expect(page.locator("#messages .open-thread")).to_have_count(0)
        # Another device's unpin is reflected on focus, without changing subscriptions.
        ana.pin_thread(alpha["id"], own["id"], False)
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        pw.expect(roots).to_have_count(2)
        page.reload()
        pw.expect(roots).to_have_count(2)
        pw.expect(page.locator('[data-threads-sort="recent"]')).to_have_class("btn ghost small on")
        # A channel actually called 'threads' retains its existing hash; the collection uses #threads/.
        named = bob.create_channel("threads")
        bob.post(named["id"], "This is a channel")
        page.goto(env.url + "/#threads")
        page.reload()  # a full navigation sees the channel created on the other client
        pw.expect(page.locator("#messages")).to_contain_text("This is a channel")
        page.locator("#threads-open").click()
        pw.expect(roots).to_have_count(2)
        # A second browser uses account-saved pins and returns from the full-width thread to the list.
        phone = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        phone.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        mobile = phone.new_page()
        _serve_pinned_cdn(mobile)
        mobile.on("pageerror", lambda e: errors.append(str(e)))
        mobile.goto(env.url + "/#threads/")
        pw.expect(mobile.locator("#messages .msg")).to_have_count(2)
        mobile.screenshot(path=str(tmp_path / "threads-phone-overview.png"))
        mobile.locator(f'.threads-unpin[data-personal-thread-pin="{z["id"]}"]').tap()
        pw.expect(mobile.locator("#messages .msg")).to_have_count(1)
        assert not ana.thread_subscription(zulu["id"], z["id"])["pinned"]
        ana.pin_thread(zulu["id"], z["id"])
        mobile.evaluate("window.dispatchEvent(new Event('focus'))")
        pw.expect(mobile.locator("#messages .msg")).to_have_count(2)
        mobile.locator(f'#messages .replies[data-thread="{a["id"]}"]').tap()
        pw.expect(mobile.locator("#panel")).to_be_visible()
        pw.expect(mobile.locator("#panel-pin-thread")).to_have_attribute("aria-pressed", "true")
        mobile.screenshot(path=str(tmp_path / "threads-phone.png"))
        mobile.locator("#panel-close").tap()
        pw.expect(mobile.locator("#messages .msg")).to_have_count(2)
        assert mobile.evaluate("document.documentElement.scrollWidth <= innerWidth")
        phone.close()
        ctx.close()
        browser.close()
    assert not errors


def test_thread_pin_and_subscription_races_do_not_restore_stale_choices(env):
    _, token, ana = env.human("ana")
    # Return through the sidebar while remaining outside the pinned thread's channel.
    with env.http(token) as h:
        assert h.put("/me/prefs", json={"hide_unjoined": False}).status_code == 200
    _, _, bob = env.human("bob")
    channel = bob.create_channel("race-threads")
    root = bob.post(channel["id"], "Keep this thread")
    bob.post(channel["id"], "One reply", reply_to=root["id"])
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        context.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(env.url + "/#race-threads")
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pin, bell = page.locator("#panel-pin-thread"), page.locator("#panel-subscribe")
        pw.expect(pin).to_be_enabled()
        held = {}

        def hold_subscription(route):
            if route.request.method == "PUT":
                held["sub_response"] = route.fetch()
                held["sub_route"] = route
            else:
                route.continue_()

        page.route("**/subscription", hold_subscription)
        bell.click()
        page.wait_for_function("document.querySelector('#panel-subscribe').disabled")
        # An unrelated actual GET gives the route callback time to collect its real PUT response.
        with page.expect_response(lambda r: r.url.endswith('/v1/me')):
            page.evaluate("fetch('v1/me',{headers:{Authorization:'Bearer '+localStorage.getItem('msgboard:token')}})")
        assert "sub_route" in held
        pin.click()
        pw.expect(pin).to_have_attribute("aria-pressed", "true")
        held["sub_route"].fulfill(response=held["sub_response"])
        pw.expect(bell).to_have_attribute("aria-pressed", "true")
        pw.expect(pin).to_have_attribute("aria-pressed", "true")
        assert ana.thread_subscription(channel["id"], root["id"])["pinned"]
        page.unroute("**/subscription", hold_subscription)
        page.locator("#panel-close").click()

        def hold_saved_list(route):
            if "limit=100" in route.request.url and "list_route" not in held:
                held["list_response"] = route.fetch()
                held["list_route"] = route
            else:
                route.continue_()

        page.route("**/v1/me/threads?*", hold_saved_list)
        page.locator("#threads-open").click()
        with page.expect_response(lambda r: r.url.endswith('/v1/me')):
            page.evaluate("fetch('v1/me',{headers:{Authorization:'Bearer '+localStorage.getItem('msgboard:token')}})")
        assert "list_route" in held
        # Leave, unpin with the real header, then release the older list containing this pin.
        page.locator("#channels button").filter(has=page.get_by_text("race-threads", exact=True)).click()
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pw.expect(pin).to_have_attribute("aria-pressed", "true")
        pin.click()
        pw.expect(pin).to_have_attribute("aria-pressed", "false")
        held["list_route"].fulfill(response=held["list_response"])
        page.unroute("**/v1/me/threads?*", hold_saved_list)
        page.locator("#threads-open").click()
        pw.expect(page.locator("#messages .msg")).to_have_count(0)
        pw.expect(page.locator("#messages")).to_contain_text("No pinned threads yet")
        # An external delete removes the selected conversation, not only its collection row.
        ana.pin_thread(channel["id"], root["id"])
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        pw.expect(page.locator("#messages .msg")).to_have_count(1)
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pw.expect(page.locator("#panel")).to_be_visible()
        # The item can outlive its pin briefly: a fresh thread read must not turn overview Unpin into Pin.
        ana.pin_thread(channel["id"], root["id"], False)
        held.pop("list_route")
        page.route("**/v1/me/threads?*", hold_saved_list)
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pw.expect(pin).to_have_attribute("aria-pressed", "false")
        page.locator(".threads-unpin").click()
        pw.expect(page.locator("#messages .msg")).to_have_count(0)
        assert not ana.thread_subscription(channel["id"], root["id"])["pinned"]
        with page.expect_response(lambda r: r.url.endswith('/v1/me')):
            page.evaluate("fetch('v1/me',{headers:{Authorization:'Bearer '+localStorage.getItem('msgboard:token')}})")
        held["list_route"].fulfill(response=held["list_response"])
        page.unroute("**/v1/me/threads?*", hold_saved_list)
        pin.click()
        pw.expect(page.locator("#messages .msg")).to_have_count(1)
        env.op.delete_message(channel["id"], root["id"])
        page.evaluate("window.dispatchEvent(new Event('focus'))")
        pw.expect(page.locator("#messages .msg")).to_have_count(0)
        pw.expect(page.locator("#panel")).to_be_hidden()
        context.close()
        browser.close()
        assert not errors

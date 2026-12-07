"""The Back button: returns to the places you left in this tab, as you left them, without the browser's history."""
import json
import os

import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_back_returns_to_where_you_were(env):
    _, token, alex = env.human("alex")
    infra = alex.create_channel("infra")
    target = alex.post(infra["id"], "Range requests are merged.")
    design = alex.create_channel("design")
    for i in range(40):
        alex.post(design["id"], f"design note {i}\n\nwith a second paragraph so the channel scrolls")
    link = alex.post(design["id"], f"see {env.url}/#msg/{target['id']} for details")
    for i in range(40):
        alex.post(design["id"], f"later note {i}\n\nwith a second paragraph so the channel scrolls")
    root = alex.post(design["id"], "a thread to come back to")
    alex.post(design["id"], "a reply", reply_to=root["id"])

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = context.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        back = page.locator("#nav-back")
        title = page.locator("#ch-title")
        page.goto(env.url + "/#design")
        pw.expect(page.locator(f'#messages .msg[data-mid="{root["id"]}"]')).to_be_visible()
        pw.expect(back).to_be_hidden()                                   # nowhere to go back to yet
        history = page.evaluate("history.length")

        # follow a link from the middle of #design: Back returns to #design with the same message at the top
        row = page.locator(f'#messages .msg[data-mid="{link["id"]}"]')
        row.scroll_into_view_if_needed()
        page.evaluate(f"""() => {{ const sc = document.getElementById('scroll');
            sc.scrollTop += document.querySelector('.msg[data-mid="{link["id"]}"]').getBoundingClientRect().top - sc.getBoundingClientRect().top; }}""")
        page.wait_for_timeout(300)
        top_before = page.evaluate("""() => { const t = document.getElementById('scroll').getBoundingClientRect().top;
            return [...document.querySelectorAll('#messages .msg[data-mid]')].find(e => e.getBoundingClientRect().bottom > t + 4).dataset.mid; }""")
        row.locator('a[data-internal^="msg/"]').click()
        pw.expect(title).to_contain_text("infra")
        pw.expect(back).to_be_visible()
        pw.expect(back).to_have_attribute("title", "Back to #design")
        back.click()
        pw.expect(title).to_contain_text("design")
        page.wait_for_timeout(300)
        top_after = page.evaluate("""() => { const t = document.getElementById('scroll').getBoundingClientRect().top;
            return [...document.querySelectorAll('#messages .msg[data-mid]')].find(e => e.getBoundingClientRect().bottom > t + 4).dataset.mid; }""")
        assert top_after == top_before
        pw.expect(back).to_be_hidden()

        # an open thread comes back too, and Back walks through several pages in order
        page.locator(f'#messages .msg[data-mid="{root["id"]}"] .replies').click()
        pw.expect(page.locator("#panel")).to_be_visible()
        page.locator("#activity-open").click()
        pw.expect(title).to_have_text("Activity")
        pw.expect(page.locator("#panel")).to_be_hidden()
        page.locator("#threads-open").click()
        pw.expect(title).to_have_text("Threads")
        pw.expect(back).to_have_attribute("title", "Back to Activity")
        back.click()
        pw.expect(title).to_have_text("Activity")
        pw.expect(back).to_have_attribute("title", "Back to #design")
        back.click()
        pw.expect(title).to_contain_text("design")
        pw.expect(page.locator("#panel")).to_be_visible()
        pw.expect(page.locator("#panel-title")).to_have_text("Thread")
        pw.expect(page.locator("#panel .msg").first).to_contain_text("a thread to come back to")
        pw.expect(back).to_be_hidden()

        # the browser's own history is left alone
        assert page.evaluate("history.length") == history
        browser.close()


def _page(browser, env, token):
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
    page = context.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    return context, page


def test_back_keeps_page_state_reading_offset_and_old_threads(env):
    _, token, alex = env.human("alex")
    infra = alex.create_channel("infra")
    old_root = alex.post(infra["id"], "an old thread, long before the latest messages")
    alex.post(infra["id"], "its reply", reply_to=old_root["id"])
    for i in range(205):
        alex.post(infra["id"], f"filler {i}")
    design = alex.create_channel("design")
    long = alex.post(design["id"], "\n\n".join(f"paragraph {i} of a very long post" for i in range(120)))
    root = alex.post(design["id"], "a thread with a channel link: #infra")
    alex.post(design["id"], "needle reply", reply_to=root["id"])
    alex.pin_thread(design["id"], root["id"])
    alex.post(design["id"], "the last message")

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context, page = _page(browser, env, token)
        back, title, panel = page.locator("#nav-back"), page.locator("#ch-title"), page.locator("#panel")
        page.goto(env.url + "/#design")
        pw.expect(page.locator(f'#messages .msg[data-mid="{root["id"]}"]')).to_be_visible()

        # how far into a long post you had read comes back, not only the post
        offset = page.evaluate(f"""() => {{ const sc = document.getElementById('scroll'), el = document.querySelector('.msg[data-mid="{long["id"]}"]');
            sc.scrollTop += el.getBoundingClientRect().top - sc.getBoundingClientRect().top + 900;
            return sc.getBoundingClientRect().top - el.getBoundingClientRect().top; }}""")
        assert offset > 800
        page.wait_for_timeout(200)
        page.locator("#activity-open").click()
        pw.expect(title).to_have_text("Activity")
        back.click()
        pw.expect(title).to_contain_text("design")
        page.wait_for_timeout(300)
        after = page.evaluate(f"""() => document.getElementById('scroll').getBoundingClientRect().top
            - document.querySelector('.msg[data-mid="{long["id"]}"]').getBoundingClientRect().top""")
        assert abs(after - offset) < 3, (offset, after)

        # a channel link clicked inside an open thread: Back brings the thread back
        page.locator(f'#messages .msg[data-mid="{root["id"]}"] .replies').click()
        pw.expect(panel).to_be_visible()
        page.locator(f'#messages .msg[data-mid="{root["id"]}"] .chan-link[data-channel="{infra["id"]}"]').click()
        pw.expect(title).to_contain_text("infra")
        back.click()
        pw.expect(title).to_contain_text("design")
        pw.expect(panel).to_be_visible()
        pw.expect(page.locator("#panel .msg").first).to_contain_text("a thread with a channel link")
        pw.expect(back).to_be_hidden()                                  # one step, not two

        # Search keeps its query and filters
        page.goto(env.url + "/#search")
        page.locator("#search-q").fill("needle")
        page.locator("#sf-by").select_option("person")
        page.locator("#search-form button").first.click()
        result = page.locator("#search-results .sres").first
        pw.expect(result).to_contain_text("needle reply")
        result.click()
        pw.expect(title).to_contain_text("design")
        back.click()
        pw.expect(title).to_have_text("Search")
        pw.expect(page.locator("#search-q")).to_have_value("needle")
        pw.expect(page.locator("#sf-by")).to_have_value("person")

        # the thread open on the Threads page comes back
        page.locator("#threads-open").click()
        pw.expect(title).to_have_text("Threads")
        page.locator("#messages .msg .replies").first.click()
        pw.expect(panel).to_be_visible()
        page.locator("#activity-open").click()
        pw.expect(panel).to_be_hidden()
        back.click()
        pw.expect(title).to_have_text("Threads")
        pw.expect(panel).to_be_visible()
        pw.expect(page.locator("#panel .msg").first).to_contain_text("a thread with a channel link")

        # an old thread, far outside the loaded messages, is fetched and reopened
        page.goto(env.url + f"/#msg/{old_root['id']}")
        pw.expect(title).to_contain_text("infra")
        page.locator(f'#messages .msg[data-mid="{old_root["id"]}"] .replies').click()
        pw.expect(page.locator("#panel .msg").first).to_contain_text("an old thread")
        page.evaluate("() => { const sc = document.getElementById('scroll'); sc.scrollTop = sc.scrollHeight; }")
        page.wait_for_timeout(300)
        page.locator("#channels").get_by_text("design", exact=True).click()
        pw.expect(title).to_contain_text("design")
        page.evaluate("() => { const sc = document.getElementById('scroll'); sc.scrollTop = sc.scrollHeight; }")
        back.click()
        pw.expect(title).to_contain_text("infra")
        pw.expect(panel).to_be_visible()
        pw.expect(page.locator("#panel .msg").first).to_contain_text("an old thread")
        context.close()
        browser.close()


def test_navigating_while_back_loads_is_still_recorded(env):
    _, token, alex = env.human("alex")
    chans = {name: alex.create_channel(name) for name in ("alpha", "beta", "gamma")}
    for c in chans.values():
        alex.post(c["id"], "hello " + c["name"])
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context, page = _page(browser, env, token)
        back, title = page.locator("#nav-back"), page.locator("#ch-title")
        page.goto(env.url + "/#alpha")
        pw.expect(title).to_contain_text("alpha")
        page.locator("#channels").get_by_text("beta", exact=True).click()
        pw.expect(title).to_contain_text("beta")
        held = []
        page.route(f"**/v1/channels/{chans['alpha']['id']}/messages*", lambda route: held.append(route))
        back.click()                                                    # alpha's messages are held
        page.wait_for_function(f"() => true")
        pw.expect(title).to_contain_text("alpha")
        page.locator("#channels").get_by_text("gamma", exact=True).click()
        pw.expect(title).to_contain_text("gamma")
        page.unroute(f"**/v1/channels/{chans['alpha']['id']}/messages*")
        for route in held:
            route.continue_()
        pw.expect(back).to_be_visible()
        pw.expect(back).to_have_attribute("title", "Back to #alpha")
        page.wait_for_timeout(300)
        pw.expect(title).to_contain_text("gamma")                       # the late answer does not pull you back
        context.close()
        browser.close()


def test_picking_a_thread_while_back_loads_an_old_one_wins(env):
    _, token, alex = env.human("alex")
    infra = alex.create_channel("infra")
    old_root = alex.post(infra["id"], "an old thread")
    alex.post(infra["id"], "old reply", reply_to=old_root["id"])
    for i in range(205):
        alex.post(infra["id"], f"filler {i}")
    new_root = alex.post(infra["id"], "a newer thread")
    alex.post(infra["id"], "newer reply", reply_to=new_root["id"])
    alex.create_channel("design")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context, page = _page(browser, env, token)
        back, title, first = page.locator("#nav-back"), page.locator("#ch-title"), page.locator("#panel .msg").first
        page.goto(env.url + f"/#msg/{old_root['id']}")
        pw.expect(title).to_contain_text("infra")
        page.locator(f'#messages .msg[data-mid="{old_root["id"]}"] .replies').click()
        pw.expect(first).to_contain_text("an old thread")
        page.evaluate("() => { const sc = document.getElementById('scroll'); sc.scrollTop = sc.scrollHeight; }")
        page.wait_for_timeout(300)
        page.locator("#channels").get_by_text("design", exact=True).click()
        pw.expect(title).to_contain_text("design")
        held = []
        page.route(f"**/v1/messages/{old_root['id']}", lambda route: held.append(route))
        back.click()                                                    # the old root is fetched and held
        pw.expect(title).to_contain_text("infra")
        page.wait_for_function("() => true")
        page.locator(f'#messages .msg[data-mid="{new_root["id"]}"] .replies').click()
        pw.expect(first).to_contain_text("a newer thread")
        page.unroute(f"**/v1/messages/{old_root['id']}")
        assert held
        for route in held:
            route.continue_()
        page.wait_for_timeout(800)
        pw.expect(first).to_contain_text("a newer thread")              # your pick stays
        context.close()
        browser.close()


def test_back_returns_to_browse_after_a_preview(env):
    _, _, alex = env.human("alex")
    lobby = alex.create_channel("lobby")
    alex.post(lobby["id"], "welcome")
    _, token, _ = env.human("bea")                                      # not a member of #lobby
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context, page = _page(browser, env, token)
        back, title = page.locator("#nav-back"), page.locator("#ch-title")
        page.goto(env.url + "/#browse/")
        pw.expect(title).to_have_text("Browse channels")
        page.locator(f'[data-browse-preview="{lobby["id"]}"]').click()
        pw.expect(title).to_contain_text("lobby")
        pw.expect(back).to_have_attribute("title", "Back to Browse channels")
        back.click()
        pw.expect(title).to_have_text("Browse channels")
        context.close()
        browser.close()

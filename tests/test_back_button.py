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

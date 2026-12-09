"""Agent messages fade at rest and return to their normal appearance on interaction."""

import json
import os

import pytest

pw = pytest.importorskip("playwright.sync_api")

THEMES = (None, "swiss", "ledger", "terminal", "messenger", "paper", "grid", "ruled", "cards")


def test_agent_message_contrast_in_feed_and_thread(env):
    _, token, reader = env.human("reader", display_name="Build bot")
    channel = reader.create_channel("contrast")
    _, _, agent = env.agent("helper", owner=reader, channels=[channel["name"]], display_name="Alex")
    _, _, service = env.agent("service", owner=reader, channels=[channel["name"]], identity_type="system")
    root = reader.post(channel["id"], "Can someone check the release?")
    reply = agent.post(channel["id"], "The release is ready.", reply_to=root["id"])
    update = agent.post(channel["id"], "The preview is ready. [Release notes](https://example.com)")
    service.post(channel["id"], "Notification delivered.")
    agent.react(channel["id"], update["id"], "👍")

    with env.http(token) as http, pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def open_feed(**options):
            context = browser.new_context(**options)
            context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            page = context.new_page()
            page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page.goto(env.url + "/#contrast")
            pw.expect(page.locator("#messages .msg")).to_have_count(3)
            return context, page

        def appearance_of(page, selector):
            return page.evaluate("""selector => {
                const row = document.querySelector(selector);
                const style = selector => getComputedStyle(row.querySelector(selector));
                return [style('.body').color, style('.head .name').color, style(':scope > .avatar').opacity];
            }""", selector)

        for theme in THEMES:
            for appearance in (None, "dark"):
                prefs = {"theme": theme, "appearance": appearance, "line_limit": bool(theme)}
                assert http.put("/me/prefs", json=prefs).status_code == 200
                context, page = open_feed(viewport={"width": 1380, "height": 760}, color_scheme="light")
                page.locator(f'#messages [data-mid="{root["id"]}"] .replies').click()
                page.mouse.move(0, 0)

                for scope, message in (("#messages", update), ("#panel", reply)):
                    selector = f'{scope} .msg.k-agent[data-mid="{message["id"]}"]'
                    row = page.locator(selector)
                    body = row.locator("> .content > .body")
                    pw.expect(body).to_be_visible()
                    resting = appearance_of(page, selector)
                    assert float(resting[2]) < 1, (theme, appearance, scope, resting)
                    contrast = row.locator(".body, .head .name").evaluate_all("""nodes => nodes.map(e => {
                        const ctx = document.createElement('canvas').getContext('2d');
                        const backgrounds = [];
                        for (let node = e; node; node = node.parentElement)
                            backgrounds.unshift(getComputedStyle(node).backgroundColor);
                        const paint = color => { ctx.fillStyle = color; ctx.fillRect(0, 0, 1, 1); };
                        const luminance = () => {
                            const rgb = [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3);
                            const linear = rgb.map(v => v / 255).map(v =>
                                v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
                            return linear[0] * 0.2126 + linear[1] * 0.7152 + linear[2] * 0.0722;
                        };
                        paint('white');
                        backgrounds.forEach(paint);
                        const background = luminance();
                        paint(getComputedStyle(e).color);
                        const foreground = luminance();
                        return (Math.max(foreground, background) + 0.05)
                             / (Math.min(foreground, background) + 0.05);
                    })""")
                    assert min(contrast) >= 4.5, (theme, appearance, scope, contrast)
                    row.hover()
                    normal = appearance_of(page, selector)
                    assert normal[0] != resting[0] and normal[1] != resting[1]
                    assert normal[2] == "1"
                    row.locator("[data-copy-link]").focus()
                    page.mouse.move(0, 0)
                    assert appearance_of(page, selector) == normal
                    pw.expect(row.locator("> .actions")).to_have_css("opacity", "1")
                    row.locator("[data-copy-link]").blur()
                    assert appearance_of(page, selector) == resting
                    pw.expect(row).to_have_css("opacity", "1")

                for kind in ("person", "service"):
                    selector = f"#messages .msg.k-{kind}"
                    row = page.locator(selector)
                    normal = appearance_of(page, selector)
                    assert normal[2] == "1"
                    row.hover()
                    assert appearance_of(page, selector) == normal
                context.close()

        assert http.put("/me/prefs", json={"theme": "messenger", "appearance": "light"}).status_code == 200
        context, page = open_feed(viewport={"width": 390, "height": 844}, color_scheme="dark",
                                  is_mobile=True, has_touch=True)
        selector = f'#messages .msg.k-agent[data-mid="{update["id"]}"]'
        row = page.locator(selector)
        body = row.locator("> .content > .body")
        resting = appearance_of(page, selector)
        reaction = row.locator(".rchip[data-react]")
        pw.expect(reaction).to_have_css("opacity", "1")
        link = body.get_by_role("link", name="Release notes")
        link.focus()
        normal = appearance_of(page, selector)
        assert all(a != b for a, b in zip(resting, normal))
        link.blur()
        assert appearance_of(page, selector) == resting

        touch = context.new_cdp_session(page)
        box = body.bounding_box()
        point = {"x": box["x"] + 10, "y": box["y"] + 10}
        touch.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
        pw.expect(row.locator(":scope > .avatar")).to_have_css("opacity", "1")
        assert appearance_of(page, selector) == normal
        touch.send("Input.dispatchTouchEvent", {"type": "touchCancel", "touchPoints": []})
        pw.expect(row.locator(":scope > .avatar")).to_have_css("opacity", resting[2])
        assert appearance_of(page, selector) == resting

        reaction.tap()
        pw.expect(reaction).to_have_class("rchip mine")
        pw.expect(reaction.locator(".rc")).to_have_text("2")
        context.close()

        context, page = open_feed(forced_colors="active")
        row = page.locator(selector)
        resting = appearance_of(page, selector)
        assert resting[2] == "1"
        row.hover()
        assert appearance_of(page, selector) == resting
        context.close()

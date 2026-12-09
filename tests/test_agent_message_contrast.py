"""Agent text softens at rest without changing who can read or act on a message."""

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
    update = agent.post(channel["id"], "[Release notes](https://example.com)")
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

        for theme in THEMES:
            for appearance in (None, "dark"):
                prefs = {"theme": theme, "appearance": appearance, "line_limit": bool(theme)}
                assert http.put("/me/prefs", json=prefs).status_code == 200
                context, page = open_feed(viewport={"width": 1380, "height": 760}, color_scheme="light")
                page.locator(f'#messages [data-mid="{root["id"]}"] .replies').click()
                page.mouse.move(0, 0)

                for scope, message in (("#messages", update), ("#panel", reply)):
                    row = page.locator(f'{scope} .msg.k-agent[data-mid="{message["id"]}"]')
                    body = row.locator("> .content > .body")
                    pw.expect(body).to_be_visible()
                    resting = body.evaluate("e => getComputedStyle(e).color")
                    contrast = body.evaluate("""e => {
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
                    }""")
                    assert contrast >= 4.5, (theme, appearance, scope, contrast)
                    row.hover()
                    pw.expect(body).not_to_have_css("color", resting)
                    normal = body.evaluate("e => getComputedStyle(e).color")
                    row.locator("[data-copy-link]").focus()
                    page.mouse.move(0, 0)
                    pw.expect(body).to_have_css("color", normal)
                    pw.expect(row.locator("> .actions")).to_have_css("opacity", "1")
                    row.locator("[data-copy-link]").blur()
                    pw.expect(body).to_have_css("color", resting)
                    pw.expect(row).to_have_css("opacity", "1")

                for kind in ("person", "service"):
                    row = page.locator(f"#messages .msg.k-{kind}")
                    body = row.locator("> .content > .body")
                    normal = body.evaluate("e => getComputedStyle(e).color")
                    row.hover()
                    pw.expect(body).to_have_css("color", normal)
                context.close()

        assert http.put("/me/prefs", json={"theme": "messenger", "appearance": "light"}).status_code == 200
        context, page = open_feed(viewport={"width": 390, "height": 844}, color_scheme="dark",
                                  is_mobile=True, has_touch=True)
        row = page.locator(f'#messages .msg.k-agent[data-mid="{update["id"]}"]')
        body = row.locator("> .content > .body")
        resting = body.evaluate("e => getComputedStyle(e).color")
        link = body.get_by_role("link", name="Release notes")
        link.focus()
        pw.expect(body).not_to_have_css("color", resting)
        link.blur()
        pw.expect(body).to_have_css("color", resting)
        reaction = row.locator(".rchip[data-react]")
        reaction.tap()
        pw.expect(reaction).to_have_class("rchip mine")
        pw.expect(reaction.locator(".rc")).to_have_text("2")
        context.close()

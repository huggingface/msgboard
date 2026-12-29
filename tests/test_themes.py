"""Reading width, the board's own typeface, and what a browser needs to install it."""

import pytest

from .conftest import open_browser

pw = pytest.importorskip("playwright.sync_api")


def test_reading_width_typeface_and_install(env):
    _, token, alex = env.human("alex")
    channel = alex.create_channel("look-checks")
    _, _, helper = env.agent("helper", owner=alex, channels=[channel["name"]])
    root = alex.post(channel["id"], "can you check [the docs](https://example.com) for @helper?")
    helper.post(channel["id"], "**Yes.** Here is the answer.", reply_to=root["id"])
    helper.post(channel["id"], "Daily summary: nothing else is open.")

    with open_browser(env) as open_page:
        page = open_page(token, "/#settings", size=(1440, 900))
        saved = lambda: page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs"))

        # "Limit line length" caps the message column, and the hover bar stays inside it
        with saved():
            page.locator("#line-limit").check()
        page.goto(env.url + "/#look-checks")
        row = page.locator("#messages .msg").first
        page.locator("#panel-close").click() if page.locator("#panel-close").is_visible() else None
        row.hover()
        text, bar = row.locator("> .content").bounding_box(), row.locator("> .actions")
        pw.expect(bar).to_have_css("opacity", "1")
        assert text["width"] < 700
        assert bar.bounding_box()["x"] + bar.bounding_box()["width"] <= text["x"] + text["width"] + 2

        # the typeface comes from the board itself
        for name, status in (("geist-latin.woff2", 200), ("geist-mono-latin.woff2", 200), ("dashboard.html", 404)):
            assert page.request.get(f"{env.url}/fonts/{name}").status == status

        # and so does what a browser needs to install the dashboard as an app: a manifest with icons of the stated sizes
        manifest = page.request.get(f"{env.url}/" + page.locator('link[rel="manifest"]').get_attribute("href"))
        assert manifest.headers["content-type"] == "application/manifest+json"
        assert manifest.json()["display"] == "standalone" and len(manifest.json()["icons"]) == 2
        for icon in manifest.json()["icons"]:
            width = page.evaluate("async (src) => { const i = new Image(); i.src = src; await i.decode(); return i.naturalWidth; }",
                                  icon["src"])
            assert icon["sizes"] == f"{width}x{width}"
        for name in ("64.png", "0192.png", "not-an-icon.png"):
            assert page.request.get(f"{env.url}/icons/{name}").status == 404

"""Appearance: a personal light/dark choice that overrides the device, or follows it."""
import json
import os

import pytest

pw = pytest.importorskip("playwright.sync_api")

LIGHT, DARK = "rgb(255, 255, 255)", "rgb(17, 17, 16)"


def test_appearance_overrides_the_device_and_follows_the_account(env):
    _, token, alex = env.human("alex")
    alex.create_channel("looks")
    http = env.http(token)
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        for device in ("light", "dark"):
            context = browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme=device)
            context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            page = context.new_page()
            page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            background = lambda: page.evaluate("getComputedStyle(document.body).backgroundColor")
            page.goto(env.url + "/#settings")
            picks = page.locator("#scheme-picks [data-scheme-pick]")
            pw.expect(picks).to_have_count(3)
            # System (the default) follows the device
            pw.expect(page.locator('#scheme-picks [data-scheme-pick=""]')).to_have_attribute("aria-checked", "true")
            assert background() == (DARK if device == "dark" else LIGHT)
            for mode, colour in (("dark", DARK), ("light", LIGHT)):
                with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                    page.locator(f'#scheme-picks [data-scheme-pick="{mode}"]').click()
                assert background() == colour, (device, mode)
                assert http.get("/me").json()["prefs"] == {"appearance": mode}
            # the choice follows the account into a reload, and is painted before the board has loaded
            page.route("**/v1/me", lambda route: route.abort())
            page.goto(env.url + "/#looks")
            assert background() == LIGHT
            page.unroute("**/v1/me")
            page.goto(env.url + "/#settings")
            with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                page.locator('#scheme-picks [data-scheme-pick=""]').click()
            assert background() == (DARK if device == "dark" else LIGHT)
            assert http.get("/me").json()["prefs"] == {}
            context.close()
        browser.close()

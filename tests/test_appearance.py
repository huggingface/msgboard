"""Appearance: a personal light/dark choice that overrides the device, or follows it."""

import pytest

from .conftest import open_browser

pw = pytest.importorskip("playwright.sync_api")


def test_appearance_overrides_the_device_and_follows_the_account(env):
    _, token, alex = env.human("alex")
    alex.create_channel("looks")
    http = env.http(token)
    with open_browser(env) as open_page:
        for device in ("light", "dark"):
            page = open_page(token, size=(1280, 800), color_scheme=device)
            painted = lambda: "dark" if page.evaluate("getComputedStyle(document.body).backgroundColor.match(/\\d+/g).every((c) => c < 128)") else "light"
            page.goto(env.url + "/#settings")
            picks = page.locator("#scheme-picks [data-scheme-pick]")
            pw.expect(picks).to_have_count(3)
            # System (the default) follows the device
            pw.expect(page.locator('#scheme-picks [data-scheme-pick=""]')).to_have_attribute("aria-checked", "true")
            assert painted() == device
            for mode in ("dark", "light"):
                with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                    page.locator(f'#scheme-picks [data-scheme-pick="{mode}"]').click()
                assert painted() == mode, (device, mode)
                assert http.get("/me").json()["prefs"] == {"appearance": mode}
            # the choice follows the account into a reload, and is painted before the board has loaded
            page.route("**/v1/me", lambda route: route.abort())
            page.reload()                                                   # a real reload, not a hash change
            assert painted() == "light"
            assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "light"
            page.unroute("**/v1/me")
            page.goto(env.url + "/#settings")
            with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                page.locator('#scheme-picks [data-scheme-pick=""]').click()
            assert painted() == device
            assert http.get("/me").json()["prefs"] == {}
            # print: a pinned Light never brings the dark rules back (and Dark never the light ones)
            for mode, other in (("light", "dark"), ("dark", "light")):
                http.put("/me/prefs", json={"appearance": mode})
                page.reload()
                pw.expect(page.locator("html")).to_have_attribute("data-scheme", mode)   # the account's choice is in
                page.emulate_media(media="print")
                assert painted() == mode, (device, mode, "print")
                page.emulate_media(media="screen")
            http.put("/me/prefs", json={"appearance": None})

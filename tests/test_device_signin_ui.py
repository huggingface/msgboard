"""Sign in on another device: accessible and clearly explained in Settings -> Personal and Profile."""

import json
import os
import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_device_signin_link_in_settings_and_profile(env):
    _, token_user, user = env.human("alice")
    _, token_agent, _ = env.agent("bot", owner=user)
    user.create_channel("general")

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            # 1. Human user: Settings -> Personal exposes "Sign in on another device"
            ctx = browser.new_context(viewport={"width": 1200, "height": 720})
            page = ctx.new_page()
            page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page.add_init_script(f"localStorage.setItem('msgboard:token', {json.dumps(token_user)});")
            page.goto(env.url + "/#general")
            pw.expect(page.locator("#app")).to_be_visible()

            page.locator("#settings-open").click()
            sec = page.locator("#device-signin-preferences")
            pw.expect(sec).to_be_visible()
            sec_text = sec.inner_text()
            assert "Sign in on another device" in sec_text
            assert "15 minutes" in sec_text
            assert "profile" in sec_text.lower()

            # Clicking Create sign-in link opens the modal with a valid /?invite=... URL
            page.locator("#settings-device-link").click()
            pw.expect(page.locator("#show-dialog")).to_be_visible()
            code_val = page.locator("#show-code").inner_text().strip()
            assert code_val.startswith(f"{env.url}/?invite="), code_val
            assert "15 minutes" in page.locator("#show-text").inner_text()
            page.locator("#show-close").click()

            # Profile panel also has the link, explained on hover
            page.locator("#settings-back").click()
            page.locator("#me-who").click()
            pw.expect(page.locator("#device-link")).to_be_visible()
            # the explanation is the button's hover text, so the actions fit on one line
            assert "Settings" in page.locator("#device-link").get_attribute("title")
            assert page.locator("#signout").bounding_box()["y"] == page.locator("#device-link").bounding_box()["y"]
            page.locator("#device-link").click()
            pw.expect(page.locator("#show-dialog")).to_be_visible()
            code_val_2 = page.locator("#show-code").inner_text().strip()
            assert code_val_2.startswith(f"{env.url}/?invite="), code_val_2
            assert code_val_2 != code_val
            page.locator("#show-close").click()
            ctx.close()

            # 2. Agent account: Settings -> Personal does not render user device sign-in button
            ctx_a = browser.new_context(viewport={"width": 1200, "height": 720})
            page_a = ctx_a.new_page()
            page_a.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            page_a.add_init_script(f"localStorage.setItem('msgboard:token', {json.dumps(token_agent)});")
            page_a.goto(env.url + "/#general")
            pw.expect(page_a.locator("#app")).to_be_visible()
            page_a.locator("#settings-open").click()
            pw.expect(page_a.locator("#sbody")).to_be_visible()
            pw.expect(page_a.locator("#settings-device-link")).to_have_count(0)
            ctx_a.close()
        finally:
            browser.close()

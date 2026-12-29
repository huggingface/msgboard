"""Sign in on another device: accessible and clearly explained in Settings -> Personal and Profile."""

import pytest

from .conftest import open_browser

pw = pytest.importorskip("playwright.sync_api")


def test_device_signin_link_in_settings_and_profile(env):
    _, token_user, user = env.human("alice")
    _, token_agent, _ = env.agent("bot", owner=user)
    user.create_channel("general")

    with open_browser(env) as open_page:
        # 1. Human user: Settings -> Personal exposes "Sign in on another device"
        page = open_page(token_user, "/#general", size=(1200, 720))
        pw.expect(page.locator("#app")).to_be_visible()

        page.locator("#settings-open").click()
        sec = page.locator("#device-signin-preferences")
        pw.expect(sec).to_be_visible()
        sec_text = sec.inner_text()
        assert "Sign in on another device" in sec_text

        # Clicking Create sign-in link opens the modal with a valid /?invite=... URL
        page.locator("#settings-device-link").click()
        pw.expect(page.locator("#show-dialog")).to_be_visible()
        code_val = page.locator("#show-code").inner_text().strip()
        assert code_val.startswith(f"{env.url}/?invite="), code_val
        assert "15 minutes" in page.locator("#show-text").inner_text()
        page.locator("#show-close").click()

        # Profile panel also has the link, explained on hover
        page.locator("#me-who").click()
        pw.expect(page.locator("#device-link")).to_be_visible()
        # the explanation is the button's hover text, so the actions fit on one line
        assert "Settings" in page.locator("#device-link").get_attribute("title")
        page.locator("#device-link").click()
        pw.expect(page.locator("#show-dialog")).to_be_visible()
        code_val_2 = page.locator("#show-code").inner_text().strip()
        assert code_val_2.startswith(f"{env.url}/?invite="), code_val_2
        assert code_val_2 != code_val
        page.locator("#show-close").click()

        # 2. Agent account: Settings -> Personal does not render user device sign-in button
        page_a = open_page(token_agent, "/#general", size=(1200, 720))
        pw.expect(page_a.locator("#app")).to_be_visible()
        page_a.locator("#settings-open").click()
        pw.expect(page_a.locator("#sbody")).to_be_visible()
        pw.expect(page_a.locator("#settings-device-link")).to_have_count(0)

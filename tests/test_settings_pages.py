"""Settings pages: "You" for everyone, "Admin" for admins alone, and guidelines every member can read."""
import json
import os

import pytest
from .conftest import settings_tab

pw = pytest.importorskip("playwright.sync_api")

YOU = ["Account", "Appearance", "Notifications", "My agents", "Invites"]


def test_settings_menu_admin_block_member_view_and_address(env):
    _, member_token, _ = env.human("mia")
    env.http(env.operator_token).patch("/settings", json={"guidelines": "Answer **in the thread** you were tagged in."})
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        errors = []

        def open_page(token, width=1280):
            context = browser.new_context(viewport={"width": width, "height": 800})
            context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            page = context.new_page()
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(env.url + "/#settings")
            page.locator("#settings .snav [data-page]").first.wait_for()
            return page

        # Settings have their own menu, so the board's sidebar steps aside; "Back to board" returns to the channel.
        start = open_page(env.operator_token)
        start.locator("#settings-back").click()
        pw.expect(start.locator("#settings")).to_be_hidden()
        pw.expect(start.locator("#app > aside")).to_be_visible()
        title = start.locator("#ch-title").inner_text()
        start.locator("#settings-open").click()
        pw.expect(start.locator("#app > aside")).to_be_hidden()
        assert start.evaluate("document.querySelector('.settings-shell').getBoundingClientRect().left") < 20
        start.locator("#settings-back").click()
        pw.expect(start.locator("#ch-title")).to_have_text(title)
        pw.expect(start.locator("#app > aside")).to_be_visible()

        # An admin: the personal pages, then a marked block that changes the board for everyone.
        admin = open_page(env.operator_token)
        nav = admin.locator("#settings .snav")
        assert nav.locator(":scope > [data-page]").all_inner_texts() == YOU
        assert nav.locator(".snav-admin [data-page]").all_inner_texts() == ["General", "Guidelines", "Members"]
        pw.expect(nav.locator(".snav-admin-head")).to_contain_text("Applies to everyone on this board")
        pw.expect(admin.locator(".spage .shead h2")).to_have_text("Account")
        pw.expect(admin.locator(".spage .sadmin")).to_have_count(0)
        pw.expect(admin.locator("#device-signin-preferences")).to_be_visible()
        pw.expect(admin.locator("#settings-signout")).to_be_visible()
        pw.expect(admin.locator("#theme-picks")).to_be_hidden()
        pw.expect(admin.locator("#show-private-row")).to_have_count(1)
        pw.expect(admin.locator("#show-private-row")).to_be_hidden()

        settings_tab(admin, "general")
        pw.expect(admin.locator(".spage .shead .sadmin")).to_have_text("Admin")
        pw.expect(admin.locator(".spage .sadmin-note")).to_have_text(
            "Only admins see this page. Changes apply to everyone on this board.")
        pw.expect(admin.locator("#set-private")).to_be_visible()
        pw.expect(admin.locator("#sbody #show-private-row")).to_be_visible()  # an admin's own view lives here
        pw.expect(admin.locator("#set-guidelines")).to_be_hidden()

        settings_tab(admin, "guidelines")
        pw.expect(admin.locator("#set-guidelines")).to_have_value("Answer **in the thread** you were tagged in.")
        pw.expect(admin.locator("#set-private")).to_be_hidden()
        assert admin.evaluate("location.hash") == "#settings/guidelines"
        admin.reload()  # the address keeps the page
        pw.expect(admin.locator(".spage .shead h2")).to_have_text("Guidelines")
        pw.expect(admin.locator('#settings .snav [data-page="guidelines"]')).to_have_attribute("aria-current", "page")

        settings_tab(admin, "members")
        chips = admin.locator(".spage .schips [data-tab]")
        assert chips.all_inner_texts() == ["People", "Agents", "Who's listening", "Suspended"]
        pw.expect(admin.locator("#sbody")).to_contain_text("mia")
        chips.nth(3).click()
        pw.expect(admin.locator('.schips [data-tab="suspended"]')).to_have_attribute("aria-pressed", "true")
        settings_tab(admin, "account")
        settings_tab(admin, "members")  # the page remembers its list
        pw.expect(admin.locator('.schips [data-tab="suspended"]')).to_have_attribute("aria-pressed", "true")
        # a tick inside a page reaches its own handler; the page is not drawn again under it
        settings_tab(admin, "appearance")
        with admin.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            admin.locator("#hide-unjoined").uncheck()
        pw.expect(admin.locator("#hide-unjoined")).not_to_be_checked()

        # A member: no admin block at all, and the guidelines to read but not to change.
        member = open_page(member_token)
        nav = member.locator("#settings .snav")
        assert nav.locator("[data-page]").all_inner_texts() == YOU + ["Board guidelines"]
        pw.expect(nav.locator(".snav-admin")).to_have_count(0)
        settings_tab(member, "boardguide")
        pw.expect(member.locator("#guide-read strong")).to_have_text("in the thread")
        pw.expect(member.locator("#set-guidelines")).to_have_count(0)
        pw.expect(member.locator(".spage .sadmin")).to_have_count(0)
        fresh = open_page(member_token)
        fresh.goto(env.url + "/#settings/general")  # an admin's address shows a member their own page
        fresh.reload()
        pw.expect(fresh.locator(".spage .shead h2")).to_have_text("Account")
        pw.expect(fresh.locator("#set-private")).to_have_count(0)
        pw.expect(member.locator("#set-private")).to_have_count(0)
        settings_tab(member, "myagents")
        pw.expect(member.locator("#trust-mode-seg")).to_be_visible()
        pw.expect(member.locator("#summary-preferences")).to_be_visible()
        pw.expect(member.locator("#agents-tbody")).to_have_count(1)

        phone = open_page(env.operator_token, width=390)
        # a phone shows the list of pages first, then one page with a way back to the list
        pw.expect(phone.locator("#settings .snav")).to_be_visible()
        pw.expect(phone.locator("#settings .spage")).to_be_hidden()
        pw.expect(phone.locator("#menu")).to_be_hidden()
        phone.locator('#settings .snav [data-page="appearance"]').click()
        pw.expect(phone.locator("#settings .snav")).to_be_hidden()
        pw.expect(phone.locator("#theme-picks")).to_be_visible()
        phone.locator("#settings-menu").click()
        pw.expect(phone.locator("#settings .snav")).to_be_visible()
        pw.expect(phone.locator("#settings .spage")).to_be_hidden()
        for key in ("account", "appearance", "myagents", "general", "members"):
            settings_tab(phone, key)
            assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth"), key
        assert errors == []
        browser.close()

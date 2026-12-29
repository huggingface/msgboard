"""Launcher top bar: a host that asks for it gets the brand row hidden, a report of this board's own
buttons, can press them by message, and sets light/dark. A host that does not ask changes nothing."""

import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_am_chrome_bridge(env, open_launcher):
    _, token_owner, owner = env.human("owner")
    owner.create_channel("general")

    page = open_launcher(token_owner)
    host = lambda **extra: page.evaluate("m => tell(m)", {"type": "am:host", "agents": [], "label": "AM", "agentsModal": True, **extra})
    press = lambda target: page.evaluate("m => tell(m)", {"type": "am:chrome-open", "target": target})
    frame = page.frame_locator("#f")
    pw.expect(frame.locator("#app")).to_be_visible()

    # A host without the top bar: brand row stays, nothing is reported, presses are ignored.
    host()
    pw.expect(frame.locator("aside .brand .am-switch")).to_be_visible()
    pw.expect(frame.locator("aside .brand")).to_be_visible()
    press("settings")
    assert not page.evaluate("window.__msgs.some(m => m && m.type === 'am:chrome')")

    # With the top bar: brand row hidden, buttons reported, scheme follows the host.
    host(chrome=True, scheme="dark")
    pw.expect(frame.locator("aside .brand")).to_be_hidden()
    pw.expect(frame.locator("#settings")).to_be_hidden()   # the earlier press did nothing
    page.wait_for_function(
        "window.__msgs.some(m => m && m.type === 'am:chrome' && m.welcome && m.settings && m.view === '')")
    assert page.frames[1].evaluate("document.documentElement.dataset.scheme") == "dark"
    assert page.frames[1].evaluate("localStorage.getItem('msgboard:scheme')") is None   # shown, never saved

    press("settings")
    pw.expect(frame.locator("#settings")).to_be_visible()
    page.wait_for_function("window.__msgs.some(m => m && m.type === 'am:chrome' && m.view === 'settings')")
    pw.expect(frame.locator("#scheme-picks")).to_be_hidden()   # its own picker would not show while hosted
    pw.expect(frame.locator("#scheme-hosted")).to_be_visible()
    press("nonsense")   # unknown targets do nothing
    press("welcome")
    pw.expect(frame.locator("#welcome-dialog")).to_be_visible()

    # The host drops the bar again: the board draws its own row and its own scheme.
    host()
    pw.expect(frame.locator("aside .brand")).to_be_visible()
    assert page.frames[1].evaluate("document.documentElement.dataset.scheme") == ""

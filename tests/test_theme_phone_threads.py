"""A thread stays readable on a touch phone."""

import pytest

from .conftest import open_browser

pw = pytest.importorskip("playwright.sync_api")


def test_phone_threads_keep_their_text_column(env):
    _, token, alex = env.human("alex")
    channel = alex.create_channel("phones")
    _, _, bea = env.human("bea")
    alex.add_member(channel["id"], bea.me()["id"])
    root = alex.post(channel["id"], "A root message long enough to wrap onto a second line on a phone screen.")
    bea.post(channel["id"], "a reply that should be readable", reply_to=root["id"])
    for c in (alex, bea):
        c._request("PUT", f"/channels/{channel['id']}/messages/{root['id']}/reactions/%E2%9D%A4%EF%B8%8F")

    with open_browser(env) as open_page:
        page = open_page(token, "/#phones", size=(390, 760), phone=True)
        page.locator("#messages .replies").click()
        pw.expect(page.locator("#panel .msg")).to_have_count(2)
        # the text keeps its column: neither the touch bar nor a generic phone rule squeezes it
        for sel, least in [("#messages .msg .body", 250), ("#panel .msg.mine .body", 250), ("#panel .msg:not(.mine) .body", 120)]:
            box = page.locator(sel).bounding_box()
            assert box["width"] > least, (sel, box)

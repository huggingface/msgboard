import json
import os

import pytest

from msgboard.client import BoardError

pw = pytest.importorskip("playwright.sync_api")
from tests.test_message_unfurl import _serve_pinned_cdn  # noqa: E402


def test_mentioning_someone_outside_the_conversation_opens_their_profile_without_notifying(env):
    _, token, reader = env.human("reader", display_name="person-a")
    outsider, _, newcomer = env.human("newcomer", display_name="person-b")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    general = env.op.create_channel("general")
    alert = sender.post(dm["id"], "New person joined: @person-b. Raw email a@person-b stays plain.")
    # The server still records nothing for someone who can't read the DM: no mention, no activity, no access.
    assert alert["mentions"] == []
    assert alert["id"] not in [m["id"] for m in newcomer.activity()]
    with pytest.raises(BoardError) as exc:
        newcomer.read(dm["id"])
    assert exc.value.status == 404
    normal = reader.post(general["id"], "ping @newcomer")
    assert [m["id"] for m in normal["mentions"]] == [outsider["id"]]

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        _serve_pinned_cdn(page)
        page.goto(env.url + "/#" + dm["name"])
        msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
        chip = msg.locator(".mention.quiet")
        pw.expect(chip).to_have_count(1)
        pw.expect(chip).to_have_text("@person-b")
        pw.expect(chip).to_have_attribute("data-profile", str(outsider["id"]))
        pw.expect(chip).to_have_attribute("title", "person-b (person) · not notified")
        chip.click()
        pw.expect(page.locator("#name-row h3")).to_have_text("person-b")
        # A real mention in a channel the person can read is unchanged.
        page.goto(env.url + "/#general")
        real = page.locator(f'#messages .msg[data-mid="{normal["id"]}"] .mention')
        pw.expect(real).to_have_count(1)
        pw.expect(real).not_to_have_class("mention quiet")
        assert not errors
        browser.close()
    # Viewing it changed nothing on the server.
    assert sender.read(dm["id"])["messages"][0]["mentions"] == []
    assert alert["id"] not in [m["id"] for m in newcomer.activity()]

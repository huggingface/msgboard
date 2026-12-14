"""Regression tests for quiet @name chips (PR #122), from blue's review reproductions."""
import json
import os

import pytest
from msgboard.client import BoardError
from tests.test_message_unfurl import _serve_pinned_cdn

pw = pytest.importorskip("playwright.sync_api")


def record(name, data):
    pass


@pytest.fixture
def browser():
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"])
        yield b
        b.close()


def open_page(browser, token):
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
    page = ctx.new_page()
    _serve_pinned_cdn(page)
    return ctx, page


def test_guest_directory_after_in_page_reauthentication(env, browser):
    reader_id, token, reader = env.human("member-reader")
    guest_id, guest_token, guest = env.human("guest-reader", role="guest")
    hidden, _, outside = env.human("hidden-handle", display_name="Confidential Display")
    service, _, sender = env.agent("announcer", identity_type="system")
    channel = env.op.create_channel("restricted", private=True)
    for who in [reader_id, guest_id, service]:
        env.op.add_member(channel["id"], who["id"])
    alert = sender.post(channel["id"], "Notice @hidden-handle")
    assert alert["mentions"] == []
    directory = guest._request("GET", "/principals").json()["principals"]
    assert hidden["id"] not in [x["id"] for x in directory]
    with pytest.raises(BoardError) as exc:
        guest._request("GET", f"/principals/{hidden['id']}/profile")
    assert exc.value.status == 404
    cold, page = open_page(browser, guest_token)
    with page.expect_response(lambda r: r.url.endswith("/v1/principals") and r.status == 200) as reply:
        page.goto(env.url + "/#restricted")
    reply.value.finished()
    msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
    pw.expect(msg).to_contain_text("@hidden-handle")
    cold_count = msg.locator(".mention.quiet").count()
    assert cold_count == 0
    cold.close()
    ctx, page = open_page(browser, token)
    page.clock.install()
    with page.expect_response(lambda r: r.url.endswith("/v1/principals") and r.status == 200) as reply:
        page.goto(env.url + "/#restricted")
    reply.value.finished()
    msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
    pw.expect(msg).to_contain_text("@hidden-handle")
    # Let already-ready fetch continuations finish, without manipulating application state.
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    token_id = reader.me()["token"]["id"]
    reader._request("DELETE", "/tokens/" + token_id)
    page.clock.fast_forward(11000)  # the ordinary channel-refresh timer sees the revoked token
    pw.expect(page.locator("#token-input")).to_be_visible()
    page.locator("#token-input").fill(guest_token)
    with page.expect_response(lambda r: f"/v1/channels/{channel['id']}/messages?top_level=true" in r.url and r.status == 200) as reopened:
        page.get_by_role("button", name="Open board", exact=True).click()
    reopened.value.finished()
    pw.expect(page.locator("#me-name")).to_have_text("guest-reader")
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    pw.expect(msg).to_contain_text("@hidden-handle")
    pw.expect(page.locator("#login")).to_be_hidden()
    chips = msg.locator(f'.mention.quiet[data-profile="{hidden["id"]}"]')
    facts = {"cold_guest_quiet_chips": cold_count, "warm_guest_quiet_chips": chips.count(),
             "guest_directory_contains_hidden_person": False, "guest_profile_status": exc.value.status,
             "chip_title": chips.first.get_attribute("title") if chips.count() else None,
             "active_viewer": page.locator("#me-name").inner_text(), "guest_channel_response_status": reopened.value.status}
    record("guest-reauth", facts)
    assert chips.count() == 0, "guest must not reuse the previous member's directory or rendered chips"
    ctx.close()


def test_new_joiner_appears_after_directory_refresh(env, browser):
    _, token, reader = env.human("reader")
    _, _, known = env.human("known")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    initial = sender.post(dm["id"], "Known person @known")
    ctx, page = open_page(browser, token)
    page.clock.install()
    page.goto(env.url + "/#" + dm["name"])
    pw.expect(page.locator(f'#messages .msg[data-mid="{initial["id"]}"] .mention.quiet')).to_have_count(1)
    newcomer, _, _ = env.human("brand-new", display_name="Brand New")
    alert = sender.post(dm["id"], "A fresh join: @brand-new")
    msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
    pw.expect(msg).to_contain_text("@brand-new")
    before = msg.locator(".mention.quiet").count()
    with page.expect_response(lambda r: r.url.endswith("/v1/principals") and r.status == 200) as reply:
        page.clock.fast_forward(31000)
    data = reply.value.json()
    assert newcomer["id"] in [x["id"] for x in data["principals"]]
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    after = msg.locator(".mention.quiet").count()
    record("new-joiner", {"before_refresh": before, "after_refresh": after, "refreshed_directory_includes_newcomer": True})
    assert after == 1, "fresh directory content must repaint the already-open join alert"
    ctx.close()


def test_cached_unfurl_repaints_when_lazy_directory_arrives(env, browser):
    _, token, reader = env.human("reader")
    outside, _, _ = env.human("outsider")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    source = sender.post(dm["id"], "Notice @outsider")
    reference = sender.post(dm["id"], env.url + "/#msg/" + str(source["id"]))
    ctx, page = open_page(browser, token)
    held = []
    page.route("**/v1/principals", lambda route: held.append(route))
    page.goto(env.url + "/#" + dm["name"])
    card = page.locator(f'#messages .msg[data-mid="{reference["id"]}"] .msg-unfurl-body')
    pw.expect(card).to_contain_text("@outsider")
    for route in held:
        route.continue_()
    page.unroute("**/v1/principals")
    normal = page.locator(f'#messages .msg[data-mid="{source["id"]}"] .body .mention.quiet')
    pw.expect(normal).to_have_count(1)
    count = card.locator(".mention.quiet").count()
    record("unfurl", {"ordinary_source_quiet_chips": normal.count(), "cached_unfurl_quiet_chips": count})
    assert count == 1, "cached unfurl content must include the new directory version"
    ctx.close()


def test_activity_repaints_after_lazy_directory(env, browser):
    _, token, reader = env.human("reader")
    outsider, _, _ = env.human("outsider")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    alert = sender.post(dm["id"], "Notice @outsider")
    ctx, page = open_page(browser, token)
    with page.expect_response(lambda r: r.url.endswith("/v1/principals") and r.status == 200) as reply:
        page.goto(env.url + "/#activity")
    reply.value.finished()
    msg = page.locator(f'#activity [data-act-msg="{alert["id"]}"]')
    pw.expect(msg).to_contain_text("@outsider")
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    before = msg.locator(".mention.quiet").count()
    page.locator('#activity [data-af="all"]').click()
    pw.expect(msg.locator(".mention.quiet")).to_have_count(1)
    record("activity", {"after_lazy_directory": before, "after_clicking_all_filter": msg.locator(".mention.quiet").count()})
    assert before == 1, "the lazy directory must repaint activity without an extra user action"
    ctx.close()


def test_name_matching_code_groups_aliases_and_inactive(env, browser):
    _, token, reader = env.human("reader")
    target, _, _ = env.human("agent-style-name", display_name="Long Display Name")
    old, _, _ = env.human("renamed", display_name="Former Display")
    env.op.update_identity(old["id"], display_name="Current Display")
    disabled, _, _ = env.human("disabled-name")
    env.op.update_identity(disabled["id"], disabled=True)
    agent, _, _ = env.agent("quiet-agent")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    body = """@Long Display Name / @agent-style-name / @agent style name / @Former Display / @Current Display / @disabled-name / @quiet-agent

email a@agent-style-name; code `@agent-style-name`; group @all; longer @agent-style-nameX

```
@quiet-agent
```"""
    alert = sender.post(dm["id"], body)
    assert target["id"] not in [x["id"] for x in alert["mentions"]]
    public = env.op.create_channel("public-check")
    word_alias = reader.post(public["id"], "@agent style name")
    former_alias = reader.post(public["id"], "@Former Display")
    assert target["id"] in [x["id"] for x in word_alias["mentions"]]
    assert old["id"] in [x["id"] for x in former_alias["mentions"]]
    ctx, page = open_page(browser, token)
    page.goto(env.url + "/#" + dm["name"])
    msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
    # display name, handle, and the handle written with spaces (which the server also accepts)
    pw.expect(msg.locator(f'.mention.quiet[data-profile="{target["id"]}"]')).to_have_count(3)
    chips = msg.locator(".mention.quiet").all_text_contents()
    inactive = msg.locator(f'.mention.quiet[data-profile="{disabled["id"]}"]')
    record("matching", {"quiet_chip_texts": chips, "group_chips": msg.locator(".mention.group").all_text_contents(),
                       "code_quiet_chips": msg.locator("code .mention.quiet").count(), "inactive_classes": inactive.get_attribute("class"),
                       "word_alias_matches_on_server": True, "former_alias_matches_on_server": True})
    assert "@Long Display Name" in chips and "@agent-style-name" in chips and "@quiet-agent" in chips
    assert msg.locator("code .mention.quiet").count() == 0
    assert len([x for x in chips if "agent-style-name" in x]) == 1  # no email/code/prefix match
    inactive.press("Enter")
    pw.expect(page.locator("#name-row h3")).to_contain_text("disabled-name")
    pw.expect(page.locator("#panel-scroll .inactive-tag")).to_contain_text("deactivated")
    record("matching-profile", {"inactive_profile_keyboard_opens": True})
    ctx.close()

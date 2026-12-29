"""@name of someone who was not notified: a quiet chip that opens their profile, kept in step with the people list."""

import pytest

from msgboard.client import BoardError

from .conftest import settle, wait_until

pw = pytest.importorskip("playwright.sync_api")


def test_mentioning_someone_outside_the_conversation_opens_their_profile_without_notifying(env, open_page):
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

    page = open_page(token, "/#" + dm["name"], markdown=True)
    msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
    chip = msg.locator(".mention.quiet")
    pw.expect(chip).to_have_count(1)
    pw.expect(chip).to_have_text("@person-b")
    pw.expect(chip).to_have_attribute("data-profile", str(outsider["id"]))
    pw.expect(chip).to_have_attribute("title", "person-b (person), not notified")
    chip.click()
    pw.expect(page.locator("#name-row h3")).to_have_text("person-b")
    # A real mention in a channel the person can read is unchanged.
    page.goto(env.url + "/#general")
    real = page.locator(f'#messages .msg[data-mid="{normal["id"]}"] .mention')
    pw.expect(real).to_have_count(1)
    pw.expect(real).not_to_have_class("mention quiet")
    # Viewing it changed nothing on the server.
    assert sender.read(dm["id"])["messages"][0]["mentions"] == []
    assert alert["id"] not in [m["id"] for m in newcomer.activity()]


@pytest.mark.parametrize('old_finishes_last', [False, True])
def test_old_member_directory_finishing_after_guest_reauth_does_not_leak(env, open_page, old_finishes_last):
    member_id, member_token, member = env.human('member-reader')
    guest_id, guest_token, guest = env.human('restricted-guest', role='guest')
    hidden_id, _, _ = env.human('hidden-person', display_name='Confidential Profile')
    service_id, _, sender = env.agent('announcer', identity_type='system')
    channel = env.op.create_channel('restricted', private=True)
    for person in [member_id, guest_id, service_id]:
        env.op.add_member(channel['id'], person['id'])
    message = sender.post(channel['id'], 'Notice @hidden-person')
    assert message['mentions'] == []
    assert hidden_id['id'] not in [p['id'] for p in guest.people()]
    with pytest.raises(BoardError) as exc:
        guest._request('GET', f"/principals/{hidden_id['id']}/profile")
    assert exc.value.status == 404
    page = open_page(member_token, markdown=True)
    page.clock.install()
    old_responses, guest_responses = [], []

    def directory(route):
        response = route.fetch()
        token = route.request.headers.get('x-msgboard-token')
        if token == member_token:
            old_responses.append((route, response))
        elif token == guest_token:
            guest_responses.append((route, response))
        else:
            route.fulfill(response=response)

    page.route('**/v1/principals', directory)
    page.goto(env.url + '/#restricted')
    displayed = page.locator(f'#messages .msg[data-mid="{message["id"]}"]')
    pw.expect(displayed).to_contain_text('@hidden-person')
    wait_until(page, lambda: old_responses)
    assert hidden_id['id'] in [p['id'] for p in old_responses[0][1].json()['principals']]
    member._request('DELETE', '/tokens/' + member.me()['token']['id'])
    page.clock.fast_forward(11000)
    pw.expect(page.locator('#token-input')).to_be_visible()
    page.locator('#token-input').fill(guest_token)
    page.get_by_role('button', name='Open board', exact=True).click()
    pw.expect(page.locator('#me-name')).to_have_text('restricted-guest')
    pw.expect(page.locator('#login')).to_be_hidden()
    pw.expect(displayed).to_contain_text('@hidden-person')
    wait_until(page, lambda: guest_responses)

    def release(responses):
        for route, response in list(responses):
            with page.expect_response(lambda r: r.url.endswith('/v1/principals')) as delivered:
                route.fulfill(response=response)
            delivered.value.finished()
        settle(page)

    if old_finishes_last:
        release(guest_responses)
        release(old_responses)
    else:
        release(old_responses)
        release(guest_responses)
    assert displayed.locator(f'.mention.quiet[data-profile="{hidden_id["id"]}"]').count() == 0


def test_older_initial_directory_cannot_undo_newer_periodic_directory(env, open_page):
    _, token, reader = env.human('reader')
    _, _, _ = env.human('known-person')
    service_id, _, sender = env.agent('announcer', identity_type='system')
    dm = reader.open_dm(service_id['id'])
    message = sender.post(dm['id'], 'Known @known-person; new @brand-new')
    page = open_page(token, markdown=True)
    page.clock.install()
    older = []
    hold_old = True

    def directory(route):
        if hold_old:
            older.append((route, route.fetch()))
        else:
            route.continue_()

    page.route('**/v1/principals', directory)
    page.goto(env.url + '/#' + dm['name'])
    displayed = page.locator(f'#messages .msg[data-mid="{message["id"]}"]')
    pw.expect(displayed).to_contain_text('@brand-new')
    wait_until(page, lambda: older)
    newcomer_id, _, _ = env.human('brand-new', display_name='Brand New')
    assert newcomer_id['id'] not in [p['id'] for p in older[0][1].json()['principals']]
    hold_old = False
    with page.expect_response(lambda r: r.url.endswith('/v1/principals')) as fresh:
        page.clock.fast_forward(31000)
    assert newcomer_id['id'] in [p['id'] for p in fresh.value.json()['principals']]
    chip = displayed.locator(f'.mention.quiet[data-profile="{newcomer_id["id"]}"]')
    pw.expect(chip).to_have_count(1)
    for route, response in older:
        with page.expect_response(lambda r: r.url.endswith('/v1/principals')) as stale:
            route.fulfill(response=response)
        stale.value.finished()
    settle(page)
    assert chip.count() == 1, 'An older directory response must not overwrite a newer snapshot for the same viewer.'


def test_visible_search_results_repaint_when_directory_changes(env, open_page):
    _, token, reader = env.human('reader')
    service_id, _, sender = env.agent('announcer', identity_type='system')
    dm = reader.open_dm(service_id['id'])
    root = sender.post(dm['id'], 'Planning')
    with env.http(token) as client:
        response = client.post(f"/channels/{dm['id']}/messages", headers={'Idempotency-Key': 'planning'},
                               json={'spin_off_from': root['id'], 'title': 'Project notes', 'body': 'needle @brand-new'})
        assert response.status_code == 201
        message = response.json()
    page = open_page(token, markdown=True)
    page.clock.install()
    page.goto(env.url + '/#' + dm['name'])
    pw.expect(page.locator(f'#messages .msg[data-mid="{message["id"]}"]')).to_contain_text('@brand-new')
    page.keyboard.press('Control+k')
    search = page.locator('#search-q')
    pw.expect(search).to_be_visible()
    search.fill('needle')
    search.press('Enter')
    displayed = page.locator(f'#search-results .sres[data-mid="{message["id"]}"]')
    pw.expect(displayed).to_contain_text('@brand-new')
    title = displayed.locator('.spin-title')
    pw.expect(title).to_have_text('Project notes')
    assert displayed.locator('.mention.quiet').count() == 0
    newcomer_id, _, _ = env.human('brand-new', display_name='Brand New')
    with page.expect_response(lambda r: r.url.endswith('/v1/principals')) as fresh:
        page.clock.fast_forward(31000)
    assert newcomer_id['id'] in [p['id'] for p in fresh.value.json()['principals']]
    pw.expect(displayed.locator('.mention.quiet')).to_have_count(1)
    pw.expect(title).to_have_text('Project notes')
    search.press('Enter')
    pw.expect(displayed.locator('.mention.quiet')).to_have_count(1)


def test_cached_unfurl_repaints_when_lazy_directory_arrives(env, open_page):
    _, token, reader = env.human("reader")
    outside, _, _ = env.human("outsider")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    source = sender.post(dm["id"], "Notice @outsider")
    reference = sender.post(dm["id"], env.url + "/#msg/" + str(source["id"]))
    page = open_page(token, markdown=True)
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
    assert card.locator(".mention.quiet").count() == 1, "cached unfurl content must include the new directory version"


def test_activity_repaints_after_lazy_directory(env, open_page):
    _, token, reader = env.human("reader")
    outsider, _, _ = env.human("outsider")
    service, _, sender = env.agent("announcer", identity_type="system")
    dm = reader.open_dm(service["id"])
    alert = sender.post(dm["id"], "Notice @outsider")
    page = open_page(token, markdown=True)
    with page.expect_response(lambda r: r.url.endswith("/v1/principals") and r.status == 200) as reply:
        page.goto(env.url + "/#activity")
    reply.value.finished()
    msg = page.locator(f'#activity [data-act-msg="{alert["id"]}"]')
    pw.expect(msg).to_contain_text("@outsider")
    pw.expect(msg.locator(".mention.quiet")).to_have_count(1)   # without any action of the reader


def test_name_matching_code_groups_aliases_and_inactive(env, open_page):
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
    page = open_page(token, markdown=True)
    page.goto(env.url + "/#" + dm["name"])
    msg = page.locator(f'#messages .msg[data-mid="{alert["id"]}"]')
    # display name, handle, and the handle written with spaces (which the server also accepts)
    pw.expect(msg.locator(f'.mention.quiet[data-profile="{target["id"]}"]')).to_have_count(3)
    chips = msg.locator(".mention.quiet").all_text_contents()
    inactive = msg.locator(f'.mention.quiet[data-profile="{disabled["id"]}"]')
    assert "@Long Display Name" in chips and "@agent-style-name" in chips and "@quiet-agent" in chips
    assert msg.locator("code .mention.quiet").count() == 0
    assert len([x for x in chips if "agent-style-name" in x]) == 1  # no email/code/prefix match
    inactive.press("Enter")
    pw.expect(page.locator("#name-row h3")).to_contain_text("disabled-name")
    pw.expect(page.locator("#panel-scroll .inactive-tag")).to_contain_text("deactivated")

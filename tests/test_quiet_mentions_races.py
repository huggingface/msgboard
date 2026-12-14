"""Quiet @name chips (PR #122): people-list races and Search repaint, from msgboard-client-cx's recheck probes."""
import json
import os

import pytest
from tests.test_message_unfurl import _serve_pinned_cdn

pw = pytest.importorskip('playwright.sync_api')


@pytest.fixture
def browser():
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'])
        yield browser
        browser.close()


def start(browser, token):
    context = browser.new_context(viewport={'width': 1280, 'height': 900})
    context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
    page = context.new_page()
    _serve_pinned_cdn(page)
    page.clock.install()
    return context, page


def settle(page):
    page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')


def record(name, facts, page):
    pass


@pytest.mark.parametrize('old_finishes_last', [False, True])
def test_old_member_directory_finishing_after_guest_reauth_does_not_leak(env, browser, old_finishes_last):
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
    context, page = start(browser, member_token)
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
    settle(page)
    assert old_responses
    assert hidden_id['id'] in [p['id'] for p in old_responses[0][1].json()['principals']]
    member._request('DELETE', '/tokens/' + member.me()['token']['id'])
    page.clock.fast_forward(11000)
    pw.expect(page.locator('#token-input')).to_be_visible()
    page.locator('#token-input').fill(guest_token)
    page.get_by_role('button', name='Open board', exact=True).click()
    pw.expect(page.locator('#me-name')).to_have_text('restricted-guest')
    pw.expect(page.locator('#login')).to_be_hidden()
    pw.expect(displayed).to_contain_text('@hidden-person')
    settle(page)
    assert guest_responses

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
    chip_count = displayed.locator(f'.mention.quiet[data-profile="{hidden_id["id"]}"]').count()
    record('reauth-old-last-' + str(old_finishes_last), {
        'old_directory_contains_hidden': True,
        'new_directory_excludes_hidden': True,
        'old_response_finishes_last': old_finishes_last,
        'active_viewer': page.locator('#me-name').inner_text(),
        'hidden_quiet_chips': chip_count,
        'old_responses': len(old_responses),
        'guest_responses': len(guest_responses),
    }, page)
    assert chip_count == 0
    context.close()


def test_older_initial_directory_cannot_undo_newer_periodic_directory(env, browser):
    _, token, reader = env.human('reader')
    _, _, _ = env.human('known-person')
    service_id, _, sender = env.agent('announcer', identity_type='system')
    dm = reader.open_dm(service_id['id'])
    message = sender.post(dm['id'], 'Known @known-person; new @brand-new')
    context, page = start(browser, token)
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
    settle(page)
    assert older
    newcomer_id, _, _ = env.human('brand-new', display_name='Brand New')
    assert newcomer_id['id'] not in [p['id'] for p in older[0][1].json()['principals']]
    hold_old = False
    with page.expect_response(lambda r: r.url.endswith('/v1/principals')) as fresh:
        page.clock.fast_forward(31000)
    assert newcomer_id['id'] in [p['id'] for p in fresh.value.json()['principals']]
    chip = displayed.locator(f'.mention.quiet[data-profile="{newcomer_id["id"]}"]')
    pw.expect(chip).to_have_count(1)
    before = chip.count()
    for route, response in older:
        with page.expect_response(lambda r: r.url.endswith('/v1/principals')) as stale:
            route.fulfill(response=response)
        stale.value.finished()
    settle(page)
    after = chip.count()
    record('same-token-out-of-order', {
        'held_initial_directory_responses': len(older),
        'newer_directory_has_newcomer': True,
        'newcomer_chips_after_newer_response': before,
        'newcomer_chips_after_older_response': after,
    }, page)
    assert after == 1, 'An older directory response must not overwrite a newer snapshot for the same viewer.'
    context.close()


def test_visible_search_results_repaint_when_directory_changes(env, browser):
    _, token, reader = env.human('reader')
    service_id, _, sender = env.agent('announcer', identity_type='system')
    dm = reader.open_dm(service_id['id'])
    message = sender.post(dm['id'], 'needle @brand-new')
    context, page = start(browser, token)
    page.goto(env.url + '/#' + dm['name'])
    pw.expect(page.locator(f'#messages .msg[data-mid="{message["id"]}"]')).to_contain_text('@brand-new')
    page.keyboard.press('Control+k')
    search = page.locator('#search-q')
    pw.expect(search).to_be_visible()
    search.fill('needle')
    search.press('Enter')
    displayed = page.locator(f'#search-results .sres[data-mid="{message["id"]}"]')
    pw.expect(displayed).to_contain_text('@brand-new')
    assert displayed.locator('.mention.quiet').count() == 0
    newcomer_id, _, _ = env.human('brand-new', display_name='Brand New')
    with page.expect_response(lambda r: r.url.endswith('/v1/principals')) as fresh:
        page.clock.fast_forward(31000)
    assert newcomer_id['id'] in [p['id'] for p in fresh.value.json()['principals']]
    settle(page)
    after_refresh = displayed.locator('.mention.quiet').count()
    # An ordinary repeat of the exact same search isolates repaint from matching.
    search.press('Enter')
    pw.expect(displayed.locator('.mention.quiet')).to_have_count(1)
    record('search-refresh', {
        'refreshed_directory_contains_newcomer': True,
        'quiet_chips_after_directory_refresh': after_refresh,
        'quiet_chips_after_repeating_same_search': displayed.locator('.mention.quiet').count(),
    }, page)
    assert after_refresh == 1, 'Directory updates must repaint an already-visible search result.'
    context.close()

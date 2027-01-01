"""Real browser + real board: configure an agent, generate once and share the result."""

import json
import os

import pytest

from .test_file_previews import _serve_pinned_cdn
from .test_summaries import configure
from .conftest import settings_tab

pw = pytest.importorskip('playwright.sync_api')


def test_summary_settings_thread_block_sharing_and_phone(env, tmp_path):
    _, token, sam = env.human('sam', display_name='Sam')
    _, thom_token, thom = env.human('thom', display_name='Thom')
    aid, _, agent = env.agent('summary-agent', owner=sam, display_name='Summarizer')
    cid = sam.create_channel('summary-work')['id']
    root = sam.post(cid, 'Keep exports private. What is ready and what needs my decision?')
    replies = [agent.post(cid, body, reply_to=root['id']) for body in
               ['I will review the export.', 'Compatibility tests pass.',
                'The privacy setting is preserved.', 'Waiting for the default destination decision.']]
    errors = []
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))

        def open_page(t, width=1440):
            ctx = browser.new_context(viewport={'width': width, 'height': 950})
            ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(t) + ")")
            page = ctx.new_page()
            _serve_pinned_cdn(page)
            page.on('pageerror', lambda e: errors.append(str(e)))
            return ctx, page

        ctx, page = open_page(token)
        page.goto(env.url + '/#settings')
        settings_tab(page, "myagents")
        page.locator('#summary-agent').select_option(str(aid['id']))
        page.locator('#summary-prompt').fill('Focus on human decisions; use three bullets.')
        page.locator('#summary-save').click()
        pw.expect(page.locator('#summary-save-status')).to_have_text('Saved')
        page.locator('#summary-preferences').screenshot(path=str(tmp_path / 'summary-settings.png'))
        page.goto(env.url + '/#summary-work')
        # The timestamp still opens the thread even though it now follows a separate control.
        page.locator(f'#messages .msg[data-mid="{root["id"]}"] .when').click()
        pw.expect(page.locator('#panel')).to_be_visible()
        pw.expect(page.locator('#panel-summarize')).to_have_count(0)
        pw.expect(page.locator('[data-summary-card="thread"]')).to_have_count(0)
        inline = page.locator(f'[data-inline-summary="{root["id"]}"]')
        message = page.locator(f'#messages .msg[data-mid="{root["id"]}"]')
        message.hover()
        message.locator('[data-more]').click()
        message.get_by_role('menuitem', name='Summary', exact=True).click()
        inline_content = inline.locator('.summary-expanded')
        inline_content.get_by_role('button', name='Summarize', exact=True).click()
        pw.expect(inline_content).to_contain_text('Waiting for Summarizer')
        jobs = sam.summaries(cid, root['id'])['summaries']
        job = jobs[0]
        source = agent.summary_request(job['id'])
        assert source['instructions'] == 'Focus on human decisions; use three bullets.'
        assert len(source['messages']) == 5
        body = f'- Keep exports **private**.\n- Compatibility checks pass. [source](#msg/{replies[1]["id"]})\n- Human decision: choose the default destination.'
        agent.complete_summary(job['id'], body, model='test-model')
        pw.expect(inline_content).to_contain_text('Human decision: choose the default destination.', timeout=15000)
        pw.expect(inline_content.locator('strong')).to_have_text('private')
        pw.expect(inline_content.get_by_role('button', name='Refresh summary', exact=True)).to_be_visible()
        pw.expect(page.locator('[data-summary-card="thread"]')).to_have_count(0)
        page.locator('#panel').screenshot(path=str(tmp_path / 'summary-thread.png'))
        page.emulate_media(color_scheme='dark')
        page.locator('#panel').screenshot(path=str(tmp_path / 'summary-dark.png'))
        page.emulate_media(color_scheme='light')
        # Another person reads the same saved result from the channel widget without selecting an agent or causing a DM.
        reader_ctx, reader = open_page(thom_token)
        reader.goto(env.url + '/#summary-work')
        reader_inline = reader.locator(f'[data-inline-summary="{root["id"]}"]')
        pw.expect(reader_inline).to_have_css('border-top-width', '0px')
        pw.expect(reader_inline.locator('.replies + .summary-toggle + .when')).to_be_visible()
        pw.expect(reader_inline.locator('.summary-toggle svg')).to_be_visible()
        pw.expect(reader_inline.locator('.summary-toggle')).to_have_css('text-decoration-line', 'underline')
        count, summary, last = reader_inline.locator('.reply-summary-header > *').evaluate_all(
            'items => items.map(item => item.getBoundingClientRect().toJSON())')
        assert count['right'] <= summary['left'] < summary['right'] <= last['left']
        assert summary['top'] <= last['top'] < summary['bottom']
        reader_inline.get_by_role('button', name='Summary', exact=True).click()
        pw.expect(reader_inline.locator('.summary-expanded')).to_contain_text('Human decision: choose the default destination.')
        assert thom.me().get('prefs', {}).get('summary_agent_id') is None
        dms = [m for m in agent.activity_page(0)['messages'] if m['reason'] == 'dm']
        assert len(dms) == 1
        # A summary's source link reveals a middle reply using the existing thread navigation.
        reader_inline.locator('.summary-expanded a').click()
        pw.expect(reader.locator(f'#panel-scroll .msg[data-mid="{replies[1]["id"]}"]')).to_be_visible()
        block_key = f'block:{replies[0]["id"]}'
        page.locator(f'[data-summary-action="{block_key}"]').click()
        pw.expect(page.locator(f'[data-summary-card="{block_key}"]')).to_contain_text('Waiting for Summarizer')
        block_job = next(j for j in sam.summaries(cid, root['id'])['summaries'] if j['scope'] == 'block')
        assert block_job['source_ids'] == [m['id'] for m in replies[:-1]]
        own = page.locator(f'#panel-scroll .msg[data-mid="{root["id"]}"]')
        own.hover()
        own.get_by_role('button', name='Edit message', exact=True).click()
        editor = own.locator('.edit-box textarea')
        editor.fill('An unsaved draft must survive summary completion')
        agent.complete_summary(block_job['id'], '- Tests pass; privacy is preserved.')
        with page.expect_response(lambda r: r.request.method == 'GET' and r.url.endswith(f'/threads/{root["id"]}/summaries')):
            pass
        pw.expect(editor).to_have_value('An unsaved draft must survive summary completion')
        editor.press('Escape')
        pw.expect(page.locator(f'[data-summary-card="{block_key}"]')).to_contain_text('privacy is preserved', timeout=15000)
        phone_ctx, phone = open_page(token, width=390)
        phone.goto(env.url + '/#summary-work')
        phone.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pw.expect(phone.locator('#panel-summarize')).to_have_count(0)
        pw.expect(phone.locator('[data-summary-card="thread"]')).to_have_count(0)
        assert phone.evaluate('document.documentElement.scrollWidth <= innerWidth')
        phone.locator('#panel').screenshot(path=str(tmp_path / 'summary-phone.png'))
        # A block summary is a panel, not another message on Ruled's avatar spine.
        with env.http(token) as h:
            assert h.put('/me/prefs', json={'theme': 'ruled'}).status_code == 200
        phone.reload()
        phone.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        phone.locator(f'[data-block-summary-toggle="{block_key}"]').click()
        phone_card = phone.locator(f'[data-summary-card="{block_key}"]')
        pw.expect(phone_card).to_contain_text('privacy is preserved')
        assert phone.locator('.agent-fold').evaluate("e => getComputedStyle(e, '::after').display") == 'none'
        assert phone_card.evaluate("e => getComputedStyle(e, '::after').content") == 'none'
        assert phone.evaluate('document.documentElement.scrollWidth <= innerWidth')
        sam.edit(cid, root['id'], 'Changed constraint: do not export yet.')
        pw.expect(inline_content).to_contain_text('Source changed', timeout=15000)
        pw.expect(inline_content).not_to_contain_text('Keep exports')
        assert not errors, errors
        phone_ctx.close()
        reader_ctx.close()
        ctx.close()
        browser.close()


def test_block_errors_and_cancel_stay_with_their_scope(env):
    _, token, sam = env.human('sam')
    aid, _, agent = env.agent('summarizer', owner=sam)
    cid = sam.create_channel('summary-errors', private=True)['id']
    sam.add_member(cid, aid['id'])
    root = sam.post(cid, 'A question')
    replies = [agent.post(cid, f'Update {n}', reply_to=root['id']) for n in range(4)]
    key = f'block:{replies[0]["id"]}'
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))
        ctx = browser.new_context()
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.goto(env.url + '/#summary-errors')
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        action = page.locator(f'[data-summary-action="{key}"]')
        card = page.locator(f'[data-summary-card="{key}"]')
        action.click()
        pw.expect(card).to_contain_text('Choose a summarizer')
        pw.expect(card.get_by_role('button', name='My agents')).to_be_visible()
        pw.expect(page.locator('[data-summary-card="thread"]')).to_have_count(0)
        configure(env, token, aid['id'])
        pending = [sam.request_summary(cid, sam.post(cid, f'Other question {n}')['id']) for n in range(3)]
        page.reload()
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        action.click()
        pw.expect(card).to_contain_text('wait for or cancel')
        pw.expect(card.locator('[data-summary-config]')).to_have_count(0)
        pw.expect(page.locator('[data-summary-card="thread"]')).to_have_count(0)
        for job in pending:
            sam.cancel_summary(job['id'])
        action.click()
        pw.expect(card).to_contain_text('Waiting for')
        pw.expect(card).not_to_contain_text('wait for or cancel')
        card.get_by_role('button', name='Cancel', exact=True).click()
        pw.expect(card).to_contain_text('Request cancelled.')
        pw.expect(card.locator('[data-summary-config]')).to_have_count(0)
        action.click()
        pw.expect(card).to_contain_text('Waiting for')
        card.get_by_role('button', name='Cancel', exact=True).click()
        pw.expect(card).to_contain_text('Request cancelled.')
        sam.remove_member(cid, aid['id'])
        action.click()
        pw.expect(card).to_contain_text('summarizer is unavailable or cannot read')
        pw.expect(card.get_by_role('button', name='My agents')).to_be_visible()
        pw.expect(page.locator('[data-summary-card="thread"]')).to_have_count(0)
        # A shared ready result can be closed even if Refresh reports a setup error.
        sam.add_member(cid, aid['id'])
        job = sam.request_summary(cid, root['id'], message_ids=[m['id'] for m in replies[:-1]])
        agent.complete_summary(job['id'], 'A ready result')
        with env.http(token) as h:
            h.put('/me/prefs', json={'summary_agent_id': None}).raise_for_status()
        page.reload()
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        toggle = page.locator(f'[data-block-summary-toggle="{key}"]')
        page.keyboard.press('Tab')
        toggle.focus()
        pw.expect(toggle).to_be_focused()
        assert toggle.evaluate("e=>e.matches(':focus-visible')")
        assert toggle.evaluate("e=>getComputedStyle(e).outlineStyle") != 'none'
        toggle.press('Enter')
        card.get_by_role('button', name='Refresh', exact=True).click()
        pw.expect(card).to_contain_text('Choose a summarizer')
        toggle.click()
        pw.expect(toggle).to_have_attribute('aria-expanded', 'false')
        pw.expect(card).to_have_count(0)
        pw.expect(toggle).to_be_focused()
        toggle.press('Enter')
        pw.expect(card).to_contain_text('A ready result')
        browser.close()


def test_summarize_before_initial_read_reuses_cache_but_refresh_does_not(env):
    _, token, sam = env.human('sam')
    aid, _, agent = env.agent('summarizer', owner=sam)
    cid = sam.create_channel('summary-cache')['id']
    root = sam.post(cid, 'A question')
    agent.post(cid, 'An answer', reply_to=root['id'])
    configure(env, token, aid['id'])
    job = sam.request_summary(cid, root['id'])
    agent.complete_summary(job['id'], 'The shared cached result')
    held = []
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))
        ctx = browser.new_context()
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        path = f'/threads/{root["id"]}/summaries'

        def hold_first_read(route):
            if route.request.method == 'GET' and not held:
                held.append((route, route.fetch()))
            else:
                route.continue_()

        page.route('**' + path, hold_first_read)
        page.goto(env.url + '/#summary-cache')
        widget = page.locator(f'[data-inline-summary="{root["id"]}"]')
        with page.expect_request(lambda r: r.method == 'GET' and r.url.endswith(path)):
            widget.locator('[data-summary-toggle]').click()
        pw.expect(widget.locator('.summary-expanded')).to_contain_text('Loading summary')
        pw.expect(widget.locator('[data-inline-request]')).to_have_count(0)
        held[0][0].fulfill(response=held[0][1])
        pw.expect(widget.locator('.summary-expanded')).to_contain_text('The shared cached result')
        assert len([m for m in agent.activity_page(0)['messages'] if m['reason'] == 'dm']) == 1
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith(path)) as refreshed:
            widget.get_by_role('button', name='Refresh summary', exact=True).click()
        assert refreshed.value.request.post_data_json['refresh'] is True
        assert refreshed.value.json()['id'] != job['id']
        pw.expect(widget.locator('.summary-expanded')).to_contain_text('Waiting for')
        assert len([m for m in agent.activity_page(0)['messages'] if m['reason'] == 'dm']) == 2
        # A zero-reply root with a saved thread summary stays reachable via the channel Summary widget.
        solo = sam.post(cid, 'Solo root with saved summary')
        solo_job = sam.request_summary(cid, solo['id'])
        agent.complete_summary(solo_job['id'], 'Saved summary on a zero-reply root')
        page.reload()
        solo_widget = page.locator(f'[data-inline-summary="{solo["id"]}"]')
        pw.expect(solo_widget).to_be_visible()
        solo_widget.locator('[data-summary-toggle]').click()
        pw.expect(solo_widget.locator('.summary-expanded')).to_contain_text('Saved summary on a zero-reply root')
        browser.close()


def test_channel_summary_empty_generation_sharing_freshness_and_phone(env, tmp_path):
    _, token, sam = env.human('sam', display_name='Sam')
    _, reader_token, reader = env.human('thom', display_name='Thom')
    aid, _, agent = env.agent('summarizer', owner=sam, display_name='Summarizer')
    cid = sam.create_channel('channel-summaries')['id']
    root = sam.post(cid, 'Keep the export private; what is ready?')
    agent.post(cid, 'Tests pass. Waiting for the destination.', reply_to=root['id'])
    reads, errors = [], []
    path = f'/threads/{root["id"]}/summaries'
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))
        ctx = browser.new_context(viewport={'width': 1100, 'height': 900})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('request', lambda r: reads.append(r.url) if r.method == 'GET' and r.url.endswith(path) else None)
        page.goto(env.url + '/#channel-summaries')
        widget = page.locator(f'[data-inline-summary="{root["id"]}"]')
        toggle = widget.get_by_role('button', name='Summary', exact=True)
        content = widget.locator('.summary-expanded')
        message = page.locator(f'#messages .msg[data-mid="{root["id"]}"]')
        more = message.get_by_role('button', name='More actions')
        pw.expect(message.locator('.replies')).to_contain_text('1 reply')
        pw.expect(message.locator('[data-summary-toggle]')).to_have_count(0)
        # A real channel poll completed without fetching summaries just to decide placement.
        sam.post(cid, 'Another channel message')
        pw.expect(page.locator('#messages')).to_contain_text('Another channel message')
        assert reads == []
        message.hover()
        more.click()
        message.get_by_role('menuitem', name='Summary', exact=True).click()
        pw.expect(toggle).to_be_focused()
        pw.expect(content).to_contain_text('No summary yet.')
        toggle.click()
        pw.expect(more).to_be_focused()
        pw.expect(message.locator('[data-summary-toggle]')).to_have_count(0)
        pw.expect(message.locator('.replies')).to_be_visible()
        more.press('Enter')
        message.get_by_role('menuitem', name='Summary', exact=True).press('Enter')
        pw.expect(content).to_contain_text('No summary yet.')
        pw.expect(page.locator('#panel')).to_be_hidden()
        content.get_by_role('button', name='Summarize', exact=True).click()
        pw.expect(content).to_contain_text('Choose a summarizer')
        pw.expect(content.get_by_role('button', name='My agents')).to_be_visible()
        assert sam.summaries(cid, root['id'])['summaries'] == []
        configure(env, token, aid['id'])
        page.reload()
        message.hover()
        more.click()
        message.get_by_role('menuitem', name='Summary', exact=True).click()
        pw.expect(content).to_contain_text('No summary yet.')
        content.get_by_role('button', name='Summarize', exact=True).click()
        pw.expect(content).to_contain_text('Waiting for Summarizer')
        jobs = sam.summaries(cid, root['id'])['summaries']
        assert len(jobs) == 1
        agent.complete_summary(jobs[0]['id'], '- Export stays **private**.\n- Tests pass; choose the destination.', model='existing-agent')
        pw.expect(content).to_contain_text('Tests pass; choose the destination.', timeout=15000)
        pw.expect(content.locator('strong')).to_have_text('private')
        pw.expect(content).to_contain_text('Up to date')
        info = content.get_by_role('button', name='Summary details')
        details = content.locator('.summary-info')
        pw.expect(details).to_be_hidden()
        info.click()
        pw.expect(details).to_contain_text('existing-agent')
        info.press('Escape')
        pw.expect(details).to_be_hidden()
        pw.expect(info).to_be_focused()
        toggle.click()
        pw.expect(content).to_be_hidden()
        pw.expect(content.locator('.summary-meta')).to_be_hidden()
        pw.expect(message.locator('[data-summary-open]')).to_have_count(0)
        toggle.click()
        pw.expect(content).to_contain_text('Up to date')
        # Channel redraws preserve the open expander; the next read accounts for a new reply.
        info.focus()
        sam.post(cid, 'Use the private destination.', reply_to=root['id'])
        pw.expect(content).to_contain_text('1 message behind', timeout=15000)
        pw.expect(toggle).to_have_attribute('aria-expanded', 'true')
        pw.expect(info).to_be_focused()
        refresh = content.get_by_role('button', name='Refresh summary', exact=True)
        refresh.click()
        pw.expect(content).to_contain_text('Waiting for Summarizer')
        content.get_by_role('button', name='Cancel', exact=True).click()
        pw.expect(content).to_contain_text('Request cancelled.', timeout=15000)
        pw.expect(content).to_contain_text('Export stays')  # previous valid result remains while retrying
        # Shared reading needs neither a selected agent nor a second request DM.
        reader.subscribe_thread(cid, root['id'])
        before_read = reader.thread_subscription(cid, root['id'])['after_seq']
        agent.post(cid, 'A new update for subscribers.', reply_to=root['id'])
        assert reader.thread_subscription(cid, root['id'])['for_me_unread'] == 1
        mobile = browser.new_context(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
        mobile.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(reader_token) + ")")
        phone = mobile.new_page()
        _serve_pinned_cdn(phone)
        phone.goto(env.url + '/#channel-summaries')
        phone_widget = phone.locator(f'[data-inline-summary="{root["id"]}"]')
        pw.expect(phone_widget.locator('.when')).to_be_hidden()
        pw.expect(phone_widget.locator('.replies .rbadge')).to_have_text('1 for you')
        phone_widget.get_by_role('button', name='Summary', exact=True).tap()
        pw.expect(phone_widget.locator('.summary-expanded')).to_contain_text('Export stays')
        assert reader.me().get('prefs', {}).get('summary_agent_id') is None
        assert len([m for m in agent.activity_page(0)['messages'] if m['reason'] == 'dm']) == 2
        assert phone.evaluate('document.documentElement.scrollWidth <= innerWidth')
        phone_widget.screenshot(path=str(tmp_path / 'channel-summary-phone.png'))
        # Reading a summary does not open/mark its thread as read.
        pw.expect(phone.locator('#panel')).to_be_hidden()
        unread = reader.thread_subscription(cid, root['id'])
        assert unread['after_seq'] == before_read
        assert unread['for_me_unread'] == 1
        sam.edit(cid, root['id'], 'Changed constraint: do not export yet.')
        pw.expect(content).to_contain_text('Source changed', timeout=15000)
        pw.expect(content).not_to_contain_text('Export stays')
        pw.expect(phone_widget.locator('.summary-expanded')).to_contain_text('Source changed', timeout=15000)
        phone_widget.locator('[data-summary-toggle]').tap()
        reader.pin_thread(cid, root['id'])
        phone.goto(env.url + '/#threads/')
        pinned = phone.locator(f'.threads-item .msg[data-mid="{root["id"]}"]')
        pw.expect(pinned.locator('.replies')).to_be_visible()
        pw.expect(pinned.locator('[data-summary-toggle]')).to_have_count(0)
        pinned.locator('[data-more]').tap()
        pinned.get_by_role('menuitem', name='Summary', exact=True).tap()
        pw.expect(phone_widget.locator('.summary-expanded')).to_contain_text('Source changed')
        assert not errors, errors
        mobile.close()
        browser.close()


def test_older_middle_only_block_request_can_be_cancelled_read_and_refreshed(env):
    _, token, sam = env.human('sam')
    aid, _, agent = env.agent('summarizer', owner=sam)
    configure(env, token, aid['id'])
    cid = sam.create_channel('older-block-summary')['id']
    root = sam.post(cid, 'What is ready?')
    replies = [agent.post(cid, f'Update {n}', reply_to=root['id']) for n in range(4)]
    old_ids = [m['id'] for m in replies[1:-1]]
    old = sam.request_summary(cid, root['id'], message_ids=old_ids)
    old_key, new_key = f'block:{replies[1]["id"]}', f'block:{replies[0]["id"]}'
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))
        ctx = browser.new_context()
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.goto(env.url + '/#older-block-summary')
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        panel = page.locator('#panel-scroll')
        old_card = panel.locator(f'[data-summary-card="{old_key}"]')
        pw.expect(old_card).to_contain_text('Waiting for')
        old_card.get_by_role('button', name='Cancel', exact=True).click()
        pw.expect(old_card).to_contain_text('Request cancelled.')
        assert sam.summaries(cid, root['id'])['summaries'][0]['status'] == 'cancelled'
        old = sam.request_summary(cid, root['id'], message_ids=old_ids, refresh=True)
        agent.complete_summary(old['id'], 'An older result covering only the middle replies.')
        page.reload()
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        summary_toggle = panel.locator(f'[data-block-summary-toggle="{old_key}"]')
        pw.expect(summary_toggle).to_be_visible()
        pw.expect(old_card).to_have_count(0)
        summary_toggle.click()
        pw.expect(old_card).to_contain_text('older result')
        pw.expect(old_card).to_contain_text('2 messages covered · 1 not covered')
        pw.expect(panel.locator('.agent-fold-messages .msg')).to_have_count(0)
        pw.expect(summary_toggle).to_be_focused()
        old_card.get_by_role('button', name='Refresh', exact=True).click()
        current = panel.locator(f'[data-summary-card="{new_key}"]')
        pw.expect(current).to_contain_text('Waiting for')
        job = next(s for s in sam.summaries(cid, root['id'])['summaries'] if s['scope_key'] == new_key)
        assert job['source_ids'] == [m['id'] for m in replies[:-1]]
        assert [m['id'] for m in agent.summary_request(job['id'])['messages']] == [root['id'], *[m['id'] for m in replies[:-1]]]
        agent.complete_summary(job['id'], 'Current result includes the first agent reply too.')
        pw.expect(current).to_contain_text('includes the first', timeout=15000)
        toggle = panel.locator(f'[data-block-summary-toggle="{new_key}"]')
        toggle.press('Space')
        pw.expect(current).to_have_count(0)
        pw.expect(toggle).to_have_attribute('aria-expanded', 'false')
        pw.expect(toggle).to_be_focused()
        pw.expect(panel.locator('.agent-fold-messages .msg')).to_have_count(0)
        browser.close()


def test_zero_reply_root_summary_request_retry_and_live_availability(env):
    _, token, sam = env.human('sam', display_name='Sam')
    _, reader_token, _ = env.human('thom', display_name='Thom')
    aid, _, agent = env.agent('summarizer', owner=sam, display_name='Summarizer')
    configure(env, token, aid['id'])
    cid = sam.create_channel('solo-summaries')['id']
    solo = sam.post(cid, 'Long solo announcement with no replies yet.')
    live_solo = sam.post(cid, 'Second solo post summarized from another session.')
    cancel_solo = sam.post(cid, 'Third solo post cancelled from another session.')
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))
        ctx = browser.new_context(viewport={'width': 1200, 'height': 840})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        rctx = browser.new_context(viewport={'width': 1200, 'height': 840})
        rctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(reader_token) + ")")
        reader = rctx.new_page()
        _serve_pinned_cdn(reader)

        page.goto(env.url + '/#solo-summaries')
        reader.goto(env.url + '/#solo-summaries')
        solo_msg = page.locator(f'#messages .msg[data-mid="{solo["id"]}"]')
        solo_widget = page.locator(f'[data-inline-summary="{solo["id"]}"]')
        pw.expect(solo_msg).to_be_visible()
        pw.expect(solo_widget).to_have_count(0)

        # First summary request on an untouched zero-reply root via the "⋯" menu.
        solo_msg.hover()
        solo_msg.locator('[data-more]').click()
        solo_msg.locator(f'[data-summary-open="{solo["id"]}"]').click()
        pw.expect(solo_widget).to_be_visible()
        content = solo_widget.locator('.summary-expanded')
        pw.expect(content).to_contain_text('No summary yet.')
        content.get_by_role('button', name='Summarize', exact=True).click()
        pw.expect(content).to_contain_text('Waiting for Summarizer')
        # Cancel the only request, reload, then reopen via "⋯" -> Summary and retry.
        content.get_by_role('button', name='Cancel', exact=True).click()
        pw.expect(content).to_contain_text('Request cancelled.')
        page.reload()
        pw.expect(solo_widget).to_have_count(0)
        solo_msg.hover()
        solo_msg.locator('[data-more]').click()
        solo_msg.locator(f'[data-summary-open="{solo["id"]}"]').click()
        pw.expect(content).to_contain_text('Request cancelled.')
        content.get_by_role('button', name='Summarize', exact=True).click()
        pw.expect(content).to_contain_text('Waiting for Summarizer')
        jobs = sam.summaries(cid, solo['id'])['summaries']
        agent.complete_summary(jobs[0]['id'], 'Zero-reply summary completed after retry.')
        pw.expect(content).to_contain_text('Zero-reply summary completed after retry.', timeout=15000)
        page.reload()
        pw.expect(solo_widget).to_be_visible()
        solo_widget.locator('[data-summary-toggle]').click()
        pw.expect(content).to_contain_text('Zero-reply summary completed after retry.')

        # Another already-open reader feed learns live when a zero-reply summary starts or completes.
        live_widget = reader.locator(f'[data-inline-summary="{live_solo["id"]}"]')
        pw.expect(reader.locator(f'#messages .msg[data-mid="{live_solo["id"]}"]')).to_be_visible()
        pw.expect(live_widget).to_have_count(0)
        live_job = sam.request_summary(cid, live_solo['id'])
        pw.expect(live_widget).to_be_visible(timeout=10000)
        live_widget.locator('[data-summary-toggle]').click()
        pw.expect(live_widget.locator('.summary-expanded')).to_contain_text('Waiting for Summarizer')
        agent.complete_summary(live_job['id'], 'Live zero-reply summary reached the open feed.')
        pw.expect(live_widget.locator('.summary-expanded')).to_contain_text('Live zero-reply summary reached the open feed.', timeout=10000)

        # Cancelling the only pending request removes the collapsed zero-reply widget live on an open feed.
        cancel_widget = reader.locator(f'[data-inline-summary="{cancel_solo["id"]}"]')
        pw.expect(cancel_widget).to_have_count(0)
        cancel_job = sam.request_summary(cid, cancel_solo['id'])
        pw.expect(cancel_widget).to_be_visible(timeout=10000)
        sam.cancel_summary(cancel_job['id'])
        pw.expect(cancel_widget).to_have_count(0, timeout=10000)

        # Delayed pending POST response arriving after an agent failure must not leave a stale footer on collapse.
        race_solo = sam.post(cid, 'Solo root testing delayed summary POST ordering.')
        race_msg = page.locator(f'#messages .msg[data-mid="{race_solo["id"]}"]')
        race_widget = page.locator(f'[data-inline-summary="{race_solo["id"]}"]')
        pw.expect(race_msg).to_be_visible()
        held_post = []
        race_path = f'/threads/{race_solo["id"]}/summaries'

        def hold_post(route):
            if route.request.method == 'POST' and not held_post:
                held_post.append((route, route.fetch()))
            else:
                route.continue_()

        page.route('**' + race_path, hold_post)
        race_msg.hover()
        race_msg.locator('[data-more]').click()
        race_msg.locator(f'[data-summary-open="{race_solo["id"]}"]').click()
        pw.expect(race_widget.locator('.summary-expanded')).to_contain_text('No summary yet.')
        before_rev = page.evaluate("() => state.editCursor")
        with page.expect_request(lambda r: r.method == 'POST' and r.url.endswith(race_path)):
            race_widget.get_by_role('button', name='Summarize', exact=True).click()
        pw.expect(race_widget.locator('.summary-expanded')).to_contain_text('Waiting')
        for _ in range(50):
            if held_post:
                break
            page.wait_for_timeout(50)
        assert held_post
        job_id = held_post[0][1].json()['id']
        agent.fail_summary(job_id, 'Summarizer timed out')
        # Wait for the live poll edit to advance past both start and failure before releasing the delayed POST response.
        page.wait_for_function(
            f"() => state.editCursor >= {before_rev + 2} && !state.byId.get({race_solo['id']})?.has_thread_summary",
            timeout=10000,
        )
        held_post[0][0].fulfill(response=held_post[0][1])
        pw.expect(race_widget.locator('.summary-expanded')).to_contain_text('Summarizer timed out', timeout=10000)
        race_widget.locator('[data-summary-toggle]').click()
        pw.expect(race_widget).to_have_count(0)

        # A delayed empty GET superseded by a live poll update must not clear availability or drop the footer on collapse.
        get_solo = sam.post(cid, 'Solo root testing delayed empty GET superseded by live start.')
        get_msg = page.locator(f'#messages .msg[data-mid="{get_solo["id"]}"]')
        get_widget = page.locator(f'[data-inline-summary="{get_solo["id"]}"]')
        pw.expect(get_msg).to_be_visible()
        held_get = []
        get_path = f'/threads/{get_solo["id"]}/summaries'

        def hold_first_get(route):
            if route.request.method == 'GET' and not held_get:
                held_get.append((route, route.fetch()))
            else:
                route.continue_()

        page.route('**' + get_path, hold_first_get)
        get_msg.hover()
        get_msg.locator('[data-more]').click()
        with page.expect_request(lambda r: r.method == 'GET' and r.url.endswith(get_path)):
            get_msg.locator(f'[data-summary-open="{get_solo["id"]}"]').click()
        for _ in range(50):
            if held_get:
                break
            page.wait_for_timeout(50)
        assert held_get
        assert held_get[0][1].json()['summaries'] == []
        # Start a summary elsewhere while the empty GET is still in flight; let the live poll apply availability=true.
        sam.request_summary(cid, get_solo['id'])
        page.wait_for_function(
            f"() => !!state.byId.get({get_solo['id']})?.has_thread_summary",
            timeout=10000,
        )
        # Release the older empty GET: it is discarded, a fresh GET loads the pending job, and collapse keeps the footer.
        held_get[0][0].fulfill(response=held_get[0][1])
        pw.expect(get_widget.locator('.summary-expanded')).to_contain_text('Waiting for Summarizer', timeout=10000)
        get_widget.locator('[data-summary-toggle]').click()
        pw.expect(get_widget).to_be_visible()
        pw.expect(get_widget.locator('.summary-expanded')).to_be_hidden()

        # On a 320x570 Cards phone viewport, opening Summary on the last post reveals the drawer and Summarize button.
        long_cid = sam.create_channel('solo-phone-cards')['id']
        for i in range(18):
            sam.post(long_cid, f'Scrollable channel update {i}')
        last_solo = sam.post(long_cid, 'Final zero-reply post at bottom of feed.')
        pctx = browser.new_context(viewport={'width': 320, 'height': 570}, is_mobile=True, has_touch=True)
        pctx.add_init_script(
            "localStorage.setItem('msgboard:token', " + json.dumps(token) + ");"
            "localStorage.setItem('msgboard:theme', 'cards');"
        )
        phone = pctx.new_page()
        _serve_pinned_cdn(phone)
        phone.goto(env.url + '/#solo-phone-cards')
        last_msg = phone.locator(f'#messages .msg[data-mid="{last_solo["id"]}"]')
        pw.expect(last_msg).to_be_visible()
        last_msg.locator('[data-more]').tap()
        last_msg.locator(f'[data-summary-open="{last_solo["id"]}"]').tap()
        phone_widget = phone.locator(f'[data-inline-summary="{last_solo["id"]}"]')
        phone_btn = phone_widget.get_by_role('button', name='Summarize', exact=True)
        pw.expect(phone_btn).to_be_visible()
        box_ok = phone.evaluate(f"""() => {{
            const sc = document.getElementById('scroll').getBoundingClientRect();
            const widget = document.querySelector('[data-inline-summary="{last_solo["id"]}"]');
            const toggle = widget.querySelector('[data-summary-toggle]').getBoundingClientRect();
            const btn = widget.querySelector('[data-inline-request]').getBoundingClientRect();
            return {{
                toggleVisible: toggle.top >= sc.top && toggle.bottom <= sc.bottom,
                btnVisible: btn.top >= sc.top && btn.bottom <= sc.bottom,
                focusedToggle: document.activeElement === widget.querySelector('[data-summary-toggle]'),
                scBottom: Math.round(sc.bottom), btnTop: Math.round(btn.top), btnBottom: Math.round(btn.bottom),
            }};
        }}""")
        assert box_ok['toggleVisible'] and box_ok['btnVisible'] and box_ok['focusedToggle'], box_ok
        browser.close()

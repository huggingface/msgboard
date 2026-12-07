"""Real browser + real board: configure an agent, generate once and share the result."""

import json
import os

import pytest

from .test_file_previews import _serve_pinned_cdn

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
        page.locator('#summary-agent').select_option(str(aid['id']))
        page.locator('#summary-prompt').fill('Focus on human decisions; use three bullets.')
        page.locator('#summary-save').click()
        pw.expect(page.locator('#summary-save-status')).to_have_text('Saved')
        page.locator('#summary-preferences').screenshot(path=str(tmp_path / 'summary-settings.png'))
        page.goto(env.url + '/#summary-work')
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        page.locator('#panel-summarize').click()
        card = page.locator('[data-summary-card="thread"]')
        pw.expect(card).to_contain_text('Waiting for Summarizer')
        jobs = sam.summaries(cid, root['id'])['summaries']
        job = jobs[0]
        source = agent.summary_request(job['id'])
        assert source['instructions'] == 'Focus on human decisions; use three bullets.'
        assert len(source['messages']) == 5
        body = f'- Keep exports **private**.\n- Compatibility checks pass. [source](#msg/{replies[1]["id"]})\n- Human decision: choose the default destination.'
        agent.complete_summary(job['id'], body, model='test-model')
        pw.expect(card).to_contain_text('Human decision: choose the default destination.')
        pw.expect(card.locator('strong')).to_have_text('private')
        pw.expect(page.locator('#panel-summarize')).to_have_text('Refresh thread')
        page.locator('#panel').screenshot(path=str(tmp_path / 'summary-thread.png'))
        page.emulate_media(color_scheme='dark')
        page.locator('#panel').screenshot(path=str(tmp_path / 'summary-dark.png'))
        page.emulate_media(color_scheme='light')
        # Another person reads the same saved result without selecting an agent or causing a DM.
        reader_ctx, reader = open_page(thom_token)
        reader.goto(env.url + '/#summary-work')
        reader.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pw.expect(reader.locator('[data-summary-card="thread"]')).to_contain_text('requested by Sam')
        assert thom.me().get('prefs', {}).get('summary_agent_id') is None
        dms = [m for m in agent.activity_page(0)['messages'] if m['reason'] == 'dm']
        assert len(dms) == 1
        # A summary's source link reveals a middle reply using the existing thread navigation.
        reader.locator('[data-summary-card="thread"] a').click()
        pw.expect(reader.locator(f'#panel-scroll .msg[data-mid="{replies[1]["id"]}"]')).to_be_visible()
        block_key = f'block:{replies[1]["id"]}'
        page.locator(f'[data-summary-action="{block_key}"]').click()
        pw.expect(page.locator(f'[data-summary-card="{block_key}"]')).to_contain_text('Waiting for Summarizer')
        block_job = next(j for j in sam.summaries(cid, root['id'])['summaries'] if j['scope'] == 'block')
        assert block_job['source_ids'] == [m['id'] for m in replies[1:3]]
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
        pw.expect(phone.locator('#panel-summarize')).to_be_visible()
        pw.expect(phone.locator('[data-summary-card="thread"]')).to_contain_text('Human decision:')
        assert phone.evaluate('document.documentElement.scrollWidth <= innerWidth')
        phone.locator('#panel').screenshot(path=str(tmp_path / 'summary-phone.png'))
        # The summary is a panel, not another message on Ruled's avatar spine.
        with env.http(token) as h:
            assert h.put('/me/prefs', json={'theme': 'ruled'}).status_code == 200
        phone.reload()
        phone.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        phone_card = phone.locator('[data-summary-card="thread"]')
        pw.expect(phone_card).to_contain_text('Human decision:')
        assert phone_card.evaluate("e => getComputedStyle(e, '::after').display") == 'none'
        assert phone.evaluate('document.documentElement.scrollWidth <= innerWidth')
        sam.edit(cid, root['id'], 'Changed constraint: do not export yet.')
        pw.expect(card).to_contain_text('Source changed', timeout=15000)
        pw.expect(card).not_to_contain_text('Keep exports')
        assert not errors, errors
        phone_ctx.close()
        reader_ctx.close()
        ctx.close()
        browser.close()

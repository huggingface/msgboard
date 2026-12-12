"""Task attention, DM history and thread reading positions on a real board."""

import json
import os
import re
import struct
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_thread_panel_preserves_channel_reading_position(env):
    _, token, owner = env.human("reader", role="admin")
    channel = owner.create_channel("reading")
    for i in range(18):
        owner.create_channel(f"scroll-sidebar-{i}")
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    image = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1200, 900, 8, 2, 0, 0, 0))
             + chunk(b"IDAT", zlib.compress((b"\0" + bytes([230, 230, 230]) * 1200) * 900)) + chunk(b"IEND", b""))
    messages = []
    for i in range(45):
        attachments = [owner.upload(channel["id"], image, filename=f"preview-{i}.png", content_type="image/png")["id"]] if i in (4, 12) else []
        body = f"Message {i}: " + "A longer paragraph wraps differently when the thread opens. " * (200 if i == 30 else 12)
        if i == 22:
            body += "\n```python\nvalue = 'a line that can scroll sideways'\nprint(value)\n```\nEnd of this post."
        messages.append(owner.post(channel["id"], body, attachments=attachments))
    for message in (messages[22], messages[30], messages[-1]):
        owner.post(channel["id"], "A reply that needs scrolling. " * 60, reply_to=message["id"])
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"), ignore_default_args=["--hide-scrollbars"])
        context = browser.new_context(viewport={"width": 1440, "height": 850})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        # Observe native object URL allocations without substituting the image decoder.
        context.add_init_script("""(() => {
            window.previewURLs = 0;
            const create = URL.createObjectURL;
            URL.createObjectURL = function(blob) {
                if (blob.type === 'image/png') window.previewURLs++;
                return create.call(this, blob);
            };
        })()""")
        context.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        held_images = []
        slow_images = [True]
        def hold_images(route):
            if route.request.url.endswith('/info') or not slow_images[0]:
                route.continue_()
            else:
                held_images.append(route)
        page.route('**/v1/attachments/**', hold_images)
        page.goto(env.url + "/#reading")
        pw.expect(page.locator('#messages .msg')).to_have_count(45)
        pw.expect(page.locator('#messages .fchip .fname').filter(has_text=re.compile(r'\.png$'))).to_have_count(2)
        assert len(held_images) == 2
        # Redraw before either decode finishes: old and new copies must share one load.
        previous_message = page.locator('#messages .msg').first.element_handle()
        page.locator('#me-who').click()
        pw.expect(page.locator('#panel-scroll .profile')).to_be_visible()
        page.locator('#panel-close').click()
        page.wait_for_function("previous => document.querySelector('#messages .msg') !== previous", arg=previous_message)
        held_images[0].continue_()
        page.wait_for_function("[...document.querySelectorAll('#messages .fchip img')].filter(i => i.complete && i.naturalWidth > 0).length === 1")
        # Entering a channel stays at the end after delayed image previews have decoded.
        page.wait_for_function("(()=>{const s=document.getElementById('scroll');return s.scrollHeight-s.scrollTop-s.clientHeight<3})()")
        root_id = messages[22]["id"]
        root = page.locator(f'#messages .msg[data-mid="{root_id}"]')
        code = root.locator('pre')
        code.evaluate("el => { const sc=document.getElementById('scroll'); sc.scrollTop += el.getBoundingClientRect().top-sc.getBoundingClientRect().top-30; }")
        top = code.bounding_box()["y"]
        # One preview is still decoding above the reading line: its growth must not move it.
        slow_images[0] = False
        held_images[1].continue_()
        page.wait_for_function("[...document.querySelectorAll('#messages .fchip img')].filter(i => i.complete && i.naturalWidth > 0).length === 2")
        assert abs(code.bounding_box()["y"] - top) < 3
        assert page.evaluate('window.previewURLs') == 2
        # Opening, reading and closing a thread must preserve the feed rows and decoded previews.
        preview = page.locator(f'#messages .msg[data-mid="{messages[4]["id"]}"]')
        preview.evaluate("el => { const sc=document.getElementById('scroll'); sc.scrollTop += el.getBoundingClientRect().top-sc.getBoundingClientRect().top-30; }")
        page.evaluate("""() => {
            window.previewFlashes = 0;
            window.previewObserver = new MutationObserver(() => {
                if (document.querySelector('#messages .fchip:not(.img)')) window.previewFlashes++;
            });
            window.previewObserver.observe(document.getElementById('messages'), {childList: true, subtree: true});
        }""")
        feed_row = preview.element_handle()
        preview.hover(position={'x': 120, 'y': 30})
        preview.locator('.actions [data-thread]').click()
        pw.expect(preview).to_have_class(re.compile('open-thread'))
        assert page.evaluate('window.previewFlashes') == 0
        page.locator('#panel-close').click()
        pw.expect(preview).not_to_have_class(re.compile('open-thread'))
        assert page.evaluate('window.previewFlashes') == 0
        assert feed_row.evaluate('el => el.isConnected')
        page.evaluate('window.previewObserver.disconnect()')
        code.evaluate("el => { const sc=document.getElementById('scroll'); sc.scrollTop += el.getBoundingClientRect().top-sc.getBoundingClientRect().top-30; }")
        top = code.bounding_box()["y"]
        # A native click, rather than calling the dashboard's internal functions.
        root.locator(f'.replies[data-thread="{root_id}"]').click()
        pw.expect(page.locator('#panel-composer textarea')).to_be_visible()
        pw.expect(root).to_be_in_viewport()
        page.wait_for_function("({id,top}) => Math.abs(document.querySelector('#messages .msg[data-mid=\"'+id+'\"] pre').getBoundingClientRect().top-top)<3", arg={"id":root_id,"top":top}, timeout=3000)
        page.locator('#panel-close').click()
        page.wait_for_function("({id,top}) => Math.abs(document.querySelector('#messages .msg[data-mid=\"'+id+'\"] pre').getBoundingClientRect().top-top)<3", arg={"id":root_id,"top":top}, timeout=3000)
        # A partially visible message header is also a valid nearby anchor.
        root.evaluate("el => { const sc=document.getElementById('scroll'); sc.scrollTop += el.getBoundingClientRect().top-sc.getBoundingClientRect().top+30; }")
        header_top = root.bounding_box()['y']
        root.locator('.replies').click()
        pw.expect(root).to_have_class(re.compile('open-thread'))
        page.wait_for_function("({id,top}) => Math.abs(document.querySelector('#messages .msg[data-mid=\"'+id+'\"]').getBoundingClientRect().top-top)<3", arg={"id":root_id,"top":header_top}, timeout=3000)
        page.locator('#panel-close').click()
        # A long post's header is offscreen when its visible reply control opens a thread.
        long_id = messages[30]["id"]
        long = page.locator(f'#messages .msg[data-mid="{long_id}"]')
        reply = long.locator('.replies')
        reply.scroll_into_view_if_needed()
        assert long.bounding_box()['y'] < page.locator('#scroll').bounding_box()['y']
        reply_top = reply.bounding_box()['y']
        reply.click()
        pw.expect(long).to_have_class(re.compile('open-thread'))
        page.wait_for_function("({id,top}) => Math.abs(document.querySelector('#messages .msg[data-mid=\"'+id+'\"] .replies').getBoundingClientRect().top-top)<3", arg={"id": long_id, "top": reply_top})
        # Deleting the only reply removes the saved reply-control anchor on redraw.
        message_top = long.bounding_box()['y']
        page.once('dialog', lambda dialog: dialog.accept())
        panel_reply = page.locator('#panel-scroll .msg[data-mid]').last
        panel_reply.hover()
        panel_reply.locator('[data-more]').click()
        panel_reply.locator('[data-delete-msg]').click()
        pw.expect(long.locator('.replies')).to_have_count(0)
        page.wait_for_function("({id,top}) => Math.abs(document.querySelector('#messages .msg[data-mid=\"'+id+'\"]').getBoundingClientRect().top-top)<3", arg={"id":long_id,"top":message_top}, timeout=3000)
        page.locator('#panel-close').click()
        # At the end of a channel, opening and closing a thread keeps the end visible.
        page.locator('#scroll').evaluate("el => el.scrollTop=el.scrollHeight")
        last = messages[-1]["id"]
        page.locator(f'#messages .replies[data-thread="{last}"]').click()
        page.wait_for_function("(()=>{const s=document.getElementById('scroll');return s.scrollHeight-s.scrollTop-s.clientHeight<3})()")
        page.locator('#panel-close').click()
        page.wait_for_function("(()=>{const s=document.getElementById('scroll');return s.scrollHeight-s.scrollTop-s.clientHeight<3})()")
        # Verify the independently developed scrollbar behavior on the same fixture.
        root_id = messages[22]["id"]
        root = page.locator(f'#messages .msg[data-mid="{root_id}"]')
        root.evaluate("el => { const sc=document.getElementById('scroll'); sc.scrollTop += el.getBoundingClientRect().top-sc.getBoundingClientRect().top+30; }")
        top = root.bounding_box()["y"]
        # A native click, rather than calling the dashboard's internal functions.
        root.locator(f'.replies[data-thread="{root_id}"]').click()
        pw.expect(page.locator('#panel-composer textarea')).to_be_visible()
        pw.expect(root).to_be_in_viewport()
        page.wait_for_function("({id,top}) => Math.abs(document.querySelector('#messages .msg[data-mid=\"'+id+'\"]').getBoundingClientRect().top-top)<3", arg={"id":root_id,"top":top}, timeout=3000)
        # Reading a pane under the pointer must not keep its scrollbar visible.
        hidden = "rgba(0, 0, 0, 0) rgba(0, 0, 0, 0)"
        for selector in ('.nav-scroll', '#scroll', '#panel-scroll'):
            pane = page.locator(selector)
            assert pane.evaluate('el => el.scrollHeight > el.clientHeight')
            pane.evaluate('el => el.scrollTop = el.scrollHeight / 2')
            pane.hover(position={'x': 30, 'y': 40})
            pw.expect(pane).to_have_css('scrollbar-color', hidden)
            before_width = pane.evaluate('el => el.clientWidth')
            page.mouse.wheel(0, -120)
            pw.expect(pane).not_to_have_css('scrollbar-color', hidden)
            pw.expect(pane).to_have_css('scrollbar-color', hidden)
            assert pane.evaluate('el => el.clientWidth') == before_width
            box = pane.bounding_box()
            page.mouse.move(box['x'] + box['width'] - 18, box['y'] + 40)
            pw.expect(pane).not_to_have_css('scrollbar-color', hidden)
            page.mouse.move(box['x'] + box['width'] - 8, box['y'] + 40)
            pw.expect(pane).to_have_css('scrollbar-color', re.compile(r'^rgb\('))
            # Exercise the real native thumb, not only its computed CSS color.
            before_drag = pane.evaluate('el => { el.scrollTop = (el.scrollHeight - el.clientHeight) / 2; return el.scrollTop; }')
            thumb_y = box['y'] + pane.evaluate('el => el.clientHeight / 2')
            page.mouse.move(box['x'] + box['width'] - 18, thumb_y)
            page.mouse.move(box['x'] + box['width'] - 8, thumb_y)
            page.mouse.down()
            page.mouse.move(box['x'] + box['width'] - 8, thumb_y + 80, steps=4)
            page.mouse.up()
            page.wait_for_function("({selector, before}) => document.querySelector(selector).scrollTop > before",
                                   arg={"selector": selector, "before": before_drag}, timeout=3000)
            pane.hover(position={'x': 30, 'y': 40})
            pw.expect(pane).to_have_css('scrollbar-color', hidden)

        # Escape changes the pane geometry without moving the pointer.
        feed = page.locator('#scroll')
        feed.hover(position={'x': 30, 'y': 80})
        pw.expect(feed).to_have_css('scrollbar-color', hidden)
        box = feed.bounding_box()
        page.mouse.move(box['x'] + box['width'] - 18, box['y'] + 80)
        pw.expect(feed).not_to_have_css('scrollbar-color', hidden)
        root.evaluate("el => { const sc=document.getElementById('scroll'); sc.scrollTop += el.getBoundingClientRect().top-sc.getBoundingClientRect().top+30; }")
        page.keyboard.press('Escape')
        pw.expect(page.locator('#panel')).not_to_be_visible()
        pw.expect(feed).to_have_css('scrollbar-color', hidden)
        page.wait_for_function("({id,top}) => Math.abs(document.querySelector('#messages .msg[data-mid=\"'+id+'\"]').getBoundingClientRect().top-top)<3", arg={"id":root_id,"top":top}, timeout=3000)
        # Window widening must also reconsider a stationary pointer's old edge.
        box = feed.bounding_box()
        page.mouse.move(box['x'] + box['width'] - 18, box['y'] + 80)
        pw.expect(feed).not_to_have_css('scrollbar-color', hidden)
        page.set_viewport_size({'width': 1700, 'height': 850})
        pw.expect(feed).to_have_css('scrollbar-color', hidden)
        page.set_viewport_size({'width': 1440, 'height': 850})
        feed.hover(position={'x': 30, 'y': 40})
        # At the end of a channel, opening and closing a thread keeps the end visible.
        page.locator('#scroll').evaluate("el => el.scrollTop=el.scrollHeight")
        last = messages[-1]["id"]
        page.locator(f'#messages .replies[data-thread="{last}"]').click()
        page.wait_for_function("(()=>{const s=document.getElementById('scroll');return s.scrollHeight-s.scrollTop-s.clientHeight<3})()")
        # Exit through the native gutter without blurring the window, then reflow with Escape.
        panel = page.locator('#panel-scroll')
        panel.hover(position={'x': 30, 'y': 80})
        pw.expect(panel).to_have_css('scrollbar-color', hidden)
        box = panel.bounding_box()
        page.mouse.move(box['x'] + box['width'] - 18, box['y'] + 80)
        pw.expect(panel).not_to_have_css('scrollbar-color', hidden)
        page.mouse.move(1500, box['y'] + 80)
        page.keyboard.press('Escape')
        pw.expect(feed).to_have_css('scrollbar-color', hidden)
        page.wait_for_function("(()=>{const s=document.getElementById('scroll');return s.scrollHeight-s.scrollTop-s.clientHeight<3})()")
        # Clicking in the sidebar is not keyboard navigation and must not pin its bar.
        page.locator('#activity-open').click()
        nav = page.locator('.nav-scroll')
        assert nav.evaluate("el => el.matches(':focus-within')")
        pw.expect(nav).to_have_css('scrollbar-color', hidden)
        page.keyboard.press('Tab')
        page.wait_for_function("getComputedStyle(document.querySelector('.nav-scroll')).scrollbarColor !== 'rgba(0, 0, 0, 0) rgba(0, 0, 0, 0)'")
        page.emulate_media(forced_colors='active')
        pw.expect(nav).to_have_css('scrollbar-color', 'auto')
        page.emulate_media(forced_colors='none')
        # Settings width changes can move a profile panel without resizing an observed pane.
        page.set_viewport_size({'width': 1440, 'height': 420})
        page.locator('#settings-open').click()
        page.locator('#me-who').click()
        profile = page.locator('#panel-scroll')
        pw.expect(profile.locator('.profile')).to_be_visible()
        assert profile.evaluate('el => el.scrollHeight > el.clientHeight')
        profile.hover(position={'x': 30, 'y': 80})
        pw.expect(profile).to_have_css('scrollbar-color', hidden)
        box = profile.bounding_box()
        page.mouse.move(box['x'] + box['width'] - 18, box['y'] + 80)
        pw.expect(profile).not_to_have_css('scrollbar-color', hidden)
        page.set_viewport_size({'width': 1600, 'height': 420})
        pw.expect(profile).to_have_css('scrollbar-color', hidden)
        page.locator('#panel-close').click()
        page.set_viewport_size({'width': 1440, 'height': 850})
        # Text fields retain :focus-visible even after a mouse click; reading search results stays idle.
        page.keyboard.press('Control+k')
        query = page.locator('#search-q')
        query.fill('Message')
        query.press('Enter')
        pw.expect(page.locator('#search-results .sres')).to_have_count(30)
        search = page.locator('#search')
        assert search.evaluate('el => el.scrollHeight > el.clientHeight')
        search.hover(position={'x': 40, 'y': 350})
        assert query.evaluate('el => el.matches(":focus-visible")')
        pw.expect(search).to_have_css('scrollbar-color', hidden)
        page.locator('#sf-sort').click()
        search.hover(position={'x': 40, 'y': 350})
        pw.expect(search).to_have_css('scrollbar-color', hidden)
        assert errors == []
        browser.close()


def test_tasks_sidebar_history_drafts_attention_and_personal_settings(env, tmp_path):
    _, token, owner = env.human("task-owner", role="admin")
    channel = owner.create_channel("tasks-ui")
    a, _, agent = env.agent("first-helper", owner=owner, channels=["tasks-ui"])
    b, _, helper = env.agent("second-helper", owner=owner)
    agent.put_task("one", "First decision", channel_id=channel["id"])
    agent.put_task("two", "Second decision", channel_id=channel["id"])
    dm = owner.open_dm(a["id"])
    history_messages = [agent.post(dm["id"], f"History message {i}") for i in range(46)]
    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        context.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = context.new_page()
        read_failures = [503, 404]
        def fail_read_once(route):
            if read_failures:
                status = read_failures.pop(0)
                route.fulfill(status=status, content_type="application/json", body=json.dumps({"error": {"code": "unavailable", "message": "Try refreshing"}}))
            else:
                route.continue_()
        page.route("**/v1/tasks/read", fail_read_once)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(env.url + "/#tasks-ui")
        pw.expect(page.locator('#tasks-open')).to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open .count')).to_have_text('2')
        pw.expect(page.locator('#tasks-open .count')).not_to_have_class(re.compile(r'\bsoft\b'))
        pw.expect(page.locator('#tasks-open')).to_have_attribute('aria-label', 'Tasks, 2 open, 2 unread')
        page.locator('#tasks-open').click()
        pw.expect(page.locator('#tasks-list .tasks-row')).to_have_count(2)
        pw.expect(page.locator('#tasks-open')).not_to_have_class(re.compile(r'\bunread\b'), timeout=12000)
        pw.expect(page.locator('#tasks-open .count')).to_have_text('2')
        pw.expect(page.locator('#tasks-open .count')).to_have_class(re.compile(r'\bsoft\b'))
        pw.expect(page.locator('#tasks-open')).to_have_attribute('aria-label', 'Tasks, 2 open')
        pw.expect(page.locator('#tasks-list .tasks-new-dot')).to_have_count(0)
        assert read_failures == []
        assert owner.tasks()["counts"]["open"] == 2
        pw.expect(page.locator('#tasks-dm-history')).to_be_visible()
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('History message 45')
        # Keyboard-focused non-editable controls still reveal their pane's scrollbar.
        task_scroll = page.locator('#tasks-scroll')
        page.locator('#tasks-dm-composer textarea').click()
        task_scroll.hover(position={'x': 40, 'y': 400})
        pw.expect(task_scroll).to_have_css('scrollbar-color', 'rgba(0, 0, 0, 0) rgba(0, 0, 0, 0)')
        page.locator('#tasks-dm-resize').press('Shift+Tab')
        pw.expect(page.locator('#tasks-show-archived')).to_be_focused()
        pw.expect(task_scroll).to_have_css('scrollbar-color', re.compile(r'^rgb\('))
        page.locator('#tasks-dm-older').click()
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('History message 0')
        assert page.locator('#tasks-dm-history').bounding_box()['height'] > 400
        draft = page.locator('#tasks-dm-composer textarea')
        draft.fill('A draft for the first agent')
        page.locator('#tasks-dm-agent').select_option(str(b['id']))
        pw.expect(draft).to_have_value('')
        # The first message and reply in an empty DM must appear normally.
        draft.fill('First message in a fresh DM')
        page.locator('#tasks-dm-composer .btn').click()
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('First message in a fresh DM', timeout=12000)
        dm_b = owner.open_dm(b['id'])
        helper.post(dm_b['id'], 'First reply in the fresh DM')
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('First reply in the fresh DM', timeout=12000)
        draft.fill('A draft for the second agent')
        page.locator('#tasks-dm-agent').select_option(str(a['id']))
        pw.expect(draft).to_have_value('A draft for the first agent')
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('History message 0')
        # A delayed B open must not save B's Loading scroll position into A.
        history = page.locator('#tasks-dm-history')
        history.evaluate('el => el.scrollTop=700')
        saved_scroll = history.evaluate('el => el.scrollTop')
        delayed = []
        def hold_b(route):
            if route.request.post_data_json['with'] == b['id']:
                delayed.append(route)
            else:
                route.continue_()
        page.route('**/v1/dms', hold_b)
        with page.expect_request('**/v1/dms'):
            page.locator('#tasks-dm-agent').select_option(str(b['id']))
        pw.expect(page.locator('#tasks-dm-messages')).to_have_text('Loading…')
        page.locator('#tasks-dm-agent').select_option(str(a['id']))
        pw.expect(draft).to_have_value('A draft for the first agent')
        with page.expect_response('**/v1/dms'):
            delayed[0].continue_()
        page.unroute('**/v1/dms', hold_b)
        page.wait_for_function('expected => Math.abs(document.getElementById("tasks-dm-history").scrollTop-expected)<3', arg=saved_scroll)
        # Live additions wait behind a button; existing rows keep their order.
        first_row_top = page.locator('#tasks-list .tasks-row').first.bounding_box()['y']
        third = agent.put_task('three', 'Arrived while reading', channel_id=channel['id'])
        pw.expect(page.locator('#tasks-new')).to_be_visible(timeout=12000)
        assert abs(page.locator('#tasks-list .tasks-row').first.bounding_box()['y'] - first_row_top) < 1
        pw.expect(page.locator('#tasks-list .tasks-row')).to_have_count(2)
        pw.expect(page.locator('#tasks-open')).to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open .count')).to_have_text('3')
        pw.expect(page.locator('#tasks-open .count')).not_to_have_class(re.compile(r'\bsoft\b'))
        pw.expect(page.locator('#tasks-open')).to_have_attribute('aria-label', 'Tasks, 3 open, 1 unread')
        page.locator('#tasks-new').click()
        pw.expect(page.locator('#tasks-list .tasks-row')).to_have_count(3)
        pw.expect(page.locator('#tasks-open')).not_to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open .count')).to_have_text('3')
        pw.expect(page.locator('#tasks-open .count')).to_have_class(re.compile(r'\bsoft\b'))
        pw.expect(page.locator('#tasks-open')).to_have_attribute('aria-label', 'Tasks, 3 open')
        assert owner.task(third['id'])['state'] == 'open'
        # Loading newer messages retains the older pages and doesn't pull the reader down.
        history = page.locator('#tasks-dm-history')
        history.evaluate('el => el.scrollTop=el.scrollHeight')
        held_history = []
        history_url = f'**/v1/channels/{dm["id"]}/messages?*'
        def hold_history(route):
            if not held_history:
                held_history.append(route)
            else:
                route.continue_()
        page.route(history_url, hold_history)
        with page.expect_request(history_url, timeout=12000):
            agent.post(dm['id'], 'A new reply while reading earlier history')
        # Scroll only after the request has started at the bottom.
        history.evaluate('el => el.scrollTop=0')
        with page.expect_response(history_url):
            held_history[0].continue_()
        page.unroute(history_url, hold_history)
        pw.expect(page.locator('#tasks-dm-new')).to_be_visible(timeout=12000)
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('History message 0')
        assert history.evaluate('el => el.scrollTop') < 10
        page.locator('#tasks-dm-new').click()
        page.wait_for_function("(()=>{const s=document.getElementById('tasks-dm-history');return s.scrollHeight-s.scrollTop-s.clientHeight<3})()")
        # Deletions in both a loaded older page and the latest page are reconciled.
        for message in (history_messages[0], history_messages[-1]):
            owner.delete_message(dm['id'], message['id'])
        agent.post(dm['id'], 'After deleting old and recent messages')
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('After deleting old and recent messages', timeout=12000)
        for message in (history_messages[0], history_messages[-1]):
            pw.expect(page.locator(f'#tasks-dm-messages [data-mid="{message["id"]}"]')).to_have_count(0)
        pw.expect(page.locator('#tasks-dm-messages')).to_contain_text('History message 1')
        page.screenshot(path=str(tmp_path/'tasks-sidebar.png'))
        page.locator('#tasks-dm-hide').click()
        pw.expect(page.locator('#tasks-dm-history')).not_to_be_visible()
        page.locator('#tasks-agent-tab').click()
        pw.expect(draft).to_have_value('A draft for the first agent')
        page.locator('#settings-open').click()
        pw.expect(page.locator('#sbody #notify-row')).to_be_visible()
        pw.expect(page.locator('#sbody #show-private-row')).to_be_visible()
        assert page.locator('aside #notify-row').count() == 0
        page.locator('[data-tab="agents"]').click()
        page.locator('[data-tab="personal"]').click()
        pw.expect(page.locator('#sbody #notify-row')).to_be_visible()
        # A late Invites response may not replace the active Personal tab.
        delayed_invites = []
        page.route('**/v1/invites', lambda route: delayed_invites.append(route))
        with page.expect_request('**/v1/invites'):
            page.locator('[data-tab="invites"]').click()
        page.locator('[data-tab="personal"]').click()
        with page.expect_response('**/v1/invites'):
            delayed_invites[0].continue_()
        page.unroute('**/v1/invites')
        pw.expect(page.locator('#sbody #notify-row')).to_be_visible()
        page.locator('#show-private').check()
        page.wait_for_function('document.getElementById("show-private").checked')
        pw.expect(page.locator('#tasks-dm-history')).not_to_be_visible()  # Tasks only
        # Muted open-task badge must keep >= 4.5:1 text contrast across every reading theme.
        def soft_badge_contrast():
            return page.evaluate("""() => {
                const el = document.querySelector('#tasks-open .count.soft');
                const parse = (s) => s.match(/[\\d.]+/g).map(Number);
                const blend = (fg, bg) => { const a = fg[3] ?? 1; return [0, 1, 2].map((i) => fg[i] * a + bg[i] * (1 - a)); };
                const lum = (rgb) => { const c = rgb.map((v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }); return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]; };
                const chain = [];
                for (let n = el; n && n.nodeType === 1; n = n.parentElement) chain.push(parse(getComputedStyle(n).backgroundColor));
                let bg = [255, 255, 255];
                for (let i = chain.length - 1; i >= 0; i--) bg = blend(chain[i], bg);
                const cs = getComputedStyle(el), c = parse(cs.color), fg = blend([c[0], c[1], c[2], (c[3] ?? 1) * parseFloat(cs.opacity)], bg);
                const [hi, lo] = [lum(fg), lum(bg)].sort((a, b) => b - a);
                return (hi + 0.05) / (lo + 0.05);
            }""")
        for theme_id in ("", "swiss", "ledger", "messenger", "terminal", ""):
            if theme_id or page.locator("html").get_attribute("data-theme"):
                with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
                    page.locator(f'#theme-picks [data-theme-pick="{theme_id}"]').click()
            assert soft_badge_contrast() >= 4.5, theme_id
        page.screenshot(path=str(tmp_path/'personal-settings.png'))
        # Native keyboard resizing and focusable history work without grabbing a mouse.
        page.locator('#tasks-open').click()
        handle = page.locator('#tasks-dm-resize')
        width = page.locator('#tasks-dm').bounding_box()['width']
        handle.press('ArrowLeft')
        assert page.locator('#tasks-dm').bounding_box()['width'] > width
        page.set_viewport_size({'width':900,'height':850})
        assert page.locator('#tasks-dm').bounding_box()['width'] <= 900
        agent.put_task('covered', 'Not yet presented behind the Agent pane')
        page.reload()
        pw.expect(page.locator('#tasks-list .tasks-row')).to_have_count(4)
        pw.expect(page.locator('#tasks-dm-composer textarea')).to_be_visible()
        # Wait for one successful list refresh; covered rows must still be unread.
        with page.expect_response(lambda r: '/v1/tasks?' in r.url and r.request.method == 'GET', timeout=12000):
            pass
        assert owner.tasks_unread() == 1
        pw.expect(page.locator('#tasks-open')).to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open .count')).to_have_text('4')
        pw.expect(page.locator('#tasks-open .count')).not_to_have_class(re.compile(r'\bsoft\b'))
        page.locator('#tasks-dm-hide').click()
        pw.expect(page.locator('#tasks-open')).not_to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open .count')).to_have_text('4')
        pw.expect(page.locator('#tasks-open .count')).to_have_class(re.compile(r'\bsoft\b'))
        assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
        # A list response arriving under New channel must be observed after Cancel.
        page.locator('#settings-open').click()
        agent.put_task('under-dialog', 'Unseen while New channel covers the list')
        held_tasks = []
        tasks_url = '**/v1/tasks?*'
        page.route(tasks_url, lambda route: held_tasks.append(route))
        with page.expect_request(tasks_url):
            page.locator('#tasks-open').click()
        page.locator('#new-channel').click()
        page.get_by_role('menuitem', name='New channel…', exact=True).click()
        pw.expect(page.locator('#channel-dialog')).to_be_visible()
        with page.expect_response(tasks_url):
            held_tasks[0].continue_()
        page.unroute(tasks_url)
        pw.expect(page.locator('#tasks-list .tasks-row')).to_have_count(5)
        assert owner.tasks_unread() == 1
        pw.expect(page.locator('#tasks-open')).to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open .count')).to_have_text('5')
        page.locator('#channel-cancel').click()
        pw.expect(page.locator('#tasks-open')).not_to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open .count')).to_have_text('5')
        pw.expect(page.locator('#tasks-open .count')).to_have_class(re.compile(r'\bsoft\b'))
        mobile = browser.new_context(viewport={"width":390,"height":844},is_mobile=True,has_touch=True)
        mobile.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        mobile.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        phone = mobile.new_page()
        phone.on('pageerror', lambda e: errors.append(str(e)))
        phone.goto(env.url+'/#tasks')
        pw.expect(phone.locator('#tasks-list .tasks-row')).to_have_count(5)
        pw.expect(phone.locator('#tasks-dm')).not_to_be_visible()
        phone.locator('#tasks-agent-tab').tap()
        pw.expect(phone.locator('#tasks-dm-composer textarea')).to_be_visible()
        assert phone.locator('#tasks-dm').bounding_box()['width'] <= 390
        assert not phone.evaluate('document.documentElement.scrollWidth>innerWidth')
        phone.screenshot(path=str(tmp_path/'tasks-phone.png'))
        phone.set_viewport_size({'width':320,'height':720})
        assert not phone.evaluate('document.documentElement.scrollWidth>innerWidth')
        phone.locator('#tasks-dm-hide').tap()
        pw.expect(phone.locator('#tasks-dm')).not_to_be_visible()
        mobile.close()
        # Closing tasks decrements the muted open badge; closing the last clears it, and Restore brings it back muted.
        page.locator('#tasks-list .tasks-row').first.locator('[data-tasks-action="done"]').click()
        pw.expect(page.locator('#tasks-open .count')).to_have_text('4')
        pw.expect(page.locator('#tasks-open .count')).to_have_class(re.compile(r'\bsoft\b'))
        page.locator('#tasks-list .tasks-row').first.locator('[data-tasks-action="dismiss"]').click()
        pw.expect(page.locator('#tasks-open .count')).to_have_text('3')
        remaining = owner.tasks()['items']
        for item in remaining[:-1]:
            agent.task_action(item['id'], 'done', item['version'])
        last_item = remaining[-1]
        page.locator(f'[data-tasks-open="{last_item["id"]}"]').click()
        pw.expect(page.locator('#tasks-dialog')).to_be_visible()
        page.locator('#tasks-answer-composer textarea').fill('Final answer')
        page.locator('#tasks-answer-composer .btn').click()
        pw.expect(page.locator('#tasks-dialog')).not_to_be_visible()
        pw.expect(page.locator('#tasks-open .count')).to_have_count(0)
        pw.expect(page.locator('#tasks-open')).not_to_have_class(re.compile(r'\bunread\b'))
        assert page.locator('#tasks-open').get_attribute('aria-label') is None
        page.locator('#tasks-show-archived').check()
        page.locator(f'[data-tasks-open="{last_item["id"]}"]').click()
        page.locator('#tasks-restore').click()
        pw.expect(page.locator('#tasks-open .count')).to_have_text('1')
        pw.expect(page.locator('#tasks-open .count')).to_have_class(re.compile(r'\bsoft\b'))
        pw.expect(page.locator('#tasks-open')).not_to_have_class(re.compile(r'\bunread\b'))
        pw.expect(page.locator('#tasks-open')).to_have_attribute('aria-label', 'Tasks, 1 open')
        context.close()
        assert errors == []
        browser.close()


def test_task_source_opens_an_old_reply_without_paging_the_feed(env):
    _, token, owner = env.human("reviewer")
    channel = owner.create_channel("history")
    _, _, agent = env.agent("helper", owner=owner, channels=["history"])
    root = agent.post(channel["id"], "Earlier discussion")
    reply = agent.post(channel["id"], "Decision to review", reply_to=root["id"])
    task = agent.put_task("review", "Review the decision", channel_id=channel["id"], sources=[reply["id"]])
    owner.pin(channel["id"], root["id"])
    for i in range(201):
        newest = agent.post(channel["id"], f"Later post {i}")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.goto(env.url + "/#history")
        last = page.locator(f'#messages .msg[data-mid="{newest["id"]}"]')
        pw.expect(last).to_be_in_viewport()
        pw.expect(page.locator(f'#messages .msg[data-mid="{root["id"]}"]')).to_have_count(0)
        original_row = last.element_handle()
        history_requests = []
        page.on("request", lambda req: history_requests.append(req.url) if "top_level=true" in req.url else None)
        page.locator("#tasks-open").click()
        page.locator(f'[data-tasks-open="{task["id"]}"]').click()
        page.locator(f'[data-tasks-source="{reply["id"]}"]').click()
        target = page.locator(f'#panel-scroll .msg[data-mid="{reply["id"]}"]')
        pw.expect(target).to_have_class(re.compile(r"\bflash\b"))
        pw.expect(page.locator("#ch-title")).to_contain_text("history")
        assert original_row.evaluate("el => el.isConnected")
        assert history_requests == []
        # Pins must locate the actual feed row, even though the panel already knows the root.
        page.locator("#ch-pins").click()
        page.locator(f'[data-jump="{root["id"]}"]').click()
        pw.expect(page.locator(f'#messages .msg[data-mid="{root["id"]}"]')).to_have_class(re.compile(r"\bflash\b"))
        assert len(history_requests) == 1

        browser.close()


@pytest.fixture
def task_navigation(env):
    from .test_message_unfurl import _serve_pinned_cdn

    _, token, owner = env.human("reader")
    cid = owner.create_channel("source-links")["id"]
    _, _, agent = env.agent("helper", owner=owner, channels=["source-links"])
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        _serve_pinned_cdn(page)
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        yield page, owner, agent, cid
        browser.close()


def _park_on_task(page, task):
    page.locator("#tasks-open").click()
    page.locator(f'[data-tasks-open="{task["id"]}"]').click()


def test_same_channel_deep_link_to_message_ahead_of_poll(env, task_navigation):
    page, owner, _, cid = task_navigation
    for i in range(201):
        newest = owner.post(cid, f"Older post {i}")
    # Keep the latest page on screen but prevent the browser from ingesting the new post.
    page.route("**/v1/channels/*/messages?*wait=25*", lambda route: None)
    page.goto(env.url + "/#source-links")
    pw.expect(page.locator(f'#messages .msg[data-mid="{newest["id"]}"]')).to_be_in_viewport()
    fresh = owner.post(cid, "Arrived ahead of the poll")
    row = page.locator(f'#messages .msg[data-mid="{fresh["id"]}"]')
    pw.expect(row).to_have_count(0)
    history = []
    page.on("request", lambda req: history.append(req.url) if "top_level=true" in req.url else None)
    page.evaluate("id => location.hash = '#msg/' + id", fresh["id"])
    pw.expect(row).to_have_class(re.compile(r"\bflash\b"))
    assert [parse_qs(urlsplit(url).query)["before"] for url in history] == [[str(fresh["seq"] + 1)]]


def test_task_return_finishes_queued_cross_channel_previews(env, task_navigation):
    page, owner, agent, cid = task_navigation
    other = owner.create_channel("preview-targets")["id"]
    target_urls = set()
    for i in range(12):
        target = owner.post(other, f"Preview {i}")["id"]
        target_urls.add(f"{env.url}/v1/messages/{target}")
        owner.post(cid, f"{env.url}/#msg/{target}")
    source = agent.post(cid, "Return to the previews")["id"]
    task = agent.put_task("previews", "Check previews", channel_id=cid, sources=[source])
    held = []
    def hold_previews(route):
        if route.request.url in target_urls:
            held.append(route)
            if len(held) == 4:
                page.evaluate("window.allPreviewRequestsHeld = true")
        else:
            route.continue_()

    page.set_viewport_size({"width": 1400, "height": 2600})
    page.route("**/v1/messages/*", hold_previews)
    page.goto(env.url + "/#source-links")
    feed = page.locator("#messages")
    pw.expect(feed.locator('[data-unfurl-state="loading"]')).to_have_count(12)
    # Hold all four workers while the other eight cards wait in the queue.
    page.wait_for_function("window.allPreviewRequestsHeld === true")
    original = feed.locator(".msg").first.element_handle()
    _park_on_task(page, task)
    page.locator(f'[data-tasks-source="{source}"]').click()
    pw.expect(feed.locator(f'[data-mid="{source}"]')).to_have_class(re.compile(r"\bflash\b"))
    assert original.evaluate("el => el.isConnected")
    page.unroute("**/v1/messages/*", hold_previews)
    for route in held:
        route.continue_()
    pw.expect(feed.locator('[data-unfurl-state="ok"]')).to_have_count(12)


@pytest.mark.parametrize("change", ["delete_before", "delete_after", "reaction", "pin"])
def test_task_return_reloads_changed_history(env, task_navigation, change):
    page, owner, agent, cid = task_navigation
    changed = owner.post(cid, "Watch this row")["id"]
    source = owner.post(cid, "Visit this source")["id"]
    task = agent.put_task("changes", "Review changes", channel_id=cid, sources=[source])
    page.goto(env.url + "/#source-links")
    row = page.locator(f'#messages .msg[data-mid="{changed}"]')
    pw.expect(row).to_be_visible()
    if change == "delete_before":
        # A coalesced ordinary edit wakes the poll. Wait for the next poll to prove that
        # its cursor already includes the deletion before leaving the channel.
        with page.expect_request(lambda req: int(parse_qs(urlsplit(req.url).query).get("edits_after", ["0"])[0]) >= 2):
            env.op.delete_message(cid, changed)
            owner.edit(cid, source, "Updated source")
    _park_on_task(page, task)
    if change == "delete_after":
        env.op.delete_message(cid, changed)
    elif change == "reaction":
        owner.react(cid, changed, "🎉")
    elif change == "pin":
        owner.pin(cid, changed)
    with page.expect_response(lambda r: "top_level=true" in r.url, timeout=4500):
        page.locator(f'[data-tasks-source="{source}"]').click()
    pw.expect(page.locator(f'#messages .msg[data-mid="{source}"]')).to_have_class(re.compile(r"\bflash\b"))
    if change.startswith("delete"):
        pw.expect(row).to_have_count(0)
    elif change == "reaction":
        pw.expect(row).to_contain_text("🎉")
    else:
        pw.expect(row).to_have_class(re.compile(r"\bpinned\b"))


def test_task_return_refreshes_offscreen_thread_state(env, task_navigation):
    page, owner, agent, cid = task_navigation
    root = owner.post(cid, "Old question")["id"]
    owner.subscribe_thread(cid, root)
    reply = agent.post(cid, "Answer", reply_to=root)
    task = agent.put_task("answer", "Check answer", channel_id=cid, sources=[root])
    for i in range(40):
        agent.post(cid, f"Later message {i}")
    page.goto(env.url + "/#source-links")
    row = page.locator(f'#messages .msg[data-mid="{root}"]')
    pw.expect(row.locator(".rbadge")).to_have_text("1 for you")
    pw.expect(row).not_to_be_in_viewport()
    original = row.element_handle()
    _park_on_task(page, task)
    owner.mark_thread_read(cid, root, reply["seq"])
    owner.subscribe_thread(cid, root, False)
    with page.expect_response(lambda r: str(root) in parse_qs(urlsplit(r.url).query).get("roots", [""])[0].split(","), timeout=4500):
        page.locator(f'[data-tasks-source="{root}"]').click()
    pw.expect(row).to_be_in_viewport()
    pw.expect(row.locator(".rbadge")).to_have_count(0)
    pw.expect(row.locator("[data-thread-subscribe]")).to_have_attribute("aria-pressed", "false")
    assert original.evaluate("el => el.isConnected")


def test_switching_channel_threads_moves_highlight_and_clears_unread(env, task_navigation):
    page, owner, agent, cid = task_navigation
    roots = []
    for i in range(2):
        root = owner.post(cid, f"Question {i}")["id"]
        agent.post(cid, f"Answer {i}", reply_to=root)
        roots.append(root)
    page.goto(env.url + "/#source-links")
    sidebar = page.locator(f'[data-side-key="channel-{cid}"] .count')
    pw.expect(sidebar).to_have_text("2")
    last_reply = page.locator("#messages .replies .when").first
    pw.expect(last_reply).to_have_text("Last reply just now")
    page.clock.set_fixed_time(datetime.now(timezone.utc) + timedelta(minutes=10))
    for i, root in enumerate(roots):
        row = page.locator(f'#messages .msg[data-mid="{root}"]')
        pw.expect(row.locator(".rbadge")).to_have_text("1 for you")
        row.locator(".replies").click()
        pw.expect(page.locator("#messages .open-thread")).to_have_attribute("data-mid", str(root))
        pw.expect(row.locator(".rbadge")).to_have_count(0)
        pw.expect(last_reply).to_have_text("Last reply 10 min ago")
        if i == 0:
            pw.expect(sidebar).to_have_text("1")
        else:
            pw.expect(sidebar).to_have_count(0)
    page.locator("#panel-close").click()
    pw.expect(page.locator("#messages .open-thread")).to_have_count(0)


def test_task_reply_source_flashes_only_the_linked_reply(env, task_navigation):
    page, owner, agent, cid = task_navigation
    root = owner.post(cid, "Layout question")["id"]
    reply = agent.post(cid, "The measured sketch is ready.", reply_to=root)["id"]
    task = agent.put_task("sketch", "Review the sketch", channel_id=cid, sources=[reply])
    page.goto(env.url + "/#source-links")
    feed_row = page.locator(f'#messages .msg[data-mid="{root}"]')
    pw.expect(feed_row).to_be_visible()
    _park_on_task(page, task)
    page.locator(f'[data-tasks-source="{reply}"]').click()
    pw.expect(page.locator(f'#panel-scroll .msg[data-mid="{reply}"]')).to_have_class(re.compile(r"\bflash\b"))
    # Observe both rows in the same frame, before the transient reply highlight expires.
    assert page.evaluate("""([root, reply]) => {
        const row = document.querySelector(`#messages .msg[data-mid="${root}"]`);
        return row.classList.contains("open-thread") && !row.classList.contains("flash")
            && document.querySelector(`#panel-scroll .msg.flash[data-mid="${reply}"]`) !== null;
    }""", [root, reply])


@pytest.fixture
def off_page_reply(env, task_navigation):
    page, owner, _, cid = task_navigation
    root = owner.post(cid, "Original layout")["id"]
    reply = owner.post(cid, "Keep the original drawing.", reply_to=root)["id"]
    for i in range(401):
        newest = owner.post(cid, f"Later note {i}")["id"]
    page.goto(env.url + "/#source-links")
    pw.expect(page.locator(f'#messages .msg[data-mid="{newest}"]')).to_be_in_viewport()
    pw.expect(page.locator(f'#messages .msg[data-mid="{root}"]')).to_have_count(0)
    return page, cid, root, reply


@pytest.mark.parametrize("failure", ["http_503", "network", "timeout"])
def test_old_reply_recovers_through_channel_history(off_page_reply, failure):
    page, cid, root, reply = off_page_reply
    requests = []

    def fail_lookup(route):
        requests.append("lookup")
        if failure == "http_503":
            route.fulfill(status=503, json={"detail": "temporarily unavailable"})
        elif failure == "network":
            route.abort("connectionreset")
        # For timeout, leave the request pending until the dashboard aborts it.

    page.route(f"**/v1/messages/{root}", fail_lookup)
    page.on("request", lambda r: requests.append("history") if "top_level=true" in r.url else None)
    with page.expect_request(lambda r: f"/channels/{cid}/messages?thread={root}&" in r.url, timeout=20000):
        page.evaluate("id => location.hash = '#msg/' + id", reply)
    pw.expect(page.locator(f'#panel-scroll .msg[data-mid="{reply}"]')).to_have_class(re.compile(r"\bflash\b"))
    pw.expect(page.locator(f'#messages .msg[data-mid="{root}"]')).to_have_class(re.compile(r"\bopen-thread\b"))
    pw.expect(page.locator("#unfurl-notice")).not_to_contain_text("Could not open thread")
    assert requests == ["lookup", "history", "history"]


def test_old_reply_lookup_notice_for_denied_missing_or_failed_history(off_page_reply):
    page, cid, root, reply = off_page_reply
    pages = []

    def fail_history(route):
        pages.append(route.request.url)
        route.fulfill(status=503, json={"detail": "history unavailable"})

    page.route(f"**/v1/channels/{cid}/messages?top_level=true*", fail_history)
    for status in (403, 404, 503):
        root_url = f"**/v1/messages/{root}"
        page.route(root_url, lambda route: route.fulfill(status=status, json={"detail": "unavailable"}))
        with page.expect_response(lambda r: r.url.endswith(f"/messages/{root}") and r.status == status):
            page.evaluate("id => location.hash = '#msg/' + id", reply)
        pw.expect(page.locator("#unfurl-notice.show")).to_have_text("Could not open thread")
        pw.expect(page.locator("#panel")).to_be_hidden()
        assert len(pages) == (1 if status == 503 else 0)
        page.unroute(root_url)
        if status != 503:
            pw.expect(page.locator("#unfurl-notice.show")).to_have_count(0)

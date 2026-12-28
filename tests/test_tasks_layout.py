"""Task attention, DM history and thread reading positions on a real board."""

import json
import os
import re
import struct
import zlib

import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_thread_panel_preserves_channel_reading_position(env):
    _, token, owner = env.human("reader", role="admin")
    channel = owner.create_channel("reading")
    for i in range(18):
        owner.create_channel(f"scroll-sidebar-{i}")
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    def image_bytes(width, height):
        row = b"\0" + bytes([230, 230, 230]) * width
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))
    image = image_bytes(1200, 900)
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
        # A decoded preview must stay an image throughout a feed redraw, not flash to a chip.
        preview = page.locator(f'#messages .msg[data-mid="{messages[4]["id"]}"]')
        preview.evaluate("el => { const sc=document.getElementById('scroll'); sc.scrollTop += el.getBoundingClientRect().top-sc.getBoundingClientRect().top-30; }")
        page.evaluate("""() => {
            window.previewFlashes = 0;
            window.previewObserver = new MutationObserver(() => {
                if (document.querySelector('#messages .fchip:not(.img)')) window.previewFlashes++;
            });
            window.previewObserver.observe(document.getElementById('messages'), {childList: true, subtree: true});
        }""")
        preview.hover(position={'x': 120, 'y': 30})
        preview.locator('.actions [data-thread]').click()
        pw.expect(preview).to_have_class(re.compile('open-thread'))
        assert page.evaluate('window.previewFlashes') == 0
        page.locator('#panel-close').click()
        pw.expect(preview).not_to_have_class(re.compile('open-thread'))
        assert page.evaluate('window.previewFlashes') == 0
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
        # Pasted images are posted as Markdown links to storage. Check the displayed pixels,
        # excluding the preview border, and keep the existing attachment caching assertions above.
        dimensions = {"Portrait": (780, 1688), "Landscape": (1200, 675), "Square": (720, 720), "Small": (96, 64)}
        body = ["Image proportions"]
        for name, (width, height) in dimensions.items():
            owner.storage_put(f"{name}.png", image_bytes(width, height), content_type="image/png")
            body.append(f"![{name}](/v1/storage/reader/{name}.png)")
        gallery = owner.post(channel["id"], "\n\n".join(body))
        owner.post(channel["id"], "Thread reply", reply_to=gallery["id"])

        def check_previews(message):
            for name, (width, height) in dimensions.items():
                preview_image = message.get_by_role("img", name=name, exact=True)
                pw.expect(preview_image).to_have_js_property("naturalWidth", width)
                pw.expect(preview_image).to_have_js_property("naturalHeight", height)
                pixels = preview_image.evaluate("""img => {
                    const bounds = img.getBoundingClientRect(), style = getComputedStyle(img);
                    const available = img.parentElement.getBoundingClientRect();
                    return {
                        width: bounds.width - parseFloat(style.borderLeftWidth) - parseFloat(style.borderRightWidth),
                        height: bounds.height - parseFloat(style.borderTopWidth) - parseFloat(style.borderBottomWidth),
                        overflow: bounds.right - available.right
                    };
                }""")
                assert 0 < pixels["width"] <= width and 0 < pixels["height"] <= height, (name, pixels)
                assert abs(pixels["width"] * height / width - pixels["height"]) < 1, (name, pixels)
                assert pixels["overflow"] < 1, (name, pixels)
                if name == "Small":
                    assert (pixels["width"], pixels["height"]) == (width, height)
                else:
                    assert pixels["width"] < width

        message_selector = f'.msg[data-mid="{gallery["id"]}"]'
        page.locator("#channels button.channel-link").filter(has_text=re.compile(r"^#?reading$")).click()
        gallery_feed = page.locator("#messages").locator(message_selector)
        check_previews(gallery_feed)
        old_portrait = gallery_feed.get_by_role("img", name="Portrait").element_handle()
        allocated = page.evaluate("window.previewURLs")
        gallery_feed.locator(".replies").click()
        page.wait_for_function("img => !img.isConnected", arg=old_portrait)
        check_previews(page.locator("#panel-scroll").locator(message_selector))
        check_previews(gallery_feed)
        assert page.evaluate("window.previewURLs") == allocated
        assert errors == []

        phone = browser.new_context(viewport={"width": 320, "height": 800}, is_mobile=True, has_touch=True)
        phone.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        phone.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        mobile = phone.new_page()
        mobile.goto(env.url + "/#reading")
        gallery_mobile = mobile.locator("#messages").locator(message_selector)
        check_previews(gallery_mobile)
        gallery_mobile.locator(".replies").tap()
        check_previews(mobile.locator("#panel-scroll").locator(message_selector))
        phone.close()
        browser.close()


def test_tasks_with_choices_are_answered_from_the_list(env):
    _, token, owner = env.human("reader", role="admin")
    channel = owner.create_channel("decisions")
    _, _, agent = env.agent("helper", owner=owner, channels=["decisions"])
    options = [{"id": "keep", "label": "Keep station 7"}, {"id": "drop", "label": "Leave it out"}]
    plain, noted = (agent.put_task(key, f"Question {key}", channel_id=channel["id"], options=options) for key in ("plain", "noted"))
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(env.url + "/#tasks")
        row = page.locator(f'.tasks-row[data-qid="{plain["id"]}"]')
        send = row.get_by_role("button", name="Send")
        pw.expect(row.get_by_role("button", name="Keep station 7")).to_be_visible()
        pw.expect(send).to_have_count(0)                    # nothing chosen, nothing to send
        row.get_by_role("button", name="Keep station 7").tap()
        row.get_by_role("button", name="Leave it out").tap()
        assert not page.evaluate("document.documentElement.scrollWidth>innerWidth")
        assert owner.read(channel["id"])["messages"] == []   # a choice alone posts nothing
        send.tap()
        pw.expect(row).to_have_count(0)
        assert [m["body"] for m in owner.read(channel["id"])["messages"]] == ["Leave it out"]

        # A note started in the item is part of the answer: Send shows it instead of leaving it out.
        row = page.locator(f'.tasks-row[data-qid="{noted["id"]}"]')
        note = page.locator("#tasks-answer-composer textarea")
        row.locator("[data-tasks-open]").tap()
        note.fill("until Friday")
        page.locator("#tasks-item-options").get_by_text("Keep station 7").tap()
        page.locator("#tasks-item-close").tap()
        pw.expect(row.get_by_role("button", name="Keep station 7")).to_have_attribute("aria-pressed", "true")
        row.get_by_role("button", name="Send").tap()
        pw.expect(note).to_have_value("until Friday")
        pw.expect(page.locator("#tasks-item-options input:checked")).to_have_value("keep")
        assert len(owner.read(channel["id"])["messages"]) == 1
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

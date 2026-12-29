"""File previews use real storage, the shipped Markdown renderer, and native media."""

import io
import json
import math
import struct
import wave

import pytest

from .conftest import wait_until

pw = pytest.importorskip("playwright.sync_api")


def test_markdown_preview_source_fallback_and_stale_opening(env, open_page):
    _, token, person = env.human("reader")
    channel = person.create_channel("previews")
    source = '# Notes\n\n## Details\n\n**Ready** and `code`.\n\n| File | State |\n| --- | --- |\n| notes.md | ready |\n\n```python\nprint("hello")\n```\n\n<b>Literal HTML</b>\n'
    person.storage_put("notes.md", source.encode(), content_type="text/markdown")
    person.storage_put("delayed.markdown", b"# Second opening", content_type="text/plain")
    person.post(channel["id"], "[Notes](/v1/storage/reader/notes.md) · [Delayed](/v1/storage/reader/delayed.markdown)")
    page = open_page(token, "/#previews", markdown=True)
    notes = page.locator('#messages [data-board-file="storage:reader/notes.md"]')
    notes.click()
    pw.expect(page.locator("#v-body article h2")).to_have_text("Notes")
    pw.expect(page.locator("#v-body article strong")).to_have_text("Ready")
    pw.expect(page.locator("#v-body article table td")).to_have_count(2)
    pw.expect(page.locator("#v-body article b")).to_have_count(0)
    pw.expect(page.locator("#v-body article")).to_contain_text("<b>Literal HTML</b>")
    page.locator('#v-tabs [data-view="source"]').click()
    pw.expect(page.locator("#v-body .v-code")).to_contain_text("# Notes")
    pw.expect(page.locator("#v-body article")).to_have_count(0)
    page.locator('#v-tabs [data-view="render"]').click()
    pw.expect(page.locator("#v-body article h2")).to_have_text("Notes")
    page.locator("#v-close").click()
    # A failed metadata read for an old opening must not replace the reopened file.
    held = []
    def hold_first(route):
        if not held:
            held.append(route)
        else:
            route.continue_()
    page.route("**/v1/storage/reader/delayed.markdown?info=true", hold_first)
    page.locator('#messages [data-board-file="storage:reader/delayed.markdown"]').click()
    page.wait_for_function("document.querySelector('#v-name').textContent === 'Loading…'")
    wait_until(page, lambda: held)
    page.locator("#v-close").click()
    page.locator('#messages [data-board-file="storage:reader/delayed.markdown"]').click()
    pw.expect(page.locator("#v-body article h2")).to_have_text("Second opening")
    held[0].fulfill(status=503, content_type="application/json", body='{"error":{"message":"unavailable"}}')
    pw.expect(page.locator("#v-body article h2")).to_have_text("Second opening")
    # A missing CDN leaves readable source, and mobile keeps the tabs within the viewer.
    page = open_page(token, "/#previews", phone=True)
    page.locator('#messages [data-board-file="storage:reader/notes.md"]').click()
    pw.expect(page.locator("#v-body")).to_contain_text("Markdown preview is unavailable. Showing source.")
    pw.expect(page.locator("#v-body .v-code")).to_contain_text("# Notes")
    pw.expect(page.locator('#v-tabs [data-view="source"]')).to_have_class("on")
    assert page.locator("#v-body .v-code").bounding_box()["y"] < page.locator("#v-body").bounding_box()["y"] + 100
    notice = page.locator("#v-body > .v-empty").bounding_box()
    assert notice["y"] + notice["height"] <= page.locator("#v-body .v-code").bounding_box()["y"] + 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_audio_native_play_seek_cleanup_and_late_links(env, open_page):
    _, token, person = env.human("listener")
    channel = person.create_channel("previews")
    data = io.BytesIO()
    with wave.open(data, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(8000)
        sound.writeframes(b"".join(struct.pack("<h", int(1000 * math.sin(i / 8))) for i in range(8000)) * 120)
    # An attachment plus storage exercise both existing metadata/download paths.
    att = person.upload(channel["id"], data.getvalue(), filename="tone.wav", content_type="audio/wav")
    person.storage_put("recording", data.getvalue(), content_type="audio/wav")
    person.post(channel["id"], "[Audio](/v1/storage/listener/recording)", attachments=[att["id"]])
    page = open_page(token, "/#previews", markdown=True)
    cdp = page.context.new_cdp_session(page)
    cdp.send("Network.enable")
    cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": 10,
                                               "downloadThroughput": 64000, "uploadThroughput": 1000000})
    expired = set()
    page.route("**/v1/downloads/*", lambda route: route.fulfill(status=404, content_type="application/json",
               body='{"error":{"message":"expired"}}') if route.request.url in expired else route.continue_())
    page.locator('#messages [data-att="' + att["id"] + '"]').click()
    audio = page.locator("#v-body audio")
    pw.expect(audio).to_be_visible()
    page.wait_for_function("document.querySelector('audio').duration === 120")
    assert audio.evaluate("a => a.paused && !a.autoplay")
    audio.click(position={"x": 25, "y": 27})
    page.wait_for_function("document.querySelector('audio').currentTime > 0.05")
    audio.evaluate("a => {a.currentTime=6;}")
    page.wait_for_function("document.querySelector('audio').currentTime >= 6")
    # A native control pause followed by a seek on an expired link must stay paused.
    audio.click(position={"x": 25, "y": 27})
    page.wait_for_function("document.querySelector('audio').paused")
    old = audio.evaluate("a => a.currentSrc")
    expired.add(old)
    audio.evaluate("a => {a.currentTime=110;}")
    page.wait_for_function("old => {const a=document.querySelector('audio'); return a.currentSrc!==old && a.readyState>=2 && !a.seeking && a.currentTime>=110;}", arg=old)
    assert audio.evaluate("a => a.paused")
    cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": 0,
                                               "downloadThroughput": -1, "uploadThroughput": -1})
    audio.evaluate("a => { window.oldPreviewAudio=a; }")
    page.locator("#v-close").click()
    assert page.evaluate("oldPreviewAudio.paused && !oldPreviewAudio.getAttribute('src')")
    # Hold the old link, then reopen the same file. Its late failure is ignored.
    held = []
    def hold_first(route):
        if not held:
            held.append(route)
        else:
            route.continue_()
    page.route("**/v1/downloads", hold_first)
    link = page.locator('#messages [data-board-file="storage:listener/recording"]')
    link.click()
    pw.expect(page.locator("#v-name")).to_have_text("recording")
    wait_until(page, lambda: held)
    page.locator("#v-close").click()
    link.click()
    pw.expect(page.locator("#v-body audio")).to_be_visible()
    page.wait_for_function("document.querySelector('audio').duration === 120")
    held[0].fulfill(status=503, content_type="application/json", body='{"error":{"message":"unavailable"}}')
    pw.expect(page.locator("#v-body audio")).to_be_visible()
    page = open_page(token, "/#previews", phone=True, markdown=True)
    page.locator('#messages [data-board-file="storage:listener/recording"]').click()
    pw.expect(page.locator("#v-body audio")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_media_gallery_spans_one_thread_in_display_order(env, open_page):
    _, token, person = env.human("reader")
    channel = person.create_channel("previews")
    image = b'<svg xmlns="http://www.w3.org/2000/svg" width="1000" height="600"><rect width="1000" height="600" fill="#468"/></svg>'
    person.storage_put("overview.svg", image, content_type="image/svg+xml")
    person.storage_put("neighbor.svg", image, content_type="image/svg+xml")
    inline = person.upload(channel["id"], image, filename="detail.svg", content_type="image/svg+xml")
    attached = person.upload(channel["id"], image, filename="result.svg", content_type="image/svg+xml")
    notes = person.upload(channel["id"], b"View notes", filename="notes.txt", content_type="text/plain")
    message = person.post(
        channel["id"],
        "Gallery\n\n![Overview](/v1/storage/reader/overview.svg)\n\n"
        f"![Detail](/v1/attachments/{inline['id']})\n\n"
        "![Missing](/v1/storage/reader/deleted.svg)\n\n![External](https://example.invalid/chart.svg)",
        attachments=[notes["id"], inline["id"], attached["id"]],
    )
    person.post(channel["id"], "![Neighbor](/v1/storage/reader/neighbor.svg)")
    person.storage_put("follow-up.svg", image, content_type="image/svg+xml")
    voice = io.BytesIO()
    with wave.open(voice, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(bytes(16000))
    person.storage_put("voice", voice.getvalue(), content_type="audio/wav")
    reply = person.post(channel["id"], "[Recording](/v1/storage/reader/voice)", reply_to=message["id"])
    person.post(channel["id"], "![Later](/v1/storage/reader/follow-up.svg)", reply_to=reply["id"])

    page = open_page(token, "/#previews", markdown=True)
    gallery = page.locator("#messages .msg", has_text="Gallery")
    preview = page.get_by_role("dialog", name="Attachment preview")
    prev = preview.get_by_role("button", name="Previous media item")
    next_image = preview.get_by_role("button", name="Next media item")

    def expect_image(name):
        pw.expect(preview.get_by_role("img", name=name, exact=True)).to_have_js_property("naturalWidth", 1000)

    gallery.get_by_role("img", name="Overview", exact=True).click()
    expect_image("overview.svg")
    pw.expect(preview.get_by_text("1 of 5", exact=True)).to_be_visible()
    page.keyboard.press("ArrowRight")
    expect_image("detail.svg")
    pw.expect(preview.get_by_text("2 of 5", exact=True)).to_be_visible()
    left, right = prev.bounding_box(), next_image.bounding_box()
    image_box = preview.get_by_role("img", name="detail.svg", exact=True).bounding_box()
    assert left["x"] < image_box["x"] + image_box["width"] / 2 < right["x"]
    assert left["y"] > image_box["y"] and right["y"] > image_box["y"]

    zoom = preview.get_by_role("button", name="Zoom in", exact=True)
    zoom.click()
    zoom.click()
    center_x = image_box["x"] + image_box["width"] / 2
    center_y = image_box["y"] + image_box["height"] / 2
    page.mouse.move(center_x, center_y)
    page.mouse.down()
    page.mouse.move(center_x - 120, center_y)
    page.mouse.up()
    assert next_image.bounding_box() == right
    next_image.click()
    expect_image("result.svg")
    next_image.click()
    pw.expect(preview.locator("audio")).to_be_visible()
    pw.expect(preview.get_by_text("4 of 5", exact=True)).to_be_visible()
    preview.get_by_role("button", name="Next file").click()
    expect_image("follow-up.svg")
    pw.expect(next_image).to_be_disabled()
    page.keyboard.press("ArrowRight")
    expect_image("follow-up.svg")
    page.keyboard.press("ArrowLeft")
    pw.expect(preview.locator("audio")).to_be_visible()
    page.keyboard.press("ArrowLeft")
    expect_image("result.svg")
    page.keyboard.press("ArrowLeft")
    expect_image("detail.svg")
    prev.click()
    expect_image("overview.svg")
    pw.expect(prev).to_be_disabled()
    page.keyboard.press("Escape")
    pw.expect(preview).to_be_hidden()

    gallery.get_by_role("img", name="result.svg", exact=True).click()
    expect_image("result.svg")
    pw.expect(preview.get_by_text("3 of 5", exact=True)).to_be_visible()
    prev.click()
    expect_image("detail.svg")
    page.keyboard.press("Escape")

    page.get_by_role("img", name="Neighbor", exact=True).click()
    expect_image("neighbor.svg")
    pw.expect(prev).to_be_hidden()
    pw.expect(next_image).to_be_hidden()
    page.keyboard.press("Escape")
    gallery.get_by_role("button", name="notes.txt", exact=False).click()
    pw.expect(preview).to_contain_text("View notes")
    pw.expect(preview.get_by_role("button", name="Next file")).to_be_enabled()
    page.keyboard.press("Escape")
    gallery.get_by_role("link", name="deleted.svg", exact=False).click()
    pw.expect(preview).to_contain_text("This file is not available.")
    page.keyboard.press("Escape")

    gallery.get_by_text("2 replies", exact=True).click()
    thread = page.locator("#panel")
    thread.locator('[data-board-file="storage:reader/voice"]').click()
    pw.expect(preview.get_by_text("4 of 5", exact=True)).to_be_visible()
    page.keyboard.press("ArrowLeft")
    expect_image("result.svg")
    page.keyboard.press("Escape")
    thread.get_by_role("img", name="Later", exact=True).click()
    pw.expect(preview.get_by_text("5 of 5", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    thread.get_by_role("img", name="result.svg", exact=True).click()
    expect_image("result.svg")
    pw.expect(preview.get_by_text("3 of 5", exact=True)).to_be_visible()
    assert preview.bounding_box()["width"] <= thread.bounding_box()["x"] + 1
    page.keyboard.press("ArrowLeft")
    expect_image("detail.svg")
    field = thread.get_by_role("textbox")
    field.fill("Draft")
    field.press("ArrowRight")
    expect_image("detail.svg")
    field.press("Escape")
    pw.expect(preview).to_be_hidden()
    pw.expect(thread).to_be_visible()

    phone = open_page(token, "/#previews", phone=True, markdown=True)
    phone.get_by_role("img", name="Overview", exact=True).tap()
    preview = phone.get_by_role("dialog", name="Attachment preview")
    next_image = preview.get_by_role("button", name="Next media item")
    pw.expect(next_image).to_be_in_viewport(ratio=1)
    next_image.tap()
    expect_image("detail.svg")
    pw.expect(preview.get_by_text("2 of 5", exact=True)).to_be_visible()
    prev = preview.get_by_role("button", name="Previous media item")
    pw.expect(prev).to_be_in_viewport(ratio=1)
    person.storage_delete("overview.svg")
    prev.tap()
    pw.expect(preview).to_contain_text("This file is not available.")
    next_image.tap()
    expect_image("detail.svg")


def test_html_preview_50mb_limit_source_cap_and_sandbox(env, open_page):
    _, token, person = env.human("html-reader")
    channel = person.create_channel("previews")
    small_html = (
        "<!doctype html><body><h1 id='title'>Café — ready</h1><p id='sandbox-out'>pending</p>"
        "<script>"
        "let blocked = false; try { void window.parent.localStorage.getItem('msgboard:token'); } catch (e) { blocked = true; }"
        "document.getElementById('sandbox-out').textContent = window.origin + ':' + blocked;"
        "</script></body>"
    ).encode("utf-8")
    pad = "<!-- " + ("x" * 100) + " -->\n"
    large_html = (
        "<!doctype html><body><h1 id='big'>Large report</h1>"
        + (pad * 25000)
        + "</body>"
    ).encode("utf-8")
    assert 2 * 1024 * 1024 < len(large_html) < 50 * 1024 * 1024
    large_txt = (b"a" * (2 * 1024 * 1024 + 1024))

    person.storage_put("small.html", small_html, content_type="text/html")
    person.storage_put("vector.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', content_type="image/svg+xml")
    person.storage_put("large.html", large_html, content_type="text/html")
    person.storage_put("huge.html", b"<!doctype html><body>huge</body>", content_type="text/html")
    person.storage_put("large.txt", large_txt, content_type="text/plain")
    person.post(
        channel["id"],
        "[Small](/v1/storage/html-reader/small.html) · "
        "[Vector](/v1/storage/html-reader/vector.svg) · "
        "[Large](/v1/storage/html-reader/large.html) · "
        "[Huge](/v1/storage/html-reader/huge.html) · "
        "[Text](/v1/storage/html-reader/large.txt)",
    )

    page = open_page(token, "/#previews")

    # 1. Small HTML renders in an opaque-origin sandboxed blob iframe with UTF-8 and working Source tab.
    page.locator('#messages [data-board-file="storage:html-reader/small.html"]').click()
    iframe = page.locator('#v-body iframe[title="HTML preview"]')
    pw.expect(iframe).to_be_visible()
    pw.expect(iframe).to_have_attribute("sandbox", "allow-scripts")
    assert iframe.get_attribute("src", timeout=5000).startswith("blob:")
    frame = page.frame_locator('#v-body iframe[title="HTML preview"]')
    pw.expect(frame.locator("#title")).to_have_text("Café — ready")
    pw.expect(frame.locator("#sandbox-out")).to_have_text("null:true")
    page.locator('#v-tabs [data-view="source"]').click()
    pw.expect(page.locator("#v-body .v-code")).to_contain_text("Café — ready")
    page.locator('#v-tabs [data-view="render"]').click()
    pw.expect(frame.locator("#title")).to_have_text("Café — ready")
    page.locator("#v-close").click()

    # A home-screen app must not open active content outside its sandbox in a browser sheet.
    page.evaluate("Object.defineProperty(navigator, 'standalone', { value: true })")
    for name, preview in [("small.html", iframe), ("vector.svg", page.locator("#v-body img"))]:
        page.locator(f'#messages [data-board-file="storage:html-reader/{name}"]').click()
        pw.expect(preview).to_be_visible()
        page.locator("#v-download").click()
        pw.expect(page.locator("#v-download-status")).to_contain_text("open the board in Safari")
        assert len(page.context.pages) == 1
        page.locator("#v-close").click()

    # 2. Large HTML (> 2 MB, <= 50 MB) renders preview, caps Source at 2 MB while keeping tabs to switch back.
    page.locator('#messages [data-board-file="storage:html-reader/large.html"]').click()
    pw.expect(iframe).to_be_visible()
    pw.expect(frame.locator("#big")).to_have_text("Large report")
    pw.expect(page.locator("#v-tabs")).to_be_visible()
    page.locator('#v-tabs [data-view="source"]').click()
    pw.expect(page.locator("#v-tabs")).to_be_visible()
    pw.expect(page.locator('#v-tabs [data-view="source"]')).to_have_class("on")
    pw.expect(page.locator("#v-body")).to_contain_text("Too large to view source")
    pw.expect(page.locator("#v-body .v-code")).to_have_count(0)
    page.locator('#v-tabs [data-view="render"]').click()
    pw.expect(frame.locator("#big")).to_have_text("Large report")
    page.locator("#v-close").click()

    # 3. HTML above 50 MB is rejected before downloading the file bytes.
    fetched_huge_bytes = []
    page.route("**/v1/storage/html-reader/huge.html", lambda route: (fetched_huge_bytes.append(1), route.continue_()))
    def fake_50mb_plus_one(route):
        resp = route.fetch()
        data = resp.json()
        data["size"] = 50 * 1024 * 1024 + 1
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))
    page.route("**/v1/storage/html-reader/huge.html?info=true", fake_50mb_plus_one)
    page.locator('#messages [data-board-file="storage:html-reader/huge.html"]').click()
    pw.expect(page.locator("#v-body")).to_contain_text("Too large to preview")
    pw.expect(page.locator("#v-tabs")).to_be_hidden()
    assert not fetched_huge_bytes
    page.locator("#v-close").click()

    # 4. Plain text stays capped at 2 MB.
    page.locator('#messages [data-board-file="storage:html-reader/large.txt"]').click()
    pw.expect(page.locator("#v-body")).to_contain_text("Too large to preview")

"""File previews use real storage, the shipped Markdown renderer, and native media."""

import gzip
import io
import json
import math
import os
import struct
import wave
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")


def _serve_pinned_cdn(page):
    def serve(route):
        path = Path(__file__).parent / "fixtures" / "cdn" / (route.request.url.rsplit("/", 1)[-1] + ".gz")
        if path.exists():
            route.fulfill(status=200, content_type="text/css" if path.name.endswith(".css.gz") else "application/javascript", body=gzip.decompress(path.read_bytes()))
        else:
            route.abort()
    page.route("https://cdnjs.cloudflare.com/**", serve)


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        yield b
        b.close()


def open_page(browser, env, token, *, markdown=True, phone=False):
    ctx = browser.new_context(viewport={"width": 390 if phone else 1280, "height": 844},
                              is_mobile=phone, has_touch=phone)
    ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
    page = ctx.new_page()
    if markdown:
        _serve_pinned_cdn(page)
    else:
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    page.goto(env.url + "/#previews")
    pw.expect(page.locator("#messages")).to_be_visible()
    return ctx, page


def test_markdown_preview_source_fallback_and_stale_opening(env, browser, tmp_path):
    _, token, person = env.human("reader")
    channel = person.create_channel("previews")
    source = '# Notes\n\n## Details\n\n**Ready** and `code`.\n\n| File | State |\n| --- | --- |\n| notes.md | ready |\n\n```python\nprint("hello")\n```\n\n<b>Literal HTML</b>\n'
    person.storage_put("notes.md", source.encode(), content_type="text/markdown")
    person.storage_put("delayed.markdown", b"# Second opening", content_type="text/plain")
    person.post(channel["id"], "[Notes](/v1/storage/reader/notes.md) · [Delayed](/v1/storage/reader/delayed.markdown)")
    ctx, page = open_page(browser, env, token)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    notes = page.locator('#messages [data-board-file="storage:reader/notes.md"]')
    notes.click()
    pw.expect(page.locator("#v-body article h2")).to_have_text("Notes")
    pw.expect(page.locator("#v-body article strong")).to_have_text("Ready")
    pw.expect(page.locator("#v-body article table td")).to_have_count(2)
    pw.expect(page.locator("#v-body article b")).to_have_count(0)
    pw.expect(page.locator("#v-body article")).to_contain_text("<b>Literal HTML</b>")
    page.screenshot(path=str(tmp_path / "markdown-preview.png"))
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
    # Wait for the real request callback, rather than sleeping for its arrival.
    with page.expect_response(lambda r: r.url.endswith("/v1/me")):
        page.evaluate("fetch('v1/me', {headers:{Authorization:'Bearer '+localStorage.getItem('msgboard:token')}})")
    assert held
    page.locator("#v-close").click()
    page.locator('#messages [data-board-file="storage:reader/delayed.markdown"]').click()
    pw.expect(page.locator("#v-body article h2")).to_have_text("Second opening")
    held[0].fulfill(status=503, content_type="application/json", body='{"error":{"message":"unavailable"}}')
    pw.expect(page.locator("#v-body article h2")).to_have_text("Second opening")
    assert not errors
    ctx.close()
    # A missing CDN leaves readable source, and mobile keeps the tabs within the viewer.
    ctx, page = open_page(browser, env, token, markdown=False, phone=True)
    page.locator('#messages [data-board-file="storage:reader/notes.md"]').click()
    pw.expect(page.locator("#v-body")).to_contain_text("Markdown preview is unavailable. Showing source.")
    pw.expect(page.locator("#v-body .v-code")).to_contain_text("# Notes")
    pw.expect(page.locator('#v-tabs [data-view="source"]')).to_have_class("on")
    assert page.locator("#v-body .v-code").bounding_box()["y"] < page.locator("#v-body").bounding_box()["y"] + 100
    notice = page.locator("#v-body > .v-empty").bounding_box()
    assert notice["y"] + notice["height"] <= page.locator("#v-body .v-code").bounding_box()["y"] + 1
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    ctx.close()


def test_audio_native_play_seek_cleanup_and_late_links(env, browser, tmp_path):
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
    ctx, page = open_page(browser, env, token)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    cdp = ctx.new_cdp_session(page)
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
    page.screenshot(path=str(tmp_path / "audio-preview.png"))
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
    with page.expect_response(lambda r: r.url.endswith("/v1/me")):
        page.evaluate("fetch('v1/me', {headers:{Authorization:'Bearer '+localStorage.getItem('msgboard:token')}})")
    assert held
    page.locator("#v-close").click()
    link.click()
    pw.expect(page.locator("#v-body audio")).to_be_visible()
    page.wait_for_function("document.querySelector('audio').duration === 120")
    held[0].fulfill(status=503, content_type="application/json", body='{"error":{"message":"unavailable"}}')
    pw.expect(page.locator("#v-body audio")).to_be_visible()
    assert not errors
    ctx.close()
    ctx, page = open_page(browser, env, token, phone=True)
    page.locator('#messages [data-board-file="storage:listener/recording"]').click()
    pw.expect(page.locator("#v-body audio")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    ctx.close()


def test_message_image_gallery_stays_in_display_order_and_in_one_message(env, browser):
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
    person.post(channel["id"], "Reply", reply_to=message["id"])

    ctx, page = open_page(browser, env, token)
    gallery = page.locator("#messages .msg", has_text="Gallery")
    preview = page.get_by_role("dialog", name="Attachment preview")
    prev = preview.get_by_role("button", name="Previous image")
    next_image = preview.get_by_role("button", name="Next image")

    def expect_image(name):
        pw.expect(preview.get_by_role("img", name=name, exact=True)).to_have_js_property("naturalWidth", 1000)

    gallery.get_by_role("img", name="Overview", exact=True).click()
    expect_image("overview.svg")
    page.keyboard.press("ArrowRight")
    expect_image("detail.svg")
    pw.expect(preview.get_by_text("2 of 3", exact=True)).to_be_visible()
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
    pw.expect(next_image).to_be_disabled()
    page.keyboard.press("ArrowRight")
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
    pw.expect(preview.get_by_text("3 of 3", exact=True)).to_be_visible()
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

    gallery.get_by_text("1 reply", exact=True).click()
    thread = page.locator("#panel")
    thread.get_by_role("img", name="result.svg", exact=True).click()
    expect_image("result.svg")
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
    ctx.close()

    ctx, phone = open_page(browser, env, token, phone=True)
    phone.get_by_role("img", name="Overview", exact=True).tap()
    preview = phone.get_by_role("dialog", name="Attachment preview")
    next_image = preview.get_by_role("button", name="Next image")
    pw.expect(next_image).to_be_in_viewport(ratio=1)
    next_image.tap()
    expect_image("detail.svg")
    pw.expect(preview.get_by_text("2 of 3", exact=True)).to_be_visible()
    prev = preview.get_by_role("button", name="Previous image")
    pw.expect(prev).to_be_in_viewport(ratio=1)
    person.storage_delete("overview.svg")
    prev.tap()
    pw.expect(preview).to_contain_text("This file is not available.")
    next_image.tap()
    expect_image("detail.svg")
    ctx.close()

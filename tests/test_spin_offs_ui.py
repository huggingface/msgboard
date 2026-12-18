"""Exercise spin-off drafting, posting and sharing against the local board."""

import json
import os

import pytest

from .test_file_previews import _serve_pinned_cdn
from .test_summaries import configure

pw = pytest.importorskip("playwright.sync_api")


def test_spin_off_and_share_to_parent(env):
    _, token, sam = env.human("sam", display_name="Sam")
    aid, _, agent = env.agent("plotter", owner=sam)
    cid = sam.create_channel("talks")["id"]
    target = sam.create_channel("figures")["id"]
    root = sam.post(cid, "Workshop slides")["id"]
    reply = sam.post(cid, "Prepare two charts.", reply_to=root)["id"]
    sam.post(cid, "Later topic", reply_to=root)
    configure(env, token, aid["id"])
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        _serve_pinned_cdn(page)
        page.goto(env.url + "/#talks")
        page.locator(f'#messages [data-thread="{root}"]').first.click()
        panel = page.locator("#panel-scroll")

        def menu(mid):
            msg = panel.locator(f'.msg[data-mid="{mid}"]')
            msg.hover()
            msg.locator("[data-more]").click()
            return msg

        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/summaries")) as resp:
            menu(reply).get_by_text("Spin off thread…").click()
        job = resp.value.json()
        assert job["source_ids"] == [root, reply]
        pw.expect(page.locator("#spin-channel")).to_have_value(str(cid))
        page.locator("#spin-title").fill("Charts")
        page.locator("#spin-channel").select_option(str(target))
        page.locator("#spin-agent").select_option("plotter")
        agent.complete_summary(job["id"], "Prepare two charts.")
        brief = page.locator("#spin-brief")
        pw.expect(brief).to_have_value("@plotter Prepare two charts.", timeout=10000)
        brief.fill("@plotter Prepare two charts by Friday.")
        page.locator("#spin-post").click()
        pw.expect(panel.locator(".spin-link")).to_have_text(f"Spun off from Workshop slides · #msg/{reply}")
        pw.expect(panel).to_contain_text("by Friday.")
        child = agent.read(target)["messages"][0]
        assert child["mentions"][0]["id"] == aid["id"]
        result = agent.post(target, "Charts are ready.", reply_to=child["id"])
        menu(result["id"]).get_by_text("Share to parent").click()
        pw.expect(panel.locator(".spin-card")).to_contain_text("Charts")
        pw.expect(panel.locator(".spin-card")).to_contain_text("1 reply")
        pw.expect(panel.locator(".spin-list")).to_contain_text("Sam")
        panel.locator(".spin-list summary").click()
        pw.expect(panel.locator(".spin-list a")).to_be_hidden()
        shared = sam.read(cid)["messages"][-1]
        assert shared["reply_to"] == reply and f'#msg/{result["id"]}' in shared["body"]
        pw.expect(panel.locator(".msg-unfurl")).to_contain_text("Charts are ready.")
        panel.locator(".spin-card").click()
        panel.locator(".spin-link").click()
        pw.expect(panel.locator(".spin-list")).to_be_visible()
        browser.close()


def test_spin_off_on_phone_without_summarizer(env):
    _, token, sam = env.human("sam")
    cid = sam.create_channel("talks")["id"]
    root = sam.post(cid, "Slides")["id"]
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        _serve_pinned_cdn(page)
        page.goto(env.url + "/#talks")
        page.locator(f'[data-more="{root}"]').tap()
        page.locator(f'[data-spin-off="{root}"]').tap()
        pw.expect(page.locator("#spin-brief")).to_have_value("")
        assert page.locator("#spin-dialog").evaluate("el => el.scrollWidth <= el.clientWidth")
        page.locator("#spin-title").fill("Slide review")
        page.locator("#spin-brief").fill("Check the outline.")
        page.locator("#spin-post").tap()
        pw.expect(page.locator("#panel .spin-link")).to_be_visible()
        page.locator("#panel .spin-link").tap()
        pw.expect(page.locator("#panel .spin-card")).to_contain_text("Slide review")
        browser.close()

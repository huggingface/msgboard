"""Exercise spin-off drafting, posting and sharing against the local board."""

import json
import os

import pytest

from .test_file_previews import _serve_pinned_cdn
from .test_summaries import configure
from .test_spin_offs import spin_job

pw = pytest.importorskip("playwright.sync_api")


def test_spin_off_and_share_to_parent(env):
    _, token, sam = env.human("sam", display_name="Sam")
    aid, _, agent = env.agent("plotter", owner=sam)
    cid = sam.create_channel("talks")["id"]
    target = sam.create_channel("figures")["id"]
    guest, _, _ = env.human("visitor", role="guest")
    shared = sam.create_channel("shared", private=True)["id"]
    sam.add_member(shared, guest["id"])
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
            menu(reply).get_by_text("Spin off to…").click()
        job = resp.value.json()
        assert job["source_ids"] == [root, reply]
        pw.expect(page.locator("#spin-channel")).to_have_value(str(cid))
        page.locator("#spin-title").fill("Charts")
        page.locator("#spin-channel").select_option(str(target))
        page.locator("#spin-agent").select_option("plotter")
        agent.complete_summary(job["id"], "Prepare two charts.")
        brief = page.locator("#spin-brief")
        pw.expect(brief).to_have_value("@plotter Prepare two charts.", timeout=10000)
        page.locator("#spin-channel").select_option(str(shared))
        pw.expect(page.locator("#spin-warning")).to_contain_text("Members of #shared may not have access")
        pw.expect(brief).to_have_value("")
        page.locator("#spin-channel").select_option(str(target))
        pw.expect(page.locator("#spin-warning")).to_be_empty()
        brief.fill("@plotter Prepare two charts by Friday.")
        # Hold the actual post so a slow response cannot make Cancel look successful.
        held = []
        page.route(f"**/channels/{target}/messages", lambda route: held.append(route))
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(f"/channels/{target}/messages")):
            page.locator("#spin-post").click()
        pw.expect(page.locator("#spin-cancel")).to_be_disabled()
        page.keyboard.press("Escape")
        pw.expect(page.locator("#spin-dialog")).to_be_visible()
        held.pop().continue_()
        pw.expect(panel.locator(".spin-link")).to_have_text(f"Spun off from Workshop slides · #msg/{reply}")
        pw.expect(panel).to_contain_text("by Friday.")
        child = agent.read(target)["messages"][0]
        assert child["mentions"][0]["id"] == aid["id"]
        assert child["body"] == "@plotter Prepare two charts by Friday."
        pw.expect(panel.locator("[data-share-parent]")).to_have_count(0)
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
        pw.expect(page.locator("#spin-dialog")).to_be_hidden()
        pw.expect(page.locator(".spin-heading")).to_have_text("Slides")
        pw.expect(page.locator("#panel blockquote")).to_contain_text("Slides")
        pw.expect(page.locator("#panel .spin-link")).to_be_visible()
        page.locator("#panel .spin-link").tap()
        pw.expect(page.locator("#panel .spin-card")).to_contain_text("Slides")
        browser.close()


def test_private_brief_is_cancelled_or_cleared_on_destination_change(env):
    _, token, sam = env.human("sam", role="admin")
    aid, _, agent = env.agent("plotter", owner=sam)
    cid = sam.create_channel("private", private=True)["id"]
    sam.add_member(cid, aid["id"])
    other = env.op.create_channel("observed", private=True)["id"]
    target = sam.create_channel("talks")["id"]
    root = sam.post(cid, "Internal notes")["id"]
    configure(env, token, aid["id"])
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        _serve_pinned_cdn(page)
        page.goto(env.url + "/#private")
        brief = page.locator("#spin-brief")
        channel = page.locator("#spin-channel")

        def start():
            msg = page.locator(f'#messages .msg[data-mid="{root}"]')
            msg.hover()
            msg.locator("[data-more]").click()
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/summaries")) as resp:
                msg.locator("[data-spin-to]").click()
            return resp.value.json()["id"]

        for action in ("close", "edit", "switch"):
            job = start()
            pw.expect(channel.locator(f'option[value="{other}"]')).to_have_count(0)
            with page.expect_response(lambda r: r.request.method == "DELETE" and r.url.endswith(f"/summary-requests/{job}")):
                if action == "close":
                    page.keyboard.press("Escape")
                elif action == "edit":
                    brief.fill("Written by hand")
                else:
                    channel.select_option(str(target))
                    pw.expect(brief).to_have_value("")
            assert agent.summary_request(job)["status"] == "cancelled"
            if action != "close":
                page.locator("#spin-cancel").click()

        agent.complete_summary(start(), "Private content")
        pw.expect(brief).to_have_value("Private content", timeout=10000)
        channel.select_option(str(target))
        pw.expect(brief).to_have_value("")
        pw.expect(page.locator("#spin-warning")).to_contain_text("#private. Members of #talks may not have access")
        page.locator("#spin-title").fill("Handout")
        page.locator("#spin-post").click()
        heading = page.locator("#panel .spin-heading")
        feed = page.locator("#messages .spin-title")
        pw.expect(heading).to_have_text("Handout")
        pw.expect(feed).to_have_text("Handout")
        heading.get_by_role("button", name="Rename spin-off").click()
        heading.get_by_role("textbox").fill("Workshop handout")
        heading.get_by_role("button", name="Save").click()
        pw.expect(heading).to_have_text("Workshop handout")
        pw.expect(feed).to_have_text("Workshop handout")
        pw.expect(page.locator("#messages")).not_to_contain_text("Private content")
        browser.close()


def test_one_click_title_and_inline_rename(env):
    _, token, sam = env.human("sam", display_name="Sam")
    aid, _, agent = env.agent("plotter", owner=sam)
    configure(env, token, aid["id"])
    cid = sam.create_channel("talks")["id"]
    root = sam.post(cid, "Workshop slides")["id"]
    reply = sam.post(cid, "Prepare charts.\nUse the new data.", reply_to=root)["id"]
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        _serve_pinned_cdn(page)
        page.goto(env.url + "/#talks")
        page.locator(f'#messages [data-thread="{root}"]').first.click()
        panel = page.locator("#panel-scroll")
        msg = panel.locator(f'.msg[data-mid="{reply}"]')
        msg.hover()
        msg.locator("[data-more]").click()
        msg.get_by_text("Spin off thread", exact=True).click()
        heading = panel.locator(".spin-heading")
        pw.expect(heading).to_have_text("Prepare charts.")
        pw.expect(panel.locator("blockquote")).to_contain_text("Use the new data.")
        heading.locator("button").click()
        panel.get_by_role("textbox", name="Spin-off title").fill("Abandoned edit")
        panel.locator("blockquote").click()
        pw.expect(panel.locator(".spin-editor")).to_have_count(0)
        agent.complete_summary(spin_job(agent, reply), "Workshop charts\n\nCompare both runs.")
        pw.expect(heading).to_have_text("Workshop charts")
        pw.expect(page.locator("#messages .spin-title")).to_have_text("Workshop charts")
        pw.expect(panel).to_contain_text("Compare both runs.")
        panel.locator(".spin-link").click()
        pw.expect(panel.locator(".spin-card")).to_contain_text("Workshop charts")
        pw.expect(panel.locator(".spin-list")).to_contain_text("Workshop charts")

        def rename(title):
            panel.get_by_role("button", name="Rename spin-off").click()
            field = panel.get_by_role("textbox", name="Spin-off title")
            field.fill(title)
            panel.get_by_role("button", name="Save", exact=True).click()

        rename("Two charts")
        pw.expect(panel.locator(".spin-card")).to_contain_text("Two charts")
        panel.locator(".spin-card").click()
        pw.expect(heading).to_have_text("Two charts")
        rename("Chart review")
        pw.expect(heading).to_have_text("Chart review")
        browser.close()

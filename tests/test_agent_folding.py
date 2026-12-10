"""Long agent blocks fold in the real thread UI; boundaries, history and actions remain usable."""

import json
import os
import re

import pytest

from .test_file_previews import _serve_pinned_cdn

pw = pytest.importorskip("playwright.sync_api")


def test_agent_runs_keyboard_links_live_updates_and_message_actions(env, tmp_path):
    _, token, sam = env.human("sam", role="admin", display_name="Sam")
    _, _, ana = env.human("ana", display_name="Ana")
    _, _, builder = env.agent("builder", owner=sam, display_name="Builder <A>")
    _, _, reviewer = env.agent("reviewer", owner=sam, display_name="Reviewer")
    _, _, service = env.agent("service", owner=sam, identity_type="system")
    cid = sam.create_channel("folding")["id"]
    for person in [ana, builder, reviewer, service]:
        sam.add_member(cid, person.me()["id"])
    root = builder.post(cid, "The agent root always stays visible")
    a1 = builder.post(cid, "First reply is folded with the earlier updates", reply_to=root["id"])
    a2 = reviewer.post(cid, "Middle review reply", reply_to=root["id"])
    a3 = builder.post(cid, "Middle implementation reply", reply_to=root["id"])
    a4 = reviewer.post(cid, "Last reply stays visible", reply_to=root["id"])
    question = reviewer.post(cid, "@sam should I ship? Waiting for your answer", reply_to=root["id"])
    short = [builder.post(cid, "@ana please check the follow-up", reply_to=root["id"]),
             reviewer.post(cid, "A short discussion stays visible", reply_to=root["id"]),
             builder.post(cid, "Three replies are not enough to fold", reply_to=root["id"])]
    h1 = sam.post(cid, "Keep the human request visible", reply_to=root["id"])
    h2 = ana.post(cid, "A human separates the blocks", reply_to=root["id"])
    solo = builder.post(cid, "An isolated agent stays visible", reply_to=root["id"])
    system = service.post(cid, "Service message stays visible", reply_to=root["id"])
    tail = [builder.post(cid, f"Single-agent update {i}", reply_to=root["id"]) for i in range(1, 4)]

    def history():
        with env.http(token) as h:
            r = h.get(f"/channels/{cid}/messages", params={"thread": root["id"]})
            assert r.status_code == 200
            return r.json()["messages"]

    with env.http(token) as h:
        assert h.put("/me/prefs", json={"theme": "ruled"}).status_code == 200
    messages_before = history()
    errors = []
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(env.url + "/#folding")
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        panel = page.locator("#panel-scroll")
        pw.expect(panel.locator(".agent-fold")).to_have_count(1)
        first = panel.locator(f'[data-agent-fold="{a1["id"]}"]')
        first_label = panel.locator(f'[data-agent-fold-label="{a1["id"]}"]')
        second = panel.locator(f'[data-agent-fold="{tail[0]["id"]}"]')
        second_label = panel.locator(f'[data-agent-fold-label="{tail[0]["id"]}"]')
        for m in [root, a4, question, *short, h1, h2, solo, system, *tail]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        for m in [a1, a2, a3]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_have_count(0)
        pw.expect(panel.locator(f'.msg[data-mid="{question["id"]}"]')).to_have_class(re.compile(r".*\bfor-me\b.*"))
        pw.expect(first).to_contain_text("3 earlier replies")
        pw.expect(first).to_contain_text("Builder <A>, Reviewer")
        pw.expect(first.locator("b")).to_have_count(1)  # display names stay literal
        assert [m["id"] for m in history()] == [m["id"] for m in messages_before]
        assert panel.locator(".msg").first.evaluate("e=>getComputedStyle(e, '::after').content") == '""'
        pw.expect(first.locator('.agent-fold-avatars .avatar')).to_have_count(2)
        pw.expect(first.locator('.agent-fold-chevron')).to_have_count(1)
        assert first.locator('.agent-fold-avatars .avatar').evaluate_all(
            "els=>els.every(e=>parseFloat(getComputedStyle(e).borderTopLeftRadius)<e.clientWidth/2)")
        assert first.locator('..').bounding_box()['height'] <= 42
        group = panel.locator(f'[data-agent-fold-row="{a1["id"]}"]')
        assert group.evaluate("e=>parseFloat(getComputedStyle(e).borderLeftWidth)") >= 1
        assert group.locator('.msg').count() == 0
        first.focus()
        first.press("Enter")
        pw.expect(first).to_have_count(0)
        pw.expect(first_label).to_be_focused()
        pw.expect(first_label.locator('.agent-fold-chevron')).to_have_count(0)
        for m in [a1, a2, a3, a4]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        for m in [a1, a2, a3]:
            pw.expect(group.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        for m in [a4]:
            pw.expect(group.locator(f'.msg[data-mid="{m["id"]}"]')).to_have_count(0)
        end = group.locator('[data-agent-fold-end]')
        pw.expect(end).to_be_visible()
        pw.expect(end).to_have_text('')  # icon only; the accessible name remains descriptive
        pw.expect(end).to_have_attribute('aria-label', re.compile(r'Hide 3 earlier agent replies'))
        assert end.locator('svg').bounding_box()['x'] > end.bounding_box()['x'] + end.bounding_box()['width'] / 2
        first_label.press('Enter')  # the expanded heading is not a second collapse control
        pw.expect(end).to_be_visible()
        end.click()
        pw.expect(first).to_have_attribute('aria-expanded', 'false')
        pw.expect(first).to_be_focused()
        first.press('Enter')
        # Four updates from just one agent fold, leaving only the latest visible.
        fourth = builder.post(cid, "Fourth update completes a long block", reply_to=root["id"])
        pw.expect(second).to_contain_text("3 earlier replies")
        for m in [fourth]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        for m in tail:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_have_count(0)
        pw.expect(first_label).to_be_focused()
        end.focus()
        fifth = builder.post(cid, "Fifth update is the new visible end", reply_to=root["id"])
        pw.expect(second).to_contain_text("4 earlier replies")
        pw.expect(panel.locator(f'.msg[data-mid="{fourth["id"]}"]')).to_have_count(0)
        pw.expect(panel.locator(f'.msg[data-mid="{fifth["id"]}"]')).to_be_visible()
        pw.expect(end).to_be_focused()
        end.press("Space")
        pw.expect(first).to_have_attribute("aria-expanded", "false")
        pw.expect(first).to_be_focused()
        for m in [a4]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        # A link to the visible latest reply leaves the earlier messages collapsed.
        page.goto(env.url + f'/#msg/{a4["id"]}')
        pw.expect(first).to_have_attribute("aria-expanded", "false")
        pw.expect(panel.locator(f'.msg[data-mid="{a1["id"]}"]')).to_have_count(0)
        sam.edit(cid, h1["id"], "Edited human request")
        pw.expect(panel.locator(f'.msg[data-mid="{h1["id"]}"]')).to_contain_text("Edited human request")
        pw.expect(first).to_have_attribute("aria-expanded", "false")
        # A link to a hidden middle reply reveals it using the original navigation.
        page.goto(env.url + f'/#msg/{a2["id"]}')
        target = panel.locator(f'.msg[data-mid="{a2["id"]}"]')
        pw.expect(target).to_be_visible()
        pw.expect(first_label).to_be_visible()
        pw.expect(target).to_have_class(re.compile(r".*\bflash\b.*"))

        def delete_row(message):
            row = panel.locator(f'.msg[data-mid="{message["id"]}"]')
            row.hover()
            row.get_by_role("button", name="More actions", exact=True).click()
            page.once("dialog", lambda d: d.accept())
            row.get_by_role("menuitem", name="Delete message (admin)", exact=True).click()

        delete_row(a2)
        pw.expect(first).to_have_count(0)  # below four replies, everything is visible again
        for m in [a1, a3, a4]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        for theme in ["grid", "ruled", "messenger"]:
            with env.http(token) as h:
                assert h.put("/me/prefs", json={"theme": theme}).status_code == 200
            page.reload()
            if page.locator("#panel").is_visible():
                page.locator("#panel-close").click()
            page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
            pw.expect(second).to_be_visible()
            assert panel.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        mobile.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        phone = mobile.new_page()
        _serve_pinned_cdn(phone)
        phone.on("pageerror", lambda e: errors.append(str(e)))
        phone.goto(env.url + "/#folding")
        phone.locator(f'#messages .replies[data-thread="{root["id"]}"]').tap()
        toggle = phone.locator(f'[data-agent-fold="{tail[0]["id"]}"]')
        toggle.tap()
        pw.expect(toggle).to_have_count(0)
        pw.expect(phone.locator(f'#panel-scroll .msg[data-mid="{fourth["id"]}"]')).to_be_visible()
        phone.locator(f'[data-agent-fold-end="{tail[0]["id"]}"]').tap()
        pw.expect(toggle).to_be_focused()
        for m in [fifth]:
            pw.expect(phone.locator(f'#panel-scroll .msg[data-mid="{m["id"]}"]')).to_be_visible()
        assert phone.evaluate("document.documentElement.scrollWidth<=innerWidth")
        phone.screenshot(path=str(tmp_path / "folded-phone.png"))
        mobile.close()
        field = page.locator("#panel-composer textarea")
        field.focus()
        field.press("ArrowUp")
        editor = panel.locator(f'.msg[data-mid="{h1["id"]}"] .edit-box textarea')
        pw.expect(editor).to_have_value("Edited human request")
        editor.fill("Updated through the original editor")
        editor.press("Enter")
        pw.expect(editor).to_have_count(0)
        pw.expect(panel.locator(f'.msg[data-mid="{h1["id"]}"]')).to_contain_text("Updated through the original editor")
        pw.expect(second).to_have_attribute("aria-expanded", "false")
        second.click()
        delete_row(fourth)
        pw.expect(second_label).to_contain_text("3 earlier replies")
        delete_row(fifth)
        pw.expect(second).to_have_count(0)
        for m in tail:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        assert not errors, errors
        ctx.close()
        browser.close()


def test_summary_completion_keeps_the_reply_inside_an_expanded_group_in_view(env):
    _, token, sam = env.human('sam', role='admin')
    aid, _, agent = env.agent('builder', owner=sam)
    cid = sam.create_channel('long-agent-group')['id']
    root = sam.post(cid, 'Review this discussion')
    replies = [agent.post(cid, '\n\n'.join(f'Reply {i}, paragraph {j}. ' * 4 for j in range(10)),
                          reply_to=root['id']) for i in range(6)]
    with env.http(token) as h:
        h.put('/me/prefs', json={'summary_agent_id': aid['id']}).raise_for_status()
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH'))
        ctx = browser.new_context(viewport={'width': 1280, 'height': 900})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.goto(env.url + '/#long-agent-group')
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        panel = page.locator('#panel-scroll')
        panel.locator(f'[data-summary-action="block:{replies[0]["id"]}"]').click()
        pw.expect(panel.locator(f'[data-summary-card="block:{replies[0]["id"]}"]')).to_contain_text('Waiting for')
        job = sam.summaries(cid, root['id'])['summaries'][0]
        panel.locator('[data-agent-fold]').click()
        reading = panel.locator(f'.msg[data-mid="{replies[3]["id"]}"] .body p').nth(3)
        reading.evaluate("e=>{const box=document.getElementById('panel-scroll');box.scrollTop+=e.getBoundingClientRect().top-box.getBoundingClientRect().top-20}")
        before = reading.bounding_box()['y']
        agent.complete_summary(job['id'], '\n\n'.join(f'Result paragraph {i}. ' * 4 for i in range(10)))
        pw.expect(panel.locator(f'[data-summary-card="block:{replies[0]["id"]}"]')).to_contain_text('Result paragraph 0', timeout=15000)
        assert abs(reading.bounding_box()['y'] - before) < 2
        browser.close()


def test_robot_toggle_collapses_agent_runs_and_remembers_the_choice(env):
    _, token, person_a = env.human("person-a", role="admin", display_name="person-a")
    _, _, person_b = env.human("person-b", display_name="person-b")
    _, _, agent_a = env.agent("agent-a", owner=person_a, display_name="agent-a")
    _, _, agent_b = env.agent("agent-b", owner=person_a, display_name="agent-b")
    cid = person_a.create_channel("robots")["id"]
    for member in [person_b, agent_a, agent_b]:
        person_a.add_member(cid, member.me()["id"])
    root = agent_a.post(cid, "An agent root stays visible")
    pair = [agent_a.post(cid, "Pair one", reply_to=root["id"]), agent_b.post(cid, "Pair two", reply_to=root["id"])]
    h1 = person_a.post(cid, "What person-a said", reply_to=root["id"])
    long = [agent_b.post(cid, f"Long block {i}", reply_to=root["id"]) for i in range(1, 5)]
    h2 = person_b.post(cid, "What person-b said", reply_to=root["id"])
    single = agent_a.post(cid, "One last agent note", reply_to=root["id"])
    agents = [*pair, *long, single]

    errors = []
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(env.url + "/#robots")
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        panel, toggle = page.locator("#panel-scroll"), page.locator("#panel-agent-collapse")
        runs = panel.locator(".agent-run")

        def view():
            pw.expect(panel.locator(f'.msg[data-mid="{single["id"]}"]')).to_be_visible()
            return panel.evaluate("b=>[...b.querySelectorAll('.msg[data-mid], .agent-fold, .agent-run')]"
                                  ".map(e=>e.className.split(' ')[0]+':'+(e.dataset.mid||e.dataset.agentFoldRow||''))")

        # Off by default: the normal view, with the long block folded as before.
        pw.expect(toggle).to_be_visible()
        pw.expect(toggle).to_have_attribute("aria-pressed", "false")
        pw.expect(toggle).to_have_attribute("title", "Collapse agent messages")
        assert toggle.locator("svg").count() == 1
        pw.expect(panel.locator(".agent-fold")).to_have_count(1)
        panel.locator(f'[data-agent-fold="{long[0]["id"]}"]').click()  # an opened long block stays open
        pw.expect(panel.locator(f'.msg[data-mid="{long[0]["id"]}"]')).to_be_visible()
        before = view()
        pw.expect(runs).to_have_count(0)

        toggle.click()
        pw.expect(toggle).to_have_attribute("aria-pressed", "true")
        pw.expect(runs).to_have_count(3)
        for m in [root, h1, h2]:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        for m in agents:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_have_count(0)
        pw.expect(panel.locator(".agent-fold")).to_have_count(0)
        pw.expect(runs.nth(0)).to_have_text("2 agent messages")
        pw.expect(runs.nth(0).locator(".avatar")).to_have_count(2)
        pw.expect(runs.nth(1)).to_have_text("4 agent messages")
        pw.expect(runs.nth(1).locator(".avatar")).to_have_count(1)
        pw.expect(runs.nth(2)).to_have_text("1 agent message")
        assert runs.nth(0).bounding_box()["height"] <= 28

        # Opening a run shows the normal view of it, including the long-block fold; the keyboard closes it.
        runs.nth(1).click()
        pw.expect(runs.nth(1)).to_have_attribute("aria-expanded", "true")
        pw.expect(runs.nth(1)).to_be_focused()
        pw.expect(panel.locator(".agent-fold")).to_have_count(1)
        for m in long:
            pw.expect(panel.locator(f'.msg[data-mid="{m["id"]}"]')).to_be_visible()
        pw.expect(panel.locator(f'.msg[data-mid="{pair[0]["id"]}"]')).to_have_count(0)
        # A new reply joins the open run, which stays open.
        late = agent_b.post(cid, "Late agent update", reply_to=root["id"])
        pw.expect(runs.nth(2)).to_have_text("2 agent messages")
        runs.nth(2).press("Enter")
        pw.expect(panel.locator(f'.msg[data-mid="{late["id"]}"]')).to_be_visible()
        runs.nth(1).press("Enter")
        pw.expect(runs.nth(1)).to_have_attribute("aria-expanded", "false")
        pw.expect(panel.locator(f'.msg[data-mid="{long[-1]["id"]}"]')).to_have_count(0)

        # Turning it off restores exactly the original view, opened fold included; Enter works too.
        toggle.focus()
        toggle.press("Enter")
        pw.expect(toggle).to_have_attribute("aria-pressed", "false")
        pw.expect(runs).to_have_count(0)
        assert view() == before + [f"msg:{late['id']}"]
        assert page.evaluate("localStorage.getItem('msgboard:collapse-agents')") is None

        # The choice is per browser and survives a reload.
        toggle.click()
        assert page.evaluate("localStorage.getItem('msgboard:collapse-agents')") == "1"
        page.reload()
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        pw.expect(toggle).to_have_attribute("aria-pressed", "true")
        pw.expect(runs).to_have_count(3)
        pw.expect(panel.locator(f'.msg[data-mid="{root["id"]}"]')).to_be_visible()
        assert errors == []
        browser.close()

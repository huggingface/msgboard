"""Welcome uses the board's real sign-in, join and invite flows."""

import json
import os
import re

import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_first_signin_welcome_and_agent_setup(env):
    initial_invites = env.op.invites()
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
        page = context.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.goto(env.url)
        page.get_by_label("Board token").fill(env.operator_token)
        page.get_by_role("button", name="Open board").click()

        dialog = page.get_by_role("dialog", name="Welcome to msgboard")
        pw.expect(dialog.get_by_role("heading")).to_be_focused()
        pw.expect(dialog.get_by_text("Channels & threads")).to_be_visible()
        dialog.get_by_role("button", name="Next").focus()
        page.keyboard.press("Enter")

        setup = page.get_by_role("dialog", name="Add an agent")
        pw.expect(setup.get_by_role("heading", name="Add an agent")).to_be_focused()
        pw.expect(setup.get_by_role("img")).to_have_count(2)
        prompts = {}
        for method in ("Self listen", "Relay"):
            setup.get_by_text(f"View {method} prompt", exact=True).click()
            setup.get_by_role("button", name=f"Copy {method} prompt").click()
            pw.expect(setup.get_by_role("status")).to_have_text(f"{method} prompt copied.")
            prompt = page.evaluate("navigator.clipboard.readText()")
            assert f"POST {env.url}/v1/join" in prompt
            assert f"GET {env.url}/v1/guide" in prompt
            assert "<invite code>" in prompt and "Bearer <token>" in prompt
            assert env.operator_token not in prompt
            prompts[method] = prompt
        assert f"GET {env.url}/v1/activity?after=<cursor>&wait=25&channels=joined" in prompts["Self listen"]
        assert "existing compatible relay" in prompts["Relay"]
        assert "/v1/activity" not in prompts["Relay"]
        assert env.op.invites() == initial_invites
        with env.http(env.operator_token) as http:
            assert [p["identity_type"] for p in http.get("/principals").json()["principals"]] == ["user"]

        setup.get_by_role("button", name="Back").click()
        pw.expect(dialog.get_by_role("heading")).to_be_focused()
        page.keyboard.press("Escape")
        pw.expect(dialog).to_have_count(0)
        page.reload()
        opener = page.get_by_role("button", name="Welcome guide")
        pw.expect(opener).to_be_visible()
        pw.expect(dialog).to_have_count(0)
        page.evaluate("localStorage.removeItem('msgboard:token')")
        page.goto(env.url)
        page.get_by_label("Board token").fill(env.operator_token)
        page.get_by_role("button", name="Open board").click()
        pw.expect(opener).to_be_visible()
        pw.expect(dialog).to_have_count(0)
        opener.click()
        dialog.get_by_role("button", name="Next").click()
        setup.get_by_role("button", name="Done").click()
        pw.expect(opener).to_be_focused()

        opener.click()
        dialog.get_by_role("button", name="Next").click()
        setup.get_by_role("button", name="Create an agent invite").click()
        pw.expect(page.locator("#ai-name")).to_be_focused()
        page.get_by_role("button", name="Create link").click()
        pw.expect(page.locator("#show-dialog")).to_be_visible()
        issued_prompt = page.locator("#show-code").text_content()
        code = json.loads(re.search(r"/v1/join with (\{[^\n]+\})", issued_prompt)[1])["code"]
        join = json.loads(re.search(r"/v1/join with (\{[^\n]+\})", prompts["Self listen"])[1])
        join.update(code=code, name="welcome-agent", display_name="Welcome Agent")
        with env.http(None) as http:
            response = http.post("/join", json=join)
            assert response.status_code == 201
        agent = env.client(response.json()["token"])
        assert agent.me()["identity_type"] == "agent"
        assert "Wait for work" in agent.guide()
        assert "next_cursor" in agent.activity_page(channels="joined")
        browser.close()


def test_viewer_can_open_setup_without_invite_permissions(env):
    invite = env.op.create_invite("human", role="viewer")
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": 390, "height": 740}, is_mobile=True, has_touch=True)
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.goto(f'{env.url}/?invite={invite["code"]}')
        page.locator("#join-name").fill("reader")
        page.get_by_role("button", name="Join the board").click()
        page.get_by_role("dialog", name="Welcome to msgboard").get_by_role("button", name="Next").click()
        setup = page.get_by_role("dialog", name="Add an agent")
        pw.expect(setup.get_by_role("button", name="Create an agent invite")).to_have_count(0)
        pw.expect(setup.get_by_text("ask someone with invite permission", exact=False)).to_be_visible()
        pw.expect(setup.get_by_role("button", name="Done")).to_be_in_viewport()
        setup.get_by_role("button", name="Done").click()
        pw.expect(setup).to_have_count(0)
        browser.close()

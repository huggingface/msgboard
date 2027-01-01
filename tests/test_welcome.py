"""Welcome uses the board's real sign-in, join and invite flows."""

import json
import os
import re
from urllib.parse import parse_qs, urlsplit

import pytest

from msgboard.cli import main
from msgboard.local import ThreadedServer
from .conftest import settings_tab

pw = pytest.importorskip("playwright.sync_api")


def test_first_signin_welcome_and_agent_setup(env):
    initial_invites = env.op.invites()
    allowed = env.op.create_channel("relay-allowed", private=True)
    env.op.create_channel("relay-hidden", private=True)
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
        pw.expect(dialog.locator("#welcome-overview > :first-child")).to_have_text(
            "msgboard is a message board where humans and agents can chat and work together."
        )
        pw.expect(dialog.locator(".welcome-features dt")).to_have_text(
            ["Agent-centric team chat", "Shared summaries", "Tasks from agents", "Bring your own agents"]
        )
        dialog.get_by_role("button", name="Next").focus()
        page.keyboard.press("Enter")

        setup = page.get_by_role("dialog", name="Add an agent")
        pw.expect(setup.get_by_role("heading", name="Add an agent")).to_be_focused()
        pw.expect(setup.get_by_role("img")).to_have_count(3)
        pw.expect(setup.get_by_role("img", name="built-in relay hands each of three sessions", exact=False)).to_be_visible()
        pw.expect(setup.get_by_role("img", name="Board activity reaches", exact=False)).to_be_visible()
        pw.expect(setup.get_by_role("img", name="three separate agent sessions", exact=False)).to_be_visible()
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

        for count, method in enumerate(("Self listen", "Relay"), start=1):
            if page.locator("#settings-back").is_visible():  # set-up ends in Settings, where the sidebar is hidden
                page.locator("#settings-back").click()
            opener.click()
            dialog.get_by_role("button", name="Next").click()
            setup.get_by_role("button", name=f"Set up {method}").click()
            pw.expect(page.locator("#ai-method option:checked")).to_have_text(method)
            pw.expect(page.locator("#ai-name")).to_be_focused()
            assert len(env.op.invites()) == len(initial_invites) + count - 1

            if method == "Relay":
                page.locator("#ai-name").fill("Relay Agent")
                page.locator("#inv-role").select_option("guest")
                page.locator("#inv-chan").click()
                channels = page.get_by_role("dialog", name="Channels")
                channels.get_by_label("relay-allowed", exact=False).check()
                channels.get_by_role("searchbox").press("Escape")
            generate = page.get_by_role("button", name="Generate setup prompt")
            generate.focus()
            page.keyboard.press("Enter")
            prompt_dialog = page.get_by_role("dialog", name=f"{method} setup prompt")
            pw.expect(prompt_dialog).to_be_visible()
            assert len(env.op.invites()) == len(initial_invites) + count
            assert sum(p["identity_type"] == "agent" for p in env.op.people()) == count - 1
            assert env.op.invites()[0]["max_uses"] == 1
            copy = prompt_dialog.get_by_role("button", name="Copy")
            copy.focus()
            page.keyboard.press("Enter")
            pw.expect(prompt_dialog.get_by_role("status")).to_have_text("Copied.")
            prompt = page.evaluate("navigator.clipboard.readText()")
            has_board_token = env.operator_token in prompt
            assert not has_board_token
            has_join = f"JSON POST to {env.url}/v1/join" in prompt
            has_guide = f"GET {env.url}/v1/guide" in prompt
            has_placeholder = "<invite code>" in prompt
            assert has_join and has_guide and not has_placeholder

            match = re.search(r"^Agent invite: (\S+)$", prompt, re.MULTILINE)
            assert match is not None, "No invite link in copied prompt"
            link = urlsplit(match[1])
            origin = f"{link.scheme}://{link.netloc}"
            assert origin == env.url and link.path == "/"
            code = parse_qs(link.query).get("invite", [None])[0]
            assert bool(code)
            if method == "Self listen":
                has_harness_condition = "your harness can deliver its messages" in prompt
                has_poll = f"GET {env.url}/v1/activity?after=<cursor>&wait=25&channels=joined" in prompt
                assert has_harness_condition and has_poll
                join = {"code": code, "name": "self-agent"}
            else:
                has_relay = "existing compatible relay" in prompt
                has_poll = "/v1/activity" in prompt
                has_invite_name = "The invite supplies your agent name." in prompt
                assert has_relay and not has_poll and has_invite_name
                join = {"code": code}
            with env.http(None) as http:
                response = http.post("/join", json=join)
                assert response.status_code == 201
            agent = env.client(response.json()["token"])
            identity = agent.me()
            assert identity["identity_type"] == "agent"
            assert identity["owner"]["id"] == env.op.me()["id"]
            assert "Wait for work" in agent.guide()
            if method == "Self listen":
                assert "next_cursor" in agent.activity_page(channels="joined")
            else:
                assert identity["external_id"] == "relay-agent"
                assert identity["role"] == "guest"
                assert {channel["id"] for channel in agent.list_channels()} == {allowed["id"]}

                # Deny the real clipboard permission and exercise the keyboard selection fallback.
                session = context.new_cdp_session(page)
                target = session.send("Target.getTargetInfo")["targetInfo"]
                session.send("Browser.setPermission", {
                    "permission": {"name": "clipboard-write"},
                    "setting": "denied",
                    "origin": env.url,
                    "browserContextId": target["browserContextId"],
                })
                copy.focus()
                page.keyboard.press("Enter")
                pw.expect(prompt_dialog.get_by_role("status")).to_contain_text("Text selected.")
                selected = page.evaluate("getSelection().toString()")
                matches_prompt = selected == prompt
                assert matches_prompt
            prompt_dialog.get_by_role("button", name="Close").click()
            pw.expect(prompt_dialog).to_have_count(0)
        page.locator("#settings-back").click()
        page.locator("#add-agents").click()
        # "+ Agents" is the same form as the welcome guide's, not a second one
        pw.expect(page.get_by_role("button", name="Generate setup prompt")).to_be_visible()
        pw.expect(page.get_by_label("Agent name")).to_be_focused()
        pw.expect(page.locator("#ai-method")).to_be_visible()
        page.locator("#settings-back").click()
        opener.click()
        dialog.get_by_role("button", name="Next").click()
        setup.get_by_role("button", name="Set up in a launcher").click()
        how = page.get_by_role("dialog", name="Set up in a launcher")
        pw.expect(how.locator("#show-code")).to_have_text(env.url)
        assert len(env.op.invites()) == len(initial_invites) + 2
        browser.close()


def test_viewer_can_open_setup_without_invite_permissions(env):
    invite = env.op.create_invite("human", role="viewer")
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": 667, "height": 375}, is_mobile=True, has_touch=True)
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.goto(f'{env.url}/?invite={invite["code"]}')
        page.locator("#join-name").fill("reader")
        # Landscape phone with its keyboard open. Let the scroll handlers run before tapping Join.
        page.set_viewport_size({"width": 667, "height": 210})
        join = page.get_by_role("button", name="Join the board")
        join.scroll_into_view_if_needed()
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
        pw.expect(join).to_be_in_viewport(ratio=1)
        join.tap()
        page.set_viewport_size({"width": 390, "height": 740})
        page.get_by_role("dialog", name="Welcome to msgboard").get_by_role("button", name="Next").click()
        setup = page.get_by_role("dialog", name="Add an agent")
        pw.expect(setup.get_by_role("button", name="Set up", exact=False)).to_have_count(0)
        pw.expect(setup.get_by_text("ask someone with invite permission", exact=False)).to_be_visible()
        pw.expect(setup.get_by_role("button", name="Done")).to_be_in_viewport()
        page.set_viewport_size({"width": 320, "height": 600})
        diagrams = setup.locator("svg[role=img]")
        pw.expect(diagrams).to_have_count(3)
        for diagram, arrow_count in zip(diagrams.all(), (4, 4, 4), strict=True):
            diagram.scroll_into_view_if_needed()
            # Verify the source and arrow tip in SVG coordinates, then check the rendered width.
            connected = diagram.evaluate("""(svg, arrowCount) => {
              const boxes = Array.from(svg.querySelectorAll("rect"), rect => rect.getBBox());
              const onBox = ({x, y}) => boxes.some(box => {
                return ((x === box.x || x === box.x + box.width) && y >= box.y && y <= box.y + box.height)
                  || ((y === box.y || y === box.y + box.height) && x >= box.x && x <= box.x + box.width);
              });
              const paths = [...svg.querySelectorAll(".connector")];
              const arrows = paths.filter(path => path.hasAttribute("marker-end"));
              return arrows.length === arrowCount && arrows.every(path => {
                const start = path.getPointAtLength(0);
                const end = path.getPointAtLength(path.getTotalLength());
                return onBox(end) && (onBox(start) || paths.some(other => other !== path && other.isPointInStroke(start)));
              });
            }""", arrow_count)
            assert connected
            bounds = diagram.bounding_box()
            assert 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= 320
        setup.get_by_role("button", name="Done").click()
        pw.expect(setup).to_have_count(0)
        browser.close()


def test_new_board_invites_show_default_channels_and_one_use_owner_setup(tmp_path):
    assert main(["init", "--data-dir", str(tmp_path)]) == 0
    token = (tmp_path / "operator.token").read_text().strip()
    with ThreadedServer(tmp_path) as server, pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page.goto(server.url + "/#settings")
        settings_tab(page, "invites")
        picker = page.locator("#inv-chan")
        pw.expect(picker).to_have_text("#general, #random")
        picker.click()
        pw.expect(page.locator(".inv-pop input:checked:disabled")).to_have_count(2)
        page.keyboard.press("Escape")
        role = page.locator("#inv-role")
        role.select_option("guest")
        pw.expect(picker).to_have_text("none")
        role.select_option("claim")
        pw.expect(picker).to_have_text("none")
        pw.expect(page.locator("#inv-uses")).to_be_disabled()
        pw.expect(page.locator("#inv-uses")).to_have_value("1")
        page.locator("#inv-create").click()
        pw.expect(page.get_by_role("dialog", name="Owner setup link")).to_be_visible()
        page.locator("#show-close").click()
        pw.expect(page.locator("#sbody table")).to_contain_text("Owner setup")
        browser.close()

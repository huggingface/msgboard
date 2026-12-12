"""Launcher host bridge: switch button, owned-agent terminal jump + profile notify, read-only open-dm."""

import http.server
import json
import os
import threading
from urllib.parse import urlencode

import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_am_host_bridge_and_standalone_unchanged(env):
    _, token_owner, owner = env.human("owner")
    _, token_other, other = env.human("other")
    my_linked, _, _ = env.agent("my-linked", owner=owner)
    my_unlinked, _, _ = env.agent("my-unlinked", owner=owner)
    other_agent, _, _ = env.agent("other-agent", owner=other)
    ch = owner.create_channel("general")
    owner.add_member(ch["id"], other.me()["id"])
    owner.post(ch["id"], "hello from owner")

    # Minimal separate-origin host page simulating a launcher framing an external board.
    class HostHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            am_origin = f"http://127.0.0.1:{self.server.server_port}"
            html = f"""<!doctype html><html><body style="margin:0;height:100vh">
              <iframe id="f" style="width:100%;height:100%;border:0"></iframe>
              <script>
                window.__msgs = [];
                window.addEventListener("message", (e) => {{
                  if (e.origin === {json.dumps(env.url)}) window.__msgs.push(e.data);
                }});
                document.getElementById("f").src = {json.dumps(env.url + "/embed?" + urlencode({"embed": am_origin}))};
              </script>
            </body></html>""".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, *args):
            pass

    host_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), HostHandler)
    am_origin = f"http://127.0.0.1:{host_srv.server_port}"
    threading.Thread(target=host_srv.serve_forever, daemon=True).start()

    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
            ctx = browser.new_context(viewport={"width": 1200, "height": 720})
            page = ctx.new_page()
            page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())

            # 1. Standalone board: zero launcher buttons, Sign out stays visible.
            page.add_init_script(f"localStorage.setItem('msgboard:token', {json.dumps(token_owner)});")
            page.goto(env.url + "/#general")
            pw.expect(page.locator("#app")).to_be_visible()
            pw.expect(page.locator("aside .brand .am-switch")).to_have_count(0)
            page.locator("#me-who").click()
            pw.expect(page.locator("#signout")).to_be_visible()
            page.evaluate(f"openProfile({my_linked['id']})")
            pw.expect(page.locator("#dm-start")).to_be_visible()
            pw.expect(page.locator("#am-open-session")).to_have_count(0)

            # 2. Framed inside a separate-origin launcher host.
            page2 = ctx.new_page()
            page2.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
            dm_posts = []
            page2.on("request", lambda r: dm_posts.append(r.url) if r.method == "POST" and r.url.endswith("/v1/dms") else None)
            page2.goto(am_origin + "/")
            page2.wait_for_function("window.__msgs.some(m => m && m.type === 'msgboard:hello')")

            frame = page2.frame_locator("#f")
            pw.expect(frame.locator("#app")).to_be_visible()
            # Before am:host arrives, still no switch button.
            pw.expect(frame.locator("aside .brand .am-switch")).to_have_count(0)

            # Send am:host with my_linked + other_agent (other_agent must NOT show launcher jump to owner).
            page2.evaluate(
                """([target, agents]) => {
                  const f = document.getElementById("f").contentWindow;
                  f.postMessage({ type: "msgboard:active", active: true }, target);
                  f.postMessage({ type: "am:host", agents, label: "Workspace" }, target);
                }""",
                [env.url, [my_linked["id"], other_agent["id"]]],
            )
            pw.expect(frame.locator("aside .brand .am-switch")).to_be_visible()
            pw.expect(frame.locator("aside .brand .am-switch .am-badge")).to_have_count(0)
            page2.wait_for_function("window.__msgs.some(m => m && m.type === 'am:switch-visible' && m.visible === true)")

            # Clicking >_ sends am:open.
            frame.locator("aside .brand .am-switch").click()
            page2.wait_for_function("window.__msgs.some(m => m && m.type === 'am:open')")

            # Owned + linked agent shows host-labeled button and sends am:profile + am:open-session.
            child = page2.frames[1]
            child.evaluate(f"openProfile({my_linked['id']})")
            pw.expect(frame.locator("#am-open-session")).to_be_visible()
            pw.expect(frame.locator("#am-open-session")).to_have_text("Open in Workspace")
            page2.wait_for_function(
                f"window.__msgs.some(m => m && m.type === 'am:profile' && m.principalId === {my_linked['id']})"
            )
            frame.locator("#am-open-session").click()
            page2.wait_for_function(
                f"window.__msgs.some(m => m && m.type === 'am:open-session' && m.principalId === {my_linked['id']})"
            )

            # Owned unlinked agent and someone else's agent never show launcher jump, and clear am:profile.
            child.evaluate(f"openProfile({my_unlinked['id']})")
            pw.expect(frame.locator("#dm-start")).to_be_visible()
            pw.expect(frame.locator("#am-open-session")).to_have_count(0)
            page2.wait_for_function("window.__msgs[window.__msgs.length - 1]?.principalId === null")

            child.evaluate(f"openProfile({other_agent['id']})")
            pw.expect(frame.locator("#dm-start")).to_be_visible()
            pw.expect(frame.locator("#am-open-session")).to_have_count(0)

            # am:open-dm navigates without creating a DM via POST, and ignores unlinked IDs.
            page2.evaluate(
                """([target, pid]) => {
                  document.getElementById("f").contentWindow.postMessage({ type: "am:open-dm", principalId: pid }, target);
                }""",
                [env.url, my_unlinked["id"]],
            )
            pw.expect(frame.locator("#am-open-session")).to_have_count(0)
            page2.evaluate(
                """([target, pid]) => {
                  document.getElementById("f").contentWindow.postMessage({ type: "am:open-dm", principalId: pid }, target);
                }""",
                [env.url, my_linked["id"]],
            )
            pw.expect(frame.locator("#am-open-session")).to_be_visible()
            assert dm_posts == []

            # Hiding #app (e.g. sign-out / 401 login screen) reports am:switch-visible=false.
            child.evaluate("showLogin('signed out')")
            page2.wait_for_function("window.__msgs.some(m => m && m.type === 'am:switch-visible' && m.visible === false)")

            browser.close()
    finally:
        host_srv.shutdown()
        host_srv.server_close()

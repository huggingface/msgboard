"""Launcher top bar: a host that asks for it gets the brand row hidden, a report of this board's own
buttons, can press them by message, and sets light/dark. A host that does not ask changes nothing."""

import http.server
import json
import os
import threading
from urllib.parse import urlencode

import pytest

pw = pytest.importorskip("playwright.sync_api")


def test_am_chrome_bridge(env):
    _, token_owner, owner = env.human("owner")
    owner.create_channel("general")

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
                window.host = (extra) => document.getElementById("f").contentWindow.postMessage(
                  Object.assign({{ type: "am:host", agents: [], label: "AM", agentsModal: true }}, extra), {json.dumps(env.url)});
                window.press = (target) => document.getElementById("f").contentWindow.postMessage(
                  {{ type: "am:chrome-open", target }}, {json.dumps(env.url)});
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
            page.add_init_script(
                f"if (location.origin === {json.dumps(env.url)}) localStorage.setItem('msgboard:token', {json.dumps(token_owner)});")
            page.goto(am_origin + "/")
            page.wait_for_function("window.__msgs.some(m => m && m.type === 'msgboard:hello')")
            frame = page.frame_locator("#f")
            pw.expect(frame.locator("#app")).to_be_visible()

            # A host without the top bar: brand row stays, nothing is reported, presses are ignored.
            page.evaluate("host({})")
            pw.expect(frame.locator("aside .brand .am-switch")).to_be_visible()
            pw.expect(frame.locator("aside .brand")).to_be_visible()
            page.evaluate("press('settings')")
            page.wait_for_timeout(300)
            pw.expect(frame.locator("#settings")).to_be_hidden()
            assert not page.evaluate("window.__msgs.some(m => m && m.type === 'am:chrome')")

            # With the top bar: brand row hidden, buttons reported, scheme follows the host.
            page.evaluate("host({ chrome: true, scheme: 'dark' })")
            pw.expect(frame.locator("aside .brand")).to_be_hidden()
            page.wait_for_function(
                "window.__msgs.some(m => m && m.type === 'am:chrome' && m.welcome && m.settings && m.view === '')")
            assert page.frames[1].evaluate("document.documentElement.dataset.scheme") == "dark"
            assert page.frames[1].evaluate("localStorage.getItem('msgboard:scheme')") is None   # shown, never saved

            page.evaluate("press('settings')")
            pw.expect(frame.locator("#settings")).to_be_visible()
            page.wait_for_function("window.__msgs.some(m => m && m.type === 'am:chrome' && m.view === 'settings')")
            frame.locator('#settings .snav [data-page="appearance"]').click()
            pw.expect(frame.locator("#scheme-picks")).to_be_hidden()   # its own picker would not show while hosted
            pw.expect(frame.locator("#scheme-hosted")).to_be_visible()
            page.evaluate("press('nonsense')")   # unknown targets do nothing
            page.evaluate("press('welcome')")
            pw.expect(frame.locator("#welcome-dialog")).to_be_visible()

            # The host drops the bar again: the board draws its own row and its own scheme.
            page.evaluate("host({})")
            page.frames[1].evaluate("leaveSettings()")   # the sidebar is hidden while settings are open
            pw.expect(frame.locator("aside .brand")).to_be_visible()
            assert page.frames[1].evaluate("document.documentElement.dataset.scheme") == ""
            browser.close()
    finally:
        host_srv.shutdown()

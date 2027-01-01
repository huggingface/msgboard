"""Launcher host bridge: switch button, owned-agent terminal jump + profile notify, open-dm for owned agents only."""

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
    priv_ch = owner.create_channel("secret-ops", private=True)
    arch_ch = owner.create_channel("old-public")
    owner.update_channel(arch_ch["id"], archived=True)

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

            # 1. Standalone board: zero launcher buttons, Sign out stays visible, + Agents opens normal invite view.
            page.add_init_script(f"localStorage.setItem('msgboard:token', {json.dumps(token_owner)});")
            page.goto(env.url + "/#general")
            pw.expect(page.locator("#app")).to_be_visible()
            pw.expect(page.locator("aside .brand .am-switch")).to_have_count(0)
            page.locator("#add-agents").click()
            pw.expect(page.locator("#ai-name")).to_be_visible()
            page.locator("#settings-back").click()
            page.locator("#me-who").click()
            pw.expect(page.locator("#signout")).to_be_visible()
            page.evaluate(f"openProfile({my_linked['id']})")
            pw.expect(page.locator("#dm-start")).to_be_visible()
            pw.expect(page.locator("#am-open-session")).to_have_count(0)
            pw.expect(page.locator("#am-preview-session")).to_have_count(0)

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

            # Send am:host WITHOUT agentsModal first (older host): + Agents must keep opening board's own invite view.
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
            frame.locator("#add-agents").click()
            pw.expect(frame.locator("#ai-name")).to_be_visible()
            assert not page2.evaluate("window.__msgs.some(m => m && m.type === 'am:open-agents')")

            # Upgrade am:host with agentsModal: true and a checked host icon path.
            child = page2.frames[1]
            child.evaluate(f"openChannel({ch['id']})")
            page2.evaluate(
                """([target, agents]) => {
                  const f = document.getElementById("f").contentWindow;
                  f.postMessage({
                    type: "am:host",
                    agents,
                    label: "Workspace",
                    agentsModal: true,
                    icon: { viewBox: "0 0 16 16", d: "M2 2H14V14H2Z" },
                    color: "#0e7c86",
                  }, target);
                }""",
                [env.url, [my_linked["id"], other_agent["id"]]],
            )
            pw.expect(frame.locator("aside .brand .am-switch svg.am-ico-fill path")).to_have_attribute("d", "M2 2H14V14H2Z")
            assert frame.locator("aside .brand .am-switch").evaluate("b => b.style.getPropertyValue('--am-host-color')") == "#0e7c86"

            # Invalid icon payload (script/bad viewBox/too long) falls back cleanly to default glyph.
            page2.evaluate(
                """([target, agents]) => {
                  const f = document.getElementById("f").contentWindow;
                  f.postMessage({
                    type: "am:host",
                    agents,
                    label: "Workspace",
                    agentsModal: true,
                    icon: { viewBox: "0 0 10000 16", d: "M0 0<script>" },
                    color: "red; background: url(x)",
                  }, target);
                }""",
                [env.url, [my_linked["id"], other_agent["id"]]],
            )
            pw.expect(frame.locator("aside .brand .am-switch svg.am-ico")).to_be_visible()
            pw.expect(frame.locator("aside .brand .am-switch svg.am-ico-fill")).to_have_count(0)
            assert frame.locator("aside .brand .am-switch").evaluate("b => b.style.getPropertyValue('--am-host-color')") == ""

            # Clicking >_ sends am:open; clicking + Agents on a public channel sends ONLY channelId (never names/lists).
            frame.locator("aside .brand .am-switch").click()
            page2.wait_for_function("window.__msgs.some(m => m && m.type === 'am:open')")
            frame.locator("#add-agents").click()
            page2.wait_for_function(
                f"window.__msgs.some(m => m && m.type === 'am:open-agents' && m.channelId === {ch['id']} && !('channel' in m) && !('channels' in m))"
            )

            # On private or archived channels, am:open-agents sends channelId: null.
            for hidden_id in (priv_ch["id"], arch_ch["id"]):
                before = page2.evaluate("window.__msgs.length")
                child.evaluate(f"openChannel({hidden_id})")
                frame.locator("#add-agents").click()
                page2.wait_for_function(
                    f"window.__msgs.slice({before}).some(m => m && m.type === 'am:open-agents' && m.channelId === null && !('channel' in m) && !('channels' in m))"
                )

            # Parent can request read-only navigation to the invites view via am:open-invites.
            page2.evaluate(
                """(target) => {
                  document.getElementById("f").contentWindow.postMessage({ type: "am:open-invites" }, target);
                }""",
                env.url,
            )
            # The launcher pastes this link into its own setup step and links many agents with it:
            # a plain reusable link without a fixed name, not a one-use setup prompt.
            pw.expect(frame.locator("#inv-create")).to_have_text("Create link")
            pw.expect(frame.locator("#inv-uses")).to_have_value("")
            pw.expect(frame.locator("#ai-name")).to_have_count(0)

            # Owned + linked agent shows host-labeled button + Preview button and sends am:open-session / am:preview.
            child.evaluate(f"openProfile({my_linked['id']})")
            pw.expect(frame.locator("#am-open-session")).to_be_visible()
            pw.expect(frame.locator("#am-open-session")).to_have_text("Open in Workspace")
            pw.expect(frame.locator("#am-preview-session")).to_be_visible()
            page2.wait_for_function(
                f"window.__msgs.some(m => m && m.type === 'am:profile' && m.principalId === {my_linked['id']})"
            )
            before_prev = page2.evaluate("window.__msgs.length")
            frame.locator("#am-preview-session").click()
            page2.wait_for_function(
                f"window.__msgs.slice({before_prev}).some(m => m && m.type === 'am:preview' && m.principalId === {my_linked['id']})"
            )
            # Closing profile after Preview always emits am:profile null.
            before_close = page2.evaluate("window.__msgs.length")
            child.evaluate("closePanel()")
            page2.wait_for_function(
                f"window.__msgs.slice({before_close}).some(m => m && m.type === 'am:profile' && m.principalId === null)"
            )
            child.evaluate(f"openProfile({my_linked['id']})")
            pw.expect(frame.locator("#am-open-session")).to_be_visible()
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

            # am:open-dm ignores unlinked IDs, and opens the conversation with a linked agent, starting it if needed.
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
            pw.expect(frame.locator("#ch-title")).to_contain_text("my-linked")
            pw.expect(frame.locator("#composer")).to_be_visible()
            assert len(dm_posts) == 1

            # The host only NAMES its agents. Someone else's agent, even when the host lists it, gets no conversation.
            page2.evaluate(
                """([target, pid]) => {
                  document.getElementById("f").contentWindow.postMessage({ type: "am:open-dm", principalId: pid }, target);
                }""",
                [env.url, other_agent["id"]],
            )
            pw.expect(frame.locator("#panel-scroll")).to_contain_text("other-agent")
            assert len(dm_posts) == 1

            # A conversation the person hid stays hidden: the host cannot bring it back.
            hidden_id = child.evaluate(f"state.channels.find((c) => c.kind === 'dm' && dmPeer(c) && dmPeer(c).id === {my_linked['id']}).id")
            child.evaluate(f"closePanel(); hideDm(state.channels.find((c) => c.id === {hidden_id}))")
            child.wait_for_function(f"isDmHidden(state.channels.find((c) => c.id === {hidden_id}))")
            page2.evaluate(
                """([target, pid]) => {
                  document.getElementById("f").contentWindow.postMessage({ type: "am:open-dm", principalId: pid }, target);
                }""",
                [env.url, my_linked["id"]],
            )
            pw.expect(frame.locator("#panel-scroll")).to_contain_text("my-linked")
            assert child.evaluate(f"isDmHidden(state.channels.find((c) => c.id === {hidden_id})) && state.current !== {hidden_id}")
            assert len(dm_posts) == 1

            # Hiding #app (e.g. sign-out / 401 login screen) reports am:switch-visible=false.
            child.evaluate("showLogin('signed out')")
            page2.wait_for_function("window.__msgs.some(m => m && m.type === 'am:switch-visible' && m.visible === false)")

            browser.close()
    finally:
        host_srv.shutdown()
        host_srv.server_close()


def test_am_host_agent_invite_consent(env):
    _, token_owner, owner = env.human("owner")
    _, token_viewer, _ = env.human("viewer", role="viewer")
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
            try:
                # 1. Member/admin: am:request-agent-invite opens consent dialog; NEVER auto-mints before click.
                ctx = browser.new_context(viewport={"width": 1200, "height": 720})
                page = ctx.new_page()
                page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
                # Seed token on board origin first
                seed = ctx.new_page()
                seed.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
                seed.add_init_script(f"localStorage.setItem('msgboard:token', {json.dumps(token_owner)});")
                seed.goto(env.url + "/#general")
                pw.expect(seed.locator("#app")).to_be_visible()
                seed.close()

                invite_posts = []
                page.on("request", lambda r: invite_posts.append(r.url) if r.method == "POST" and r.url.endswith("/v1/invites") else None)
                page.goto(am_origin + "/")
                page.wait_for_function("window.__msgs.some(m => m && m.type === 'msgboard:hello')")
                frame = page.frame_locator("#f")
                pw.expect(frame.locator("#app")).to_be_visible()

                page.evaluate(
                    """(target) => {
                      document.getElementById("f").contentWindow.postMessage({ type: "am:host", agents: [], label: "Launcher", agentsModal: true }, target);
                    }""",
                    env.url,
                )
                page.wait_for_function(
                    "window.__msgs.some(m => m && m.type === 'am:switch-visible' && m.visible === true && m.canAuthorizeInvite === true)"
                )

                # Request invite -> dialog opens showing exact origin, ZERO POST /v1/invites yet.
                page.evaluate(
                    """(target) => {
                      document.getElementById("f").contentWindow.postMessage({ type: "am:request-agent-invite", nonce: "n-cancel" }, target);
                    }""",
                    env.url,
                )
                pw.expect(frame.locator("#am-invite-dialog")).to_be_visible()
                body_text = frame.locator("#am-invite-body").inner_text()
                assert am_origin in body_text
                assert "@owner" in body_text
                assert invite_posts == []

                # Cancel denies with reason=cancelled and still zero invites created.
                frame.locator("#am-invite-cancel").click()
                page.wait_for_function(
                    "window.__msgs.some(m => m && m.type === 'am:agent-invite-denied' && m.reason === 'cancelled' && m.nonce === 'n-cancel')"
                )
                assert invite_posts == []

                # Request again and click Allow -> mints reusable member agent invite and returns code + nonce.
                page.evaluate(
                    """(target) => {
                      document.getElementById("f").contentWindow.postMessage({ type: "am:request-agent-invite", nonce: "n-allow" }, target);
                    }""",
                    env.url,
                )
                pw.expect(frame.locator("#am-invite-dialog")).to_be_visible()
                frame.locator("#am-invite-allow").click()
                page.wait_for_function(
                    "window.__msgs.some(m => m && m.type === 'am:agent-invite' && m.nonce === 'n-allow' && typeof m.code === 'string' && m.code.length > 0)"
                )
                assert len(invite_posts) == 1
                code = page.evaluate("window.__msgs.find(m => m && m.type === 'am:agent-invite' && m.nonce === 'n-allow').code")
                # Verify invite via lookup endpoint: member-only reusable agent invite.
                import httpx
                info = httpx.get(f"{env.url}/v1/join/{code}").json()
                assert info["kind"] == "agent"
                assert info["identity_type"] == "agent"
                assert info["role"] == "member"
                assert info["status"] == "active"
                ctx.close()

                # 2. Viewer (cannot invite member agents): canAuthorizeInvite=false and request returns not-allowed.
                ctx_v = browser.new_context(viewport={"width": 1200, "height": 720})
                seed_v = ctx_v.new_page()
                seed_v.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
                seed_v.add_init_script(f"localStorage.setItem('msgboard:token', {json.dumps(token_viewer)});")
                seed_v.goto(env.url + "/#general")
                pw.expect(seed_v.locator("#app")).to_be_visible()
                seed_v.close()

                page_v = ctx_v.new_page()
                page_v.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
                page_v.goto(am_origin + "/")
                page_v.wait_for_function("window.__msgs.some(m => m && m.type === 'msgboard:hello')")
                page_v.evaluate(
                    """(target) => {
                      document.getElementById("f").contentWindow.postMessage({ type: "am:host", agents: [], label: "Launcher", agentsModal: true }, target);
                    }""",
                    env.url,
                )
                page_v.wait_for_function(
                    "window.__msgs.some(m => m && m.type === 'am:switch-visible' && m.visible === true && m.canAuthorizeInvite === false)"
                )
                page_v.evaluate(
                    """(target) => {
                      document.getElementById("f").contentWindow.postMessage({ type: "am:request-agent-invite", nonce: "n-viewer" }, target);
                    }""",
                    env.url,
                )
                page_v.wait_for_function(
                    "window.__msgs.some(m => m && m.type === 'am:agent-invite-denied' && m.reason === 'not-allowed' && m.nonce === 'n-viewer')"
                )
                ctx_v.close()
            finally:
                browser.close()
    finally:
        host_srv.shutdown()
        host_srv.server_close()

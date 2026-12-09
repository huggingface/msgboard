"""Board tabs: other boards as tabs, each in its own frame, with hiding, unread counts and host notifications."""

import json
import os

import pytest

pw = pytest.importorskip("playwright.sync_api")

# Records the notifications the top page shows, keeping each object so a test can click it.
# Framed pages keep the real Notification, which browsers block there.
NOTIFY_STUB = """
if (window.top === window) {
  window.__notes = [];
  window.Notification = class {
    constructor(title, opts) { this.title = title; this.body = opts && opts.body; window.__notes.push(this); }
    static get permission() { return "granted"; }
    static requestPermission() { return Promise.resolve("granted"); }
    close() {}
  };
  localStorage.setItem("msgboard:notify", "on");
}
"""

# An older board: it knows nothing about tabs, has no /embed and never answers. Its page records being loaded.
OLD_BOARD = "<!doctype html><title>old</title><p>old board</p><script>fetch('/loaded', { method: 'POST' })</script>"
# The same board while it still ran a version with tabs: it answers the host.
NEW_BOARD = ("<!doctype html><title>new</title><p>new board</p><script>"
             "const hi = () => parent.postMessage({ type: 'msgboard:hello', version: 1 }, '*'); hi();"
             "addEventListener('message', (e) => { if (e.data && e.data.type === 'msgboard:ping') hi(); });</script>")


def serve_board(page, origin, embed_pages):
    """Serves a fake board: GET /embed answers with the next of `embed_pages` (None = 404, as an older board does)."""
    loads = []

    def handle(route):
        r = route.request
        if r.method == "POST":
            loads.append(r.url); return route.fulfill(status=204)
        if "/embed" in r.url:
            body = embed_pages.pop(0) if embed_pages else None
            return route.fulfill(status=404, body="Not Found") if body is None else route.fulfill(status=200, content_type="text/html", body=body)
        return route.fulfill(status=200, content_type="text/html", body=OLD_BOARD)
    page.route(origin + "/**", handle)
    return loads


def launch(p, token, viewport=None, tokens=None):
    """`tokens` maps an origin to its own sign-in: separate boards never share a token."""
    browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
    context = browser.new_context(viewport=viewport or {"width": 1200, "height": 700})
    context.add_init_script(f"const t = ({json.dumps(tokens or {})})[location.origin] || {json.dumps(token)};"
                            "if (!localStorage.getItem('msgboard:token')) localStorage.setItem('msgboard:token', t)")
    context.add_init_script(NOTIFY_STUB)
    page = context.new_page()
    page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
    return browser, page


def test_board_list_preference_is_validated(env):
    _, token, person = env.human("person-a")
    agent, _, _ = env.agent("summarizer", owner=person)
    http = env.http(token)
    good = [{"url": "https://other.example.org", "label": " Team "}, {"url": "http://localhost:7860", "label": "Local"}]
    r = http.put("/me/prefs", json={"boards": good, "summary_agent_id": agent["id"], "summary_prompt": "Keep decisions"})
    assert r.status_code == 200, r.text
    assert r.json()["boards"] == [{"url": "https://other.example.org", "label": "Team"}, {"url": "http://localhost:7860", "label": "Local"}]
    for bad in ["http://other.example.org", "http://localhost.example.org", "javascript:alert(1)", "https://user@other.example.org",
                "ftp://other.example.org", "https://", "https://" + "a" * 300 + ".org"]:
        r = http.put("/me/prefs", json={"boards": [{"url": bad, "label": "X"}]})
        assert r.status_code == 400, bad
    for bad in [[{"url": "https://a.example.org", "label": ""}], [{"url": "https://a.example.org", "label": "x" * 41}],
                [{"url": "https://a.example.org", "label": "X", "extra": 1}], [{"url": f"https://b{i}.example.org", "label": "X"} for i in range(13)],
                "https://a.example.org"]:
        assert http.put("/me/prefs", json={"boards": bad}).status_code == 400, bad
    r = http.put("/me/prefs", json={"boards": None})
    assert r.status_code == 200 and "boards" not in r.json()
    assert r.json()["summary_agent_id"] == agent["id"] and r.json()["summary_prompt"] == "Keep decisions"


def test_board_tabs_frames_hiding_and_notifications(env):
    _, token, a = env.human("person-a")
    _, token_c, _ = env.human("person-c")
    _, token_d, d = env.human("person-d")   # who you are on the other board
    _, _, b = env.human("person-b")
    ch = a.create_channel("general")
    a.add_member(ch["id"], b.me()["id"])
    a.post(ch["id"], "Morning! The release notes are in the doc.")
    dm = b.open_dm(d.me()["id"])
    http = env.http(token)
    other = env.url.replace("127.0.0.1", "localhost")   # the same server under another origin stands in for another board
    http.put("/me/prefs", json={"boards": [{"url": other, "label": "Team"}]})
    with pw.sync_playwright() as p:
        browser, page = launch(p, token, tokens={other: token_d})
        frame_reads = []
        page.on("request", lambda r: frame_reads.append(r.url) if r.method == "POST" and r.url.endswith("/read")
                and r.frame != page.main_frame else None)
        page.goto(env.url + "/#general")
        pw.expect(page.locator("#messages .msg")).to_have_count(1)
        tabs = page.locator("#board-tabs")
        team = tabs.locator(f'[data-board="{other}"]')
        pw.expect(tabs.locator("button.on")).to_contain_text("msgboard")
        pw.expect(team).to_contain_text("Team")
        frame_el = page.locator("#board-frames iframe")
        frame = page.frame_locator("#board-frames iframe")

        # the other board loads hidden from /embed, is told it is not on screen, and never marks anything read
        pw.expect(frame_el).to_have_count(1)
        assert frame_el.evaluate("f => f.hidden")
        assert "/embed?embed=" in frame_el.get_attribute("src")
        pw.expect(frame.locator("aside .brand b")).to_have_text("msgboard")
        page.wait_for_function("o => boardHello.has(o)", arg=other)
        assert frame.locator("#notify-on").evaluate("e => e.disabled")   # framed boards explain where notifications come from
        page.wait_for_timeout(2000)   # past the answer timeout: it stays loaded
        pw.expect(frame_el).to_have_count(1)
        frame_reads.clear()
        # a DM raises the frame's count: its tab shows it, and the host notifies from the count alone
        b.post(dm["id"], "Can you look at the draft?")
        pw.expect(team.locator(".count")).to_have_text("1", timeout=15000)
        page.wait_for_function("window.__notes.some(n => n.title === 'Team')", timeout=10000)
        assert page.evaluate("window.__notes.filter(n => n.title === 'Team').map(n => n.body)") == ["1 new message for you"]
        page.wait_for_timeout(500)
        assert frame_reads == []

        # the frame keeps knowing it is a tab after signing out and in again (the reload drops ?embed=)
        team.click()
        pw.expect(page.locator("#app")).to_be_hidden()
        child = next(f for f in page.frames if f.url.startswith(other))
        with page.expect_event("framenavigated", lambda f: f.url.startswith(other)):
            child.evaluate("signOut()")
        child = next(f for f in page.frames if f.url.startswith(other))
        child.locator("#token-input").fill(token_c)
        child.locator("#token-form button[type=submit]").click()
        child.locator("#messages").wait_for(state="attached")
        assert "embed=" not in child.url
        assert child.evaluate("EMBED_PARENT") == env.url
        assert child.evaluate("boardURL('msg/1')") == other + "/#msg/1"   # links shared from a tab point at the board, not /embed
        tabs.locator('[data-board=""]').click()
        pw.expect(page.locator("#app")).to_be_visible()
        page.wait_for_timeout(500)
        frame_reads.clear()
        c_dm = b.open_dm(env.client(token_c).me()["id"])
        b.post(c_dm["id"], "Hidden while you read the host")
        page.wait_for_timeout(2500)
        assert frame_reads == [], "a hidden board must not mark anything read after signing in again"

        # a tab pressed while a refresh lands still switches; keyboard focus stays on its button
        held = []
        page.route(env.url + "/v1/channels", lambda route: held.append(route) if not held else route.continue_())
        with page.expect_request(lambda r: r.method == "GET" and r.url == env.url + "/v1/channels", timeout=15000):
            pass
        box = team.bounding_box()
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.mouse.down()
        before = team.element_handle()
        held[0].fulfill(response=held[0].fetch())
        page.wait_for_timeout(300)
        page.evaluate("renderBoardTabs()")
        assert team.element_handle().evaluate("(el, old) => el === old", before)
        page.mouse.up()
        pw.expect(page.locator("#app")).to_be_hidden()
        page.unroute(env.url + "/v1/channels")
        team.focus()
        page.evaluate("renderBoardTabs()")
        assert page.evaluate("document.activeElement.dataset.board") == other

        # the host's own notifications: a mention in its hidden channel is news, and clicking it brings the host back
        page.evaluate("window.__notes.length = 0")
        b.post(ch["id"], "@person-a the host channel needs you")
        page.wait_for_function("window.__notes.some(n => n.title.includes('#general'))", timeout=15000)
        page.evaluate("window.__notes.find(n => n.title.includes('#general')).onclick()")
        pw.expect(page.locator("#app")).to_be_visible()
        pw.expect(tabs.locator("button.on")).to_contain_text("msgboard")

        # hiding the tabs: the bar goes, and the key sits with the sidebar buttons of the board on screen
        team.click()
        pw.expect(page.locator("#app")).to_be_hidden()
        tabs.locator("[data-tabs-hide]").click()
        pw.expect(tabs).to_be_hidden()
        pw.expect(frame.locator("aside .tabs-reveal")).to_be_visible()
        page.evaluate("window.postMessage({ type: 'msgboard:show-tabs' }, '*')")   # not from the frame: ignored
        page.wait_for_timeout(300)
        pw.expect(tabs).to_be_hidden()
        frame.locator("aside .tabs-reveal").click()
        pw.expect(tabs).to_be_visible()
        pw.expect(frame.locator("aside .tabs-reveal")).to_be_hidden()

        # back on this board, hidden tabs are remembered across a reload
        tabs.locator('[data-board=""]').click()
        tabs.locator("[data-tabs-hide]").click()
        pw.expect(page.locator("aside .tabs-reveal")).to_be_visible()
        # The hidden-tabs key, analytics and settings icons stay grouped tightly on the right with uniform gaps.
        brand = page.locator("aside .brand").bounding_box()
        reveal_box = page.locator("aside .tabs-reveal").bounding_box()
        analytics_box = page.locator("#analytics-open").bounding_box()
        settings_box = page.locator("#settings-open").bounding_box()
        assert reveal_box["x"] > brand["x"] + brand["width"] / 2
        if analytics_box:
            assert 0 <= analytics_box["x"] - (reveal_box["x"] + reveal_box["width"]) <= 6
            assert 0 <= settings_box["x"] - (analytics_box["x"] + analytics_box["width"]) <= 6
        else:
            assert 0 <= settings_box["x"] - (reveal_box["x"] + reveal_box["width"]) <= 6
        assert (brand["x"] + brand["width"]) - (settings_box["x"] + settings_box["width"]) <= 20
        page.reload()
        pw.expect(page.locator("#messages .msg")).to_have_count(2)
        pw.expect(tabs).to_be_hidden()
        page.locator("aside .tabs-reveal").click()
        pw.expect(tabs).to_be_visible()

        # removing the board in settings takes its tab and its frame away
        pw.expect(frame_el).to_have_count(1)
        page.locator("#settings-open").click()
        page.locator('[data-board-remove="0"]').click()
        pw.expect(tabs).to_be_hidden()
        pw.expect(frame_el).to_have_count(0)
        browser.close()


def test_an_older_board_only_runs_while_on_screen(env):
    _, token, a = env.human("person-a")
    a.create_channel("general")
    old = "https://old-board.example.org"
    env.http(token).put("/me/prefs", json={"boards": [{"url": old, "label": "Old"}]})
    with pw.sync_playwright() as p:
        browser, page = launch(p, token)
        loads = serve_board(page, old, [])
        page.add_init_script("if (window.top === window) localStorage.setItem('msgboard:tabs-hidden', '1')")
        page.goto(env.url + "/#general")
        page.locator("aside .tabs-reveal").click()
        tabs = page.locator("#board-tabs")
        pw.expect(tabs).to_be_visible()
        # its /embed is a 404: nothing of it runs hidden, and the empty frame goes once it doesn't answer
        page.wait_for_function("o => olderBoards.has(o)", arg=old, timeout=8000)
        pw.expect(page.locator("#board-frames iframe")).to_have_count(0)
        assert loads == []
        # opened, it loads at its own address, on screen
        tabs.locator(f'[data-board="{old}"]').click()
        pw.expect(page.frame_locator("#board-frames iframe").locator("p")).to_have_text("old board")
        assert len(loads) == 1 and "/embed" not in page.locator("#board-frames iframe").get_attribute("src")
        tabs.locator("[data-tabs-hide]").click()
        page.wait_for_timeout(300)
        pw.expect(tabs).to_be_visible()   # it has no key to bring the tabs back, so the bar stays
        page.wait_for_timeout(2000)   # long after its answer timeout: leaving is what unloads it
        pw.expect(page.locator("#board-frames iframe")).to_have_count(1)
        tabs.locator('[data-board=""]').click()
        pw.expect(page.locator("#board-frames iframe")).to_have_count(0)   # unloaded, not left running hidden
        browser.close()


def test_a_board_that_stops_answering_is_checked_per_document(env):
    _, token, a = env.human("person-a")
    a.create_channel("general")
    board = "https://moving-board.example.org"
    env.http(token).put("/me/prefs", json={"boards": [{"url": board, "label": "Moving"}]})
    with pw.sync_playwright() as p:
        browser, page = launch(p, token)
        loads = serve_board(page, board, [NEW_BOARD])   # answers now; an older version is deployed after that
        page.add_init_script("if (window.top === window) localStorage.setItem('msgboard:tabs-hidden', '1')")
        page.goto(env.url + "/#general")
        frame_el = page.locator("#board-frames iframe")
        page.wait_for_function("o => boardHello.has(o)", arg=board, timeout=8000)
        pw.expect(frame_el).to_have_count(1)
        # the hidden frame reloads into the older version: its /embed is a 404, so nothing runs, and an earlier
        # document's hello doesn't count for this one
        child = next(f for f in page.frames if f.url.startswith(board))
        child.evaluate("location.reload()")
        page.wait_for_function("o => olderBoards.has(o) && !boardHello.has(o)", arg=board, timeout=8000)
        pw.expect(frame_el).to_have_count(0)
        assert loads == []
        # opened now, it is the older board on screen, and the tab bar stays up over it
        page.locator("aside .tabs-reveal").click()
        tabs = page.locator("#board-tabs")
        tabs.locator(f'[data-board="{board}"]').click()
        pw.expect(page.frame_locator("#board-frames iframe").locator("p")).to_have_text("old board")
        tabs.locator("[data-tabs-hide]").click()
        page.wait_for_timeout(300)
        pw.expect(tabs).to_be_visible()
        browser.close()


def test_cards_switcher_scrolls_on_phones(env):
    _, token, a = env.human("person-a")
    a.create_channel("general")
    boards = [{"url": f"https://board-{i}.example.org", "label": f"A long board label number {i}"} for i in range(3)]
    env.http(token).put("/me/prefs", json={"boards": boards, "theme": "cards"})
    with pw.sync_playwright() as p:
        browser, page = launch(p, token, viewport={"width": 390, "height": 760})
        for i in range(3):
            serve_board(page, f"https://board-{i}.example.org", [])
        page.goto(env.url + "/#general")
        tabs = page.locator("#board-tabs")
        pw.expect(tabs.locator("[data-board-add]")).to_be_attached()
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        assert tabs.evaluate("t => t.scrollWidth > t.clientWidth")
        tabs.evaluate("t => t.scrollLeft = t.scrollWidth")
        assert tabs.evaluate("t => t.scrollLeft") > 0
        tabs.locator("[data-board-add]").scroll_into_view_if_needed()
        pw.expect(tabs.locator("[data-board-add]")).to_be_in_viewport()
        browser.close()

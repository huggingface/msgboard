"""Board tabs: other boards as tabs, each in its own frame, with hiding, unread counts and host notifications."""

import json
import os

import pytest

pw = pytest.importorskip("playwright.sync_api")

# Records the notifications the top page shows. Framed pages keep the real (blocked) Notification.
NOTIFY_STUB = """
if (window.top === window) {
  window.__notes = [];
  window.Notification = class {
    constructor(title, opts) { window.__notes.push({ title, body: opts && opts.body }); }
    static get permission() { return "granted"; }
    static requestPermission() { return Promise.resolve("granted"); }
    close() {}
  };
  localStorage.setItem("msgboard:notify", "on");
}
"""


def test_board_list_preference_is_validated(env):
    _, token, _ = env.human("person-a")
    http = env.http(token)
    good = [{"url": "https://other.example.org", "label": " Team "}, {"url": "http://localhost:7860", "label": "Local"}]
    r = http.put("/me/prefs", json={"boards": good})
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


def test_board_tabs_frames_hiding_and_notifications(env):
    _, token, a = env.human("person-a")
    _, _, b = env.human("person-b")
    ch = a.create_channel("general")
    a.post(ch["id"], "Morning! The release notes are in the doc.")
    dm = b.open_dm(a.me()["id"])
    http = env.http(token)
    other = env.url.replace("127.0.0.1", "localhost")   # the same server under another origin stands in for another board
    http.put("/me/prefs", json={"boards": [{"url": other, "label": "Team"}]})
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        context = browser.new_context(viewport={"width": 1200, "height": 700})
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        context.add_init_script(NOTIFY_STUB)
        page = context.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        frame_reads = []
        page.on("request", lambda r: frame_reads.append(r.url) if r.method == "POST" and r.url.endswith("/read")
                and r.frame != page.main_frame else None)
        page.goto(env.url + "/#general")
        pw.expect(page.locator("#messages .msg")).to_have_count(1)
        tabs = page.locator("#board-tabs")
        pw.expect(tabs.locator("button.on")).to_contain_text("msgboard")
        pw.expect(tabs.locator(f'[data-board="{other}"]')).to_contain_text("Team")

        # the other board loads in the background, hidden and told it is not on screen: it never marks anything read
        frame_el = page.locator("#board-frames iframe")
        pw.expect(frame_el).to_have_count(1)
        assert frame_el.evaluate("f => f.hidden")
        assert "embed=" in frame_el.get_attribute("src")
        frame = page.frame_locator("#board-frames iframe")
        pw.expect(frame.locator("aside .brand b")).to_have_text("msgboard")
        pw.expect(page.locator("#board-frames")).to_be_hidden()

        # a DM for person-a raises the frame's count: its tab shows it, and the host notifies from the count alone
        b.post(dm["id"], "Can you look at the draft?")
        pw.expect(tabs.locator(f'[data-board="{other}"] .count')).to_have_text("1", timeout=15000)
        page.wait_for_function("window.__notes.some(n => n.title === 'Team')", timeout=10000)
        note = page.evaluate("window.__notes.find(n => n.title === 'Team')")
        assert note["body"] == "1 new message for you"
        assert "draft" not in json.dumps(page.evaluate("window.__notes.filter(n => n.title === 'Team')"))
        page.wait_for_timeout(500)
        assert frame_reads == []

        # opening the tab shows the frame; now it may mark what it shows as read
        tabs.locator(f'[data-board="{other}"]').click()
        pw.expect(page.locator("#app")).to_be_hidden()
        assert not frame_el.evaluate("f => f.hidden")
        pw.expect(frame.locator("#messages")).to_be_visible()
        page.wait_for_timeout(1500)
        assert frame_reads, "the board on screen should mark what it shows as read"

        # framed boards explain where their notifications come from
        assert frame.locator("#notify-on").evaluate("e => e.disabled")

        # hiding the tabs: the bar goes, and the key sits with the sidebar buttons of the board on screen
        tabs.locator("[data-tabs-hide]").click()
        pw.expect(tabs).to_be_hidden()
        pw.expect(frame.locator("aside .tabs-reveal")).to_be_visible()
        # a message that does not come from the frame cannot bring the tabs back
        page.evaluate("window.postMessage({ type: 'msgboard:show-tabs' }, '*')")
        page.wait_for_timeout(300)
        pw.expect(tabs).to_be_hidden()
        frame.locator("aside .tabs-reveal").click()
        pw.expect(tabs).to_be_visible()
        pw.expect(frame.locator("aside .tabs-reveal")).to_be_hidden()

        # back on this board, hidden tabs are remembered across a reload
        tabs.locator('[data-board=""]').click()
        pw.expect(page.locator("#app")).to_be_visible()
        tabs.locator("[data-tabs-hide]").click()
        pw.expect(page.locator("aside .tabs-reveal")).to_be_visible()
        page.reload()
        pw.expect(page.locator("#messages .msg")).to_have_count(1)
        pw.expect(tabs).to_be_hidden()
        page.locator("aside .tabs-reveal").click()
        pw.expect(tabs).to_be_visible()

        # removing the board takes its tab and its frame away
        pw.expect(frame_el).to_have_count(1, timeout=8000)
        page.evaluate("saveBoards([])")
        pw.expect(tabs).to_be_hidden()
        pw.expect(frame_el).to_have_count(0)
        pw.expect(page.locator("aside .tabs-reveal")).to_be_hidden()
        browser.close()

"""Long code blocks: horizontal scrolling, visible scroll affordances, and live layout recomputation."""

import gzip
import json
import os
import re
from pathlib import Path

import pytest
from .conftest import settings_tab

pw = pytest.importorskip("playwright.sync_api")

CDN_DIR = Path(__file__).parent / "fixtures" / "cdn"

LONG_LINE = (
    "python -m training.run_eval --model meta-llama/Llama-3.3-70B-Instruct "
    "--dataset open-llm-leaderboard/mmlu-pro-eval-v2 --batch-size 64 "
    "--max-new-tokens 2048 --tensor-parallel-size 8 --output-dir /mnt/shared/runs/final_results"
)
MEDIUM_LINE = (
    "pytest -q tests/test_codeblock_scroll.py --tb=short "
    "--maxfail=1 --durations=10 --color=yes --quiet"
)


def _serve_cdn(route):
    name = route.request.url.rsplit("/", 1)[-1]
    gz = CDN_DIR / f"{name}.gz"
    if gz.exists():
        ctype = "text/css" if name.endswith(".css") else "application/javascript"
        return route.fulfill(status=200, content_type=ctype, body=gzip.decompress(gz.read_bytes()))
    return route.abort()


def test_codeblock_horizontal_scroll_and_affordances(env):
    _, token, alex = env.human("alex")
    ch = alex.create_channel("code-scroll")
    src = alex.create_channel("code-src")
    _, _, helper = env.agent("helper", owner=alex, channels=[ch["name"], src["name"]])

    ref = helper.post(src["id"], f"```bash\n{LONG_LINE}\n```")
    root = helper.post(ch["id"], f"Long block:\n\n```bash\n{LONG_LINE}\necho done\n```")
    alex.post(ch["id"], f"```bash\n{LONG_LINE}\n```", reply_to=root["id"])
    helper.post(ch["id"], "ok", reply_to=root["id"])
    alex.post(ch["id"], "ok", reply_to=root["id"])

    medium_msg = alex.post(ch["id"], f"```bash\n{MEDIUM_LINE}\n```")
    short_msg = helper.post(ch["id"], "```bash\necho hi\n```")
    unfurl_msg = alex.post(ch["id"], f"Preview:\n{env.url}/#msg/{ref['id']}")
    http = env.http(token)

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"),
            ignore_default_args=["--hide-scrollbars"],
        )
        context = browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="light")
        context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = context.new_page()
        page.route("https://cdnjs.cloudflare.com/**", _serve_cdn)

        page.goto(f"{env.url}/#code-scroll")
        long_pre = page.locator(f'#messages .msg[data-mid="{root["id"]}"] .body pre')
        medium_pre = page.locator(f'#messages .msg[data-mid="{medium_msg["id"]}"] .body pre')
        short_pre = page.locator(f'#messages .msg[data-mid="{short_msg["id"]}"] .body pre')
        pw.expect(long_pre).to_be_visible()
        pw.expect(medium_pre).to_be_visible()
        pw.expect(short_pre).to_be_visible()

        # 1. Initial state at 1440px (no panel): long scrolls with affordances; medium & short fit.
        pw.expect(long_pre).to_have_class(re.compile(r"\bhscroll\b"))
        pw.expect(long_pre).not_to_have_class(re.compile(r"\bhscroll-end\b"))
        pw.expect(medium_pre).not_to_have_class(re.compile(r"\bhscroll\b"))
        pw.expect(short_pre).not_to_have_class(re.compile(r"\bhscroll\b"))

        # Thin always-visible horizontal scrollbar (resets inherited .scroll scrollbar-color: transparent) + right-edge fade.
        long_geom = long_pre.evaluate("""pre => {
            const cs = getComputedStyle(pre);
            const after = getComputedStyle(pre.parentElement, '::after');
            return {
                scrollbarColor: cs.scrollbarColor,
                barH: pre.offsetHeight - pre.clientHeight,
                fadeContent: after.content,
                fadeOpacity: after.opacity,
            };
        }""")
        assert long_geom["scrollbarColor"] == "auto", long_geom
        assert long_geom["barH"] >= 8, long_geom  # 2px border + 6px thin scrollbar
        assert long_geom["fadeContent"] != "none" and long_geom["fadeOpacity"] == "1", long_geom

        short_fade = short_pre.evaluate("pre => getComputedStyle(pre.parentElement, '::after').content")
        assert short_fade == "none"

        # 2. Scrolling to the right edge clears the right-edge fade; scrolling back restores it.
        long_pre.evaluate("pre => { pre.scrollLeft = pre.scrollWidth; }")
        pw.expect(long_pre).to_have_class(re.compile(r"\bhscroll-end\b"))
        page.wait_for_function(
            "el => parseFloat(getComputedStyle(el.parentElement, '::after').opacity) === 0",
            arg=long_pre.element_handle(),
        )
        long_pre.evaluate("pre => { pre.scrollLeft = 0; }")
        pw.expect(long_pre).not_to_have_class(re.compile(r"\bhscroll-end\b"))
        page.wait_for_function(
            "el => parseFloat(getComputedStyle(el.parentElement, '::after').opacity) === 1",
            arg=long_pre.element_handle(),
        )

        # 3. Wrap button removes .hscroll and the fade; unwrapping restores both.
        wrap_btn = page.locator(f'#messages .msg[data-mid="{root["id"]}"] .c-wrap')
        long_pre.hover()
        wrap_btn.click()
        pw.expect(long_pre).to_have_class(re.compile(r"\bwrap\b"))
        pw.expect(long_pre).not_to_have_class(re.compile(r"\bhscroll\b"))
        assert long_pre.evaluate("pre => getComputedStyle(pre.parentElement, '::after').content") == "none"
        wrap_btn.click()
        pw.expect(long_pre).not_to_have_class(re.compile(r"\bwrap\b"))
        pw.expect(long_pre).to_have_class(re.compile(r"\bhscroll\b"))

        # 4. Opening the thread panel, dragging its .resizer, and closing it recomputes markScrollingCode() live.
        page.locator(f'#messages .msg[data-mid="{root["id"]}"] .replies').click()
        pw.expect(page.locator("#panel .msg")).to_have_count(4)
        pw.expect(page.locator("#panel .body pre").first).to_have_class(re.compile(r"\bhscroll\b"))
        pw.expect(medium_pre).to_have_class(re.compile(r"\bhscroll\b"))

        resizer = page.locator("#panel-resize")
        rbox = resizer.bounding_box()
        cx, cy = rbox["x"] + rbox["width"] / 2, rbox["y"] + rbox["height"] / 2
        # Drag panel narrower (to min 300px) -> main widens -> medium block loses .hscroll live.
        page.mouse.move(cx, cy)
        page.mouse.down()
        page.mouse.move(cx + 120, cy, steps=6)
        pw.expect(medium_pre).not_to_have_class(re.compile(r"\bhscroll\b"))
        page.mouse.up()
        pw.expect(medium_pre).not_to_have_class(re.compile(r"\bhscroll\b"))

        # Drag panel wider -> main shrinks -> medium block regains .hscroll live.
        rbox2 = resizer.bounding_box()
        cx2, cy2 = rbox2["x"] + rbox2["width"] / 2, rbox2["y"] + rbox2["height"] / 2
        page.mouse.move(cx2, cy2)
        page.mouse.down()
        page.mouse.move(cx2 - 260, cy2, steps=8)
        pw.expect(medium_pre).to_have_class(re.compile(r"\bhscroll\b"))
        page.mouse.up()
        pw.expect(medium_pre).to_have_class(re.compile(r"\bhscroll\b"))

        # Closing the panel widens main back so the medium block loses .hscroll without a window resize.
        page.locator("#panel-close").click()
        pw.expect(medium_pre).not_to_have_class(re.compile(r"\bhscroll\b"))

        # 5. All themes x line_limit in main feed and narrow thread panel: no pane overflow, pre scrolls.
        def check_all_panes(label):
            res = page.evaluate("""() => {
                const fs = document.querySelector('#scroll'), ps = document.querySelector('#panel-scroll');
                const checkPre = (pre) => {
                    pre.scrollLeft = 60;
                    const moved = pre.scrollLeft;
                    pre.scrollLeft = 0;
                    return {
                        cw: pre.clientWidth, sw: pre.scrollWidth, moved,
                        hscroll: pre.classList.contains('hscroll'),
                        barH: pre.offsetHeight - pre.clientHeight,
                    };
                };
                return {
                    feedOv: fs.scrollWidth - fs.clientWidth,
                    panelOv: ps.scrollWidth - ps.clientWidth,
                    feedLong: checkPre(fs.querySelector('.body pre')),
                    panelLong: checkPre(ps.querySelector('.body pre')),
                };
            }""")
            assert res["feedOv"] <= 0, (label, res)
            assert res["panelOv"] <= 0, (label, res)
            for key in ("feedLong", "panelLong"):
                assert res[key]["sw"] > res[key]["cw"], (label, key, res)
                assert res[key]["moved"] > 0, (label, key, res)
                assert res[key]["hscroll"] is True, (label, key, res)
                assert res[key]["barH"] >= 8, (label, key, res)

        html = page.locator("html")
        for theme in ("", "swiss", "ledger", "terminal", "paper", "grid", "ruled", "cards", "messenger"):
            for ll in ([False] if theme == "" else [False, True]):
                assert http.put("/me/prefs", json={"theme": theme or None, "line_limit": ll}).status_code == 200
                page.reload()
                if theme:
                    pw.expect(html).to_have_attribute("data-theme", theme)
                else:
                    pw.expect(html).not_to_have_attribute("data-theme", re.compile(".+"))
                if theme and ll:
                    pw.expect(html).to_have_attribute("data-line-limit", "")
                else:
                    assert html.get_attribute("data-line-limit") is None
                pw.expect(long_pre).to_be_visible()
                page.locator(f'#messages .msg[data-mid="{root["id"]}"] .replies').click()
                pw.expect(page.locator("#panel .msg")).to_have_count(4)
                check_all_panes(f"{theme or 'default'}:ll={ll}")

        # Messenger keeps short bubbles narrow and .msg.mine code blocks readable.
        short_bubble = page.locator("#panel .msg.mine").last.locator("> .content").bounding_box()
        panel_box = page.locator("#panel-scroll").bounding_box()
        assert short_bubble["width"] < panel_box["width"] * 0.5, (short_bubble, panel_box)
        mine_colors = page.locator("#panel .msg.mine .body pre").first.evaluate(
            "pre => ({ fg: getComputedStyle(pre).color, bg: getComputedStyle(pre).backgroundColor })"
        )
        assert mine_colors["fg"] != mine_colors["bg"], mine_colors

        # Theme switch + data-line-limit toggle via real Settings UI persists prefs and updates scroll state.
        # (Loop ended on messenger with line_limit=True; switching to swiss keeps line_limit=True.)
        page.goto(f"{env.url}/#settings")
        settings_tab(page, "appearance")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator('#theme-picks [data-theme-pick="swiss"]').click()
        page.goto(f"{env.url}/#code-scroll")
        pw.expect(medium_pre).to_have_class(re.compile(r"\bhscroll\b"))

        page.goto(f"{env.url}/#settings")
        settings_tab(page, "appearance")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#line-limit").uncheck()
        page.goto(f"{env.url}/#code-scroll")
        pw.expect(medium_pre).not_to_have_class(re.compile(r"\bhscroll\b"))

        page.goto(f"{env.url}/#settings")
        settings_tab(page, "appearance")
        with page.expect_response(lambda r: r.request.method == "PUT" and r.url.endswith("/me/prefs")):
            page.locator("#line-limit").check()
        page.goto(f"{env.url}/#code-scroll")
        pw.expect(medium_pre).to_have_class(re.compile(r"\bhscroll\b"))

        # Live recomputation via applyTheme() on the retained message DOM (no navigation or feed rehydration).
        retained_pre = medium_pre.element_handle()
        same_node_js = "([el, mid]) => el.isConnected && el === document.querySelector(`#messages .msg[data-mid=\"${mid}\"] .body pre`)"
        page.evaluate("() => applyTheme({ theme: 'swiss', line_limit: false })")
        assert page.evaluate(same_node_js, [retained_pre, medium_msg["id"]])
        pw.expect(medium_pre).not_to_have_class(re.compile(r"\bhscroll\b"))
        page.evaluate("() => applyTheme({ theme: 'swiss', line_limit: true })")
        assert page.evaluate(same_node_js, [retained_pre, medium_msg["id"]])
        pw.expect(medium_pre).to_have_class(re.compile(r"\bhscroll\b"))
        page.evaluate("() => applyTheme({})")
        assert page.evaluate(same_node_js, [retained_pre, medium_msg["id"]])
        pw.expect(medium_pre).not_to_have_class(re.compile(r"\bhscroll\b"))
        # Restore the saved swiss + line_limit=true prefs cleanly.
        page.evaluate("() => applyTheme(state.me.prefs)")
        pw.expect(medium_pre).to_have_class(re.compile(r"\bhscroll\b"))

        # 6. Message preview unfurl: collapsed keeps overflow-x: hidden; expanded scrolls with thin scrollbar.
        unfurl_card = page.locator(f'#messages .msg[data-mid="{unfurl_msg["id"]}"] .msg-unfurl[data-unfurl-state="ok"]')
        pw.expect(unfurl_card).to_be_visible()
        unfurl_pre = unfurl_card.locator(".msg-unfurl-body pre")
        pw.expect(unfurl_pre).to_have_css("overflow-x", "hidden")
        pw.expect(unfurl_pre).to_have_attribute("tabindex", "-1")
        unfurl_card.locator(".msg-unfurl-more").click()
        pw.expect(unfurl_pre).to_have_css("overflow-x", "auto")
        assert unfurl_pre.get_attribute("tabindex") is None
        unfurl_geom = unfurl_pre.evaluate("""pre => {
            pre.scrollLeft = 60;
            const moved = pre.scrollLeft;
            return {
                moved,
                scrollbarColor: getComputedStyle(pre).scrollbarColor,
                barH: pre.offsetHeight - pre.clientHeight,
            };
        }""")
        assert unfurl_geom["moved"] > 0, unfurl_geom
        assert unfurl_geom["scrollbarColor"] == "auto", unfurl_geom
        assert unfurl_geom["barH"] >= 8, unfurl_geom

        context.close()
        browser.close()

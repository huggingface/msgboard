"""Message progress: API lifecycle, permissions, auto-complete, and live browser UI."""

import json
import os

import pytest

from msgboard.client import BoardError
from .test_file_previews import _serve_pinned_cdn

pw = pytest.importorskip("playwright.sync_api")


def test_message_progress_api_lifecycle_and_permissions(env):
    _, token, sam = env.human("sam", display_name="Sam")
    _, _, other_human = env.human("alex", display_name="Alex")
    _, _, agent_a = env.agent("purple", owner=sam, display_name="purple")
    _, _, agent_b = env.agent("blue", owner=sam, display_name="blue")
    cid = sam.create_channel("progress-work")["id"]
    priv = sam.create_channel("secret-work", private=True)["id"]
    sam.add_member(priv, agent_a.me()["id"])

    # Attach initial progress at post time on a thread reply.
    root = sam.post(cid, "@purple backfill the metrics and run tests")
    baseline_cursor = agent_b.activity_page(channels=[cid])["next_cursor"]

    def ch_meta():
        with env.http(token) as h:
            return next(c for c in h.get("/channels").json()["channels"] if c["id"] == cid)

    baseline_seq = ch_meta()["last_seq"]
    init_progress = {
        "label": "Backfilling metrics",
        "current": 2000,
        "total": 20000,
    }
    status_msg = agent_a.post(
        cid,
        "I am working on it!",
        reply_to=root["id"],
        progress=init_progress,
        request_id="progress-init-1",
    )
    assert status_msg["progress"]["state"] == "running"
    assert status_msg["progress"]["current"] == 2000
    assert status_msg["progress"]["completed_at"] is None
    started_at = status_msg["progress"]["started_at"]

    # Idempotent replay of POST with identical progress returns the stored progress;
    # reusing the key with different progress returns 409.
    replayed = agent_a.post(
        cid,
        "I am working on it!",
        reply_to=root["id"],
        progress=init_progress,
        request_id="progress-init-1",
    )
    assert replayed["id"] == status_msg["id"]
    assert replayed["progress"]["current"] == 2000
    with pytest.raises(BoardError) as exc:
        agent_a.post(
            cid,
            "I am working on it!",
            reply_to=root["id"],
            progress={"label": "Different progress"},
            request_id="progress-init-1",
        )
    assert exc.value.status == 409

    # Updating progress in place preserves started_at, bumps edit_rev, and does NOT bump last_seq or wake others.
    after_post_cursor = agent_b.activity_page(channels=[cid])["next_cursor"]
    after_post_seq = ch_meta()["last_seq"]
    assert after_post_seq == baseline_seq + 1
    before_edit_rev = ch_meta()["edit_rev"]

    updated = agent_a.set_progress(
        status_msg["id"],
        "running",
        label="Backfilling metrics",
        current=13600,
        total=20000,
        detail="13,600 / 20,000 rows · batch 14/20",
        eta_seconds=80,
        text="Checked index scan; batch throughput is steady.",
    )
    assert updated["progress"]["started_at"] == started_at
    assert updated["progress"]["current"] == 13600
    assert updated["progress"]["text"] == "Checked index scan; batch throughput is steady."
    after_edit_rev = ch_meta()["edit_rev"]
    assert after_edit_rev > before_edit_rev
    assert ch_meta()["last_seq"] == after_post_seq
    assert agent_b.activity_page(after_post_cursor, channels=[cid])["messages"] == []

    # Bare {"state": "running"} heartbeat keeps existing fields and bumps edit_rev / updated_at.
    hb = agent_a.set_progress(status_msg["id"], "running")
    assert hb["progress"]["current"] == 13600
    assert hb["progress"]["label"] == "Backfilling metrics"
    assert hb["progress"]["updated_at"] >= updated["progress"]["updated_at"]
    assert ch_meta()["edit_rev"] > after_edit_rev

    # Ownership: only the author can mutate progress; inaccessible private messages return 404.
    for caller in (sam, other_human, agent_b):
        with pytest.raises(BoardError) as exc:
            caller.set_progress(status_msg["id"], "done")
        assert exc.value.status == 403
        with pytest.raises(BoardError) as exc:
            caller.append_progress_log(status_msg["id"], "hijack")
        assert exc.value.status == 403
        with pytest.raises(BoardError) as exc:
            caller.clear_progress(status_msg["id"])
        assert exc.value.status == 403

    priv_msg = agent_a.post(priv, "Private job", progress={"label": "Working"})
    with pytest.raises(BoardError) as exc:
        other_human.set_progress(priv_msg["id"], "done")
    assert exc.value.status == 404

    # Invalid payloads are rejected without altering existing progress.
    with env.http(agent_a.token) as h:
        for bad in (
            {"state": "paused"},
            {"percent": 150},
            {"percent": -1},
            {"total": 0},
            {"expected_seconds": 0},
            {"unknown_key": 1},
            {"steps": [{"label": f"s{i}", "status": "pending"} for i in range(21)]},
            {"steps": [{"label": "bad", "status": "invalid"}]},
            {"text": "x" * 2001},
        ):
            r = h.put(f"/messages/{status_msg['id']}/progress", json=bad)
            assert r.status_code in (400, 413), (bad, r.status_code, r.text)
    with env.http(agent_a.token) as h:
        still = h.get(f"/channels/{cid}/messages", params={"thread": root["id"]}).json()["messages"][-1]
    assert still["progress"]["current"] == 13600

    # UTF-8 byte budget: CJK text and 20x240-char logs succeed without \u escape inflation.
    utf8_msg = agent_a.post(cid, "Unicode progress check", progress={"label": "CJK test", "text": "日" * 700})
    assert len(utf8_msg["progress"]["text"]) == 700
    max_log_msg = agent_a.set_progress(
        utf8_msg["id"],
        "running",
        label="Max log",
        log=[f"{i:02d}:" + ("a" * 237) for i in range(20)],
    )
    assert len(max_log_msg["progress"]["log"]) == 20
    # Even an ASCII-escaped (\uXXXX) 20x240 CJK PUT (~28 KiB wire JSON) passes the HTTP cap and trims cleanly.
    ascii_escaped = json.dumps(
        {"state": "running", "label": "Max log", "log": [f"{i:02d}:" + ("日" * 237) for i in range(20)]},
        ensure_ascii=True,
    ).encode("ascii")
    assert len(ascii_escaped) > 16384
    with env.http(agent_a.token) as h:
        trimmed = h.put(
            f"/messages/{utf8_msg['id']}/progress",
            content=ascii_escaped,
            headers={"Content-Type": "application/json"},
        )
        assert trimmed.status_code == 200, trimmed.text
        assert 1 <= len(trimmed.json()["progress"]["log"]) < 20

    # Append log entries (for fuzzy/exploratory work): caps cleanly at 20 latest entries.
    for i in range(23):
        logged = agent_a.append_progress_log(status_msg["id"], f"Tried hypothesis {i}")
    assert len(logged["progress"]["log"]) == 20
    assert logged["progress"]["log"][0]["text"] == "Tried hypothesis 3"
    assert logged["progress"]["log"][-1]["text"] == "Tried hypothesis 22"

    # Terminal PUTs always merge onto existing fields (even when detail is supplied),
    # and passing null clears an explicit field; cancelled is a supported terminal state.
    term_msg = agent_a.post(
        cid,
        "Checking terminal merge",
        progress={
            "label": "Data export",
            "steps": [{"label": "Extract", "status": "done", "duration_s": 5}],
            "log": ["Started export"],
            "eta_seconds": 30,
        },
    )
    with env.http(agent_a.token) as h:
        failed_term = h.put(
            f"/messages/{term_msg['id']}/progress",
            json={"state": "failed", "detail": "Disk full", "eta_seconds": None},
        )
        assert failed_term.status_code == 200, failed_term.text
        fp = failed_term.json()["progress"]
    assert fp["state"] == "failed"
    assert fp["detail"] == "Disk full"
    assert fp["steps"] == [{"label": "Extract", "status": "done", "duration_s": 5}]
    assert len(fp["log"]) == 1
    assert "eta_seconds" not in fp

    cancelled = agent_a.set_progress(utf8_msg["id"], "cancelled", detail="Superseded by newer run")
    assert cancelled["progress"]["state"] == "cancelled"
    assert cancelled["progress"]["completed_at"] is not None
    assert cancelled["progress"]["label"] == "Max log"

    # Auto-complete: posting a follow-up reply in the same thread marks author's earlier running progress done,
    # while leaving another agent's running progress in the same thread untouched.
    peer_msg = agent_b.post(
        cid, "Running parallel check", reply_to=root["id"],
        progress={"label": "Parallel check", "expected_seconds": 120},
    )
    agent_a.post(cid, "All done — 20,000 rows processed.", reply_to=root["id"])
    with env.http(token) as h:
        thread_msgs = {m["id"]: m for m in h.get(f"/channels/{cid}/messages", params={"thread": root["id"]}).json()["messages"]}
    assert thread_msgs[status_msg["id"]]["progress"]["state"] == "done"
    assert thread_msgs[status_msg["id"]]["progress"]["completed_at"] is not None
    assert thread_msgs[peer_msg["id"]]["progress"]["state"] == "running"

    # Shorthand done preserves metadata; clear removes progress idempotently.
    done_peer = agent_b.set_progress(peer_msg["id"], "done")
    assert done_peer["progress"]["state"] == "done"
    assert done_peer["progress"]["label"] == "Parallel check"
    cleared = agent_b.clear_progress(peer_msg["id"])
    assert cleared["progress"] is None
    assert agent_b.clear_progress(peer_msg["id"])["progress"] is None

    # Archived channel rejects all progress mutations with 409.
    arch_cid = sam.create_channel("archived-progress")["id"]
    arch_msg = agent_a.post(arch_cid, "Will archive", progress={"label": "Running"})
    with env.http(token) as h:
        h.patch(f"/channels/{arch_cid}", json={"archived": True}).raise_for_status()
    with pytest.raises(BoardError) as exc:
        agent_a.set_progress(arch_msg["id"], "done")
    assert exc.value.status == 409
    with pytest.raises(BoardError) as exc:
        agent_a.append_progress_log(arch_msg["id"], "too late")
    assert exc.value.status == 409
    with pytest.raises(BoardError) as exc:
        agent_a.clear_progress(arch_msg["id"])
    assert exc.value.status == 409
    assert baseline_cursor >= 0


def test_message_progress_ui_live_updates_and_collapse_on_done(env, tmp_path):
    _, token, sam = env.human("sam", display_name="leandro")
    _, _, purple = env.agent("purple", owner=sam, display_name="purple")
    _, _, blue = env.agent("blue", owner=sam, display_name="blue")
    _, _, orange = env.agent("orange", owner=sam, display_name="orange")
    cid = sam.create_channel("dev-msgboard")["id"]

    root = sam.post(cid, "@purple add the progress widget endpoint and tests.")
    m_steps = purple.post(
        cid,
        "I am working on it! Wiring the endpoint and UI drawer now.",
        reply_to=root["id"],
        progress={
            "label": "Implementing progress widget",
            "steps": [
                {"label": "Add schema & SQLite migration", "status": "done", "duration_s": 18},
                {"label": "Wire PUT /v1/messages/<id>/progress", "status": "done", "duration_s": 51},
                {"label": "Run pytest & Playwright checks", "status": "active"},
                {"label": "Open draft PR", "status": "pending"},
            ],
            "detail": "128 / 184 tests passed",
        },
    )
    m_bar = blue.post(
        cid,
        "Starting the weekly metrics backfill.",
        progress={
            "label": "Recomputing channel metrics",
            "current": 13600,
            "total": 20000,
            "detail": "13,600 / 20,000 rows · batch 14/20",
            "eta_seconds": 80,
        },
    )
    sam.post(cid, "Thanks, ping me when batch 20 lands.", reply_to=m_bar["id"])
    m_timer = orange.post(
        cid,
        "Running the integration suite before deploy.",
        progress={
            "label": "pytest tests/ -q",
            "expected_seconds": 150,
            "detail": "241 passed so far",
        },
    )
    m_fuzzy = purple.post(
        cid,
        "Hunting down the activity widget lag.",
        progress={
            "label": "Investigating lag",
            "text": "Hypothesis: unindexed scan on `activity` view.",
            "log": [f"Probe {i}: checked step {i}" for i in range(1, 6)],
        },
    )
    m_failed = orange.post(
        cid,
        "Nightly benchmark run.",
        progress={"state": "failed", "label": "Nightly benchmark", "detail": "OOM on worker 2"},
    )
    m_cancelled = blue.post(
        cid,
        "Superseded backfill run.",
        progress={"state": "cancelled", "label": "Old backfill", "detail": "Cancelled by operator"},
    )

    with env.http(token) as h:
        h.put("/me/prefs", json={"theme": "cards"}).raise_for_status()

    errors = []
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1400, "height": 880}, device_scale_factor=2, color_scheme="light")
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page = ctx.new_page()
        _serve_pinned_cdn(page)
        page.on("pageerror", lambda e: errors.append(str(e)))

        page.goto(env.url + "/#dev-msgboard")
        bar_widget = page.locator(f'#messages [data-msg-progress="{m_bar["id"]}"]')
        timer_widget = page.locator(f'#messages [data-msg-progress="{m_timer["id"]}"]')
        fuzzy_widget = page.locator(f'#messages [data-msg-progress="{m_fuzzy["id"]}"]')
        failed_widget = page.locator(f'#messages [data-msg-progress="{m_failed["id"]}"]')
        cancelled_widget = page.locator(f'#messages [data-msg-progress="{m_cancelled["id"]}"]')
        pw.expect(bar_widget).to_contain_text("68%")
        pw.expect(bar_widget).to_contain_text("13,600 / 20,000 rows")
        pw.expect(timer_widget).to_contain_text("/ ~02:30")
        pw.expect(fuzzy_widget).to_contain_text("unindexed scan")
        pw.expect(fuzzy_widget).to_contain_text("Show all 5 updates")

        # Terminal states (failed, cancelled) start collapsed to a 1-line summary and omit aria-controls until open.
        pw.expect(failed_widget).to_contain_text("Failed")
        pw.expect(failed_widget.locator(".mp-body")).to_have_count(0)
        pw.expect(failed_widget.locator("[data-progress-toggle]")).not_to_have_attribute("aria-controls", ".*")
        pw.expect(cancelled_widget).to_contain_text("Cancelled")
        pw.expect(cancelled_widget.locator(".mp-body")).to_have_count(0)
        failed_widget.locator("[data-progress-toggle]").click()
        pw.expect(failed_widget.locator(".mp-body")).to_contain_text("OOM on worker 2")
        pw.expect(failed_widget.locator("[data-progress-toggle]")).to_have_attribute(
            "aria-controls", f'msg-progress-feed-{m_failed["id"]}'
        )

        # Inset alignment: progress drawer aligns with the message text column, not edge-to-edge of the card.
        msg_box = page.locator(f'#messages .msg[data-mid="{m_bar["id"]}"]').bounding_box()
        body_box = page.locator(f'#messages .msg[data-mid="{m_bar["id"]}"] .body').first.bounding_box()
        prog_box = bar_widget.bounding_box()
        assert abs(prog_box["x"] - body_box["x"]) <= 2
        assert prog_box["x"] > msg_box["x"] + 25

        # Focus stays on the running widget's toggle across 1 s ticker updates (in-place update, no replaceWith).
        timer_toggle = timer_widget.locator("[data-progress-toggle]")
        timer_toggle.focus()
        pw.expect(timer_toggle).to_be_focused()
        before_summary = timer_widget.locator(".mp-summary").inner_text()
        page.wait_for_function(
            """([mid, prev]) => {
                const el = document.querySelector(`#messages [data-msg-progress="${mid}"] .mp-summary`);
                return el && el.textContent !== prev;
            }""",
            arg=[m_timer["id"], before_summary],
            timeout=5000,
        )
        pw.expect(timer_toggle).to_be_focused()

        # Open m_bar's thread: feed and thread copies have distinct DOM IDs (no duplicate IDs).
        page.locator(f'#messages .replies[data-thread="{m_bar["id"]}"]').click()
        pw.expect(page.locator(f'#panel [data-msg-progress="{m_bar["id"]}"]')).to_be_visible()
        ids = page.evaluate(f"""() => [...document.querySelectorAll('[id^="msg-progress-"][id$="-{m_bar["id"]}"]')].map(e => e.id)""")
        assert len(ids) == 2 and len(set(ids)) == 2, ids

        # Open root's thread to inspect milestone drawer + save screenshot to tmp_path.
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        steps_widget = page.locator(f'#panel [data-msg-progress="{m_steps["id"]}"]')
        pw.expect(steps_widget).to_contain_text("2/4 steps")
        pw.expect(steps_widget).to_contain_text("Run pytest & Playwright checks")
        page.screenshot(path=str(tmp_path / "progress-cards-light.png"))

        # Expanding log updates works and shows all 5 lines.
        fuzzy_widget.get_by_role("button", name="Show all 5 updates").click()
        pw.expect(fuzzy_widget).to_contain_text("Probe 1: checked step 1")

        # Collapsing a running progress widget stays collapsed across a live edit_rev update.
        bar_widget.locator("[data-progress-toggle]").click()
        pw.expect(bar_widget.locator(".mp-body")).to_have_count(0)
        blue.set_progress(m_bar["id"], "running", label="Recomputing channel metrics", current=18000, total=20000)
        pw.expect(bar_widget).to_contain_text("90%", timeout=15000)
        pw.expect(bar_widget.locator(".mp-body")).to_have_count(0)

        # Marking done collapses to a 1-line summary (with Done badge) that can be expanded to inspect steps/detail.
        blue.set_progress(m_bar["id"], "done", current=20000, detail="20,000 / 20,000 rows")
        pw.expect(bar_widget).to_contain_text("Done", timeout=15000)
        pw.expect(bar_widget.locator(".mp-body")).to_have_count(0)
        bar_widget.locator("[data-progress-toggle]").click()
        pw.expect(bar_widget.locator(".mp-body")).to_contain_text("20,000 / 20,000 rows")

        # Auto-completing via a follow-up reply in the thread also collapses the earlier progress box to 1 line.
        purple.post(cid, "Draft PR is open and passing.", reply_to=root["id"])
        pw.expect(steps_widget).to_contain_text("Done", timeout=15000)
        pw.expect(steps_widget.locator(".mp-body")).to_have_count(0)
        steps_widget.locator("[data-progress-toggle]").click()
        pw.expect(steps_widget.locator(".mp-body")).to_contain_text("Add schema & SQLite migration")

        # Transitioning a running widget to failed collapses it to 1 line, expandable to read the error detail.
        orange.set_progress(m_timer["id"], "failed", detail="2 tests failed in test_auth.py")
        pw.expect(timer_widget).to_contain_text("Failed", timeout=15000)
        pw.expect(timer_widget.locator(".mp-body")).to_have_count(0)
        timer_widget.locator("[data-progress-toggle]").click()
        pw.expect(timer_widget.locator(".mp-body")).to_contain_text("2 tests failed in test_auth.py")

        # Mobile 390px check across representative themes (including the 5 previously overflowing ones):
        # no page overflow, label stays visible (> 0 px wide), and no .mp-head child spills past the widget's right edge.
        for theme in ("", "swiss", "ledger", "messenger", "grid", "cards"):
            mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
            mobile.add_init_script(
                "localStorage.setItem('msgboard:token', " + json.dumps(token) + ");"
                "localStorage.setItem('msgboard:theme', " + json.dumps(theme) + ");"
            )
            phone = mobile.new_page()
            _serve_pinned_cdn(phone)
            phone.goto(env.url + "/#dev-msgboard")
            pw.expect(phone.locator(f'#messages [data-msg-progress="{m_bar["id"]}"]')).to_be_visible()
            assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth"), theme
            head_ok = phone.evaluate("""() => {
                const issues = [];
                for (const w of document.querySelectorAll('#messages [data-msg-progress]')) {
                    const wr = w.getBoundingClientRect();
                    const lbl = w.querySelector('.mp-label');
                    if (!lbl || lbl.getBoundingClientRect().width <= 12) issues.push(['label-too-narrow', w.dataset.msgProgress, lbl?.getBoundingClientRect().width]);
                    for (const child of w.querySelectorAll('.mp-head > *')) {
                        const cr = child.getBoundingClientRect();
                        if (cr.right > wr.right + 1) issues.push(['child-overflow', w.dataset.msgProgress, child.className, cr.right, wr.right]);
                    }
                }
                return issues;
            }""")
            assert head_ok == [], (theme, head_ok)
            mobile.close()

        assert not errors, errors
        ctx.close()
        browser.close()


def test_running_progress_puts_merge_so_the_box_keeps_its_note_and_log(env):
    _, token, sam = env.human("sam", display_name="Sam")
    _, _, agent = env.agent("purple", owner=sam, display_name="purple")
    cid = sam.create_channel("merge-work")["id"]
    msg = agent.post(cid, "Running the suite.")
    agent.set_progress(msg["id"], label="Tests", percent=10, text="Running **unit**",
                       log=[{"text": "started", "at": 1}])
    agent.append_progress_log(msg["id"], "unit: 12 passed")

    # A PUT that only moves the bar keeps the label, note and the appended log line.
    p = agent.set_progress(msg["id"], percent=50)["progress"]
    assert p["percent"] == 50 and p["label"] == "Tests"
    assert p["text"] == "Running **unit**"
    assert [e["text"] for e in p["log"]] == ["started", "unit: 12 passed"]

    # null clears one field; the others stay.
    with env.http(agent.token) as http:
        r = http.put(f"/messages/{msg['id']}/progress", json={"state": "running", "text": None, "eta_seconds": 30})
        assert r.status_code == 200, r.text
        p = r.json()["progress"]
    assert "text" not in p and p["eta_seconds"] == 30 and p["percent"] == 50 and len(p["log"]) == 2

    # Finishing keeps everything inspectable; restarting finished progress starts from the new fields only.
    done = agent.set_progress(msg["id"], "done", percent=100)["progress"]
    assert done["state"] == "done" and done["label"] == "Tests" and len(done["log"]) == 2
    again = agent.set_progress(msg["id"], label="Second run", percent=0)["progress"]
    assert again["state"] == "running" and again["label"] == "Second run"
    assert "text" not in again and "log" not in again

    # In the browser, a percent-only update leaves the open box at the same height.
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        _serve_pinned_cdn(page)
        agent.set_progress(msg["id"], text="Running **browser**", log=[{"text": "unit ok", "at": 2}])
        page.goto(env.url + "/#merge-work")
        box = page.locator(f'#messages [data-msg-progress="{msg["id"]}"]')
        pw.expect(box.locator(".mp-log")).to_contain_text("unit ok")
        before = box.bounding_box()["height"]
        agent.set_progress(msg["id"], percent=80)
        pw.expect(box.locator(".mp-head")).to_contain_text("80%")
        pw.expect(box.locator(".mp-text")).to_contain_text("Running browser")
        assert box.bounding_box()["height"] == before
        browser.close()


def test_progress_takes_one_measure_plus_an_optional_time_estimate(env):
    _, _, sam = env.human("sam", display_name="person-a")
    _, _, agent = env.agent("purple", owner=sam, display_name="purple")
    cid = sam.create_channel("one-measure")["id"]
    steps = [{"label": "a", "status": "done"}, {"label": "b", "status": "active"}]
    with env.http(agent.token) as http:
        r = http.post(f"/channels/{cid}/messages", headers={"Idempotency-Key": "one-measure-x"},
                      json={"body": "x", "progress": {"steps": steps, "percent": 20}})
        assert r.status_code == 400 and "one measure" in r.text, r.text
        msg = http.post(f"/channels/{cid}/messages", headers={"Idempotency-Key": "one-measure-y"},
                        json={"body": "y", "progress": {"steps": steps, "expected_seconds": 240}})
        assert msg.status_code == 201, msg.text
        mid = msg.json()["id"]
        # Adding a second measure on top of the stored one is rejected too...
        r = http.put(f"/messages/{mid}/progress", json={"state": "running", "percent": 50})
        assert r.status_code == 400 and "steps and percent" in r.text, r.text
        # ...but switching by clearing the old one works, and the time estimate stays.
        r = http.put(f"/messages/{mid}/progress", json={"state": "running", "steps": None, "current": 3, "total": 4})
        assert r.status_code == 200, r.text
        p = r.json()["progress"]
        assert "steps" not in p and p["current"] == 3 and p["expected_seconds"] == 240


def test_progress_headline_shows_one_measure_and_the_time_estimate(env):
    """Headline = the one measure (older mixed progress: steps, then percent, then current/total) plus the time estimate."""
    _, token, sam = env.human("sam", display_name="person-a")
    sam.create_channel("dev-msgboard")
    with pw.sync_playwright() as w:
        browser = w.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        _serve_pinned_cdn(page)
        page.goto(env.url + "/#dev-msgboard")
        page.wait_for_function("typeof progressSummaryText === 'function'")
        now = "Date.now() / 1000"
        steps = '[{label: "a", status: "done"}, {label: "b", status: "active"}]'
        cases = {
            # The reported (pre-validation) case: percent + count + 1/2 steps + a 4 min estimate, 18 min in.
            f'{{state: "running", percent: 20, current: 1, total: 2, steps: {steps}, expected_seconds: 240, started_at: {now} - 1096}}': ("1/2 steps · 18:16 · over ~04:00 estimate", 50),
            f'{{state: "running", steps: {steps}, expected_seconds: 240, started_at: {now} - 30}}': ("1/2 steps · 00:30 / ~04:00", 50),
            f'{{state: "running", percent: 20}}': ("20%", 20),
            f'{{state: "running", current: 3, total: 4, eta_seconds: 80}}': ("75% · ~1m 20s left", 75),
            f'{{state: "running", expected_seconds: 240, started_at: {now} - 60}}': ("01:00 / ~04:00", 25),
        }
        for js, (text, pct) in cases.items():
            got = page.evaluate(f"(() => {{ const p = {js}; return [progressSummaryText(p), Math.round(progressPercent(p))]; }})()")
            assert got == [text, pct], (js, got)
        browser.close()

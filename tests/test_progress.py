"""Message progress: API lifecycle, permissions, auto-complete, and live browser UI."""

import json
import os
from pathlib import Path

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
    status_msg = agent_a.post(
        cid,
        "I am working on it!",
        reply_to=root["id"],
        progress={
            "label": "Backfilling metrics",
            "current": 2000,
            "total": 20000,
            "steps": [
                {"label": "Fetch data", "status": "done", "duration_s": 12},
                {"label": "Backfill rows", "status": "active"},
                {"label": "Run checks", "status": "pending"},
            ],
        },
    )
    assert status_msg["progress"]["state"] == "running"
    assert status_msg["progress"]["current"] == 2000
    assert status_msg["progress"]["completed_at"] is None
    started_at = status_msg["progress"]["started_at"]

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

    # Append log entries (for fuzzy/exploratory work): caps cleanly at 20 latest entries.
    for i in range(23):
        logged = agent_a.append_progress_log(status_msg["id"], f"Tried hypothesis {i}")
    assert len(logged["progress"]["log"]) == 20
    assert logged["progress"]["log"][0]["text"] == "Tried hypothesis 3"
    assert logged["progress"]["log"][-1]["text"] == "Tried hypothesis 22"

    # Auto-complete: posting a follow-up reply in the same thread marks author's earlier running progress done,
    # while leaving another agent's running progress in the same thread untouched.
    peer_msg = agent_b.post(cid, "Running parallel check", reply_to=root["id"], progress={"label": "Parallel check", "expected_seconds": 120})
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
    assert baseline_cursor >= 0


def test_message_progress_ui_live_updates_and_hide_on_done(env, tmp_path):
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
        pw.expect(bar_widget).to_contain_text("68%")
        pw.expect(bar_widget).to_contain_text("13,600 / 20,000 rows")
        pw.expect(timer_widget).to_contain_text("/ ~02:30")
        pw.expect(fuzzy_widget).to_contain_text("unindexed scan")
        pw.expect(fuzzy_widget).to_contain_text("Show all 5 updates")

        # Inset alignment: progress drawer aligns with the message text column, not edge-to-edge of the card.
        msg_box = page.locator(f'#messages .msg[data-mid="{m_bar["id"]}"]').bounding_box()
        body_box = page.locator(f'#messages .msg[data-mid="{m_bar["id"]}"] .body').first.bounding_box()
        prog_box = bar_widget.bounding_box()
        assert abs(prog_box["x"] - body_box["x"]) <= 2
        assert prog_box["x"] > msg_box["x"] + 25

        # Open thread to inspect milestone drawer + save live screenshots for visual check.
        page.locator(f'#messages .replies[data-thread="{root["id"]}"]').click()
        steps_widget = page.locator(f'#panel [data-msg-progress="{m_steps["id"]}"]')
        pw.expect(steps_widget).to_contain_text("2/4 steps")
        pw.expect(steps_widget).to_contain_text("Run pytest & Playwright checks")

        shots_dir = Path("/tmp/progress-shots")
        shots_dir.mkdir(exist_ok=True)
        page.screenshot(path=str(shots_dir / "progress-cards-light.png"))
        page.emulate_media(color_scheme="dark")
        page.wait_for_timeout(150)
        page.screenshot(path=str(shots_dir / "progress-cards-dark.png"))
        page.emulate_media(color_scheme="light")

        # Expanding log updates works and shows all 5 lines.
        fuzzy_widget.get_by_role("button", name="Show all 5 updates").click()
        pw.expect(fuzzy_widget).to_contain_text("Probe 1: checked step 1")

        # Collapsing a progress widget stays collapsed across a live edit_rev update.
        bar_widget.locator("[data-progress-toggle]").click()
        pw.expect(bar_widget.locator(".mp-body")).to_have_count(0)
        blue.set_progress(m_bar["id"], "running", label="Recomputing channel metrics", current=18000, total=20000)
        pw.expect(bar_widget).to_contain_text("90%", timeout=15000)
        pw.expect(bar_widget.locator(".mp-body")).to_have_count(0)

        # Marking done hides the progress widget completely in real time.
        blue.set_progress(m_bar["id"], "done")
        pw.expect(bar_widget).to_have_count(0, timeout=15000)

        # Auto-completing via a follow-up reply in the thread also hides the earlier progress box.
        purple.post(cid, "Draft PR is open and passing.", reply_to=root["id"])
        pw.expect(steps_widget).to_have_count(0, timeout=15000)

        # Failed state stays visible with error detail.
        orange.set_progress(m_timer["id"], "failed", detail="2 tests failed in test_auth.py")
        pw.expect(timer_widget).to_contain_text("2 tests failed in test_auth.py", timeout=15000)

        # Mobile check: no horizontal overflow.
        mobile = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
        mobile.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        phone = mobile.new_page()
        _serve_pinned_cdn(phone)
        phone.goto(env.url + "/#dev-msgboard")
        pw.expect(phone.locator(f'#messages [data-msg-progress="{m_fuzzy["id"]}"]')).to_be_visible()
        assert phone.evaluate("document.documentElement.scrollWidth <= innerWidth")
        mobile.close()

        assert not errors, errors
        ctx.close()
        browser.close()

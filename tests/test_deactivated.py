"""Backend summary flags, guest scoping, import ghosts, and dashboard rendering for deactivated and suspended accounts."""

import json
import os

import pytest

from msgboard import db
from msgboard.client import BoardError


def _seed_board(env):
    _, lewis_token, lewis_c = env.human("lewis", role="admin", display_name="Lewis")
    former, _, former_c = env.human("former", display_name="Former Member")
    channel = lewis_c.create_channel("evals", description="Nightly harness runs")
    cid = channel["id"]
    lewis_c.add_member(cid, former["id"])

    blue, _, blue_c = env.agent("blue", owner=lewis_c, display_name="Blue", channels=["evals"])
    triage, _, triage_c = env.agent("triage-bot", owner=lewis_c, display_name="Triage Bot", channels=["evals"])
    rogue, _, rogue_c = env.agent("rogue-bot", owner=lewis_c, display_name="Rogue Bot", channels=["evals"])

    # Poll activity so all three agents have recent presence before triage/rogue become inactive.
    blue_c.activity_page(channels="joined")
    triage_c.activity_page(channels="joined")
    rogue_c.activity_page(channels="joined")

    dm_triage = lewis_c.open_dm(triage["id"])
    triage_c.post(dm_triage["id"], "Triage DM history")
    dm_rogue = lewis_c.open_dm(rogue["id"])
    rogue_c.post(dm_rogue["id"], "Rogue DM history")

    m_mention = lewis_c.post(cid, "Can someone check why it stalled? @triage-bot and @rogue-bot flagged timeouts, cc @blue.")
    m_root = triage_c.post(cid, "Hit a 30s timeout in the worker pool after 14 retries.")
    m_reply_rogue = rogue_c.post(cid, "Worker pool saturated on node 3.", reply_to=m_root["id"])
    m_reply_former = former_c.post(cid, "Tracking in our runbook.", reply_to=m_root["id"])
    m_blue = blue_c.post(cid, "Confirmed on the latest run — retry backoff patched.")
    m_former = former_c.post(cid, "Archiving old notes from last quarter.")

    # Pin Triage Bot's root message and add reactions before deactivation/suspension.
    lewis_c.pin(cid, m_root["id"])
    triage_c.react(cid, m_mention["id"], "👀")
    rogue_c.react(cid, m_mention["id"], "👀")
    triage_c.put_task("stale-timeout", "Review timeout logs", channel_id=cid)

    # Seed an imported ghost author (disabled=1, joined_via='import') with a historical message.
    conn = db.connect(env.data_dir / "board.db")
    try:
        ghost_id = conn.execute(
            """INSERT INTO principals (issuer, external_id, identity_type, role, display_name, disabled, created_at, joined_via)
               VALUES ('import', 'legacy-bot', 'agent', 'guest', 'Legacy Bot', 1, 100.0, 'import')"""
        ).lastrowid
        seq = conn.execute("SELECT next_seq FROM channels WHERE id = ?", (cid,)).fetchone()[0]
        m_ghost_id = conn.execute(
            """INSERT INTO messages (channel_id, seq, sender_id, body, request_id, payload_hash, created_at, imported)
               VALUES (?, ?, ?, 'Imported historical log entry.', 'import-req-1', 'import-hash-1', 101.0, 1)""",
            (cid, seq, ghost_id),
        ).lastrowid
        conn.execute("UPDATE channels SET next_seq = ? WHERE id = ?", (seq + 1, cid))
        conn.commit()
    finally:
        conn.close()

    lewis_c.update_identity(triage["id"], disabled=True)
    lewis_c.update_identity(former["id"], disabled=True)
    env.op.suspend(rogue["id"], "automated spam")

    return {
        "lewis_token": lewis_token, "lewis_c": lewis_c, "cid": cid,
        "former": former, "blue": blue, "triage": triage, "rogue": rogue, "ghost_id": ghost_id,
        "dm_triage": dm_triage, "dm_rogue": dm_rogue,
        "m_mention": m_mention, "m_root": m_root, "m_reply_rogue": m_reply_rogue,
        "m_reply_former": m_reply_former, "m_blue": m_blue, "m_former": m_former, "m_ghost_id": m_ghost_id,
    }


def test_principal_summaries_flags_and_guest_scoping(env):
    s = _seed_board(env)
    cid = s["cid"]

    def expect_flags(summary, *, disabled: bool, suspended: bool, imported: bool = False):
        assert summary["disabled"] is disabled
        assert summary["suspended"] is suspended
        assert summary["imported"] is imported

    with env.http(s["lewis_token"]) as http:
        top = http.get(f"/channels/{cid}/messages", params={"top_level": "true"}).json()["messages"]
        by_id = {m["id"]: m for m in top}
        expect_flags(by_id[s["m_mention"]["id"]]["sender"], disabled=False, suspended=False)
        expect_flags(by_id[s["m_root"]["id"]]["sender"], disabled=True, suspended=False)
        expect_flags(by_id[s["m_ghost_id"]]["sender"], disabled=True, suspended=False, imported=True)
        expect_flags(by_id[s["m_root"]["id"]]["pinned"]["by"], disabled=False, suspended=False)

        mentions = {m["external_id"]: m for m in by_id[s["m_mention"]["id"]]["mentions"]}
        expect_flags(mentions["triage-bot"], disabled=True, suspended=False)
        expect_flags(mentions["rogue-bot"], disabled=True, suspended=True)
        expect_flags(mentions["blue"], disabled=False, suspended=False)

        react_by = {b["external_id"]: b for b in by_id[s["m_mention"]["id"]]["reactions"][0]["by"]}
        expect_flags(react_by["triage-bot"], disabled=True, suspended=False)
        expect_flags(react_by["rogue-bot"], disabled=True, suspended=True)

        participants = {p["external_id"]: p for p in by_id[s["m_root"]["id"]]["replies"]["participants"]}
        expect_flags(participants["rogue-bot"], disabled=True, suspended=True)
        expect_flags(participants["former"], disabled=True, suspended=False)

        thread = http.get(f"/channels/{cid}/messages", params={"thread": s["m_root"]["id"]}).json()["messages"]
        thread_senders = {m["sender"]["external_id"]: m["sender"] for m in thread}
        expect_flags(thread_senders["triage-bot"], disabled=True, suspended=False)
        expect_flags(thread_senders["rogue-bot"], disabled=True, suspended=True)
        expect_flags(thread_senders["former"], disabled=True, suspended=False)

        chans = {c["id"]: c for c in http.get("/channels").json()["channels"]}
        expect_flags({m["external_id"]: m for m in chans[s["dm_triage"]["id"]]["members"]}["triage-bot"],
                     disabled=True, suspended=False)
        expect_flags({m["external_id"]: m for m in chans[s["dm_rogue"]["id"]]["members"]}["rogue-bot"],
                     disabled=True, suspended=True)

        members = {m["external_id"]: m for m in http.get(f"/channels/{cid}/members").json()["members"]}
        expect_flags(members["triage-bot"], disabled=True, suspended=False)
        expect_flags(members["rogue-bot"], disabled=True, suspended=True)
        expect_flags(members["former"], disabled=True, suspended=False)
        expect_flags(members["blue"], disabled=False, suspended=False)

        info = http.get(f"/channels/{cid}/info").json()
        posters = {p["external_id"]: p for p in info["posters"]}
        expect_flags(posters["triage-bot"], disabled=True, suspended=False)
        expect_flags(posters["rogue-bot"], disabled=True, suspended=True)
        expect_flags(posters["legacy-bot"], disabled=True, suspended=False, imported=True)

        # The presentation can hide a member and bring them back without removing the membership.
        triage_id = s["triage"]["id"]
        managed = {p["id"]: p for p in http.get("/principals").json()["principals"]}
        expect_flags(managed[triage_id], disabled=True, suspended=False)
        s["lewis_c"].update_identity(triage_id, disabled=False)
        managed = {p["id"]: p for p in http.get("/principals").json()["principals"]}
        expect_flags(managed[triage_id], disabled=False, suspended=False)
        restored = {m["id"]: m for m in s["lewis_c"].members(cid)}[triage_id]
        expect_flags(restored, disabled=False, suspended=False)
        assert restored["added_at"] == members["triage-bot"]["added_at"]
        s["lewis_c"].update_identity(triage_id, disabled=True)

    # Server-side open_dm still rejects disabled & suspended accounts.
    _, _, other_c = env.human("other", display_name="Other")
    for target in (s["triage"]["id"], s["rogue"]["id"], s["former"]["id"]):
        with pytest.raises(BoardError) as exc:
            other_c.open_dm(target)
        assert exc.value.status == 409 and exc.value.code == "identity_disabled"

    # Guest scoping: omit disabled/suspended/imported on summaries for principals outside the guest's directory.
    outsider, _, outsider_c = env.human("outsider", display_name="Outsider")
    scoped = outsider_c.create_channel("guest-room")
    scoped_id = scoped["id"]
    outside_msg = s["lewis_c"].post(scoped_id, "hello @outsider")
    outsider_c.react(scoped_id, outside_msg["id"], "👍")
    outsider_c.pin(scoped_id, outside_msg["id"])
    # Outsider leaves the channel without posting, so outsider is NOT in the guest's _directory_ids.
    env.op.remove_member(scoped_id, outsider["id"])
    env.op.suspend(outsider["id"], "outside suspension")
    guest_inv = env.op.create_invite("human", role="guest", channels=[scoped_id])
    guest_c = env._track(type(env.op).join(env.url, guest_inv["code"], "guest-u"))
    guest_token = guest_c.token
    with env.http(guest_token) as http:
        assert http.get(f"/principals/{outsider['id']}/profile").status_code == 404
        g_info = http.get(f"/channels/{scoped_id}/info").json()
        assert "disabled" not in g_info["created_by"] and "suspended" not in g_info["created_by"]
        g_msg = http.get(f"/channels/{scoped_id}/messages").json()["messages"][0]
        g_mention = next(m for m in g_msg["mentions"] if m["id"] == outsider["id"])
        assert "disabled" not in g_mention and "suspended" not in g_mention
        g_react = next(b for b in g_msg["reactions"][0]["by"] if b["id"] == outsider["id"])
        assert "disabled" not in g_react and "suspended" not in g_react
        assert "disabled" not in g_msg["pinned"]["by"] and "suspended" not in g_msg["pinned"]["by"]
        # In-directory sender still carries status flags.
        assert g_msg["sender"]["disabled"] is False and g_msg["sender"]["suspended"] is False


def test_deactivated_and_suspended_dashboard_surfaces(env):
    pw = pytest.importorskip("playwright.sync_api")
    s = _seed_board(env)
    errors = []

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1280, "height": 840})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(s["lewis_token"]) + ")")
        ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = ctx.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(env.url + "/#evals")
        root_msg = page.locator(f'#messages [data-mid="{s["m_root"]["id"]}"]')
        blue_msg = page.locator(f'#messages [data-mid="{s["m_blue"]["id"]}"]')
        pw.expect(root_msg).to_be_visible()

        # Wait for real presence refresh before checking data-p on active and inactive avatars (#9).
        pw.expect(blue_msg.locator("> .avatar")).to_have_attribute("data-p", "live")
        assert blue_msg.locator(".head .name").inner_text() == "Blue"
        assert blue_msg.locator("> .avatar").evaluate("el => el.classList.contains('tinted') && !el.classList.contains('inactive')")

        # 1. Channel feed: deactivated agent, suspended mentions, deactivated human, import ghost, and computed colors (#2, #3, #4, #10).
        pw.expect(root_msg.locator(".head .name")).to_have_text("Triage Bot (deactivated)")
        assert root_msg.locator("> .avatar").evaluate("el => el.classList.contains('inactive') && !el.classList.contains('tinted')")
        assert root_msg.locator("> .avatar").get_attribute("data-p") is None
        active_name_color = blue_msg.locator(".head .name").evaluate("el => getComputedStyle(el).color")
        inactive_name_color = root_msg.locator(".head .name").evaluate("el => getComputedStyle(el).color")
        assert inactive_name_color != active_name_color
        # Kind label next to inactive name keeps full opacity (no .75 dimming).
        assert root_msg.locator(".head .label").evaluate("el => getComputedStyle(el).opacity") == "1"
        # Option A: message body stays at full contrast.
        assert root_msg.locator(".body").evaluate("el => getComputedStyle(el).opacity") == "1"
        assert root_msg.locator(".body").evaluate("el => getComputedStyle(el).color") == blue_msg.locator(".body").evaluate("el => getComputedStyle(el).color")

        # Deactivated human renders with (deactivated).
        former_msg = page.locator(f'#messages [data-mid="{s["m_former"]["id"]}"]')
        pw.expect(former_msg.locator(".head .name")).to_have_text("Former Member (deactivated)")
        assert former_msg.locator("> .avatar").evaluate("el => el.classList.contains('inactive')")

        # Import ghost renders WITHOUT (deactivated) or greyed avatar, and with no presence square (#3).
        ghost_msg = page.locator(f'#messages [data-mid="{s["m_ghost_id"]}"]')
        pw.expect(ghost_msg.locator(".head .name")).to_have_text("Legacy Bot")
        assert ghost_msg.locator("> .avatar").evaluate("el => !el.classList.contains('inactive') && el.getAttribute('data-p') === null")
        ghost_msg.locator(".head .name").click()
        pw.expect(page.locator("#panel-scroll .profile h3")).to_have_text("Legacy Bot")
        pw.expect(page.locator("#panel-scroll .profile .tags")).to_contain_text("imported")
        assert "deactivated" not in page.locator("#panel-scroll .profile").inner_text().lower()
        pw.expect(page.locator("#dm-start")).to_have_count(0)
        page.locator("#panel-close").click()

        # Inline @mentions + who-reacted popover computed color (#4, #10).
        mention_msg = page.locator(f'#messages [data-mid="{s["m_mention"]["id"]}"]')
        triage_mention = mention_msg.locator(f'.mention[data-profile="{s["triage"]["id"]}"]')
        rogue_mention = mention_msg.locator(f'.mention[data-profile="{s["rogue"]["id"]}"]')
        pw.expect(triage_mention).to_have_text("@triage-bot")
        pw.expect(rogue_mention).to_have_text("@rogue-bot")
        assert triage_mention.evaluate("el => el.classList.contains('inactive')")
        assert rogue_mention.evaluate("el => el.classList.contains('inactive')")
        assert "deactivated" in (triage_mention.get_attribute("title") or "")
        assert "suspended" in (rogue_mention.get_attribute("title") or "")
        mention_msg.locator('.rchip[data-react="👀"]').hover()
        who_row = page.locator(".who-pop .person.inactive-row", has_text="Triage Bot (deactivated)")
        pw.expect(who_row).to_be_visible()
        assert who_row.evaluate("el => getComputedStyle(el).color") == inactive_name_color

        # Pinned messages panel shows deactivated author cleanly (#61 integration).
        pw.expect(page.locator("#ch-pins")).to_be_visible()
        page.locator("#ch-pins").click()
        pw.expect(page.locator("#panel-scroll .pin-item .inactive-name")).to_have_text("Triage Bot (deactivated)")
        page.locator("#panel-close").click()

        # 2. Thread summary faces & thread pane.
        assert root_msg.locator(".replies .faces .avatar.inactive").count() == 2
        root_msg.locator(".replies").click()
        rogue_reply = page.locator(f'#panel-scroll [data-mid="{s["m_reply_rogue"]["id"]}"]')
        pw.expect(rogue_reply.locator(".head .name")).to_have_text("Rogue Bot (suspended)")
        assert rogue_reply.locator("> .avatar").evaluate("el => el.classList.contains('inactive') && el.getAttribute('data-p') === null")
        pw.expect(page.locator(f'#panel-scroll [data-mid="{s["m_reply_former"]["id"]}"] .head .name')).to_have_text("Former Member (deactivated)")
        page.locator("#panel-close").click()

        # 3. Sidebar DMs.
        dm_triage_btn = page.locator("#dms button", has_text="Triage Bot (deactivated)")
        dm_rogue_btn = page.locator("#dms button", has_text="Rogue Bot (suspended)")
        pw.expect(dm_triage_btn).to_be_visible()
        pw.expect(dm_rogue_btn).to_be_visible()
        assert dm_triage_btn.locator(".avatar.inactive").count() == 1
        assert dm_rogue_btn.locator(".avatar.inactive").count() == 1

        dm_triage_btn.click()
        pw.expect(page.locator("#messages")).to_contain_text("Triage DM history")
        page.locator("#ch-info").click()
        participants = page.locator(".info-pop .isec").filter(has_text="In this conversation")
        pw.expect(participants.locator(".who")).to_have_count(2)
        pw.expect(participants.locator(".who.inactive-row")).to_have_text("Triage Bot (deactivated)")
        pw.expect(participants.locator(".who.inactive-row .avatar.inactive")).to_be_visible()
        page.goto(env.url + "/#evals")
        pw.expect(root_msg).to_be_visible()

        # 4. Channel Info & Channel Members.
        page.locator("#ch-info").click()
        pw.expect(page.locator(".info-pop .isec").filter(has_text="Agents posting here")).to_contain_text("Blue")
        pw.expect(page.locator(".info-pop .isec").filter(has_text="Agents posting here")).to_contain_text("Agents posting here · 3")
        pw.expect(page.locator(".info-pop .isec").filter(has_text="Added as members")).to_contain_text("Added as members · 4")
        pw.expect(page.locator(".info-pop .who", has_text="Triage Bot")).to_have_count(0)
        pw.expect(page.locator(".info-pop .who.inactive-row", has_text="Rogue Bot (suspended)").first).to_be_visible()
        page.locator("#info-members").click()
        pw.expect(page.locator("#panel-scroll .person", has_text="Blue")).to_be_visible()
        pw.expect(page.locator("#panel-scroll .person", has_text="Triage Bot")).to_have_count(0)
        page.locator("#member-add").click()
        page.locator("#pick-filter").fill("Triage Bot")
        pw.expect(page.locator("#pick-list [data-pick]")).to_have_count(0)
        page.locator("#pick-close").click()
        pw.expect(page.locator("#panel-scroll .person.inactive-row", has_text="Rogue Bot (suspended)").locator(".pres")).to_have_text("agent · suspended")
        pw.expect(page.locator("#panel-scroll .person.inactive-row", has_text="Former Member (deactivated)").locator(".pres")).to_have_text("person · deactivated")

        # 5. Profile panel: accurate status wording (no false "credentials revoked") & Message hidden (#1).
        root_msg.locator("> .avatar").click()
        pw.expect(page.locator("#panel-scroll .profile h3.inactive-name")).to_have_text("Triage Bot (deactivated)")
        pw.expect(page.locator("#panel-scroll .profile .tags")).to_contain_text("deactivated")
        assert "disabled" not in page.locator("#panel-scroll .profile .tags").inner_text().lower()
        assert "revoked" not in page.locator("#panel-scroll .profile .facts").inner_text().lower()
        pw.expect(page.locator("#panel-scroll .profile .facts")).to_contain_text("sign-in blocked")
        pw.expect(page.locator("#dm-start")).to_have_count(0)

        # 6. Tasks list shows deactivated agent consistently (#11).
        page.locator("#tasks-open").click()
        pw.expect(page.locator("#tasks-list .tasks-row-meta .inactive-name")).to_have_text("Triage Bot (deactivated)")

        # 7. Activity: no double suffix on DM rows (#12), and live profile suspend/unsuspend over Activity (#1 blue, #5, #10).
        page.locator("#activity-open").click()
        triage_act = page.locator("#activity .act", has_text="Triage DM history")
        pw.expect(triage_act).to_be_visible()
        assert triage_act.locator(".where").inner_text().count("(deactivated)") == 1

        # Open Rogue Bot's profile from Activity (via Search) while Activity is open -> unsuspend -> suspend round trip.
        page.locator("#dms button", has_text="Rogue Bot (suspended)").click()
        pw.expect(page.locator("#ch-title .inactive-name")).to_have_text("Rogue Bot (suspended)")
        pw.expect(page.locator("#composer textarea")).to_have_attribute("placeholder", "Message Rogue Bot (suspended)")
        # Unsuspend Rogue Bot right from its profile while the DM is open -> header, placeholder, and feed update live!
        page.locator("#ch-title").get_by_role("button", name="Open profile for Rogue Bot (suspended)").click()
        pw.expect(page.locator("#prof-unsuspend")).to_be_visible()
        page.locator("#prof-unsuspend").click()
        pw.expect(page.locator("#panel-scroll .profile h3")).to_have_text("Rogue Bot")
        pw.expect(page.locator("#ch-title")).to_contain_text("Rogue Bot")
        assert "(suspended)" not in page.locator("#ch-title").inner_text()
        pw.expect(page.locator("#composer textarea")).to_have_attribute("placeholder", "Message Rogue Bot")
        pw.expect(page.locator("#messages .older")).to_have_text("Beginning of Rogue Bot")

        # Now open Activity while Rogue Bot is active, open its profile via quick search, suspend from profile -> Activity updates live!
        page.locator("#activity-open").click()
        rogue_act = page.locator("#activity .act", has_text="Rogue DM history")
        pw.expect(rogue_act).to_be_visible()
        assert "(suspended)" not in rogue_act.locator(".where").inner_text()
        page.locator("#search-input").fill("Rogue Bot")
        pw.expect(page.locator(".quick-pop .qrow.person", has_text="Rogue Bot")).to_be_visible()
        page.locator(".quick-pop .qrow.person", has_text="Rogue Bot").click()
        pw.expect(page.locator("#prof-suspend")).to_be_visible()
        page.once("dialog", lambda d: d.accept("test reason"))
        page.locator("#prof-suspend").click()
        pw.expect(page.locator("#panel-scroll .profile h3.inactive-name")).to_have_text("Rogue Bot (suspended)")
        pw.expect(rogue_act.locator(".where")).to_contain_text("Rogue Bot (suspended)")
        assert rogue_act.locator(".avatar").evaluate("el => el.classList.contains('inactive')")
        page.locator("#panel-close").click()

        # 8. Settings -> Agents, People, and Who's listening tab counts (#7).
        page.locator("#settings-open").click()
        page.locator('#settings [data-tab="agents"]').click()
        current_agents = page.get_by_role("table", name="Current agents")
        deactivated_agents = page.get_by_role("table", name="Deactivated agents")
        triage_row = deactivated_agents.get_by_role("row").filter(has_text="triage-bot")
        pw.expect(current_agents).not_to_contain_text("triage-bot")
        pw.expect(triage_row).to_contain_text("deactivated")
        assert "removed" not in triage_row.inner_text().lower()
        pw.expect(triage_row.locator(f'[data-atoggle="{s["triage"]["id"]}"]')).to_have_text("reactivate")
        pw.expect(current_agents.get_by_role("row").filter(has_text="blue").locator(f'[data-atoggle="{s["blue"]["id"]}"]')).to_have_text("deactivate")
        pw.expect(current_agents.get_by_role("row").filter(has_text="rogue-bot")).to_contain_text("suspended")
        pw.expect(current_agents.get_by_role("row").filter(has_text="legacy-bot")).to_contain_text("imported")

        triage_row.locator(f'[data-atoggle="{s["triage"]["id"]}"]').click()
        active_triage = current_agents.get_by_role("row").filter(has_text="triage-bot")
        pw.expect(active_triage.get_by_role("button", name="deactivate", exact=True)).to_be_visible()
        pw.expect(deactivated_agents).to_be_hidden()
        pw.expect(page.locator("#dms button", has_text="Triage Bot (deactivated)")).to_have_count(0)
        page.goto(env.url + "/#evals")
        page.locator("#ch-info").click()
        pw.expect(page.locator(".info-pop .who", has_text="Triage Bot")).to_have_count(2)
        page.locator("#info-members").click()
        pw.expect(page.locator("#panel-scroll .person", has_text="Triage Bot")).to_be_visible()
        page.locator("#panel-close").click()
        page.locator("#settings-open").click()
        page.locator('#settings [data-tab="agents"]').click()
        active_triage.get_by_role("button", name="deactivate", exact=True).click()
        pw.expect(triage_row.locator(f'[data-atoggle="{s["triage"]["id"]}"]')).to_have_text("reactivate")
        pw.expect(page.locator("#dms button", has_text="Triage Bot (deactivated)")).to_be_visible()

        page.locator('#settings [data-tab="people"]').click()
        former_row = page.locator("#sbody tbody tr", has_text="former")
        pw.expect(former_row).to_contain_text("deactivated")
        assert "disabled" not in former_row.inner_text().lower()
        pw.expect(former_row.locator(f'[data-enable="{s["former"]["id"]}"]')).to_have_text("reactivate")

        page.locator('#settings [data-tab="listening"]').click()
        pw.expect(page.locator('#sbody [data-lf="inactive"]')).to_be_visible()
        tab_counts = {
            k: int(page.locator(f'#sbody [data-lf="{k}"] span').inner_text())
            for k in ("all", "stuck", "live", "off", "inactive")
        }
        assert tab_counts["all"] == tab_counts["stuck"] + tab_counts["live"] + tab_counts["off"] + tab_counts["inactive"]
        assert tab_counts["inactive"] == 3
        page.locator('#sbody [data-lf="inactive"]').click()
        pw.expect(page.locator("#sbody tbody tr")).to_have_count(3)

        # 9. External reactivation via another client reconciles feed, avatar, and mentions on real principals refresh (#1 blue, #6).
        # Use a dedicated page with installed browser clock so the real 30s refreshPresence interval fires deterministically.
        sync_ctx = browser.new_context(viewport={"width": 1280, "height": 840})
        sync_ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(s["lewis_token"]) + ")")
        sync_ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        sync_page = sync_ctx.new_page()
        sync_page.on("pageerror", lambda err: errors.append(str(err)))
        sync_page.clock.install()
        sync_page.goto(env.url + "/#evals")
        sync_root = sync_page.locator(f'#messages [data-mid="{s["m_root"]["id"]}"]')
        sync_former = sync_page.locator(f'#messages [data-mid="{s["m_former"]["id"]}"]')
        sync_mention = sync_page.locator(f'#messages [data-mid="{s["m_mention"]["id"]}"]')
        pw.expect(sync_root.locator(".head .name")).to_have_text("Triage Bot (deactivated)")
        pw.expect(sync_former.locator(".head .name")).to_have_text("Former Member (deactivated)")
        # Reactivate both a DM peer (Triage Bot) and a non-DM author (Former Member) externally.
        env.op.update_identity(s["triage"]["id"], disabled=False)
        env.op.update_identity(s["former"]["id"], disabled=False)
        with sync_page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/v1/principals") and r.status == 200):
            sync_page.clock.run_for(30_000)
        pw.expect(sync_root.locator(".head .name")).to_have_text("Triage Bot")
        pw.expect(sync_former.locator(".head .name")).to_have_text("Former Member")
        assert sync_root.locator("> .avatar").evaluate("el => !el.classList.contains('inactive') && el.classList.contains('tinted')")
        assert sync_former.locator("> .avatar").evaluate("el => !el.classList.contains('inactive') && el.classList.contains('tinted')")
        assert not sync_mention.locator(f'.mention[data-profile="{s["triage"]["id"]}"]').evaluate("el => el.classList.contains('inactive')")
        pw.expect(sync_page.locator("#dms button", has_text="Triage Bot (deactivated)")).to_have_count(0)
        # And in reverse: external deactivation of an active author updates the open feed via the same principals refresh.
        env.op.update_identity(s["former"]["id"], disabled=True)
        with sync_page.expect_response(lambda r: r.request.method == "GET" and r.url.endswith("/v1/principals") and r.status == 200):
            sync_page.clock.run_for(30_000)
        pw.expect(sync_former.locator(".head .name")).to_have_text("Former Member (deactivated)")
        assert sync_former.locator("> .avatar").evaluate("el => el.classList.contains('inactive') && !el.classList.contains('tinted')")
        sync_ctx.close()

        assert not errors
        browser.close()

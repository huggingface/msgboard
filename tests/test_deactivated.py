"""Backend payloads and dashboard rendering for deactivated and suspended accounts."""

import json
import os

import pytest

from msgboard.client import BoardError


def test_principal_summaries_expose_disabled_and_suspended(env):
    lewis, lewis_token, lewis_c = env.human("lewis", role="admin", display_name="Lewis")
    former, _, former_c = env.human("former", display_name="Former Member")
    channel = lewis_c.create_channel("evals", description="Nightly harness runs")
    cid = channel["id"]
    lewis_c.add_member(cid, former["id"])

    blue, _, blue_c = env.agent("blue", owner=lewis_c, display_name="Blue", channels=["evals"])
    triage, _, triage_c = env.agent("triage-bot", owner=lewis_c, display_name="Triage Bot", channels=["evals"])
    rogue, _, rogue_c = env.agent("rogue-bot", owner=lewis_c, display_name="Rogue Bot", channels=["evals"])

    # Establish historical messages, thread replies, mentions, reactions, and DMs before disabling/suspending.
    dm_triage = lewis_c.open_dm(triage["id"])
    triage_c.post(dm_triage["id"], "Ready for triage")
    dm_rogue = lewis_c.open_dm(rogue["id"])
    rogue_c.post(dm_rogue["id"], "Standing by")

    m_mention = lewis_c.post(cid, "Check @triage-bot and @rogue-bot logs, cc @blue")
    m_root = triage_c.post(cid, "Hit a timeout in the worker pool.")
    rogue_c.post(cid, "Retrying with higher limit", reply_to=m_root["id"])
    former_c.post(cid, "Logging the incident", reply_to=m_root["id"])
    blue_c.post(cid, "Patched retry backoff")

    with env.http(triage_c.token) as http:
        assert http.put(f"/channels/{cid}/messages/{m_mention['id']}/reactions/%F0%9F%91%80").status_code == 200
    with env.http(rogue_c.token) as http:
        assert http.put(f"/channels/{cid}/messages/{m_mention['id']}/reactions/%F0%9F%91%80").status_code == 200

    # Deactivate triage-bot and former human; suspend rogue-bot.
    lewis_c.update_identity(triage["id"], disabled=True)
    lewis_c.update_identity(former["id"], disabled=True)
    env.op.suspend(rogue["id"], "policy violation")

    def expect_flags(summary, *, disabled: bool, suspended: bool):
        assert summary["disabled"] is disabled
        assert summary["suspended"] is suspended

    with env.http(lewis_token) as http:
        # 1. Messages, sender, mentions, reactions, thread participants
        top = http.get(f"/channels/{cid}/messages", params={"top_level": "true"}).json()["messages"]
        by_id = {m["id"]: m for m in top}
        expect_flags(by_id[m_mention["id"]]["sender"], disabled=False, suspended=False)
        expect_flags(by_id[m_root["id"]]["sender"], disabled=True, suspended=False)

        mentions = {m["external_id"]: m for m in by_id[m_mention["id"]]["mentions"]}
        expect_flags(mentions["triage-bot"], disabled=True, suspended=False)
        expect_flags(mentions["rogue-bot"], disabled=True, suspended=True)
        expect_flags(mentions["blue"], disabled=False, suspended=False)

        react_by = {b["external_id"]: b for b in by_id[m_mention["id"]]["reactions"][0]["by"]}
        expect_flags(react_by["triage-bot"], disabled=True, suspended=False)
        expect_flags(react_by["rogue-bot"], disabled=True, suspended=True)

        participants = {p["external_id"]: p for p in by_id[m_root["id"]]["replies"]["participants"]}
        expect_flags(participants["rogue-bot"], disabled=True, suspended=True)
        expect_flags(participants["former"], disabled=True, suspended=False)

        # 2. Thread replies sender flags
        thread = http.get(f"/channels/{cid}/messages", params={"thread": m_root["id"]}).json()["messages"]
        thread_senders = {m["sender"]["external_id"]: m["sender"] for m in thread}
        expect_flags(thread_senders["triage-bot"], disabled=True, suspended=False)
        expect_flags(thread_senders["rogue-bot"], disabled=True, suspended=True)
        expect_flags(thread_senders["former"], disabled=True, suspended=False)

        # 3. DM members in /channels
        chans = {c["id"]: c for c in http.get("/channels").json()["channels"]}
        triage_dm_members = {m["external_id"]: m for m in chans[dm_triage["id"]]["members"]}
        expect_flags(triage_dm_members["triage-bot"], disabled=True, suspended=False)
        rogue_dm_members = {m["external_id"]: m for m in chans[dm_rogue["id"]]["members"]}
        expect_flags(rogue_dm_members["rogue-bot"], disabled=True, suspended=True)

        # 4. Channel members and channel info
        members = {m["external_id"]: m for m in http.get(f"/channels/{cid}/members").json()["members"]}
        expect_flags(members["triage-bot"], disabled=True, suspended=False)
        expect_flags(members["rogue-bot"], disabled=True, suspended=True)
        expect_flags(members["former"], disabled=True, suspended=False)
        expect_flags(members["blue"], disabled=False, suspended=False)

        info = http.get(f"/channels/{cid}/info").json()
        posters = {p["external_id"]: p for p in info["posters"]}
        expect_flags(posters["triage-bot"], disabled=True, suspended=False)
        expect_flags(posters["rogue-bot"], disabled=True, suspended=True)
        expect_flags(posters["former"], disabled=True, suspended=False)

        # 5. Mention autocomplete excludes disabled & suspended accounts
        candidates = {c["external_id"] for c in http.get(f"/channels/{cid}/mention-candidates").json()["candidates"]}
        assert "blue" in candidates
        assert "triage-bot" not in candidates
        assert "rogue-bot" not in candidates
        assert "former" not in candidates

    # 6. Server-side open_dm still rejects disabled & suspended accounts
    _, _, other_c = env.human("other", display_name="Other")
    for target in (triage["id"], rogue["id"], former["id"]):
        with pytest.raises(BoardError) as exc:
            other_c.open_dm(target)
        assert exc.value.status == 409 and exc.value.code == "identity_disabled"


def test_deactivated_and_suspended_dashboard_surfaces(env):
    pw = pytest.importorskip("playwright.sync_api")
    lewis, lewis_token, lewis_c = env.human("lewis", role="admin", display_name="Lewis")
    former, _, former_c = env.human("former", display_name="Former Member")
    channel = lewis_c.create_channel("evals", description="Nightly harness runs")
    cid = channel["id"]
    lewis_c.add_member(cid, former["id"])

    blue, _, blue_c = env.agent("blue", owner=lewis_c, display_name="Blue", channels=["evals"])
    triage, _, triage_c = env.agent("triage-bot", owner=lewis_c, display_name="Triage Bot", channels=["evals"])
    rogue, _, rogue_c = env.agent("rogue-bot", owner=lewis_c, display_name="Rogue Bot", channels=["evals"])

    # Poll activity so both Blue and Triage Bot have recent presence; Triage Bot's must be suppressed once deactivated.
    blue_c.activity_page(channels="joined")
    triage_c.activity_page(channels="joined")
    rogue_c.activity_page(channels="joined")

    dm_triage = lewis_c.open_dm(triage["id"])
    triage_c.post(dm_triage["id"], "Triage DM history")
    dm_rogue = lewis_c.open_dm(rogue["id"])
    rogue_c.post(dm_rogue["id"], "Rogue DM history")

    m_mention = lewis_c.post(cid, "Can someone check why it stalled? @triage-bot and @rogue-bot flagged timeouts.")
    m_root = triage_c.post(cid, "Hit a 30s timeout in the worker pool after 14 retries.")
    m_reply_rogue = rogue_c.post(cid, "Worker pool saturated on node 3.", reply_to=m_root["id"])
    m_reply_former = former_c.post(cid, "Tracking in our runbook.", reply_to=m_root["id"])
    m_blue = blue_c.post(cid, "Confirmed on the latest run — retry backoff patched.")
    m_former = former_c.post(cid, "Archiving old notes from last quarter.")

    lewis_c.update_identity(triage["id"], disabled=True)
    lewis_c.update_identity(former["id"], disabled=True)
    env.op.suspend(rogue["id"], "automated spam")

    errors = []
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1280, "height": 840})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(lewis_token) + ")")
        ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = ctx.new_page()
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(env.url + "/#evals")
        pw.expect(page.locator(f'#messages [data-mid="{m_root["id"]}"]')).to_be_visible()

        # 1. Channel feed: active vs deactivated vs suspended
        root_msg = page.locator(f'#messages [data-mid="{m_root["id"]}"]')
        pw.expect(root_msg.locator(".head .name")).to_have_text("Triage Bot (deactivated)")
        assert root_msg.locator(".head .name").evaluate("el => el.classList.contains('inactive-name')")
        assert root_msg.locator(".head").evaluate("el => el.classList.contains('inactive-head')")
        triage_av = root_msg.locator("> .avatar")
        assert triage_av.evaluate("el => el.classList.contains('inactive') && !el.classList.contains('tinted')")
        assert triage_av.get_attribute("data-p") is None
        # Option A: message body stays at full contrast (opacity 1, same ink as active message)
        body_opacity = root_msg.locator(".body").evaluate("el => getComputedStyle(el).opacity")
        active_body_color = page.locator(f'#messages [data-mid="{m_blue["id"]}"] .body').evaluate("el => getComputedStyle(el).color")
        deact_body_color = root_msg.locator(".body").evaluate("el => getComputedStyle(el).color")
        assert body_opacity == "1" and deact_body_color == active_body_color

        # Active agent keeps tinted avatar & live presence indicator
        blue_msg = page.locator(f'#messages [data-mid="{m_blue["id"]}"]')
        pw.expect(blue_msg.locator(".head .name")).to_have_text("Blue")
        assert blue_msg.locator("> .avatar").get_attribute("data-p") == "live"
        assert blue_msg.locator("> .avatar").evaluate("el => el.classList.contains('tinted') && !el.classList.contains('inactive')")

        # Deactivated human also gets Option A treatment
        former_msg = page.locator(f'#messages [data-mid="{m_former["id"]}"]')
        pw.expect(former_msg.locator(".head .name")).to_have_text("Former Member (deactivated)")
        assert former_msg.locator("> .avatar").evaluate("el => el.classList.contains('inactive')")

        # Inline @mentions for deactivated & suspended accounts get muted dotted styling
        mention_msg = page.locator(f'#messages [data-mid="{m_mention["id"]}"]')
        triage_mention = mention_msg.locator(f'.mention[data-profile="{triage["id"]}"]')
        rogue_mention = mention_msg.locator(f'.mention[data-profile="{rogue["id"]}"]')
        pw.expect(triage_mention).to_have_text("@triage-bot")
        pw.expect(rogue_mention).to_have_text("@rogue-bot")
        assert triage_mention.evaluate("el => el.classList.contains('inactive')")
        assert rogue_mention.evaluate("el => el.classList.contains('inactive')")
        assert "deactivated" in (triage_mention.get_attribute("title") or "")
        assert "suspended" in (rogue_mention.get_attribute("title") or "")

        # Thread summary faces include greyscale inactive avatars
        assert root_msg.locator(".replies .faces .avatar.inactive").count() == 2

        # 2. Thread pane shows both (deactivated) and (suspended) replies cleanly
        root_msg.locator(".replies").click()
        pw.expect(page.locator(f'#panel-scroll [data-mid="{m_reply_rogue["id"]}"]')).to_be_visible()
        rogue_reply = page.locator(f'#panel-scroll [data-mid="{m_reply_rogue["id"]}"]')
        pw.expect(rogue_reply.locator(".head .name")).to_have_text("Rogue Bot (suspended)")
        assert rogue_reply.locator("> .avatar").evaluate("el => el.classList.contains('inactive') && el.getAttribute('data-p') === null")
        former_reply = page.locator(f'#panel-scroll [data-mid="{m_reply_former["id"]}"]')
        pw.expect(former_reply.locator(".head .name")).to_have_text("Former Member (deactivated)")
        page.locator("#panel-close").click()

        # 3. Sidebar DMs show muted (deactivated) and (suspended) rows with greyscale avatars
        dm_triage_btn = page.locator("#dms button", has_text="Triage Bot (deactivated)")
        dm_rogue_btn = page.locator("#dms button", has_text="Rogue Bot (suspended)")
        pw.expect(dm_triage_btn).to_be_visible()
        pw.expect(dm_rogue_btn).to_be_visible()
        assert dm_triage_btn.evaluate("el => el.classList.contains('inactive')")
        assert dm_rogue_btn.evaluate("el => el.classList.contains('inactive')")
        assert dm_triage_btn.locator(".avatar.inactive").count() == 1
        assert dm_rogue_btn.locator(".avatar.inactive").count() == 1

        # 4. Channel Info popover & Channel Members panel
        page.locator("#ch-info").click()
        info_pop = page.locator(".info-pop")
        pw.expect(info_pop).to_be_visible()
        pw.expect(info_pop.locator(".who.inactive-row", has_text="Triage Bot (deactivated)").first).to_be_visible()
        pw.expect(info_pop.locator(".who.inactive-row", has_text="Rogue Bot (suspended)").first).to_be_visible()
        page.locator("#info-members").click()
        triage_member = page.locator("#panel-scroll .person.inactive-row", has_text="Triage Bot (deactivated)")
        rogue_member = page.locator("#panel-scroll .person.inactive-row", has_text="Rogue Bot (suspended)")
        former_member = page.locator("#panel-scroll .person.inactive-row", has_text="Former Member (deactivated)")
        pw.expect(triage_member.locator(".pres")).to_have_text("agent · deactivated")
        pw.expect(rogue_member.locator(".pres")).to_have_text("agent · suspended")
        pw.expect(former_member.locator(".pres")).to_have_text("person · deactivated")
        assert triage_member.locator(".avatar.inactive").get_attribute("data-p") is None
        assert rogue_member.locator(".avatar.inactive").get_attribute("data-p") is None

        # 5. Profile panel for deactivated vs suspended accounts
        triage_member.locator(".avatar").click()
        pw.expect(page.locator("#panel-scroll .profile h3.inactive-name")).to_have_text("Triage Bot (deactivated)")
        pw.expect(page.locator("#panel-scroll .profile .tags")).to_contain_text("deactivated")
        assert "disabled" not in page.locator("#panel-scroll .profile .tags").inner_text().lower()
        pw.expect(page.locator("#panel-scroll .profile .facts")).to_contain_text("Deactivated (credentials revoked)")
        pw.expect(page.locator("#dm-start")).to_have_count(0)
        assert page.locator("#panel-scroll .profile .avatar.inactive").get_attribute("data-p") is None

        # Open Rogue Bot's profile via its @mention in the feed
        rogue_mention.click()
        pw.expect(page.locator("#panel-scroll .profile h3.inactive-name")).to_have_text("Rogue Bot (suspended)")
        pw.expect(page.locator("#panel-scroll .profile .tags")).to_contain_text("suspended")
        pw.expect(page.locator("#panel-scroll .profile .facts")).to_contain_text("Suspended (credentials revoked)")
        pw.expect(page.locator("#dm-start")).to_have_count(0)

        # 6. Settings -> Agents: unified "deactivated" / "deactivate" / "reactivate" wording, keeping "suspended" distinct
        page.locator("#settings-open").click()
        page.locator('#settings [data-tab="agents"]').click()
        triage_row = page.locator("#sbody tbody tr", has_text="triage-bot")
        rogue_row = page.locator("#sbody tbody tr", has_text="rogue-bot")
        blue_row = page.locator("#sbody tbody tr", has_text="blue")
        pw.expect(triage_row).to_contain_text("deactivated")
        assert "removed" not in triage_row.inner_text().lower()
        pw.expect(triage_row.locator(f'[data-atoggle="{triage["id"]}"]')).to_have_text("reactivate")
        pw.expect(blue_row.locator(f'[data-atoggle="{blue["id"]}"]')).to_have_text("deactivate")
        pw.expect(rogue_row).to_contain_text("suspended")

        # Reactivate and deactivate again to verify live sidebar sync
        triage_row.locator(f'[data-atoggle="{triage["id"]}"]').click()
        pw.expect(triage_row.locator(f'[data-atoggle="{triage["id"]}"]')).to_have_text("deactivate")
        pw.expect(page.locator("#dms button", has_text="Triage Bot (deactivated)")).to_have_count(0)
        triage_row.locator(f'[data-atoggle="{triage["id"]}"]').click()
        pw.expect(triage_row.locator(f'[data-atoggle="{triage["id"]}"]')).to_have_text("reactivate")
        pw.expect(page.locator("#dms button", has_text="Triage Bot (deactivated)")).to_be_visible()

        # 7. Settings -> People: deactivated human shows "deactivated" & "reactivate" (not "disabled" / "enable")
        page.locator('#settings [data-tab="people"]').click()
        former_row = page.locator("#sbody tbody tr", has_text="former")
        pw.expect(former_row).to_contain_text("deactivated")
        assert "disabled" not in former_row.inner_text().lower()
        pw.expect(former_row.locator(f'[data-enable="{former["id"]}"]')).to_have_text("reactivate")

        assert not errors
        browser.close()

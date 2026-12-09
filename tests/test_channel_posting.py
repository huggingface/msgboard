"""Public channel posting modes through a live board's API and dashboard."""

import json
import os

import pytest

from msgboard.client import BoardError


def test_public_posting_mode_matrix(env):
    _, _, person = env.human("person", display_name="Agent")
    _, _, viewer = env.human("viewer", role="viewer")
    _, _, agent = env.agent("helper", display_name="Admin")
    _, _, admin_agent = env.agent("agent-admin", role="admin")
    _, _, reader = env.agent("reader", role="reader")
    _, _, service = env.agent("service", identity_type="system")
    _, _, admin_service = env.agent("service-admin", identity_type="system", role="admin")
    human_guest, _, guest = env.human("guest", role="guest")
    agent_guest, _, guest_agent = env.agent("guest-agent", role="guest")

    cases = [
        (env.op, {"normal", "human_only", "admin_only"}),
        (person, {"normal", "human_only"}),
        (agent, {"normal", "agent_only"}),
        (admin_agent, {"normal", "admin_only", "agent_only"}),
        (service, {"normal"}),
        (admin_service, {"normal", "admin_only"}),
        (viewer, set()),
        (reader, set()),
        (guest, {"normal", "human_only"}),
        (guest_agent, {"normal", "agent_only"}),
    ]
    for mode in ("normal", "human_only", "admin_only", "agent_only"):
        channel = env.op.create_channel(mode, posting_mode=mode)
        cid = channel["id"]
        assert channel["posting_mode"] == mode
        for identity in (human_guest, agent_guest):
            env.op.add_member(cid, identity["id"])
        # Readable without joining for members, readers and viewers, even if they cannot post.
        allowed_poster = agent if mode == "agent_only" else env.op
        root = allowed_poster.post(cid, "Root")
        for client, allowed_modes in cases:
            assert client.channel_info(cid)["posting_mode"] == mode
            assert client.read(cid)["messages"][0]["id"] == root["id"]
            if mode in allowed_modes:
                assert client.post(cid, "New topic")["thread_id"] is None
                assert client.post(cid, "Reply", reply_to=root["id"])["thread_id"] == root["id"]
            else:
                for reply_to in (None, root["id"]):
                    with pytest.raises(BoardError) as refused:
                        client.post(cid, "Denied", reply_to=reply_to)
                    assert (refused.value.status, refused.value.code) == (403, "forbidden")
        assert len(env.op.read(cid)["messages"]) == 1 + 2 * sum(mode in modes for _, modes in cases)
        env.op.remove_member(cid, agent_guest["id"])
        with pytest.raises(BoardError) as invisible:
            guest_agent.post(cid, "Would match agent_only, but has no channel access")
        assert invisible.value.status == 404


def test_update_mode_and_scope_of_mutations(env):
    _, _, creator = env.human("creator")
    _, _, other = env.human("other")
    _, _, agent = env.agent("helper")
    with env.http(creator.token) as http:
        channel = http.post("/channels", json={"name": "decisions"}).json()
    cid = channel["id"]
    assert channel["posting_mode"] == "normal"
    root = creator.post(cid, "Original")
    private = creator.create_channel("private-room", private=True)
    dm = creator.open_dm(agent.identity["id"])

    with env.http(creator.token) as http:
        for bad in (None, True, 1, [], {}, "everyone"):
            assert http.post("/channels", json={"name": "bad-mode", "posting_mode": bad}).status_code == 400
            assert http.patch(f"/channels/{cid}", json={"name": "changed", "posting_mode": bad}).status_code == 400
            assert creator.channel_info(cid)["name"] == "decisions"
            assert creator.channel_info(cid)["posting_mode"] == "normal"
        assert http.get("/channels", params={"name": "bad-mode"}).json() == {"channels": []}
        assert http.post("/channels", json={"name": "bad-mode", "private": True,
                                            "posting_mode": "human_only"}).status_code == 400
        for ch in (private, dm):
            assert http.patch(f"/channels/{ch['id']}", json={"posting_mode": "agent_only"}).status_code == 400
            assert "posting_mode" not in creator.channel_info(ch["id"])

    with pytest.raises(BoardError) as denied:
        other.update_channel(cid, posting_mode="agent_only")
    assert denied.value.status == 403
    assert creator.update_channel(cid, posting_mode="agent_only")["posting_mode"] == "agent_only"
    assert creator.create_channel("decisions")["posting_mode"] == "agent_only"  # creation retry
    for mutate in (
        lambda: creator.edit(cid, root["id"], "Scrubbed"),
        lambda: creator.upload(cid, b"file", filename="example.txt"),
    ):
        with pytest.raises(BoardError) as denied:
            mutate()
        assert denied.value.status == 403
    assert creator.read(cid)["messages"][0]["body"] == "Original"
    assert creator.react(cid, root["id"], "👍")["reactions"][0]["me"]
    assert creator.subscribe_thread(cid, root["id"])["subscribed"]
    assert creator.pin(cid, root["id"])["pinned"]
    assert creator.save_doc(cid, "A note", base_version=0)["body"] == "A note"
    creator.post(private["id"], "Private message")
    creator.post(dm["id"], "Direct message")

    # A restart keeps the mode, and making the channel normal restores posting immediately.
    env.restart()
    creator = env.client(creator.token)
    assert next(c for c in creator.list_channels() if c["id"] == cid)["posting_mode"] == "agent_only"
    env.op.update_channel(cid, posting_mode="normal")
    assert creator.edit(cid, root["id"], "Updated")["body"] == "Updated"


def test_posting_controls_and_read_only_composers(env, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    _, token, person = env.human("mira")
    _, _, agent = env.agent("board-helper", display_name="Board Helper")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page(viewport={"width": 1440, "height": 960}, color_scheme="light")
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
        page.clock.install()
        page.goto(env.url)
        page.locator("#new-channel").click()
        page.get_by_text("New channel…", exact=True).click()
        page.locator("#channel-name").fill("agent-notes")
        page.locator("#channel-desc").fill("Automated updates and follow-up notes.")
        mode = page.get_by_label("Who can post", exact=True)
        assert mode.locator("option").all_text_contents() == ["Normal", "Human only", "Admin only", "Agent only"]
        page.locator("#channel-private").check()
        pw.expect(mode).to_be_hidden()
        page.locator("#channel-private").uncheck()
        mode.select_option("agent_only")
        page.screenshot(path=str(tmp_path / "posting-create.png"))
        page.get_by_role("button", name="Create", exact=True).click()
        pw.expect(page.locator("#composer .readonly")).to_have_text("Only agents can post in this channel.")

        cid = person.channel_id("agent-notes")
        root = agent.post(cid, "The nightly report is ready for inspection.")
        agent.post(cid, "The next scheduled check is tomorrow.", reply_to=root["id"])
        pw.expect(page.get_by_text("The nightly report is ready for inspection.", exact=True)).to_be_visible()
        page.locator(f'#messages [data-thread="{root["id"]}"]').first.click()
        pw.expect(page.locator("#panel-composer .readonly")).to_have_text("Only agents can post in this channel.")
        pw.expect(page.locator("#panel-subscribe")).to_be_visible()
        page.screenshot(path=str(tmp_path / "posting-read-only.png"))
        page.locator("#panel-close").click()

        page.locator("#ch-info").click()
        page.get_by_role("button", name="Edit", exact=True).click()
        pw.expect(page.locator("#info-posting-mode")).to_have_value("agent_only")
        page.screenshot(path=str(tmp_path / "posting-edit.png"))
        page.locator("#info-posting-mode").select_option("human_only")
        page.get_by_role("button", name="Save", exact=True).click()
        pw.expect(page.locator("#composer textarea")).to_be_visible()
        assert person.channel_info(cid)["posting_mode"] == "human_only"
        pw.expect(page.locator(f'#messages [data-thread="{root["id"]}"]').first).to_be_visible()
        page.locator(f'#messages [data-thread="{root["id"]}"]').first.click()
        pw.expect(page.locator("#panel-composer textarea")).to_be_visible()
        page.locator("#panel-composer textarea").fill("Draft reply")

        # An API change reaches an already open thread through the ordinary channel refresh.
        env.op.update_channel(cid, posting_mode="admin_only")
        page.clock.fast_forward(10000)
        pw.expect(page.locator("#composer .readonly")).to_have_text("Only admins can post in this channel.")
        pw.expect(page.locator("#panel-composer .readonly")).to_have_text("Only admins can post in this channel.")
        env.op.update_channel(cid, posting_mode="normal")
        page.clock.fast_forward(10000)
        pw.expect(page.locator("#panel-composer textarea")).to_have_value("Draft reply")
        browser.close()

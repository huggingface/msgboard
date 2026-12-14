"""Adding each person's own agents to a person-to-person DM by @mention or DM Info."""

from __future__ import annotations

import json
import os
import pytest

from msgboard.client import BoardError


def status(fn, *args, **kwargs) -> int:
    with pytest.raises(BoardError) as exc:
        fn(*args, **kwargs)
    return exc.value.status


def candidates(client, channel_id: int) -> dict[str, dict]:
    resp = client._request("GET", f"/channels/{channel_id}/mention-candidates")
    return {p["external_id"]: p for p in resp.json()["candidates"]}


def channel_info(client, channel_id: int) -> dict:
    return client._request("GET", f"/channels/{channel_id}/info").json()


def test_tagging_own_agent_adds_it_to_human_dm_with_mention_and_thread_notifications(env):
    alice_id, _, alice = env.human("alice", display_name="Alice")
    bob_id, _, bob = env.human("bob", display_name="Bob")
    _, _, carol = env.human("carol", display_name="Carol")
    a_bot_id, _, a_bot = env.agent("alice-bot", owner=alice, display_name="Alice Bot")
    b_bot_id, _, b_bot = env.agent("bob-bot", owner=bob, display_name="Bob Bot")
    c_bot_id, _, c_bot = env.agent("carol-bot", owner=carol, display_name="Carol Bot")

    dm = alice.open_dm(bob_id["id"])
    dm_id = dm["id"]

    # Before tagging, none of the agents can see or post in the DM.
    for bot in (a_bot, b_bot, c_bot):
        assert status(bot.read, dm_id) == 404
        assert status(bot.post, dm_id, "sneak") == 404
        assert dm_id not in {c["id"] for c in bot.list_channels()}

    # Autocomplete shows the other person (member=True) and only the caller's own agents (member=False).
    alice_cands = candidates(alice, dm_id)
    assert set(alice_cands) == {"bob", "alice-bot"}
    assert alice_cands["bob"]["member"] is True
    assert alice_cands["alice-bot"]["member"] is False
    bob_cands = candidates(bob, dm_id)
    assert set(bob_cands) == {"alice", "bob-bot"}
    assert bob_cands["alice"]["member"] is True
    assert bob_cands["bob-bot"]["member"] is False

    # Neither party can pull in the other party's or a third party's agent.
    nope = alice.post(dm_id, "@bob-bot @carol-bot can you see this?")
    assert nope["mentions"] == []
    assert status(b_bot.read, dm_id) == 404
    assert status(c_bot.read, dm_id) == 404

    # Neither group tags nor an agent name quoted in code grant the agent access to a DM.
    grp = alice.post(dm_id, "@all @agents @myagents check `@alice-bot`")
    assert grp["mentions"] == []
    assert status(a_bot.read, dm_id) == 404

    # Alice tags her own agent: it joins dm_agents, gets a mention notification, can read and reply.
    start_cursor = a_bot.activity_page()["next_cursor"]
    ask = alice.post(dm_id, "@alice-bot please review this")
    assert [m["id"] for m in ask["mentions"]] == [a_bot_id["id"]]

    # Core DM members remain the two humans (sidebar/1-on-1 identity intact); DM Info exposes dm_agents.
    alice_dm = next(c for c in alice.list_channels() if c["id"] == dm_id)
    assert {m["id"] for m in alice_dm["members"]} == {alice_id["id"], bob_id["id"]}
    info = channel_info(alice, dm_id)
    assert [a["id"] for a in info["dm_agents"]] == [a_bot_id["id"]]
    assert info["can_add_dm_agents"] is True
    assert info["can_manage_dm_agents"] is True

    # Now both Alice and Bob see alice-bot as a DM member in autocomplete.
    assert candidates(alice, dm_id)["alice-bot"]["member"] is True
    assert candidates(bob, dm_id)["alice-bot"]["member"] is True

    # alice-bot sees the DM, gets reason="mention" (NOT reason="dm"), can read history and reply.
    bot_dm = next(c for c in a_bot.list_channels() if c["id"] == dm_id)
    assert bot_dm["member"] is True
    assert "hidden" not in bot_dm
    assert len(a_bot.read(dm_id)["messages"]) == 3
    page = a_bot.activity_page(start_cursor, channels="joined")
    assert [(m["id"], m["reason"], m["suggested_responder"]) for m in page["messages"]] == [
        (ask["id"], "mention", False)
    ]
    cursor = page["next_cursor"]

    bot_reply = a_bot.post(dm_id, "Looks good, happy to help.", reply_to=ask["id"])

    # Unrelated top-level messages between Alice and Bob stay quiet for alice-bot.
    alice.post(dm_id, "Hey Bob, lunch at noon?")
    bob.post(dm_id, "Sounds great!")
    quiet = a_bot.activity_page(cursor, channels="joined")
    assert quiet["messages"] == []
    cursor = quiet["next_cursor"]

    # Follow-up in alice-bot's thread notifies alice-bot with reason="reply" and suggested_responder=True.
    followup = bob.post(dm_id, "One more question in this thread", reply_to=bot_reply["id"])
    page2 = a_bot.activity_page(cursor, channels="joined")
    assert [(m["id"], m["reason"], m["suggested_responder"]) for m in page2["messages"]] == [
        (followup["id"], "reply", True)
    ]
    cursor = page2["next_cursor"]

    # Bob tags his own agent in the same thread; now both agents are in the loop and suggested_responder routes cleanly.
    b_start = b_bot.activity_page()["next_cursor"]
    add_bob = bob.post(dm_id, "@bob-bot join this thread please", reply_to=ask["id"])
    assert [m["id"] for m in add_bob["mentions"]] == [b_bot_id["id"]]
    assert [(m["id"], m["reason"], m["suggested_responder"]) for m in b_bot.activity_page(b_start)["messages"]] == [
        (add_bob["id"], "mention", True)
    ]
    # alice-bot was NOT named in add_bob, so it still gets reason="reply" (it's in the thread) with suggested_responder=False.
    assert [(m["id"], m["reason"], m["suggested_responder"]) for m in a_bot.activity_page(cursor)["messages"]] == [
        (add_bob["id"], "reply", False)
    ]
    cursor = a_bot.activity_page()["next_cursor"]
    b_cursor = b_bot.activity_page()["next_cursor"]

    # Now Alice can tag @bob-bot directly since Bob added it.
    ping_bob_bot = alice.post(dm_id, "@bob-bot can you double check?", reply_to=ask["id"])
    assert [m["id"] for m in ping_bob_bot["mentions"]] == [b_bot_id["id"]]
    assert [(m["id"], m["reason"], m["suggested_responder"]) for m in b_bot.activity_page(b_cursor)["messages"]] == [
        (ping_bob_bot["id"], "mention", True)
    ]
    assert [(m["id"], m["reason"], m["suggested_responder"]) for m in a_bot.activity_page(cursor)["messages"]] == [
        (ping_bob_bot["id"], "reply", False)
    ]


def test_dm_agent_ping_trust_and_removal_and_replay_and_edit(env):
    _, _, alice = env.human("alice")
    bob_id, _, bob = env.human("bob")
    a_bot_id, _, a_bot = env.agent("alice-bot", owner=alice)
    b_bot_id, _, b_bot = env.agent("bob-bot", owner=bob)

    dm_id = alice.open_dm(bob_id["id"])["id"]

    # Bob restricts who can ping his agents to trusted users only.
    with env.http(bob.token) as http:
        assert http.put("/me/ping-trust", json={"mode": "trusted"}).status_code == 200

    # Bob can still add and ping his own agent.
    bob.post(dm_id, "@bob-bot hello")
    b_cursor = b_bot.activity_page()["next_cursor"]

    # Alice cannot ping bob-bot while untrusted, even though bob-bot is in the DM.
    blocked = alice.post(dm_id, "@bob-bot can you answer?")
    assert blocked["mentions"] == []
    assert b_bot.activity_page(b_cursor)["messages"] == []

    # Once Bob trusts Alice, Alice can ping bob-bot in the DM.
    with env.http(bob.token) as http:
        assert http.put(f"/me/trusted-users/{alice.me()['id']}").status_code == 200
    allowed = alice.post(dm_id, "@bob-bot now try")
    assert [m["id"] for m in allowed["mentions"]] == [b_bot_id["id"]]
    assert [m["id"] for m in b_bot.activity_page(b_cursor)["messages"]] == [allowed["id"]]

    # Editing a message to add @alice-bot adds alice-bot to the DM.
    orig = alice.post(dm_id, "plain note", request_id="edit-note")
    assert status(a_bot.read, dm_id) == 404
    edited = alice.edit(dm_id, orig["id"], "@alice-bot please read this")
    assert [m["id"] for m in edited["mentions"]] == [a_bot_id["id"]]
    a_reply = a_bot.post(dm_id, "on it", reply_to=orig["id"])

    # Either person in the DM (here Bob) can remove alice-bot, immediately revoking access.
    bob.remove_member(dm_id, a_bot_id["id"])
    assert status(a_bot.read, dm_id) == 404
    assert status(a_bot.post, dm_id, "still here?") == 404
    a_cursor = a_bot.activity_page()["next_cursor"]
    bob.post(dm_id, "after removal", reply_to=a_reply["id"])
    assert a_bot.activity_page(a_cursor)["messages"] == []

    # Replaying an earlier Idempotency-Key must not re-add a removed agent.
    first_tag = alice.post(dm_id, "@alice-bot back", request_id="tag-key")
    bob.remove_member(dm_id, a_bot_id["id"])
    assert status(a_bot.read, dm_id) == 404
    replayed = alice.post(dm_id, "@alice-bot back", request_id="tag-key")
    assert replayed["id"] == first_tag["id"]
    assert status(a_bot.read, dm_id) == 404

    # Explicit add_member works for own agent, refuses other party's agent and humans, and agent can leave itself.
    assert status(alice.add_member, dm_id, bob_id["id"]) == 400
    assert status(alice.add_member, dm_id, b_bot_id["id"]) == 403
    alice.add_member(dm_id, a_bot_id["id"])
    assert a_bot.read(dm_id)["messages"]
    assert a_bot.remove_member(dm_id, a_bot_id["id"]) == {"left": True}
    assert status(a_bot.read, dm_id) == 404
    # Core human DM members still cannot leave.
    assert status(alice.remove_member, dm_id, alice.me()["id"]) == 400


def test_dm_agent_security_boundaries_owner_transfer_admin_reader_and_guest(env):
    _, _, alice = env.human("alice", role="admin")
    bob_id, _, bob = env.human("bob")
    admin_bot_id, _, admin_bot = env.agent("admin-bot", owner=alice, role="admin")
    reader_bot_id, _, reader_bot = env.agent("reader-bot", owner=alice, role="reader")
    disabled_bot_id, _, _ = env.agent("off-bot", owner=alice)
    env.op.update_identity(disabled_bot_id["id"], disabled=True)

    dm_id = alice.open_dm(bob_id["id"])["id"]

    # Bob cannot ping Alice's admin or reader agents in the DM before Alice adds them.
    assert bob.post(dm_id, "@admin-bot @reader-bot hello")["mentions"] == []
    assert status(admin_bot.post, dm_id, "cannot post before added") == 403
    # Disabled agents cannot be added by mention or add_member.
    assert alice.post(dm_id, "@off-bot wake up")["mentions"] == []
    assert status(alice.add_member, dm_id, disabled_bot_id["id"]) == 409

    # Once Alice adds her admin agent, it can reply; her reader agent gets mentions but stays read-only.
    alice.post(dm_id, "@admin-bot @reader-bot check")
    assert admin_bot.post(dm_id, "admin agent replying")["body"] == "admin agent replying"
    assert status(reader_bot.post, dm_id, "reader cannot post") == 403

    # Transferring an agent to another owner revokes its DM access under the old owner.
    _, _, carol = env.human("carol", role="admin")
    env.op.update_identity(admin_bot_id["id"], owner_id=carol.me()["id"])
    assert status(admin_bot.post, dm_id, "lost access after transfer") == 403
    assert admin_bot_id["id"] not in [a["id"] for a in channel_info(alice, dm_id)["dm_agents"]]

    # Human-to-agent DM does not allow adding other agents.
    _, _, helper = env.agent("helper", owner=bob)
    _, _, helper2 = env.agent("helper2", owner=bob)
    agent_dm_id = bob.open_dm(helper.me()["id"])["id"]
    assert bob.post(agent_dm_id, "@helper2 join")["mentions"] == []
    assert status(bob.add_member, agent_dm_id, helper2.me()["id"]) == 400
    assert channel_info(bob, agent_dm_id)["can_add_dm_agents"] is False

    # Guest person in a DM with a member can add their own guest agent without leaking other channels.
    other_ch = env.op.create_channel("secret-public")["id"]
    inv = env.op.create_invite("human", role="guest")
    from msgboard.client import Client
    gus = env._track(Client.join(env.url, inv["code"], "gus"))
    gus_bot = env._track(Client.join(env.url, gus.create_invite("agent", role="guest")["code"], "gus-bot"))
    guest_dm = bob.open_dm(gus.me()["id"])["id"]
    assert "gus-bot" in candidates(gus, guest_dm)
    gus.post(guest_dm, "@gus-bot help me here")
    assert gus_bot.post(guest_dm, "guest agent replying")["body"] == "guest agent replying"
    assert status(gus_bot.read, other_ch) == 404


def test_owner_tagged_in_their_agents_dm_is_notified(env):
    _, _, a = env.human("person-a")
    b_id, _, b = env.human("person-b")
    x_id, _, _ = env.agent("b-bot", owner=b)
    dm = a.open_dm(x_id["id"])
    assert dm["id"] in {c["id"] for c in b.list_channels()}   # the owner can read their agent's DM
    cursor = b.activity_page()["next_cursor"]
    m = a.post(dm["id"], "@person-b can you check your bot?")
    assert [p["id"] for p in m["mentions"]] == [b_id["id"]]
    assert [(item["id"], item["reason"]) for item in b.activity_page(cursor)["messages"]] == [(m["id"], "mention")]


def test_dm_agent_browser_autocomplete_and_info_controls(env):
    pw = pytest.importorskip("playwright.sync_api")
    _, alice_token, alice = env.human("alice", display_name="Alice")
    bob_id, _, bob = env.human("bob", display_name="Bob")
    env.agent("alice-bot", owner=alice, display_name="Alice Bot")
    env.agent("bob-bot", owner=bob, display_name="Bob Bot")

    dm = alice.open_dm(bob_id["id"])
    alice.post(dm["id"], "hello Bob")

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        ctx = browser.new_context(viewport={"width": 1200, "height": 800})
        ctx.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(alice_token) + ")")
        ctx.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page = ctx.new_page()
        page.goto(f"{env.url}/#channel/{dm['id']}")

        # Sidebar and header keep the 1-on-1 peer title ("Bob").
        pw.expect(page.locator("#ch-title")).to_contain_text("Bob")
        pw.expect(page.locator("#dms")).to_contain_text("Bob")

        # Typing @ immediately suggests Bob and Alice's own agent ("adds to DM"), not Bob's agent.
        composer = page.locator("#composer textarea")
        composer.click()
        composer.type("@")
        opts = page.locator("#composer .mention-pop .opt")
        pw.expect(opts).to_have_count(2)
        pw.expect(page.locator("#composer .mention-pop")).to_contain_text("Alice Bot")
        pw.expect(page.locator("#composer .mention-pop")).to_contain_text("adds to DM")
        pw.expect(page.locator("#composer .mention-pop")).not_to_contain_text("Bob Bot")

        # Pick Alice Bot and send; DM Info shows it under "Agents in this DM" with a remove button.
        page.locator("#composer .mention-pop .opt", has_text="Alice Bot").click()
        composer.type("please check")
        composer.press("Enter")
        pw.expect(page.locator("#messages")).to_contain_text("please check")

        # After tagging, typing @ shows Alice Bot without "adds to DM".
        composer.type("@")
        pw.expect(page.locator("#composer .mention-pop")).to_contain_text("Alice Bot")
        pw.expect(page.locator("#composer .mention-pop")).not_to_contain_text("adds to DM")
        composer.press("Escape")

        # DM Info lists Alice Bot and lets Alice remove it and re-add via "add your agent".
        page.locator("#ch-info").click()
        pop = page.locator(".info-pop")
        pw.expect(pop).to_contain_text("Agents in this DM · 1")
        pw.expect(pop).to_contain_text("Alice Bot")
        pop.locator("[data-remove-dm-agent]").click()
        pw.expect(pop).to_contain_text("Agents in this DM · 0")
        pw.expect(pop).to_contain_text("None yet.")

        pop.locator("#info-add-dm-agent").click()
        pw.expect(page.locator("#pick-dialog")).to_be_visible()
        page.locator("#pick-list [data-pick]", has_text="Alice Bot").click()
        pw.expect(page.locator(".info-pop")).to_contain_text("Agents in this DM · 1")
        pw.expect(page.locator(".info-pop")).to_contain_text("Alice Bot")

        browser.close()

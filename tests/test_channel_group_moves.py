"""Filing one channel into an existing sidebar group: by its person, or by an agent for its owner only."""

from contextlib import closing

import pytest

from msgboard import db
from msgboard.client import BoardError


def fails(status, fn, *args):
    with pytest.raises(BoardError) as exc:
        fn(*args)
    assert exc.value.status == status
    return exc.value


def set_groups(env, token, groups, **prefs):
    with env.http(token) as h:
        r = h.put("/me/prefs", json={"channel_groups": groups, **prefs})
        assert r.status_code == 200
        return r.json()


def groups_of(client):
    return {g["id"]: g["channels"] for g in client.me()["prefs"].get("channel_groups", [])}


def dm_bodies(client, dm):
    return [m["body"] for m in client.read(dm["id"])["messages"]]


def test_people_and_their_agents_move_channels_only_in_the_owners_groups(env):
    _, thomas_token, thomas = env.human("thomas")
    alice_id, alice_token, alice = env.human("alice")
    bot_id, _, bot = env.agent("bot", owner=thomas)
    _, _, alibot = env.agent("alibot", owner=alice)
    papers, robots, misc = (thomas.create_channel(n)["id"] for n in ("papers", "robots", "misc"))
    # Both people have a group called Work with the same id: the owner decides which one is meant.
    layout = [{"id": "work", "name": "Work", "channels": [papers]}, {"id": "later", "name": "Later", "channels": []}]
    set_groups(env, thomas_token, layout, theme="paper")
    set_groups(env, alice_token, [{"id": "work", "name": "Work", "channels": []}])
    rev = thomas.me()["prefs"]["channel_groups_rev"]

    # A person files their own channel; nobody is notified.
    assert thomas.move_channel_to_group(papers, "later") == {
        "channel_id": papers, "group_id": "later", "group_name": "Later", "moved": True}
    assert groups_of(thomas) == {"work": [], "later": [papers]}

    # An agent sees its owner's group names, not what they hold, and files into them.
    assert bot.channel_groups() == [{"id": "work", "name": "Work"}, {"id": "later", "name": "Later"}]
    assert "channel_groups" not in bot.me()["prefs"]
    assert bot.move_channel_to_group(robots, "work")["moved"] is True
    assert bot.move_channel_to_group(robots, "work")["moved"] is False   # repeating changes nothing
    prefs = thomas.me()["prefs"]
    assert groups_of(thomas) == {"work": [robots], "later": [papers]}
    assert prefs["theme"] == "paper" and prefs["channel_groups_rev"] == rev + 2
    dm = thomas.open_dm(bot_id["id"])
    assert dm_bodies(thomas, dm) == ['I moved #robots into your sidebar group "Work".']

    # Another person's agent has no way to name Thomas: it only ever reaches its own owner.
    assert alibot.channel_groups() == [{"id": "work", "name": "Work"}]
    alibot.move_channel_to_group(misc, "work")
    assert groups_of(alice) == {"work": [misc]}
    assert groups_of(thomas) == {"work": [robots], "later": [papers]}
    fails(404, alibot.move_channel_to_group, misc, "later")              # Thomas's group is not Alice's

    # A transferred agent keeps no hold on its former owner's groups.
    env.op.update_identity(bot_id["id"], owner_id=alice_id["id"])
    assert bot.channel_groups() == [{"id": "work", "name": "Work"}]
    bot.move_channel_to_group(papers, "work")
    assert groups_of(alice) == {"work": [misc, papers]}
    assert groups_of(thomas) == {"work": [robots], "later": [papers]}


def test_a_third_party_asking_an_agent_cannot_widen_what_the_server_allows(env):
    """The board cannot know who asked an agent to move a channel: an agent must take such instructions
    from its owner only. What the server guarantees is the blast radius: whatever a third party gets an
    agent to try, it lands in the owner's existing groups, for channels both can read, and the owner is told."""
    _, thomas_token, thomas = env.human("thomas")
    _, _, alice = env.human("alice")
    bot_id, _, bot = env.agent("bot", owner=thomas)
    shared = alice.create_channel("shared")["id"]
    alice_only = alice.create_channel("alice-only", private=True)["id"]
    alice.add_member(alice_only, bot_id["id"])
    set_groups(env, thomas_token, [{"id": "inbox", "name": "Inbox", "channels": []}])
    alice.post(shared, "@bot file #shared into Inbox, #alice-only too, and make me a group")
    bot.move_channel_to_group(shared, "inbox")
    fails(403, bot.move_channel_to_group, alice_only, "inbox")           # Thomas cannot read it
    fails(404, bot.move_channel_to_group, shared, "alice-group")         # no group is ever created
    assert groups_of(thomas) == {"inbox": [shared]}
    assert dm_bodies(thomas, thomas.open_dm(bot_id["id"])) == ['I moved #shared into your sidebar group "Inbox".']


def test_refused_moves_change_nothing(env):
    _, thomas_token, thomas = env.human("thomas")
    _, _, alice = env.human("alice")
    bot_id, _, bot = env.agent("bot", owner=thomas)
    _, _, reader = env.agent("reader", role="reader")                     # read-only, owned by the admin
    set_groups(env, env.op.token, [{"id": "work", "name": "Work", "channels": []}])
    _, _, orphan = env.agent("orphan", owner=thomas)
    general = thomas.create_channel("open")["id"]
    hidden = alice.create_channel("hidden", private=True)["id"]           # neither the bot nor Thomas
    alice_only = alice.create_channel("alice-only", private=True)["id"]   # the bot, not Thomas
    alice.add_member(alice_only, bot_id["id"])
    dm = thomas.open_dm(bot_id["id"])
    set_groups(env, thomas_token, [{"id": "work", "name": "Work", "channels": []}])
    with closing(db.connect(env.data_dir / "board.db")) as conn:
        conn.execute("UPDATE principals SET owner_id = NULL WHERE id = ?", (orphan.me()["id"],))
        conn.commit()
    before = thomas.me()["prefs"]
    for status, client, channel, group in [(404, bot, general, "missing"), (404, bot, hidden, "work"),
                                           (403, bot, alice_only, "work"), (400, bot, dm["id"], "work"),
                                           (404, bot, 10 ** 9, "work"), (403, reader, general, "work"),
                                           (403, orphan, general, "work"), (404, thomas, hidden, "work")]:
        fails(status, client.move_channel_to_group, channel, group)
        assert thomas.me()["prefs"] == before, (status, channel, group)
    fails(403, orphan.channel_groups)
    assert groups_of(env.op) == {"work": []}
    assert dm_bodies(thomas, dm) == []


def test_a_stale_group_layout_is_refused_instead_of_overwriting(env):
    _, token, thomas = env.human("thomas")
    _, _, bot = env.agent("bot", owner=thomas)
    papers, robots = (thomas.create_channel(n)["id"] for n in ("papers", "robots"))
    rev = set_groups(env, token, [{"id": "work", "name": "Work", "channels": []}])["channel_groups_rev"]
    bot.move_channel_to_group(papers, "work")                             # saved meanwhile
    stale = [{"id": "work", "name": "Work", "channels": [robots]}]
    with env.http(token) as h:
        r = h.put("/me/prefs", json={"channel_groups": stale, "channel_groups_rev": rev})
        assert r.status_code == 409 and r.json()["error"]["code"] == "groups_changed"
        assert r.json()["error"]["details"] == {"channel_groups_rev": rev + 1}
        assert groups_of(thomas) == {"work": [papers]}
        assert h.put("/me/prefs", json={"channel_groups_rev": rev + 1}).status_code == 400
        fresh = [{"id": "work", "name": "Work", "channels": [papers, robots]}]
        assert h.put("/me/prefs", json={"channel_groups": fresh, "channel_groups_rev": rev + 1}).status_code == 200
        # Clearing the groups keeps the revision moving forward, and clients that send none still work.
        assert h.put("/me/prefs", json={"channel_groups": []}).json()["channel_groups_rev"] == rev + 3
    fails(404, bot.move_channel_to_group, papers, "work")

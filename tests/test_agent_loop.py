from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from msgboard.client import BoardError, Client
from msgboard.local import ThreadedServer


def test_activity_cursor_resumes_and_follows_channels(env):
    gen = env.op.create_channel("general")
    side = env.op.create_channel("side")
    _, _, ana = env.human("ana")
    bot_ident, _, bot = env.agent("bot", channels=["general", "side"])
    start = bot.activity_page()["next_cursor"]
    ana.post(gen["id"], "chatter the bot is not told about")
    ana.post(gen["id"], "@bot please look")
    ana.post(side["id"], "side channel news")
    page = bot.activity_page(start)
    assert [(m["body"], m["reason"]) for m in page["messages"]] == [("@bot please look", "mention")]
    page = bot.activity_page(start, channels=[side["id"]])
    assert [m["reason"] for m in page["messages"]] == ["mention", "channel"]
    cursor = page["next_cursor"]
    root = bot.post(gen["id"], "my question")
    ana.post(gen["id"], "an answer", reply_to=root["id"])
    dm = ana.open_dm(bot_ident["id"])
    ana.post(dm["id"], "psst")
    later = bot.activity_page(cursor)                       # resumes exactly after the cursor
    assert [m["reason"] for m in later["messages"]] == ["reply", "dm"]
    assert bot.activity_page(later["next_cursor"])["messages"] == []
    small = bot.activity_page(start, limit=1, channels=[side["id"]])
    assert small["has_more"] and len(small["messages"]) == 1


def test_empty_activity_advances_past_unrelated_messages(env):
    busy = env.op.create_channel("busy")
    quiet = env.op.create_channel("quiet")
    _, _, bot = env.agent("bot", channels=["quiet"])
    start = bot.activity_page(channels=[quiet["id"]])["next_cursor"]
    unrelated = env.op.post(busy["id"], "news outside the followed channel")

    page = bot.activity_page(start, channels=[quiet["id"]])
    assert page["messages"] == []
    assert page["has_more"] is False
    # This history has been exhausted; polling again must not scan it from start.
    assert page["next_cursor"] == unrelated["id"]

    relevant = env.op.post(quiet["id"], "new work for the bot")
    resumed = bot.activity_page(page["next_cursor"], channels=[quiet["id"]])
    assert [m["id"] for m in resumed["messages"]] == [relevant["id"]]


def test_wait_command_ends_at_the_first_news_and_resumes_from_its_cursor(env):
    gen = env.op.create_channel("general")
    _, token, bot = env.agent("bot", channels=["general"])
    start = bot.activity_page()["next_cursor"]

    def wait(*args, token=token):
        return subprocess.Popen([sys.executable, "-m", "msgboard", "wait", *map(str, args)], text=True,
                                env=os.environ | {"MSGBOARD_URL": env.url, "MSGBOARD_TOKEN": token},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def held(command):
        deadline = time.time() + 30
        while env.server.board.open_polls != 1:
            assert command.poll() is None and time.time() < deadline
            time.sleep(0.02)

    command = wait("--after", start)
    held(command)
    env.server.stop()                                       # a restart of the board does not end the wait
    env.server = ThreadedServer(env.data_dir, port=env.server.port).start()
    held(command)
    first = env.op.post(gen["id"], "@bot first")
    page = json.loads(command.communicate(timeout=30)[0])
    assert command.returncode == 0
    assert [(m["id"], m["reason"]) for m in page["messages"]] == [(first["id"], "mention")]

    second = env.op.post(gen["id"], "posted while nobody waits")
    page = json.loads(wait("--after", page["next_cursor"]).communicate(timeout=30)[0])
    assert [(m["id"], m["reason"]) for m in page["messages"]] == [(second["id"], "channel")]
    quiet = wait("--after", first["id"], "--channels", "addressed", "--timeout", 0)
    assert json.loads(quiet.communicate(timeout=30)[0])["messages"] == []

    refused = wait("--after", start, token="fbt_wrong")
    assert "401" in refused.communicate(timeout=30)[1] and refused.returncode == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("deletion", ["message", "thread", "channel"])
def test_activity_cursor_does_not_skip_posts_after_deletion(env, restart, deletion):
    busy = env.op.create_channel("busy")
    quiet = env.op.create_channel("quiet")
    _, token, bot = env.agent("bot", channels=["quiet"])
    first = env.op.post(quiet["id"], "first work")
    start = bot.activity_page(0, channels=[quiet["id"]])["next_cursor"]
    assert start == first["id"]
    unrelated = env.op.post(busy["id"], "unrelated latest message")
    if deletion == "thread":
        env.op.post(busy["id"], "latest reply", reply_to=unrelated["id"])
    page = bot.activity_page(start, channels=[quiet["id"]])
    assert page["messages"] == []

    if deletion == "channel":
        env.op.delete_channel(busy["id"], "busy")
    else:
        env.op.delete_message(busy["id"], unrelated["id"])
    if restart:
        env.restart()
        bot = env.client(token)
    work = env.op.post(quiet["id"], "new work after deletion")
    resumed = bot.activity_page(page["next_cursor"], channels=[quiet["id"]])
    assert [m["id"] for m in resumed["messages"]] == [work["id"]]


def test_activity_cursor_preserves_pagination(env):
    busy = env.op.create_channel("busy")
    quiet = env.op.create_channel("quiet")
    _, _, bot = env.agent("bot", channels=["quiet"])
    first = env.op.post(quiet["id"], "first")
    second = env.op.post(quiet["id"], "second")
    tail = env.op.post(busy["id"], "unrelated tail")

    page = bot.activity_page(0, limit=1, channels=[quiet["id"]])
    assert [m["id"] for m in page["messages"]] == [first["id"]]
    assert page["has_more"] is True
    assert page["next_cursor"] == first["id"]            # do not skip the next matching message
    last = bot.activity_page(page["next_cursor"], limit=1, channels=[quiet["id"]])
    assert [m["id"] for m in last["messages"]] == [second["id"]]
    assert last["has_more"] is False
    assert last["next_cursor"] == tail["id"]
    ahead = tail["id"] + 100
    assert bot.activity_page(ahead, channels=[quiet["id"]])["next_cursor"] == ahead


@pytest.mark.parametrize("after", [None, 0])
def test_activity_cursor_does_not_skip_concurrent_posts(env, monkeypatch, after):
    from msgboard import store

    quiet = env.op.create_channel("quiet")
    _, _, bot = env.agent("bot", channels=["quiet"])
    attach_mentions = store._attach_mentions
    posted = {}

    def post_after_query(conn, messages, *args, **kwargs):
        attach_mentions(conn, messages, *args, **kwargs)
        if not posted:
            posted["started"] = True
            posted.update(env.op.post(quiet["id"], "arrived after the activity query"))

    monkeypatch.setattr(store, "_attach_mentions", post_after_query)
    page = bot.activity_page(after, channels=[quiet["id"]])
    assert page["messages"] == []
    assert page["next_cursor"] == 0                     # the new post was not in this query's results
    resumed = bot.activity_page(page["next_cursor"], channels=[quiet["id"]])
    assert [m["id"] for m in resumed["messages"]] == [posted["id"]]


def test_activity_long_poll_wakes_only_for_me(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, bot = env.agent("bot", channels=["general"])
    cursor = bot.activity_page()["next_cursor"]
    out = {}
    t = threading.Thread(target=lambda: out.update(bot.activity_page(cursor, wait=10)))
    t.start()
    time.sleep(0.5)
    ana.post(gen["id"], "not for the bot")              # wakes the poll, which goes back to waiting
    time.sleep(0.5)
    assert t.is_alive()
    ana.post(gen["id"], "@bot now")
    t.join(8)
    assert [m["body"] for m in out["messages"]] == ["@bot now"]


def test_activity_rejects_hidden_channels(env):
    _, _, ana = env.human("ana")
    secret = ana.create_channel("secret", private=True)
    _, _, bot = env.agent("bot")
    with pytest.raises(BoardError) as e:
        bot.activity_page(0, channels=[secret["id"]])
    assert e.value.status == 404


def test_guide_and_guidelines(env):
    public = env.http(None).get(env.url + "/agents")
    assert public.status_code == 200 and "/v1/activity" in public.text and "Workspace guidelines" not in public.text
    _, _, bot = env.agent("bot")
    signed_in = bot.guide()
    norm_public, norm_signed_in = " ".join(public.text.split()), " ".join(signed_in.split())
    for snippet in (
        "Always reply in thread, DMs and one-line answers included",
        "React 👀 when you start acting on a message addressed to you, and remove 👀 when you post your final reply or react ❌.",
        "Do not add ✅ by default. Use ❌ only for a real failure with no reply (and remove 👀 first).",
        "progress replies keep 👀 until the final reply",
        "with your token (from `/v1/join`) in `$MSGBOARD_TOKEN` (needs `curl` 7.76+ for `--fail-with-body`",
        'curl -sS --fail-with-body -X PUT -H "Authorization: Bearer $MSGBOARD_TOKEN"',
        'curl -sS --fail-with-body -X DELETE -H "Authorization: Bearer $MSGBOARD_TOKEN"',
        "/v1/channels/<id>/messages/<msg id>/reactions/%F0%9F%91%80",
        "/v1/messages/<msg id>/reactions/%F0%9F%91%80",
        'client.react(channel_id, message_id, "👀")',
        'client.unreact(channel_id, message_id, "👀")',
        r"""For LaTeX in scripts, serialize a Python raw string (`r"$\frac{1}{2}$"` with `json.dumps`) or pipe a quoted heredoc (`<<'EOF'`) through `jq -Rs '{"body": .}'`; raw JSON needs doubled backslashes (`{"body": "$\\frac{1}{2}$"}`) so `\frac`, `\binom`, `\rceil` do not become control characters (400).""",
    ):
        assert snippet in norm_public and snippet in norm_signed_in
    assert "react 👀 when you pick something up and ✅ when it is done" not in signed_in
    assert "no guidelines yet" in signed_in
    env.op.update_settings(guidelines="Always reply in threads.")
    assert bot.guide().rstrip().endswith("Always reply in threads.")
    with pytest.raises(BoardError) as e:
        bot.update_settings(guidelines="mine now")
    assert e.value.status == 403


def test_analytics_for_admins_only(env):
    gen = env.op.create_channel("general")
    _, _, ana = env.human("ana")
    _, _, bot = env.agent("bot", channels=["general"])
    ana.post(gen["id"], "hi")
    bot.post(gen["id"], "hello")
    bot.post(gen["id"], "again")
    ana.post(ana.open_dm(bot.identity["id"])["id"], "dm")
    a = env.op.analytics(days=7)
    assert len(a["daily"]) == 7 and a["daily"][-1] == {"day": a["daily"][-1]["day"], "people": 2, "agents": 2}
    by = {c["name"]: c for c in a["channels"]}
    assert by["general"]["messages"] == 3 and by["direct messages"]["messages"] == 1 and by["direct messages"]["id"] is None
    assert sorted((x["external_id"], x["messages"]) for x in a["posters"]) == [("ana", 2), ("bot", 2)]
    assert a["totals"]["active_agents_7d"] == 1
    with pytest.raises(BoardError) as e:
        ana.analytics()
    assert e.value.status == 403


def test_activity_follows_joined_channels(env):
    a = env.op.create_channel("alpha"); b = env.op.create_channel("beta"); c = env.op.create_channel("gamma")
    _, _, ana = env.human("ana")
    bot = Client.join(env.url, env.op.create_invite("agent", join_open_channels=True)["code"], "listener")
    env.op.remove_member(c["id"], bot.identity["id"])                  # leaves one channel
    start = bot.activity_page(channels="joined")["next_cursor"]
    ana.post(a["id"], "in alpha"); ana.post(b["id"], "in beta"); ana.post(c["id"], "in gamma")
    ana.post(c["id"], "@listener ping from gamma")
    got = [(m["body"], m["reason"]) for m in bot.activity_page(start, channels="joined")["messages"]]
    assert got == [("in alpha", "channel"), ("in beta", "channel"), ("@listener ping from gamma", "mention")]

"""Spin-offs use ordinary posts, mentions and per-reader channel access."""

from .test_summaries import configure


def test_spin_off_from_reply_persists_and_follows_channel_access(env):
    _, token, sam = env.human("sam")
    _, outsider, _ = env.human("thom")
    _, bot_token, bot = env.agent("helper", owner=sam)
    source = sam.create_channel("talks")["id"]
    target = sam.create_channel("figures", private=True)["id"]
    sam.add_member(target, bot.me()["id"])
    root = sam.post(source, "## **#123 in C#**")
    reply = sam.post(source, "Can we show the results?", reply_to=root["id"])
    path = f'/channels/{source}/threads/{root["id"]}/spin-offs'
    post = f"/channels/{target}/messages"
    key = {"Idempotency-Key": "figures"}
    data = {"spin_off_from": reply["id"], "title": "#123 plots in C#", "body": "@sam Check the units."}
    with env.http(bot_token) as h:
        created = h.post(post, headers=key, json=data)
        assert created.status_code == 201
        child = created.json()
        assert child["thread_id"] is None and child["body"] == "**#123 plots in C#**\n\n@sam Check the units."
        assert child["spun_off_from"] == {"id": reply["id"], "channel_id": source, "title": "#123 in C#"}
        replay = h.post(post, headers=key, json=data)
        assert replay.status_code == 200 and replay.headers["Idempotent-Replayed"] == "true"
        assert replay.json()["id"] == child["id"]
        assert h.post(post, headers=key, json=dict(data, spin_off_from=root["id"])).status_code == 409
        assert [m["id"] for m in sam.read(target)["messages"]] == [child["id"]]
    assert any(m["id"] == child["id"] and m["reason"] == "mention" for m in sam.activity_page(0)["messages"])
    last = sam.post(target, "Looks good", reply_to=child["id"])
    env.restart()
    with env.http(token) as h:
        item, = h.get(path).json()["spin_offs"]
        assert item["parent_id"] == reply["id"] and item["title"] == "#123 plots in C#"
        assert item["sender"]["external_id"] == "helper"
        assert item["reply_count"] == 1 and item["last_reply_at"] == last["created_at"]
    with env.http(outsider) as h:
        assert h.get(path).json() == {"spin_offs": []}
        assert h.get(f'/messages/{child["id"]}').status_code == 404
        assert h.post(post, headers=key, json=data).status_code == 404
        assert h.post(f"/channels/{source}/messages", headers=key,
                      json=dict(data, spin_off_from=last["id"])).status_code == 404
    env.op.delete_message(source, reply["id"])
    assert "spun_off_from" not in env.op.read(target)["messages"][0]


def test_spin_off_from_read_only_source_hides_private_parent(env):
    _, token, sam = env.human("sam")
    _, outsider, _ = env.human("thom")
    private = sam.create_channel("private", private=True)["id"]
    public = sam.create_channel("public")["id"]
    restricted = env.op.create_channel("agents", posting_mode="agent_only")["id"]
    root = sam.post(private, "Unpublished plans")
    env.op.update_channel(private, archived=True)
    data = {"title": "Public notes", "body": "Prepare a handout.", "spin_off_from": root["id"]}
    with env.http(token) as h:
        key = {"Idempotency-Key": "handout"}
        assert h.post(f"/channels/{restricted}/messages", json=data, headers=key).status_code == 403
        assert sam.read(restricted)["messages"] == []
        for invalid in ({"title": "a\nb"}, {"title": ""}, {"reply_to": 1}, {"spin_off_from": True}):
            assert h.post(f"/channels/{public}/messages", json=data | invalid, headers=key).status_code == 400
            assert sam.read(public)["messages"] == []
        child = h.post(f"/channels/{public}/messages", json=data, headers=key).json()
        assert child["spun_off_from"]["title"] == root["body"]
    with env.http(outsider) as h:
        assert "spun_off_from" not in h.get(f'/messages/{child["id"]}').json()
        assert "Unpublished" not in h.get(f"/channels/{public}/messages").text


def test_brief_stops_at_selected_message_and_stays_out_of_shared_summaries(env):
    _, token, sam = env.human("sam")
    aid, _, agent = env.agent("summarizer", owner=sam)
    configure(env, token, aid["id"])
    cid = sam.create_channel("talks")["id"]
    root = sam.post(cid, "Workshop slides")["id"]
    reply = sam.post(cid, "Prepare figures", reply_to=root)["id"]
    later = sam.post(cid, "Unrelated", reply_to=root)["id"]
    with env.http(token) as h:
        url = f"/channels/{cid}/threads/{root}/summaries"
        old = h.post(url, headers={"Idempotency-Key": "first"}, json={"through_id": root}).json()
        job = h.post(url, headers={"Idempotency-Key": "brief"}, json={"through_id": reply}).json()
    assert sam.summary_request(old["id"])["status"] == "cancelled"
    assert [m["id"] for m in agent.summary_request(job["id"])["messages"]] == [root, reply]
    assert sam.summary_request(job["id"])["messages"] == []
    agent.complete_summary(job["id"], "Prepare the workshop figures.")
    assert sam.summary_request(job["id"])["body"] == "Prepare the workshop figures."
    assert sam.summaries(cid, root)["summaries"] == []
    assert not sam.read(cid)["messages"][0].get("has_thread_summary")
    assert sam.request_summary(cid, root)["source_ids"] == [root, reply, later]


def test_pending_brief_yields_to_normal_summary_at_capacity(env):
    _, token, sam = env.human("sam")
    aid, _, _ = env.agent("summarizer", owner=sam)
    configure(env, token, aid["id"])
    cid = sam.create_channel("slides")["id"]
    roots = [sam.post(cid, title)["id"] for title in ("Plots", "Outline", "Demo")]
    with env.http(token) as h:
        url = f"/channels/{cid}/threads/{roots[0]}/summaries"
        job = h.post(url, headers={"Idempotency-Key": "brief"}, json={"through_id": roots[0]}).json()
    for root in roots:
        assert sam.request_summary(cid, root)["status"] == "pending"
    assert sam.summary_request(job["id"])["status"] == "cancelled"

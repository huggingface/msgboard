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
        assert child["thread_id"] is None and child["body"] == data["body"]
        assert child["spin_off_title"] == data["title"]
        assert child["spun_off_from"] == {"id": reply["id"], "channel_id": source, "title": "#123 in C#"}
        replay = h.post(post, headers=key, json=data)
        assert replay.status_code == 200 and replay.headers["Idempotent-Replayed"] == "true"
        assert replay.json()["id"] == child["id"]
        assert h.post(post, headers=key, json=dict(data, spin_off_from=root["id"])).status_code == 409
        assert [m["id"] for m in sam.read(target)["messages"]] == [child["id"]]
    mention, = [m for m in sam.activity_page(0)["messages"] if m["id"] == child["id"]]
    assert mention["reason"] == "mention" and mention["spin_off_title"] == data["title"]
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
    with env.http(bot_token) as h:
        replay = h.post(post, headers=key, json=data)
        assert replay.status_code == 200 and replay.json()["id"] == child["id"]
        assert "spun_off_from" not in replay.json()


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
        automatic = h.post(f"/channels/{public}/messages", json={"spin_off_from": root["id"]},
                           headers={"Idempotency-Key": "automatic"})
        assert automatic.status_code == 201
        assert automatic.json()["spin_off_title"] == automatic.json()["body"] == "Spin-off"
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
    aid, _, agent = env.agent("summarizer", owner=sam)
    configure(env, token, aid["id"])
    cid = sam.create_channel("slides")["id"]
    roots = [sam.post(cid, title)["id"] for title in ("Plots", "Outline", "Demo")]
    with env.http(token) as h:
        url = f"/channels/{cid}/threads/{roots[0]}/summaries"
        job = h.post(url, headers={"Idempotency-Key": "brief"}, json={"through_id": roots[0]}).json()
        child = h.post(f"/channels/{cid}/messages", headers={"Idempotency-Key": "spin"},
                       json={"spin_off_from": roots[0]}).json()
    automatic = spin_job(agent, child["id"])
    for root in roots:
        assert sam.request_summary(cid, root)["status"] == "pending"
    assert sam.summary_request(job["id"])["status"] == "cancelled"
    assert sam.summary_request(automatic)["status"] == "cancelled"


def spin_job(agent, after):
    dm, = [m for m in agent.activity_page(after, wait=5)["messages"] if m["reason"] == "dm"]
    return int(dm["body"].split("#", 1)[1].split(":")[0])


def test_one_click_quotes_then_summarizes_without_editing_the_root(env):
    _, token, sam = env.human("sam")
    _, other, thom = env.human("thom", display_name="Thom")
    aid, _, agent = env.agent("summarizer", owner=sam)
    configure(env, token, aid["id"])
    cid = sam.create_channel("talks")["id"]
    root = sam.post(cid, "Workshop slides")["id"]
    source = thom.post(cid, "  Which charts?\n@sam " + "Example " * 90, reply_to=root)["id"]
    sam.post(cid, "Later topic", reply_to=root)
    with env.http(token) as h:
        r = h.post(f"/channels/{cid}/messages", headers={"Idempotency-Key": "charts"}, json={"spin_off_from": source})
        assert r.status_code == 201
        child = r.json()
        assert child["spin_off_title"] == "Which charts?"
        assert child["body"].startswith("> **Thom**\n> Which charts?\n> @sam") and child["body"].endswith("…")
        assert not child["mentions"]
        jid = spin_job(agent, child["id"])
        assert agent.summary_request(jid)["source_ids"] == [root, source]
        assert not sam.summaries(cid, root)["summaries"]
        for _ in range(2):
            agent.complete_summary(jid, "## **#123 in C#**\n\nCompare the last two runs.", model="demo")
        post, brief = sam.read(cid)["messages"][-2:]
        assert post["body"] == child["body"] and post["spin_off_title"] == "#123 in C#"
        assert brief["reply_to"] == child["id"] and brief["sender"]["id"] == aid["id"]
        assert brief["body"] == "Compare the last two runs."
        item, = h.get(f"/channels/{cid}/threads/{root}/spin-offs").json()["spin_offs"]
        assert item["title"] == post["spin_off_title"] and item["reply_count"] == 1
    rename = f'/messages/{child["id"]}/spin-off'
    with env.http(other) as h:
        assert h.patch(rename, json={"title": "Mine"}).status_code == 403
    with env.http(env.operator_token) as h:
        assert h.patch(rename, json={"title": "Revised"}).status_code == 200
        assert h.get(f'/messages/{child["id"]}').json()["spin_off_title"] == "Revised"
    match, = sam.search("Which charts is:root")["messages"]
    assert match["id"] == child["id"] and match["spin_off_title"] == "Revised"
    sam.pin(cid, child["id"])
    with env.http(token) as h:
        pin, = h.get(f"/channels/{cid}/pins").json()["pins"]
        assert pin["spin_off_title"] == "Revised"


def test_spin_off_rename_failure_and_deletion_while_pending(env):
    _, token, sam = env.human("sam")
    aid, _, agent = env.agent("summarizer", owner=sam)
    configure(env, token, aid["id"])
    cid = sam.create_channel("talks")["id"]
    root = sam.post(cid, "Workshop slides")["id"]
    with env.http(token) as h:
        def start(key, **fields):
            res = h.post(f"/channels/{cid}/messages", headers={"Idempotency-Key": key},
                         json={"spin_off_from": root, **fields})
            assert res.status_code == 201
            mid = res.json()["id"]
            return mid, spin_job(agent, mid)

        child, job = start("rename")
        assert h.patch(f"/messages/{child}/spin-off", json={"title": "My title"}).status_code == 200
        agent.complete_summary(job, "Late title\n\nHere is the brief.")
        post, brief = sam.read(cid)["messages"][-2:]
        assert post["spin_off_title"] == "My title" and brief["body"] == "Here is the brief."

        child, job = start("failure")
        agent.fail_summary(job, "Unavailable")
        last = sam.read(cid)["messages"][-1]
        assert last["id"] == child and last["spin_off_title"] == "Workshop slides"

        child, job = start("custom", body="My own brief")
        agent.complete_summary(job, "Charts\n\nIgnored")
        last = sam.read(cid)["messages"][-1]
        assert last["body"] == "My own brief" and last["spin_off_title"] == "Charts"

        child, job = start("delete", title="My title")
        env.op.delete_message(cid, child)
        assert agent.summary_request(job)["status"] == "cancelled"


def test_spin_off_title_without_summarizer_post_access(env):
    _, token, sam = env.human("sam")
    aid, _, agent = env.agent("summarizer", owner=sam)
    configure(env, token, aid["id"])
    cid = env.op.create_channel("talks", posting_mode="human_only")["id"]
    private = sam.create_channel("slides", private=True)["id"]
    source = sam.post(cid, "Which charts should we use?")["id"]
    with env.http(token) as h:
        for dest in (cid, private):
            child = h.post(f"/channels/{dest}/messages", headers={"Idempotency-Key": f"charts-{dest}"},
                           json={"spin_off_from": source}).json()
            job = spin_job(agent, child["id"])
            result = agent.complete_summary(job, "Workshop charts\n\nCompare the latest runs.")
            assert result["status"] == "ready"
            last = sam.read(dest)["messages"][-1]
            assert last["id"] == child["id"] and last["spin_off_title"] == "Workshop charts"


def test_spin_off_does_not_copy_public_source_to_guests(env):
    _, token, sam = env.human("sam")
    guest, guest_token, visitor = env.human("visitor", role="guest")
    aid, _, agent = env.agent("summarizer", owner=sam)
    configure(env, token, aid["id"])
    source = sam.create_channel("internal")["id"]
    target = sam.create_channel("workshop", private=True)["id"]
    sam.add_member(target, guest["id"])
    sam.add_member(target, aid["id"])
    root = sam.post(source, "Unpublished figures")["id"]
    with env.http(token) as h:
        child = h.post(f"/channels/{target}/messages", headers={"Idempotency-Key": "guest"},
                       json={"spin_off_from": root}).json()
        # A same-channel spin-off is safe and gives us an observable end to the DM queue.
        local = sam.post(target, "Public slides")["id"]
        other = h.post(f"/channels/{target}/messages", headers={"Idempotency-Key": "local"},
                       json={"spin_off_from": local}).json()
    job = spin_job(agent, child["id"])
    assert agent.summary_request(job)["source_ids"] == [local]
    with env.http(guest_token) as h:
        assert h.get(f"/messages/{root}").status_code == 404
    hidden, _, visible = visitor.read(target)["messages"]
    assert hidden["body"] == hidden["spin_off_title"] == "Spin-off" and "spun_off_from" not in hidden
    assert visible["id"] == other["id"] and "Public slides" in visible["body"]

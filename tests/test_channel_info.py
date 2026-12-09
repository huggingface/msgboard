from __future__ import annotations

import pytest

from msgboard.client import BoardError


def test_channel_info_and_rename(env):
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    ch = ana.create_channel("plans", description="old")
    ana.post(ch["id"], "one")
    root = bob.post(ch["id"], "two")
    ana.post(ch["id"], "three", reply_to=root["id"])
    info = bob.channel_info(ch["id"])
    assert (info["messages"], info["threads"], info["created_by"]["external_id"]) == (3, 1, "ana")
    assert [(x["external_id"], x["messages"]) for x in info["posters"]] == [("ana", 2), ("bob", 1)]
    assert info["audience"] == "everyone" and not info["can_edit"] and not info["can_archive"]
    with pytest.raises(BoardError) as e:
        bob.update_channel(ch["id"], name="mine")
    assert e.value.status == 403
    out = ana.update_channel(ch["id"], name="roadmap", description="  where we go  ")
    assert (out["name"], out["description"]) == ("roadmap", "where we go")
    env.op.create_channel("taken")
    with pytest.raises(BoardError) as e:
        ana.update_channel(ch["id"], name="taken")
    assert e.value.status == 409
    with pytest.raises(BoardError) as e:
        bob.update_channel(ch["id"], archived=True)        # only admins and the creator archive
    assert e.value.status == 403
    assert env.op.update_channel(ch["id"], archived=True)["archived"] is True
    assert env.op.update_channel(ch["id"], archived=False)["archived"] is False


def test_creators_archive_and_admins_delete(env, tmp_path):
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    ch = ana.create_channel("scratch")
    assert ana.channel_info(ch["id"])["can_archive"] and not ana.channel_info(ch["id"])["can_delete"]
    assert ana.update_channel(ch["id"], archived=True)["archived"] is True       # the creator can archive
    with pytest.raises(BoardError) as e:
        bob.update_channel(ch["id"], archived=False)
    assert e.value.status == 403
    ana.update_channel(ch["id"], archived=False)
    root = ana.post(ch["id"], "findable needle")
    rep = bob.post(ch["id"], "reply", reply_to=root["id"])
    ana.mark_thread_read(ch["id"], root["id"], rep["seq"])                       # a thread read points at the root
    bob.react(ch["id"], root["id"], "👍")
    ana.save_doc(ch["id"], "doc", base_version=0)
    att = ana.upload(ch["id"], b"hello", filename="a.txt", content_type="text/plain")
    ana.post(ch["id"], "file", attachments=[att["id"]])
    inv = env.op.create_invite("agent", role="guest", channels=[ch["id"]])
    assert len(ana.search("needle")["messages"]) == 1
    with pytest.raises(BoardError) as e:
        ana.delete_channel(ch["id"], "scratch")                                     # admins only
    assert e.value.status == 403
    with pytest.raises(BoardError) as e:
        env.op.delete_channel(ch["id"], "wrong name")
    assert e.value.status == 400
    out = env.op.delete_channel(ch["id"], "scratch")
    assert (out["deleted"], out["messages"], out["files"]) == ("scratch", 3, 1)
    assert all(c["name"] != "scratch" for c in ana.list_channels())
    assert ana.search("needle")["messages"] == []
    assert env.http(ana.token).get(f"/messages/{root['id']}").status_code == 404
    assert not list((env.data_dir / "blobs" / "objects").rglob(att["id"] + "*"))
    assert [i for i in env.op.invites() if i["id"] == inv["id"]][0]["channels"] == []
    assert env.op.create_channel("scratch")["name"] == "scratch"                    # the name is free again


def test_channel_order_preference(env):
    _, _, ana = env.human("ana")
    a = env.op.create_channel("alpha"); b = env.op.create_channel("beta")
    http = env.http(ana.token)
    assert ana.me()["prefs"] == {}
    assert http.put("/me/prefs", json={"channel_order": [b["id"], a["id"], b["id"]]}).json() == {"channel_order": [b["id"], a["id"]]}
    assert ana.me()["prefs"]["channel_order"] == [b["id"], a["id"]]            # follows the account, any device
    assert http.put("/me/prefs", json={"channel_order": "nope"}).status_code == 400
    assert http.put("/me/prefs", json={"theme": "dark"}).status_code == 400
    assert http.put("/me/prefs", json={"channel_order": []}).json() == {}
    groups = [{"id": "work", "name": "  Work  ", "channels": [b["id"], a["id"]], "collapsed": True},
              {"id": "empty", "name": "Later"}]
    saved = http.put("/me/prefs", json={"channel_groups": groups, "hide_archived": True}).json()
    assert saved == {"channel_groups": [dict(groups[0], name="Work"),
                                       dict(groups[1], channels=[], collapsed=False)], "hide_archived": True,
                     "channel_groups_rev": 1}
    assert env.client(ana.token).me()["prefs"] == saved  # another device, same personal layout
    assert env.op.me()["prefs"] == {}                   # never changes someone else's sidebar
    invalid_groups = [None, {}, "work", [{}], [1], [dict(groups[0], id="bad id")],
                      [dict(groups[0], name=" ")], [dict(groups[0], name="x" * 81)],
                      [dict(groups[0], name="a\nb")], [dict(groups[0], collapsed=1)],
                      [dict(groups[0], channels="1")], [dict(groups[0], channels=[True])],
                      [dict(groups[0], channels=[0])], [dict(groups[0], channels=[2**63])],
                      [dict(groups[0], channels=[a["id"], a["id"]])],
                      [groups[0], groups[0]], [groups[0], dict(groups[0], id="other")],
                      [dict(groups[0], extra=True)],
                      [{"id": str(i), "name": "group"} for i in range(51)],
                      [dict(groups[0], channels=list(range(1, 1002)))]]
    for invalid in invalid_groups:
        # Invalid combined updates must not save any of their other preferences either.
        assert http.put("/me/prefs", json={"channel_groups": invalid, "hide_archived": False}).status_code == 400
        assert ana.me()["prefs"] == saved
    env.restart()
    assert env.client(ana.token).me()["prefs"] == saved
    with env.http(ana.token) as after_restart:
        cleared = after_restart.put("/me/prefs", json={"channel_groups": []}).json()
        assert cleared == {"hide_archived": True, "channel_groups_rev": 2}   # the revision outlives the groups


def test_member_flag_and_show_private_preference(env):
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    pub = env.op.create_channel("open")
    priv = ana.create_channel("secret", private=True)
    dm = ana.open_dm(bob.me()["id"])
    seen = {c["id"]: c["member"] for c in env.op.list_channels()}
    assert seen[priv["id"]] is False                                          # admin sees it, but is not in it
    assert {c["id"]: c["member"] for c in ana.list_channels()}[priv["id"]] is True
    assert seen[dm["id"]] is False
    http = env.http(env.op.token)
    assert http.put("/me/prefs", json={"show_private": True}).json() == {"show_private": True}
    assert http.put("/me/prefs", json={"show_private": "yes"}).status_code == 400
    assert http.put("/me/prefs", json={"show_private": False}).json() == {}
    assert http.put("/me/prefs", json={"tab_color": "#2563eb"}).json() == {"tab_color": "#2563eb"}
    assert http.put("/me/prefs", json={"tab_color": "blue"}).status_code == 400
    assert http.put("/me/prefs", json={"tab_color": "#123456"}).status_code == 400   # only the offered colours
    assert http.put("/me/prefs", json={"tab_color": None}).json() == {}
    assert http.put("/me/prefs", json={"theme": "ledger", "theme_colors": {"ledger": "rust"}}).json() == {
        "theme": "ledger", "theme_colors": {"ledger": "rust"}}
    for bad in ({"theme": "neon"}, {"theme": 3}, {"theme_colors": {"neon": "rust"}}, {"theme_colors": {"ledger": "#b4441a"}},
                {"theme_colors": ["rust"]}):                                         # only the offered themes and colours
        assert http.put("/me/prefs", json=bad).status_code == 400
        assert http.get("/me").json()["prefs"] == {"theme": "ledger", "theme_colors": {"ledger": "rust"}}
    assert http.put("/me/prefs", json={"theme": None, "theme_colors": None}).json() == {}
    assert http.put("/me/prefs", json={"line_limit": True}).json() == {"line_limit": True}
    for bad in ({"line_limit": "yes"}, {"line_limit": 1}, {"line_limit": None}):                # true or false only
        assert http.put("/me/prefs", json=bad).status_code == 400
    assert http.put("/me/prefs", json={"line_limit": False}).json() == {}
    assert http.put("/me/prefs", json={"appearance": "dark"}).json() == {"appearance": "dark"}
    for bad in ({"appearance": "system"}, {"appearance": "Dark"}, {"appearance": True}):  # light, dark or null only
        assert http.put("/me/prefs", json=bad).status_code == 400
    assert http.put("/me/prefs", json={"appearance": None}).json() == {}
    assert pub["id"] in seen


def test_mark_all_read_clears_channels_dms_and_threads(env):
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    ch = ana.create_channel("busy")
    root = bob.post(ch["id"], "a question")
    ana.post(ch["id"], "an answer", reply_to=root["id"])            # bob's thread now has a reply for him
    ana.post(ch["id"], "@bob look")
    dm = ana.open_dm(bob.me()["id"]); ana.post(dm["id"], "hi bob")
    before = {c["id"]: c for c in bob.list_channels()}
    assert before[ch["id"]]["for_me"] >= 2 and before[dm["id"]]["for_me"] == 1
    assert bob.mark_all_read()["channels"] >= 2
    after = {c["id"]: c for c in bob.list_channels()}
    for cid in (ch["id"], dm["id"]):
        assert (after[cid]["unread"], after[cid]["for_me"], after[cid]["threads_for_me"]) == (0, 0, 0)
    assert not any(m["unread"] for m in bob.activity_page()["messages"])
    ana.post(ch["id"], "@bob one more")                              # new messages count again
    assert {c["id"]: c for c in bob.list_channels()}[ch["id"]]["for_me"] == 1


def test_sidebar_visibility_preferences(env):
    http = env.http(env.op.token)
    _, _, other = env.human("other")
    for key in ("hide_archived", "hide_unjoined"):
        assert http.put("/me/prefs", json={key: True}).json() == {key: True}
        assert env.op.me()["prefs"][key] is True
        for bad in [1, 0, "yes", None, []]:
            assert http.put("/me/prefs", json={key: bad}).status_code == 400
            assert env.op.me()["prefs"][key] is True
        assert other.me()["prefs"] == {}
        expected = {"hide_unjoined": False} if key == "hide_unjoined" else {}
        assert http.put("/me/prefs", json={key: False}).json() == expected
        assert env.op.me()["prefs"] == expected


def test_hidden_dms_preference_and_auto_unhide(env):
    _, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    _, _, clara = env.human("clara")
    agent_info, _, agent = env.agent("helper", owner=ana)
    pub = env.op.create_channel("general")
    dm_bob = ana.open_dm(bob.me()["id"])
    dm_clara = ana.open_dm(clara.me()["id"])
    dm_agent = ana.open_dm(agent_info["id"])
    dm_other = bob.open_dm(clara.me()["id"])
    http = env.http(ana.token)

    # Full-list PUT /v1/me/prefs deduplication, isolation, validation, and GET /v1/channels exposure.
    saved = http.put("/me/prefs", json={"hidden_dms": [dm_bob["id"], dm_clara["id"], dm_bob["id"]]}).json()
    assert saved == {"hidden_dms": [dm_bob["id"], dm_clara["id"]]}
    assert env.client(ana.token).me()["prefs"] == saved
    assert bob.me()["prefs"] == {}
    listed = {c["id"]: c for c in ana.list_channels()}
    assert listed[dm_bob["id"]]["hidden"] is True
    assert listed[dm_clara["id"]]["hidden"] is True
    assert listed[dm_agent["id"]]["hidden"] is False
    assert "hidden" not in listed[pub["id"]]
    # Admins observing a DM they are not a member of do not get a `hidden` flag and cannot hide it.
    op_listed = {c["id"]: c for c in env.op.list_channels()}
    assert "hidden" not in op_listed[dm_other["id"]]
    with env.http(env.op.token) as op_http:
        assert op_http.put(f"/dms/{dm_other['id']}/hidden").status_code == 403
        assert op_http.put(f"/dms/{pub['id']}/hidden").status_code == 400

    # Invalid hidden_dms payloads are rejected atomically without changing saved prefs.
    for invalid in ("nope", 123, {}, [True], ["1"], [0], [-5], [2**63], list(range(1, 1002))):
        assert http.put("/me/prefs", json={"hidden_dms": invalid, "hide_archived": True}).status_code == 400
        assert ana.me()["prefs"] == saved
    assert http.put("/me/prefs", json={"hidden_dms": []}).json() == {}

    # Atomic per-DM hide/unhide preserves concurrent writes from other clients and server auto-unhides.
    ana_b = env.client(ana.token)
    assert ana.hide_dm(dm_bob["id"]) == {"channel_id": dm_bob["id"], "hidden": True, "hidden_dms": [dm_bob["id"]]}
    assert ana.hide_dm(dm_bob["id"])["hidden_dms"] == [dm_bob["id"]]  # idempotent
    # Two clients independently hiding A and B keep both hidden.
    assert ana_b.hide_dm(dm_clara["id"]) == {
        "channel_id": dm_clara["id"], "hidden": True, "hidden_dms": [dm_bob["id"], dm_clara["id"]],
    }
    # Auto-unhide on new message in A is preserved when a stale client hides C.
    bob.post(dm_bob["id"], "wake up bob dm", request_id="dm-race-1")
    assert ana.hide_dm(dm_agent["id"])["hidden_dms"] == [dm_clara["id"], dm_agent["id"]]
    assert ana.unhide_dm(dm_agent["id"])["hidden_dms"] == [dm_clara["id"]]
    assert ana.unhide_dm(dm_clara["id"]) == {"channel_id": dm_clara["id"], "hidden": False, "hidden_dms": []}

    # Unread DM hidden by ana stays hidden & unread; replay and POST /v1/dms do NOT unhide it.
    ana.mark_read(dm_bob["id"], 1)
    bob.post(dm_bob["id"], "first unread", request_id="dm-req-1")
    ana.hide_dm(dm_bob["id"])
    ana.hide_dm(dm_clara["id"])
    after_hide = {c["id"]: c for c in ana.list_channels()}
    assert after_hide[dm_bob["id"]]["hidden"] is True
    assert after_hide[dm_bob["id"]]["unread"] == 1
    assert after_hide[dm_bob["id"]]["for_me"] == 1
    bob.post(dm_bob["id"], "first unread", request_id="dm-req-1")  # idempotent replay
    assert {c["id"]: c for c in ana.list_channels()}[dm_bob["id"]]["hidden"] is True
    ana.open_dm(bob.me()["id"])  # POST /v1/dms (used by Tasks tab) must not unhide
    assert {c["id"]: c for c in ana.list_channels()}[dm_bob["id"]]["hidden"] is True

    # A new (non-replayed) message auto-unhides only that DM for its members.
    root = bob.post(dm_bob["id"], "brand new message", request_id="dm-req-2")
    after_new = {c["id"]: c for c in ana.list_channels()}
    assert after_new[dm_bob["id"]]["hidden"] is False
    assert after_new[dm_bob["id"]]["unread"] == 2
    assert after_new[dm_clara["id"]]["hidden"] is True

    # Thread replies: default/subscribed threads and @mentions unhide; unsubscribed threads do not
    # unhide the unsubscribed member, though the author's own reply still unhides for the author.
    ana.hide_dm(dm_bob["id"])
    bob.post(dm_bob["id"], "reply in default thread", reply_to=root["id"])
    assert {c["id"]: c for c in ana.list_channels()}[dm_bob["id"]]["hidden"] is False
    ana.subscribe_thread(dm_bob["id"], root["id"], subscribed=False)
    ana.hide_dm(dm_bob["id"])
    bob.post(dm_bob["id"], "quiet reply in unsubscribed thread", reply_to=root["id"])
    assert {c["id"]: c for c in ana.list_channels()}[dm_bob["id"]]["hidden"] is True
    bob.post(dm_bob["id"], "@ana ping in unsubscribed thread", reply_to=root["id"])
    assert {c["id"]: c for c in ana.list_channels()}[dm_bob["id"]]["hidden"] is False
    ana.hide_dm(dm_bob["id"])
    ana.post(dm_bob["id"], "author reply in unsubscribed thread", reply_to=root["id"])
    assert {c["id"]: c for c in ana.list_channels()}[dm_bob["id"]]["hidden"] is False

    # Tasks change notices are real DM messages posted by the agent, so delivering one unhides the DM.
    ana.hide_dm(dm_agent["id"])
    assert {c["id"]: c for c in ana.list_channels()}[dm_agent["id"]]["hidden"] is True
    agent.put_task("notice-unhide", "Deliver task notice")
    notices = []
    for _ in range(15):
        notices = ana.read(dm_agent["id"], after=0, wait=1)["messages"]
        if notices:
            break
    assert notices and "I updated your tasks" in notices[0]["body"]
    assert {c["id"]: c for c in ana.list_channels()}[dm_agent["id"]]["hidden"] is False

    # Clearing via None removes the preference key cleanly.
    assert http.put("/me/prefs", json={"hidden_dms": None}).json() == {}

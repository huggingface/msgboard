"""Personal pinned threads are navigation shortcuts, not subscriptions or channel pins."""

import pytest

from msgboard import db
from msgboard.client import BoardError

from .conftest import init_board


def test_personal_thread_pins_visibility_paging_and_read_state(env):
    _, token, ana = env.human("ana")
    _, _, bob = env.human("bob")
    _, _, read_only = env.human("viewer", role="viewer")
    public = bob.create_channel("public-threads")
    private = bob.create_channel("private-threads", private=True)
    roots = [bob.post(public["id"], f"Discussion {i}") for i in range(3)]
    hidden = bob.post(private["id"], "Private discussion")
    bob.post(private["id"], "Private reply", reply_to=hidden["id"])
    reply = bob.post(public["id"], "A reply", reply_to=roots[0]["id"])
    for root in roots:
        result = ana.pin_thread(public["id"], root["id"])
        assert result["pinned"] and not result["subscribed"]
        assert ana.pin_thread(public["id"], root["id"]) == result  # retry is idempotent
    assert bob.pinned_threads()["messages"] == []
    assert ana.activity() == []
    assert next(c for c in ana.list_channels() if c["id"] == public["id"])["member"] is False
    assert bob.pins(public["id"]) == []
    first = ana.pinned_threads(limit=2)
    second = ana.pinned_threads(limit=2, before=first["next_cursor"])
    assert [m["id"] for m in first["messages"] + second["messages"]] == [r["id"] for r in reversed(roots)]
    assert first["has_more"] and not second["has_more"]
    saved = second["messages"][0]
    assert saved["body"] == roots[0]["body"] and saved["channel"]["name"] == "public-threads"
    assert saved["pinned_unread"] == 1
    with env.http(token) as h:
        assert h.get('/me/threads?summary=true').json() == {"count": 3, "unread": 1}
        for cid, tid in [(public["id"], reply["id"]), (public["id"], hidden["id"]), (private["id"], hidden["id"])]:
            for method in ["PUT", "DELETE"]:
                assert h.request(method, f"/channels/{cid}/threads/{tid}/pin").status_code == 404
        for bad in [0, -1, 2**63]:
            assert h.put(f"/channels/{public['id']}/threads/{bad}/pin").status_code == 400
        for params in [{"limit": 0}, {"limit": 201}, {"before": 0}, {"before": 2**63}]:
            assert h.get('/me/threads', params=params).status_code == 422
    assert ana.mark_thread_read(public["id"], roots[0]["id"], reply["seq"])["for_me"] == 0
    assert ana.pinned_threads()["messages"][-1]["pinned_unread"] == 0
    ana.subscribe_thread(public["id"], roots[0]["id"])
    ana.pin_thread(public["id"], roots[0]["id"], False)
    assert ana.thread_subscription(public["id"], roots[0]["id"])["subscribed"]
    ana.subscribe_thread(public["id"], roots[0]["id"], False)
    ana.pin_thread(public["id"], roots[0]["id"])
    later = bob.post(public["id"], "Quiet but visibly new in saved threads", reply_to=roots[0]["id"])
    assert ana.activity() == []
    assert next(m for m in ana.pinned_threads()["messages"] if m["id"] == roots[0]["id"])["pinned_unread"] == 1
    read_only.pin_thread(public["id"], roots[0]["id"])
    assert len(read_only.pinned_threads()["messages"]) == 1
    with pytest.raises(BoardError):
        read_only.post(public["id"], "Still read-only")
    bob.add_member(private["id"], ana.me()["id"])
    ana.pin_thread(private["id"], hidden["id"])
    with env.http(token) as h:
        assert h.get('/me/threads?summary=true').json() == {"count": 4, "unread": 2}
    bob.remove_member(private["id"], ana.me()["id"])
    assert hidden["id"] not in [m["id"] for m in ana.pinned_threads()["messages"]]
    with env.http(token) as h:
        assert h.get('/me/threads?summary=true').json() == {"count": 3, "unread": 1}
    bob.add_member(private["id"], ana.me()["id"])
    assert hidden["id"] in [m["id"] for m in ana.pinned_threads()["messages"]]
    env.op.delete_message(public["id"], roots[1]["id"])
    assert roots[1]["id"] not in [m["id"] for m in ana.pinned_threads()["messages"]]
    env.restart()
    ana = env.client(token)
    saved = ana.pinned_threads()["messages"]
    assert {m["id"] for m in saved} == {roots[0]["id"], roots[2]["id"], hidden["id"]}
    assert next(m for m in saved if m["id"] == roots[0]["id"])["replies"]["last_at"] == later["created_at"]


def test_thread_pin_migration_keeps_existing_board(env):
    channel = env.op.create_channel("migration")
    root = env.op.post(channel["id"], "Existing message")
    env.server.stop()
    with db.connect(env.data_dir / "board.db") as conn:
        conn.execute("DROP TABLE thread_pin_delegates")
        conn.execute("DROP TABLE spin_offs")
        conn.execute("DROP TABLE dm_agents")
        conn.execute("DROP TABLE message_progress")
        conn.execute("DROP TABLE trusted_users")
        conn.execute("ALTER TABLE principals DROP COLUMN ping_trust_mode")
        conn.execute("ALTER TABLE principals DROP COLUMN listen_to_everyone")
        conn.execute("DROP TABLE summary_receipts")
        conn.execute("DROP TABLE summary_requests")
        conn.execute("DROP TABLE personal_thread_pins")
        conn.execute("ALTER TABLE channels DROP COLUMN posting_mode")
        conn.execute("PRAGMA user_version=34")
        conn.commit()
    init_board(env.data_dir)
    env.restart()
    assert env.op.read(channel["id"])["messages"][0]["body"] == "Existing message"
    env.op.pin_thread(channel["id"], root["id"])
    assert env.op.pinned_threads()["messages"][0]["id"] == root["id"]
    with db.connect(env.data_dir / "board.db") as conn:
        assert db.schema_version(conn) == db.SCHEMA_VERSION
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert list(env.data_dir.glob(f'board.db.pre-v{db.SCHEMA_VERSION}-*.bak'))

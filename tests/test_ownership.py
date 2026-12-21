"""Agents are owned by people: an agent that another agent invited belongs to the person at the top of the chain."""

import json
import os
import tempfile

import pytest

from msgboard import db
from msgboard.client import BoardError


def profile(env, client, pid):
    return env.http(client.token).get(f"/principals/{pid}/profile").json()


def test_agent_invited_by_an_agent_is_owned_by_its_person(env):
    me = env.op.me()
    mgr_ident, _, mgr = env.agent("mgr", role="admin")                 # an admin agent, owned by the operator
    assert mgr_ident["owner"]["id"] == me["id"]
    worker_ident, _, _ = env.agent("worker", owner=mgr)                 # invited by the agent ...
    assert worker_ident["owner"]["id"] == me["id"]                      # ... but owned by the person
    p = profile(env, env.op, worker_ident["id"])
    assert p["owner"]["id"] == me["id"]
    assert p["created_by"]["id"] == mgr_ident["id"]                     # the inviting agent stays on record
    assert worker_ident["id"] in [a["id"] for a in profile(env, env.op, me["id"])["agents"]]
    assert worker_ident["id"] not in [a["id"] for a in profile(env, env.op, mgr_ident["id"]).get("agents") or []]


def test_owner_check_uses_the_person_at_the_top(env):
    _, _, ana = env.human("ana", role="admin")
    ana_id = ana.me()["id"]
    _, _, mgr = env.agent("ana-mgr", owner=ana, role="admin")
    worker_ident, _, worker = env.agent("ana-worker", owner=mgr, role="admin")   # an admin agent needs an admin owner
    assert worker_ident["owner"]["id"] == ana_id
    worker.me()
    env.op.update_identity(ana_id, role="member")                       # ana is no longer an admin
    with pytest.raises(BoardError) as e:
        worker.me()
    assert e.value.status == 401


def test_admin_transfer_preserves_agent_and_moves_owner_permissions(env):
    old_id, old_token, old = env.human("old")
    new_id, new_token, new = env.human("new")
    agent_id, agent_token, agent = env.agent("worker", owner=old)
    cid = old.create_channel("work")["id"]
    for client in [new, agent]:
        old.add_member(cid, client.me()["id"])
    root = agent.post(cid, "Existing history stays with this identity")
    with env.http(old_token) as h:
        assert h.put('/me/prefs', json={'summary_agent_id': agent_id['id']}).status_code == 200
    pending = old.request_summary(cid, root['id'])
    old_task = agent.put_task('before-transfer', "Old owner's private task")
    old_link = old.create_invite('agent')
    for caller in [old, new, agent]:
        with pytest.raises(BoardError) as e:
            caller.update_identity(agent_id['id'], owner_id=new_id['id'])
        assert e.value.status == 403
    _, _, guest = env.human('guest-owner', role='guest')
    viewer_id, _, _ = env.human('viewer-owner', role='viewer')
    disabled_id, _, _ = env.human('inactive')
    env.op.update_identity(disabled_id['id'], disabled=True)
    for owner_id in [None, True, '1', 1.5, 0, -1, 1 << 64, 999999, agent_id['id'], guest.me()['id'], viewer_id['id'], disabled_id['id']]:
        with pytest.raises(BoardError) as e:
            env.op.update_identity(agent_id['id'], owner_id=owner_id, display_name='must not change')
        assert e.value.status in (400, 404)
        assert agent.me()['owner']['id'] == old_id['id']
        assert agent.me()['display_name'] is None
    with pytest.raises(BoardError):
        env.op.update_identity(new_id['id'], owner_id=old_id['id'])
    result = env.op.update_identity(agent_id['id'], owner_id=new_id['id'])
    assert result['owner']['id'] == new_id['id']
    assert old.summaries(cid, root['id'])['summaries'][0]['status'] == 'cancelled'
    assert agent.token == agent_token and agent.me()['id'] == agent_id['id']
    assert agent.me()['owner']['id'] == new_id['id']
    with env.http(None) as h:
        r = h.post('/join', json={'code': old_link['code'], 'name': 'worker'})
        assert r.status_code == 409 and r.json()['error']['code'] == 'identity_owner_changed'
        # The old person's generic invite still works for their other agents.
        r = h.post('/join', json={'code': old_link['code'], 'name': 'another-worker'})
        assert r.status_code == 201 and r.json()['principal']['owner']['id'] == old_id['id']
    assert agent.me()['owner']['id'] == new_id['id']  # rejoin did not rotate its credential
    assert agent.read(cid)['messages'][0]['id'] == root['id']
    assert cid in [ch['id'] for ch in agent.list_channels()]
    with pytest.raises(BoardError) as e:
        old.update_identity(agent_id['id'], display_name='no longer mine')
    assert e.value.status == 403
    new.update_identity(agent_id['id'], display_name='Still the same worker')
    new_task = agent.put_task('after-transfer', "New owner's private task")
    assert new.task(new_task['id'])['id'] == new_task['id']
    with pytest.raises(BoardError) as e:
        agent.task(old_task['id'])
    assert e.value.status == 404
    for caller, token in [(old, old_token), (new, new_token)]:
        with env.http(token) as h:
            r = h.get('/summary-agents');assert r.status_code == 200
            assert (agent_id['id'] in [a['id'] for a in r.json()['agents']]) == (caller is new)
    with pytest.raises(BoardError):
        agent.summary_request(pending['id'])
    with pytest.raises(BoardError):
        agent.complete_summary(pending['id'], 'Old assignment must not follow the transfer')
    with env.http(new_token) as h:
        assert h.put('/me/prefs', json={'summary_agent_id': agent_id['id']}).status_code == 200
    fresh = new.request_summary(cid, root['id'])
    assert fresh['id'] != pending['id']
    env.op.update_identity(agent_id['id'], owner_id=new_id['id'])
    assert agent.summary_request(fresh['id'])['messages'][0]['id'] == root['id']
    agent.complete_summary(fresh['id'], 'Same worker, new owner')
    conn = db.connect(env.data_dir / 'board.db')
    try:
        detail = conn.execute("SELECT detail FROM audit_log WHERE target = ? AND action = 'principal.update' AND detail LIKE '%previous_owner_id%' ORDER BY id LIMIT 1", (f'principal:{agent_id["id"]}',)).fetchone()[0]
    finally:
        conn.close()
    assert json.loads(detail) == {'owner_id': new_id['id'], 'previous_owner_id': old_id['id']}
    elevated_id, _, elevated = env.agent('elevated', role='admin')
    delegated = elevated.create_invite('agent')
    with pytest.raises(BoardError) as e:
        env.op.update_identity(elevated_id['id'], owner_id=new_id['id'])
    assert e.value.status == 400
    env.op.update_identity(elevated_id['id'], owner_id=new_id['id'], role='member')
    assert elevated.me()['owner']['id'] == new_id['id']
    with env.http(None) as h:
        r = h.post('/join', json={'code': delegated['code'], 'name': 'unapproved-worker'})
        assert r.status_code == 410


def test_long_chains_reach_the_person_and_loops_are_refused():
    from msgboard import store
    from msgboard.errors import ApiError
    path = os.path.join(tempfile.mkdtemp(), "board.db")
    conn = db.connect(path)
    db.migrate(conn, path)
    add = lambda name, kind, owner: conn.execute(
        "INSERT INTO principals (issuer, external_id, identity_type, role, created_at, owner_id) VALUES ('t', ?, ?, 'member', 0, ?)",
        (name, kind, owner)).lastrowid
    row = lambda pid: conn.execute("SELECT * FROM principals WHERE id = ?", (pid,)).fetchone()
    person = prev = add("person", "user", None)
    for i in range(25):
        prev = add(f"deep-{i}", "agent", prev)
    assert store._human_owner(conn, row(prev))["id"] == person
    x = add("loop-x", "agent", None); y = add("loop-y", "agent", x)
    conn.execute("UPDATE principals SET owner_id = ? WHERE id = ?", (y, x))
    with pytest.raises(ApiError):
        store._human_owner(conn, row(x))
    with pytest.raises(ApiError):
        store._human_owner(conn, row(add("top-agent", "agent", None)))
    conn.close()


def test_migration_moves_agent_owned_agents_to_their_person():
    path = os.path.join(tempfile.mkdtemp(), "board.db")
    conn = db.connect(path)
    db.migrate(conn, path)
    add = lambda name, kind, owner: conn.execute(
        "INSERT INTO principals (issuer, external_id, identity_type, role, created_at, owner_id) VALUES ('t', ?, ?, 'member', 0, ?)",
        (name, kind, owner)).lastrowid
    person = add("person", "user", None)
    a = add("agent-a", "agent", person)
    b = add("agent-b", "agent", a)          # owned by an agent
    c = add("agent-c", "agent", b)          # owned by an agent that is owned by an agent
    lone = add("lone", "agent", None)       # no owner at all: left alone
    prev = person                           # a 25-level chain still reaches its person
    for i in range(25):
        prev = add(f"deep-{i}", "agent", prev)
    deep = prev
    x = add("loop-x", "agent", None)        # a loop with no person: left as it is
    y = add("loop-y", "agent", x)
    conn.execute("UPDATE principals SET owner_id = ? WHERE id = ?", (y, x))
    orphan_top = add("orphan-top", "agent", None)
    orphan = add("orphan", "agent", orphan_top)   # ends at an agent: not re-parented to it
    for table in ("thread_pin_delegates", "spin_offs", "dm_agents", "message_progress", "trusted_users", "summary_receipts", "summary_requests", "personal_thread_pins", "message_pins", "thread_subscriptions", "task_receipts", "task_sources", "task_notices", "task_items", "task_orders"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("ALTER TABLE principals DROP COLUMN ping_trust_mode")
    conn.execute("ALTER TABLE principals DROP COLUMN listen_to_everyone")
    conn.execute("ALTER TABLE channels DROP COLUMN posting_mode")
    conn.execute("PRAGMA user_version=25")   # replay the v26 ownership migration
    conn.execute("DROP TABLE channel_imports")
    conn.execute("DELETE FROM settings WHERE key = 'transfer_board_id'")
    conn.close()
    conn = db.connect(path)
    assert db.migrate(conn, path) == db.SCHEMA_VERSION
    owner = dict(conn.execute("SELECT id, owner_id FROM principals").fetchall())
    assert (owner[a], owner[b], owner[c], owner[lone]) == (person, person, person, None)
    assert owner[deep] == person
    assert (owner[x], owner[y]) == (y, x) and owner[orphan] == orphan_top
    conn.close()

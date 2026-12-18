"""Agents a person allows can pin and unpin threads in that person's Threads page, and nothing more."""

from contextlib import closing

import pytest

from msgboard import db
from msgboard.client import BoardError


def _status(fn) -> int:
    with pytest.raises(BoardError) as e:
        fn()
    return e.value.status


def test_allowed_agent_pins_for_a_person(env):
    ana_id, ana_token, ana = env.human("ana")
    _, _, bob = env.human("bob")
    helper_id, _, helper = env.agent("helper", owner=bob)
    stranger_id, _, stranger = env.agent("stranger", owner=bob)
    public = bob.create_channel("pin-for-public")
    root = bob.post(public["id"], "Worth keeping")
    reply = bob.post(public["id"], "A reply", reply_to=root["id"])

    # Nobody is allowed by default; refusals are 403 whether or not the person or thread exist.
    assert ana.pin_delegates() == []
    assert _status(lambda: helper.pin_thread(public["id"], root["id"], for_user="ana")) == 403
    assert _status(lambda: helper.pin_thread(public["id"], 2**62, for_user=ana_id["id"])) == 403
    assert _status(lambda: helper.pin_thread(public["id"], root["id"], for_user="nobody-here")) == 403
    assert _status(lambda: helper.pin_thread(public["id"], root["id"], for_user="\u00b2")) == 403  # not an ASCII id

    # Only people manage their own list, and only agents can be on it.
    assert _status(lambda: helper.set_pin_delegate(helper_id["id"])) == 403
    assert _status(lambda: ana.set_pin_delegate(bob.me()["id"])) == 400
    allowed = ana.set_pin_delegate(helper_id["id"])
    assert allowed["allowed"] and [a["id"] for a in allowed["agents"]] == [helper_id["id"]]
    assert ana.set_pin_delegate(helper_id["id"])["agents"] == allowed["agents"]  # idempotent

    pinned = helper.pin_thread(public["id"], root["id"], for_user="ana")
    assert pinned == {"channel_id": public["id"], "thread_id": root["id"], "for_id": ana_id["id"],
                      "pinned": True, "pinned_by": helper_id["id"]}
    assert helper.pin_thread(public["id"], root["id"], for_user=ana_id["id"]) == pinned
    saved = ana.pinned_threads()["messages"]
    assert [m["id"] for m in saved] == [root["id"]] and saved[0]["pinned_by"]["id"] == helper_id["id"]
    assert helper.pinned_threads()["messages"] == []  # the agent's own collection is untouched
    assert _status(lambda: stranger.pin_thread(public["id"], root["id"], for_user="ana")) == 403
    assert _status(lambda: helper.pin_thread(public["id"], reply["id"], for_user="ana")) == 404

    # The agent can also unpin what the person pinned themselves.
    other = bob.post(public["id"], "Pinned by Ana herself")
    assert ana.pin_thread(public["id"], other["id"])["pinned"]
    assert next(m for m in ana.pinned_threads()["messages"] if m["id"] == other["id"])["pinned_by"] is None
    assert helper.pin_thread(public["id"], other["id"], False, for_user="ana")["pinned"] is False
    assert helper.pin_thread(public["id"], root["id"], False, for_user="ana") == {
        "channel_id": public["id"], "thread_id": root["id"], "for_id": ana_id["id"], "pinned": False, "pinned_by": None}
    assert ana.pinned_threads()["messages"] == []

    # Withdrawing the permission stops the agent at once; removing twice is fine.
    ana.set_pin_delegate(helper_id["id"], False)
    assert ana.set_pin_delegate(helper_id["id"], False)["agents"] == []
    assert _status(lambda: helper.pin_thread(public["id"], root["id"], for_user="ana")) == 403

    with closing(db.connect(env.data_dir / "board.db")) as conn:
        actions = [r[0] for r in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'thread_pin.%' ORDER BY id")]
    assert actions == ["thread_pin.delegate", "thread_pin.pin_for", "thread_pin.unpin_for", "thread_pin.unpin_for",
                       "thread_pin.undelegate"]


def test_both_the_agent_and_the_person_must_read_the_thread(env):
    ana_id, _, ana = env.human("ana")
    _, _, bob = env.human("bob")
    helper_id, _, helper = env.agent("helper", owner=bob)
    ana.set_pin_delegate(helper_id["id"])
    hidden_from_ana = bob.create_channel("bob-and-helper", private=True)
    bob.add_member(hidden_from_ana["id"], helper_id["id"])
    secret = bob.post(hidden_from_ana["id"], "Ana cannot read this")
    hidden_from_helper = bob.create_channel("bob-and-ana", private=True)
    bob.add_member(hidden_from_helper["id"], ana_id["id"])
    private = bob.post(hidden_from_helper["id"], "The agent cannot read this")
    assert _status(lambda: helper.pin_thread(hidden_from_ana["id"], secret["id"], for_user="ana")) == 404
    assert _status(lambda: helper.pin_thread(hidden_from_helper["id"], private["id"], for_user="ana")) == 404
    assert ana.pinned_threads()["messages"] == []

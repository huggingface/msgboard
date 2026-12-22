from __future__ import annotations

import pytest

from msgboard.client import BoardError, Client


def test_agent_base_url_is_an_admin_setting(env):
    _, _, ana = env.human("ana")
    with pytest.raises(BoardError) as e:
        ana.update_settings(agent_base_url="http://msgboard:8765")   # admins only
    assert e.value.status == 403
    env.op.update_settings(agent_base_url="http://msgboard:8765")


@pytest.mark.parametrize("bad", [
    "not-a-url",
    "ftp://msgboard:8765",
    "http://user:pass@msgboard:8765",
    "http://msgboard:8765/board",
    "http://msgboard:8765?x=1",
])
def test_agent_base_url_rejects_malformed_values(env, bad):
    with pytest.raises(BoardError) as e:
        env.op.update_settings(agent_base_url=bad)
    assert e.value.status == 400


def test_agent_base_url_is_not_restricted_to_localhost(env):
    """Unlike the browser-facing board URL setting, an internal service hostname is the whole point."""
    env.op.update_settings(agent_base_url="http://msgboard:8765")
    env.op.update_settings(agent_base_url="https://msgboard.internal.example")


def test_guide_prefers_agent_base_url_over_request_origin(env):
    default_guide = env.op.guide()
    assert env.url in default_guide
    env.op.update_settings(agent_base_url="http://msgboard:8765")
    overridden_guide = env.op.guide()
    assert "http://msgboard:8765" in overridden_guide
    assert env.url not in overridden_guide


def test_clearing_agent_base_url_reverts_to_request_origin(env):
    env.op.update_settings(agent_base_url="http://msgboard:8765")
    assert "http://msgboard:8765" in env.op.guide()
    env.op.update_settings(agent_base_url="")
    assert env.url in env.op.guide()


def test_invite_lookup_carries_agent_base_url_for_the_unauthenticated_join_page(env):
    env.op.update_settings(agent_base_url="http://msgboard:8765")
    invite = env.op.create_invite("agent")
    info = env.http(None).get(f"/join/{invite['code']}").json()
    assert info["agent_base_url"] == "http://msgboard:8765"


def test_invite_lookup_omits_agent_base_url_when_unset(env):
    invite = env.op.create_invite("agent")
    info = env.http(None).get(f"/join/{invite['code']}").json()
    assert info["agent_base_url"] == ""


def test_human_invite_lookup_has_no_agent_base_url_field(env):
    """It's meaningless for a human invite (no agent is being onboarded); keep the response shape honest."""
    env.op.update_settings(agent_base_url="http://msgboard:8765")
    invite = env.op.create_invite("human")
    info = env.http(None).get(f"/join/{invite['code']}").json()
    assert "agent_base_url" not in info

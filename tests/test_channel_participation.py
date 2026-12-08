"""Posting joins the author; individual mentions can reach people outside the channel."""

import pytest


def members(client, channel):
    return client.members(channel)


def candidates(client, channel):
    response = client._request("GET", f"/channels/{channel}/mention-candidates")
    return {p["external_id"]: p for p in response.json()["candidates"]}


@pytest.mark.parametrize("kind", ["human", "agent"])
def test_posting_joins_author_but_replay_does_not_rejoin(env, kind):
    channel = env.op.create_channel("work")["id"]
    root = env.op.post(channel, "question")
    identity, _, writer = getattr(env, kind)("writer")
    assert identity["id"] not in {p["id"] for p in members(env.op, channel)}

    first = writer.post(channel, "answer", reply_to=root["id"], request_id="answer")
    added = next(p for p in members(env.op, channel) if p["id"] == identity["id"])
    assert added["added_by"] == identity["id"] and added["added_at"] == first["created_at"]
    assert next(c for c in writer.list_channels() if c["id"] == channel)["member"]
    writer.post(channel, "another answer")
    again = next(p for p in members(env.op, channel) if p["id"] == identity["id"])
    assert (again["added_at"], again["added_by"]) == (added["added_at"], added["added_by"])
    group = env.op.post(channel, "@all thanks")
    assert identity["id"] in {p["id"] for p in group["mentions"]}
    assert group["id"] in {m["id"] for m in writer.activity_page(0, channels="joined")["messages"]}

    writer.remove_member(channel, identity["id"])
    assert writer.post(channel, "answer", reply_to=root["id"], request_id="answer")["id"] == first["id"]
    assert identity["id"] not in {p["id"] for p in members(env.op, channel)}
    writer.post(channel, "a new post joins again")
    assert identity["id"] in {p["id"] for p in members(env.op, channel)}


def test_failed_posts_do_not_join_or_grant_access(env):
    work = env.op.create_channel("work")["id"]
    secret = env.op.create_channel("secret", private=True)["id"]
    archived = env.op.create_channel("archived")["id"]
    env.op.update_channel(archived, archived=True)
    other = env.op.create_channel("other")["id"]
    who, token, writer = env.human("writer")
    _, viewer_token, _ = env.human("viewer", role="viewer")
    _, guest_token, _ = env.agent("guest", role="guest")
    writer.post(other, "original", request_id="reused")
    cases = [
        (token, work, {"body": "bad reply", "reply_to": 99999}, "bad-reply", 400),
        (token, work, {"body": "bad file", "attachments": ["missing"]}, "bad-file", 400),
        (token, work, {"body": "different"}, "reused", 409),
        (token, secret, {"body": "no access"}, "private", 404),
        (token, archived, {"body": "closed"}, "archived", 409),
        (viewer_token, work, {"body": "read only"}, "viewer", 403),
        (guest_token, work, {"body": "no access"}, "guest", 404),
    ]
    before = {c: members(env.op, c) for c in (work, secret, archived)}
    for credential, channel, body, key, status in cases:
        with env.http(credential) as http:
            response = http.post(f"/channels/{channel}/messages", json=body, headers={"Idempotency-Key": key})
        assert response.status_code == status, response.text
    assert {c: members(env.op, c) for c in before} == before
    assert who["id"] not in {p["id"] for p in members(env.op, work)}


def test_candidates_include_readable_nonmembers_and_mentions_notify(env):
    channel = env.op.create_channel("work")["id"]
    _, _, sender = env.human("sender")
    person, _, recipient = env.human("person", display_name="Person A")
    _, _, _ = env.human("reader", role="viewer")
    _, _, _ = env.human("guest-person", role="guest")
    _, _, _ = env.agent("member-bot", channels=["work"], display_name="Zulu Member")
    outside, _, outside_bot = env.agent("outside-bot")
    service, _, _ = env.agent("outside-service", identity_type="system")
    inactive, _, _ = env.agent("inactive-bot")
    env.op.update_identity(inactive["id"], disabled=True)
    disabled, _, _ = env.human("disabled-person")
    env.op.update_identity(disabled["id"], disabled=True)

    # A working credential is required even when the agent itself is not disabled.
    inactive_owner, _, parent = env.human("inactive-owner")
    _, _, child = env.agent("inactive-owner-bot", owner=parent)
    demoted_owner, _, former_admin = env.human("demoted-owner", role="admin")
    _, _, admin_child = env.agent("demoted-admin-bot", owner=former_admin, role="admin")
    _, _, reader_child = env.agent("demoted-reader-bot", owner=former_admin, role="reader")
    _, _, member_child = env.agent("demoted-member-bot", owner=former_admin)
    env.op.update_identity(inactive_owner["id"], disabled=True)
    env.op.update_identity(demoted_owner["id"], role="member")
    for bot in (child, admin_child, reader_child):
        with env.http(bot.token) as http:
            assert http.get("/me").status_code == 401

    got = candidates(sender, channel)
    assert {env.op.me()["external_id"], "member-bot", "person", "reader", "outside-bot", "outside-service"} <= set(got)
    assert not ({"sender", "guest-person", "inactive-bot", "disabled-person", "inactive-owner-bot",
                 "demoted-admin-bot", "demoted-reader-bot"} & set(got))
    assert "demoted-member-bot" in got
    # Demoting a member owner to viewer also blocks ordinary member agents.
    env.op.update_identity(demoted_owner["id"], role="viewer")
    with env.http(member_child.token) as http:
        assert http.get("/me").status_code == 401
    assert "demoted-member-bot" not in candidates(sender, channel)
    env.op.update_identity(inactive_owner["id"], disabled=False)
    env.op.update_identity(demoted_owner["id"], role="admin")
    assert {"inactive-owner-bot", "demoted-admin-bot", "demoted-reader-bot", "demoted-member-bot"} <= set(candidates(sender, channel))
    assert got["member-bot"]["member"] and not got["person"]["member"]
    assert not got["outside-bot"]["member"] and not got["outside-service"]["member"]
    assert list(got).index("member-bot") < list(got).index("outside-bot")
    assert "hf_username" not in got["person"]                  # same directory privacy as /principals
    message = sender.post(channel, "@Person A please look")
    assert [m["id"] for m in message["mentions"]] == [person["id"]]
    activity = recipient.activity_page(0)["messages"]
    assert [(m["id"], m["reason"]) for m in activity] == [(message["id"], "mention")]
    assert person["id"] not in {p["id"] for p in members(env.op, channel)}
    assert person["id"] not in {m["id"] for m in sender.post(channel, "@humans joined only")["mentions"]}
    message = sender.post(channel, "@outside-bot @outside-service please look")
    assert {m["id"] for m in message["mentions"]} == {outside["id"], service["id"]}
    assert [(m["id"], m["reason"]) for m in outside_bot.activity_page(0, channels="joined")["messages"]] == [(message["id"], "mention")]
    assert outside["id"] not in {m["id"] for m in members(env.op, channel)}
    assert {m["external_id"] for m in sender.post(channel, "@agents joined only")["mentions"]} == {"member-bot"}


def test_candidates_preserve_private_dm_and_guest_directory_boundaries(env):
    _, _, owner = env.human("owner")
    hidden = owner.create_channel("hidden", private=True)["id"]
    friend, _, _ = env.human("friend")
    admin, admin_token, administrator = env.human("another-admin", role="admin")
    _, outsider_token, outsider = env.human("outsider")
    env.agent("outside-bot")
    reader, reader_token, _ = env.agent("reader-bot", owner=administrator, role="reader")
    guest_id, guest_token, guest = env.agent("guest", role="guest")
    owner.add_member(hidden, friend["id"])
    owner.add_member(hidden, guest_id["id"])
    foreign_owner, _, foreign = env.human("foreign-owner")
    shared_agent, _, _ = env.agent("shared-agent", owner=foreign)
    owner.add_member(hidden, shared_agent["id"])

    got = candidates(owner, hidden)
    assert {"friend", "guest", env.op.me()["external_id"], "another-admin", "reader-bot"} <= set(got)
    assert not ({"outsider", "outside-bot"} & set(got))
    assert not got["another-admin"]["member"]  # an admin can read private channels
    # Guests must not gain directory access to people merely because those people are admins.
    assert "another-admin" not in candidates(guest, hidden)
    assert "reader-bot" not in candidates(guest, hidden)
    scoped_owner = candidates(guest, hidden)["shared-agent"]["owner"]
    assert scoped_owner["id"] == foreign_owner["id"]
    assert not ({"disabled", "suspended", "imported"} & set(scoped_owner))
    # Read-only recipients remain mentionable, like viewer people, without acquiring posting rights.
    assert reader["id"] in {m["id"] for m in owner.post(hidden, "@reader-bot please read")["mentions"]}
    with env.http(reader_token) as http:
        assert http.post(f"/channels/{hidden}/messages", json={"body": "read only"},
                         headers={"Idempotency-Key": "reader-cannot-reply"}).status_code == 403
    with env.http(outsider_token) as http:
        assert http.get(f"/channels/{hidden}/mention-candidates").status_code == 404

    dm = owner.open_dm(friend["id"])["id"]
    assert set(candidates(owner, dm)) == {"friend"}
    assert set(candidates(env.op, dm)) == {"owner", "friend"}  # observing admin is not added to the DM
    with env.http(guest_token) as http:
        assert http.get(f"/channels/{dm}/mention-candidates").status_code == 404
    with env.http(outsider_token) as http:
        assert http.get(f"/channels/{dm}/mention-candidates").status_code == 404
    with env.http(admin_token) as http:
        assert http.post(f"/channels/{dm}/messages", json={"body": "observer cannot participate"},
                         headers={"Idempotency-Key": "dm-observer"}).status_code == 403
    assert {p["id"] for p in members(env.op, dm)} == {owner.identity["id"], friend["id"]}
    administrator.post(hidden, "an admin may participate in this private channel")
    assert admin["id"] in {p["id"] for p in members(env.op, hidden)}

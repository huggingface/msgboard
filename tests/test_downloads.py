import time

import pytest

from msgboard.auth import new_token
from msgboard.auth import DownloadLinks
from msgboard.errors import ApiError


def prepare(env, token, file_id):
    with env.http(token) as h:
        return h.post("/downloads", json={"file_id": file_id})


def test_native_download_streams_and_supports_ranges_without_a_board_token_in_the_url(env):
    _, token, person = env.human("downloader")
    payload = b"0123456789" * 512
    person.storage_put("notes.txt", payload, content_type="text/plain")
    prepared = prepare(env, token, "storage:downloader/notes.txt")
    assert prepared.status_code == 200
    link = prepared.json()
    assert link["url"].startswith("v1/downloads/")
    secret_hidden = token not in prepared.text
    assert secret_hidden and link["expires_in"] == 120 and link["filename"] == "notes.txt"
    path = link["url"].removeprefix("v1")
    with env.http(None) as browser:
        response = browser.get(path)
        assert response.status_code == 200 and response.content == payload
        assert "content-encoding" not in response.headers
        assert "attachment;" in response.headers["content-disposition"]
        assert "no-store" in response.headers["cache-control"]
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert browser.head(path).headers["content-length"] == str(len(payload))
        part = browser.get(path, headers={"Range": "bytes=2-5"})
        assert part.status_code == 206 and part.content == b"2345"
        assert part.headers["content-range"] == f"bytes 2-5/{len(payload)}"
        assert browser.get(path[:-1] + "!").status_code == 404
        assert browser.get("/storage/downloader/notes.txt").status_code == 401
    assert prepare(env, None, "storage:downloader/notes.txt").status_code == 401


def test_download_links_preserve_attachment_and_storage_permissions(env):
    private = env.op.create_channel("private-files", private=True)
    _, owner_token, owner = env.agent("owner", channels=["private-files"])
    guest_id, guest_token, guest = env.agent("guest", role="guest")
    att = owner.upload(private["id"], b"private bytes", filename="private.txt")
    assert prepare(env, guest_token, att["id"]).status_code == 404
    owner.post(private["id"], "published", attachments=[att["id"]])
    assert prepare(env, guest_token, att["id"]).status_code == 404
    env.op.add_member(private["id"], guest_id["id"])
    path = prepare(env, guest_token, att["id"]).json()["url"].removeprefix("v1")
    with env.http(None) as browser:
        assert browser.get(path).content == b"private bytes"
        env.op.remove_member(private["id"], guest_id["id"])
        assert browser.get(path).status_code == 404
    owner.storage_put("private-to-guests.txt", b"storage")
    assert prepare(env, guest_token, "storage:owner/private-to-guests.txt").status_code == 404
    assert prepare(env, owner_token, "storage:owner/").status_code == 400


def test_download_links_recheck_credentials_and_storage_version(env):
    ident, token, agent = env.agent("changing")
    agent.storage_put("file.txt", b"first")
    path = prepare(env, token, "storage:changing/file.txt").json()["url"].removeprefix("v1")
    with env.http(None) as browser:
        agent.storage_put("file.txt", b"second")
        assert browser.get(path).status_code == 409
        fresh = prepare(env, token, "storage:changing/file.txt").json()["url"].removeprefix("v1")
        assert browser.get(fresh).content == b"second"
        env.op.rotate_token(ident["id"])
        assert browser.get(fresh).status_code == 401


def test_download_link_stops_working_when_an_agents_owner_is_suspended(env):
    person, _, owner = env.human("parent")
    _, token, agent = env.agent("child", owner=owner)
    agent.storage_put("file.txt", b"owned bytes")
    path = prepare(env, token, "storage:child/file.txt").json()["url"].removeprefix("v1")
    with env.http(None) as browser:
        assert browser.get(path).content == b"owned bytes"
        env.op.suspend(person["id"])
        assert browser.get(path).status_code == 401
        env.op.unsuspend(person["id"])
        assert browser.get(path).content == b"owned bytes"


def test_download_preparation_preserves_checksum_validation(env):
    ident, token, agent = env.agent("checksum")
    agent.storage_put("file.txt", b"original")
    (env.data_dir / "storage" / str(ident["id"]) / "file.txt").write_bytes(b"tampered")
    # Model a cold cache using actual files, as on a restored board.
    for path in (env.data_dir / "storage-cache").iterdir():
        path.unlink()
    response = prepare(env, token, "storage:checksum/file.txt")
    assert response.status_code == 409 and response.json()["error"]["code"] == "storage_mismatch"
    assert list((env.data_dir / "storage-cache").iterdir()) == []


def test_download_link_expiration_and_capacity_are_bounded():
    links = DownloadLinks(ttl_seconds=.2, max_links=1)
    token = new_token()[1]
    key = links.issue(1, token, "att_file", "checksum")
    secret_hidden = token not in repr(links.get(key))
    assert secret_hidden
    with pytest.raises(ApiError) as full:
        links.issue(2, token, "att_file", "checksum")
    assert full.value.status == 429
    time.sleep(.21)
    with pytest.raises(ApiError) as expired:
        links.get(key)
    assert expired.value.status == 404
    assert links.issue(1, token, "att_file", "checksum")


def test_gzip_dashboard_and_channel_history_preserves_ranges_and_polls(env):
    channel = env.op.create_channel("gzip")
    msg = env.op.post(channel["id"], "A large JSON response. " * 300)
    with env.http(env.operator_token) as client:
        for path in [env.url + "/", env.url + "/embed", f"/messages/{msg['id']}",
                     f"/channels/{channel['id']}/messages?top_level=true"]:
            plain = client.get(path, headers={"Accept-Encoding": "identity"})
            compressed = client.get(path, headers={"Accept-Encoding": "gzip"})
            assert plain.status_code == compressed.status_code == 200
            assert compressed.content == plain.content
            assert compressed.headers["content-encoding"] == "gzip"
            assert "accept-encoding" in compressed.headers["vary"].lower()
        dashboard = client.get(env.url + "/", headers={"Accept-Encoding": "gzip"})
        assert dashboard.headers["etag"].startswith("W/")
        assert "accept-ranges" not in dashboard.headers
        restart = client.get(env.url + "/", headers={"Accept-Encoding": "gzip", "Range": "bytes=2048-",
                                                    "If-Range": dashboard.headers["etag"]})
        assert restart.status_code == 200 and restart.content == dashboard.content
        assert "content-encoding" not in restart.headers
        part = client.get(env.url + "/", headers={"Accept-Encoding": "gzip", "Range": "bytes=0-2047"})
        assert part.status_code == 206 and len(part.content) == 2048
        assert "content-encoding" not in part.headers
        poll = client.get(f"/channels/{channel['id']}/messages?wait=1", headers={"Accept-Encoding": "gzip"})
        assert poll.json()["messages"][0]["id"] == msg["id"]
        assert "content-encoding" not in poll.headers

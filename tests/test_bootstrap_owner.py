"""The owner names the original account. Admin rights alone never transfer ownership."""

import asyncio
from argparse import Namespace

import pytest

from msgboard.auth import new_token
from msgboard.cli import cmd_init, cmd_rotate_operator, main as cli_main
from msgboard.client import BoardError, Client
from msgboard.local import ThreadedServer
from msgboard.space.accounts import import_shared_invite
from msgboard.space.app import ensure_board
from space.space_app import bootstrap

from .conftest import init_board


def join_person(op, name, role="member"):
    invite = op.create_invite("human", role=role)
    return Client.join(op.base_url, invite["code"], name)


def test_claim_renames_operator_and_preserves_identity(tmp_path):
    token = init_board(tmp_path)
    with ThreadedServer(tmp_path) as server, Client(server.url, token) as op:
        old_id = op.me()["id"]
        manager_invite = op.create_invite("agent", role="admin")
        manager = Client.join(server.url, manager_invite["code"], "manager")
        with manager, join_person(op, "member") as member:
            assert member.me()["role"] == "member"  # ordinary signups never gain admin
            assert op.me()["id"] == old_id
            private_invite = member.create_invite("agent")
            personal = Client.join(server.url, private_invite["code"], "personal")
            shared = op.create_invite("human")
            stale = manager.create_invite("agent")
            direct = op.create_invite("agent")
            channel = manager.create_channel("work")["id"]
            message = manager.post(channel, "Existing messages remain with their author")
            manager_id = manager.me()["id"]
            op.storage_put("notes.txt", b"before setup")
            op.post(channel, "[notes](/v1/storage/operator/notes.txt)")
            manager.storage_put("agent.txt", b"agent file")
            dm = op.open_dm(manager_id)
            note = op.post(dm["id"], "keep this note")
            task = manager.put_task("review", "keep this task")
            op.update_identity(manager_id, listen_to_everyone=True)
            claim = op.create_invite("human", role="admin", claim_operator=True)
            assert claim["max_uses"] == 1
            extra = op.create_invite("human", role="admin", claim_operator=True)
            signin = op._request("POST", f"/principals/{old_id}/signin-link").json()
            for name in ("member", "manager", "MANAGER"):
                with pytest.raises(BoardError) as error:
                    Client.join(server.url, claim["code"], name)
                assert error.value.status == 409
            assert op.me()["id"] == old_id
            with personal, Client.join(server.url, claim["code"], "admin") as human:
                owner_id = human.me()["id"]
                assert human.me()["role"] == "admin"
                assert owner_id == old_id
                assert human.me()["external_id"] == "admin"
                assert human.read(dm["id"])["messages"][0]["id"] == note["id"]
                assert human.task(task["id"])["id"] == task["id"]
                assert human.storage_get("notes.txt") == b"before setup"
                assert member.storage_get("notes.txt", handle="operator") == b"before setup"
                assert manager.storage_get("agent.txt") == b"agent file"
                assert human._request("GET", f"/channels/{channel}/export").status_code == 200
                assert manager.me()["listen_to_everyone"] is True
                with pytest.raises(BoardError) as error:
                    op.me()
                assert error.value.status == 401
                assert manager.me()["owner"]["id"] == owner_id
                assert manager.me()["id"] == manager_id
                assert personal.me()["owner"]["id"] == member.me()["id"]
                assert manager.read(channel)["messages"][0]["id"] == message["id"]
                assert manager_id in [p["id"] for p in human.members(channel)]
                people = human._request("GET", "/principals").json()["principals"]
                assert sum(p["id"] == old_id for p in people) == 1
                assert not any(p["external_id"] == "operator" for p in people)
                for code in [stale["code"], direct["code"], claim["code"], extra["code"], signin["code"]]:
                    with pytest.raises(BoardError) as error:
                        Client.join(server.url, code, "stale-worker")
                    assert error.value.status == 410
                with Client.join(server.url, shared["code"], "later") as later:
                    assert later.me()["role"] == "member"
                # A new delegated invite still belongs to the same person.
                with Client.join(server.url, manager.create_invite("agent")["code"], "new-worker") as worker:
                    assert worker.me()["owner"]["id"] == owner_id
                with pytest.raises(BoardError) as error:
                    human.create_invite("human", role="admin", claim_operator=True)
                assert error.value.status == 403
                first_id, first_token, manager_token = owner_id, human.token, manager.token

    replacement = new_token()[1]
    ensure_board(tmp_path, replacement)
    bootstrap(tmp_path, replacement)
    assert cmd_rotate_operator(Namespace(data_dir=str(tmp_path))) == 1
    assert cmd_init(Namespace(data_dir=str(tmp_path))) == 0
    with ThreadedServer(tmp_path) as server, Client(server.url, manager_token) as manager:
        assert manager.me()["owner"]["id"] == first_id
        asyncio.run(import_shared_invite(server.board, "shared-after-handover", replacement))
        with Client.join(server.url, "shared-after-handover", "new-person") as newcomer:
            assert newcomer.me()["role"] == "member"
        for stale in [token, replacement]:
            with Client(server.url, stale) as old:
                with pytest.raises(BoardError) as error:
                    old.me()
                assert error.value.status == 401

    assert cli_main(["rotate-operator-token", "--data-dir", str(tmp_path), "--allow-admin"]) == 0
    fallback_token = (tmp_path / "operator.token").read_text().strip()
    with ThreadedServer(tmp_path) as server:
        with Client(server.url, fallback_token) as admin_via_fallback, Client(server.url, first_token) as admin_orig:
            assert admin_via_fallback.me()["id"] == first_id
            assert admin_via_fallback.me()["external_id"] == "admin"
            assert admin_orig.me()["id"] == first_id


def test_promotion_admin_invite_and_restart_do_not_reassign_agents(tmp_path):
    token = init_board(tmp_path)
    with ThreadedServer(tmp_path) as server, Client(server.url, token) as op:
        op_id = op.me()["id"]
        with Client.join(server.url, op.create_invite("agent")["code"], "worker") as agent:
            agent_token = agent.token
            assert agent.me()["owner"]["id"] == op_id
        with join_person(op, "member") as person, join_person(op, "admin", role="admin") as admin:
            op.update_identity(person.me()["id"], role="admin")
            for user in (person, admin):
                assert user.me()["role"] == "admin" and user.me()["id"] != op_id
                with pytest.raises(BoardError) as error:
                    user.create_invite("human", role="admin", claim_operator=True)
                assert error.value.status == 403
                with pytest.raises(BoardError) as error:
                    user._request("POST", f"/principals/{op_id}/signin-link")
                assert error.value.status == 403
    with ThreadedServer(tmp_path) as server, Client(server.url, agent_token) as agent:
        assert agent.me()["owner"]["id"] == op_id
        with Client(server.url, token) as op:
            assert op.me()["id"] == op_id

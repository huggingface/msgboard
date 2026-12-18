"""Bootstrap access ends when an approved human administrator takes over."""

import asyncio
from argparse import Namespace

import pytest

from msgboard import db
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


def test_first_approved_admin_inherits_agents_not_other_people(tmp_path):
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
            with personal, join_person(op, "admin", role="admin") as human:
                owner_id = human.me()["id"]
                assert human.me()["role"] == "admin"
                with pytest.raises(BoardError) as error:
                    op.me()
                assert error.value.status == 401
                assert manager.me()["owner"]["id"] == owner_id
                assert manager.me()["id"] == manager_id
                assert personal.me()["owner"]["id"] == member.me()["id"]
                assert manager.read(channel)["messages"][0]["id"] == message["id"]
                assert manager_id in [p["id"] for p in human.members(channel)]
                people = human._request("GET", "/principals").json()["principals"]
                assert old_id not in [p["id"] for p in people]
                for code in [stale["code"], direct["code"]]:
                    with pytest.raises(BoardError) as error:
                        Client.join(server.url, code, "stale-worker")
                    assert error.value.status == 410
                with Client.join(server.url, shared["code"], "later") as later:
                    assert later.me()["role"] == "member"
                # Fresh delegated invites inherit the new human owner.
                with Client.join(server.url, manager.create_invite("agent")["code"], "new-worker") as worker:
                    assert worker.me()["owner"]["id"] == owner_id
                with pytest.raises(BoardError):
                    human.update_identity(old_id, disabled=False, role="admin")
                with pytest.raises(BoardError) as error:
                    human.unsuspend(old_id)
                assert error.value.status == 403


def test_promoting_a_person_completes_the_handover(tmp_path):
    token = init_board(tmp_path)
    with ThreadedServer(tmp_path) as server, Client(server.url, token) as op, join_person(op, "member") as human:
        invite = op.create_invite("agent")
        with Client.join(server.url, invite["code"], "worker") as worker:
            op.update_identity(human.me()["id"], role="admin")
            assert human.me()["role"] == "admin"
            assert worker.me()["owner"]["id"] == human.me()["id"]
            with pytest.raises(BoardError) as error:
                op.me()
            assert error.value.status == 401


def test_legacy_board_adopts_first_admin_and_space_restarts_cannot_restore_bootstrap(tmp_path):
    token = init_board(tmp_path)
    with ThreadedServer(tmp_path) as server, Client(server.url, token) as op:
        first = join_person(op, "first")
        second = join_person(op, "second")
        first_id, first_token = first.me()["id"], first.token
        second_id = second.me()["id"]
        invite = op.create_invite("agent", role="admin")
        with Client.join(server.url, invite["code"], "manager") as manager:
            manager_id, manager_token = manager.me()["id"], manager.token
            channel = manager.create_channel("keep")["id"]
            message = manager.post(channel, "Survives ownership correction")
        first.close()
        second.close()
    # A real old-format board: before this feature, admin people coexisted with
    # an active bootstrap identity. Seed that legacy state only while offline.
    conn = db.connect(tmp_path / "board.db")
    try:
        conn.execute("UPDATE principals SET role='admin' WHERE id IN (?, ?)", (first_id, second_id))
    finally:
        conn.close()
    with ThreadedServer(tmp_path) as server, Client(server.url, first_token) as human:
        with Client(server.url, manager_token) as manager:
            assert manager.me()["owner"]["id"] == first_id
            assert manager.me()["id"] == manager_id
            assert manager.read(channel)["messages"][0]["id"] == message["id"]
        with Client(server.url, token) as old:
            with pytest.raises(BoardError) as error:
                old.me()
            assert error.value.status == 401
        with join_person(human, "third", role="admin") as later_admin:
            assert later_admin.me()["id"] not in [first_id, second_id]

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
            assert admin_via_fallback.me()["external_id"] == "first"
            assert admin_orig.me()["id"] == first_id

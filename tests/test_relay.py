"""A real board and relay; only the external session HTTP boundary is simulated."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from msgboard.relay import Relay, create_relay_app
from msgboard.relay.adapters import HTTPAdapter


def headers(token, **extra):
    return {"Authorization": "Bearer " + token, **extra}


@asynccontextmanager
async def running(env, folder, *, run_workers=False, **kwargs):
    kwargs.setdefault("allowed_boards", [env.url])
    relay = Relay(folder, **kwargs)
    app = create_relay_app(relay, run_workers=run_workers)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://relay"
        ) as api,
    ):
        yield relay, api, headers(relay.store.admin)


async def register(api, admin, env, token, *, name="one", **kwargs):
    data = {
        "board_url": env.url,
        "board_token": token,
        "start": {"mode": "now"},
        "default_route": {"session_ref": name},
        **kwargs,
    }
    r = await api.post(
        "/v1/agents", json=data, headers={**admin, "Idempotency-Key": name}
    )
    assert r.status_code == 201, r.text
    return r.json(), data


def new_agent(env, name, channel):
    identity, token, client = env.agent(name)
    env.op.add_member(channel, identity["id"])
    return identity, token, client


async def worker_for(registration):
    return headers(Path(registration["worker_token_file"]).read_text().strip())


async def pull(api, agent, worker):
    r = await api.post(f"/v1/agents/{agent}/next", headers=worker)
    assert r.status_code == 200, r.text
    return r.json()


def test_relay_reactions_use_own_identity_and_current_source_access(env, tmp_path):
    async def check():
        channel = env.op.create_channel("reaction-work", private=True)["id"]
        identity, token, agent = new_agent(env, "reactor", channel)
        _, other_token, _ = new_agent(env, "other-reactor", channel)
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            reg, _ = await register(api, admin, env, token)
            other, _ = await register(api, admin, env, other_token, name="other")
            worker = await worker_for(reg)
            other_worker = await worker_for(other)
            source = env.op.post(channel, "@reactor check reactions")
            assert await relay.poll_once(reg["id"])
            queued = (
                await api.get(f"/v1/agents/{reg['id']}/deliveries", headers=admin)
            ).json()["deliveries"][0]
            path = f"/v1/deliveries/{queued['id']}/reactions/" + quote("👀", safe="")
            assert (await api.put(path, headers=worker)).status_code == 403
            item = await pull(api, reg["id"], worker)
            for method in ("PUT", "DELETE"):
                for actor in (other_worker, headers(relay.store.observe)):
                    assert (
                        await api.request(method, path, headers=actor)
                    ).status_code == 403
            # Retries only change this agent's reaction, without ACKing or posting.
            env.op.react(channel, source["id"], "👀")
            for _ in range(2):
                assert (await api.put(path, headers=worker)).status_code == 200
            message = agent.read(channel)["messages"][0]
            eyes = next(r for r in message["reactions"] if r["emoji"] == "👀")
            assert eyes["count"] == 2 and {p["id"] for p in eyes["by"]} == {
                identity["id"],
                env.op.identity["id"],
            }
            status = (await api.get(f"/v1/agents/{reg['id']}", headers=admin)).json()
            assert status["accepted_unhandled"] == 1
            assert status["handled_total"] == 0 and status["last_response_at"] is None
            for invalid in (" ", "..", "hello", "💡" * 17):
                suffix = "%2e%2e" if invalid == ".." else quote(invalid, safe="")
                bad = path.rsplit("/", 1)[0] + "/" + suffix
                assert (await api.delete(bad, headers=worker)).status_code in (400, 404)
            assert agent.read(channel)["messages"][0]["id"] == source["id"]
            assert (
                await api.post(
                    f"/v1/deliveries/{item['id']}/ack",
                    headers=worker,
                    json={"status": "handled"},
                )
            ).status_code == 200
            for _ in range(2):
                assert (await api.delete(path, headers=worker)).status_code == 200
            eyes = agent.read(channel)["messages"][0]["reactions"][0]
            assert eyes["count"] == 1 and not eyes["me"]
            env.op.remove_member(channel, identity["id"])
            for method in ("PUT", "DELETE"):
                assert (
                    await api.request(method, path, headers=worker)
                ).status_code in (403, 404)
            env.op.add_member(channel, identity["id"])
            env.op.delete_message(channel, source["id"])
            assert (await api.put(path, headers=worker)).status_code == 404

    asyncio.run(check())


def test_relay_delivery_reply_permissions_and_idempotency(env, tmp_path):
    async def check():
        channel = env.op.create_channel("relay-work")["id"]
        _, token, agent = new_agent(env, "worker", channel)
        _, other_token, _ = new_agent(env, "other", channel)
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            one, data = await register(api, admin, env, token)
            two, _ = await register(api, admin, env, other_token, name="two")
            worker = await worker_for(one)
            observe = headers(relay.store.observe)
            agent_id = one["id"]
            assert (await api.get("/v1/agents")).status_code == 401
            assert (await api.get("/v1/agents", headers=worker)).status_code == 403
            assert (
                await api.post("/v1/agents", headers=observe, json=data)
            ).status_code == 403
            assert (
                await api.get(f"/v1/agents/{two['id']}", headers=worker)
            ).status_code == 403
            repeated = await api.post(
                "/v1/agents", json=data, headers={**admin, "Idempotency-Key": "one"}
            )
            assert repeated.json()["id"] == agent_id
            conflict = await api.post(
                "/v1/agents",
                json={**data, "wake": "all"},
                headers={**admin, "Idempotency-Key": "one"},
            )
            assert conflict.status_code == 409
            invalid = await api.post(
                "/v1/agents",
                json={**data, "unexpected": token},
                headers={**admin, "Idempotency-Key": "bad"},
            )
            secret_leaked = token in invalid.text
            assert not secret_leaked and invalid.status_code == 422
            rejected = await api.post(
                "/v1/agents",
                json={**data, "board_token": env.operator_token},
                headers={**admin, "Idempotency-Key": "human"},
            )
            assert rejected.status_code == 422
            event_cursor = (await api.get("/v1/events", headers=observe)).json()[
                "next_cursor"
            ]
            source = env.op.post(channel, "@worker please inspect this")
            assert await relay.poll_once(agent_id)
            item = await pull(api, agent_id, worker)
            assert item["state"] == "accepted" and item["message"]["id"] == source["id"]
            assert (await pull(api, agent_id, worker))["id"] == item["id"]
            assert (
                await api.get(f"/v1/deliveries/{item['id']}?body=true", headers=observe)
            ).status_code == 403
            wrong = await api.post(
                f"/v1/agents/{agent_id}/messages",
                json={
                    "channel_id": channel,
                    "reply_to": source["id"],
                    "body": "wrong source",
                    "delivery_id": "missing",
                },
                headers={**worker, "Idempotency-Key": "wrong"},
            )
            assert wrong.status_code == 404
            payload = {
                "channel_id": channel,
                "reply_to": source["id"],
                "body": "Inspected.",
                "delivery_id": item["id"],
            }
            post = await api.post(
                f"/v1/agents/{agent_id}/messages",
                json=payload,
                headers={**worker, "Idempotency-Key": "response"},
            )
            assert post.status_code == 202 and post.json()["state"] == "queued"
            repeat = await api.post(
                f"/v1/agents/{agent_id}/messages",
                json=payload,
                headers={**worker, "Idempotency-Key": "response"},
            )
            assert repeat.json()["id"] == post.json()["id"]
            mismatch = await api.post(
                f"/v1/agents/{agent_id}/messages",
                json={**payload, "body": "changed"},
                headers={**worker, "Idempotency-Key": "response"},
            )
            assert mismatch.status_code == 409
            assert await relay.flush_once(agent_id)
            assert not await relay.flush_once(agent_id)
            receipt = (
                await api.get("/v1/outbox/" + post.json()["id"], headers=worker)
            ).json()
            assert receipt["state"] == "posted"
            messages = agent.read(channel)["messages"]
            assert (
                len(messages) == 2 and messages[1]["id"] == receipt["board_message_id"]
            )
            ack_url = f"/v1/deliveries/{item['id']}/ack"
            for _ in range(2):
                assert (
                    await api.post(ack_url, json={"status": "handled"}, headers=worker)
                ).json()["state"] == "handled"
            status = (await api.get("/v1/agents/" + agent_id, headers=observe)).json()
            assert status["delivered_total"] == status["handled_total"] == 1
            assert status["last_response_at"] and status["last_handled_at"]
            secrets_visible = token in json.dumps(status) or "board_token" in status
            assert not secrets_visible
            events = (
                await api.get(f"/v1/events?after={event_cursor}", headers=observe)
            ).json()
            kinds = [e["type"] for e in events["events"]]
            assert (
                "delivery_queued" in kinds
                and "response_posted" in kinds
                and "delivery_handled" in kinds
            )
            empty = await api.post(f"/v1/agents/{agent_id}/next", headers=worker)
            assert empty.status_code == 204 and not empty.content

    asyncio.run(check())


def test_relay_restart_queue_cursor_and_backpressure(env, tmp_path):
    async def check():
        channel = env.op.create_channel("restart-work")["id"]
        _, token, _ = new_agent(env, "restart-worker", channel)
        folder = tmp_path / "relay"
        async with running(env, folder, max_queue=1) as (relay, api, admin):
            reg, _ = await register(api, admin, env, token)
            aid = reg["id"]
            worker = await worker_for(reg)
            with pytest.raises(RuntimeError, match="already owns"):
                Relay(folder)
            messages = [
                env.op.post(channel, f"@restart-worker work {i}") for i in range(2)
            ]
            assert await relay.poll_once(aid)
            assert not await relay.poll_once(aid)
            assert (await api.get("/v1/agents/" + aid, headers=admin)).json()[
                "status"
            ] == "backpressure"
        async with running(env, folder, max_queue=1) as (relay, api, admin):
            item = await pull(api, aid, worker)
            assert item["message"]["id"] == messages[0]["id"]
        async with running(env, folder, max_queue=1) as (relay, api, admin):
            assert (await pull(api, aid, worker))["id"] == item["id"]
            dispatched = await api.post(
                f"/v1/deliveries/{item['id']}/ack",
                json={"status": "dispatched"},
                headers=worker,
            )
            assert dispatched.json()["state"] == "dispatched"
            assert await relay.poll_once(aid)
            second = await pull(api, aid, worker)
            assert second["message"]["id"] == messages[1]["id"]
            handled = await api.post(
                f"/v1/deliveries/{item['id']}/ack",
                json={"status": "handled"},
                headers=worker,
            )
            assert handled.json()["state"] == "handled"
            assert (
                await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)
            ).json()["next_cursor"] is None
            status = (await api.get("/v1/agents/" + aid, headers=admin)).json()
            assert status["delivered_total"] == 2 and status["handled_total"] == 1

    asyncio.run(check())


def test_async_ack_releases_session_lease_and_keeps_delivery_replyable(env, tmp_path):
    async def check():
        channel = env.op.create_channel("async-work")["id"]
        _, token, agent = new_agent(env, "async-worker", channel)
        posts = []

        async def boundary(request):
            if request.method == "GET":
                return httpx.Response(200, json={"state": "waiting"})
            posts.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})

        adapter = HTTPAdapter(
            {
                "one": {
                    "status_url": "http://session/status",
                    "prompt_url": "http://session/prompt",
                }
            },
            transport=httpx.MockTransport(boundary),
        )
        async with running(env, tmp_path / "relay", adapters={"session": adapter}) as (
            relay,
            api,
            admin,
        ):
            reg, _ = await register(api, admin, env, token, adapter_ref="session")
            aid, worker = reg["id"], await worker_for(reg)
            observe = headers(relay.store.observe)
            agent_path = f"/v1/agents/{aid}"
            source = env.op.post(channel, "@async-worker start a long job")
            newer = env.op.post(channel, "@async-worker newer work")
            assert await relay.poll_once(aid)
            first, second = (
                await api.get(agent_path + "/deliveries", headers=admin)
            ).json()["deliveries"]
            delivery_path = f"/v1/deliveries/{first['id']}"
            ack_path = delivery_path + "/ack"
            async_ack = {"status": "dispatched"}
            invalid = await api.post(ack_path, headers=worker, json={"status": "done"})
            assert invalid.status_code == 422
            rejected = await api.post(ack_path, headers=worker, json=async_ack)
            assert (
                rejected.status_code == 409
                and rejected.json()["error"]["code"] == "not_accepted"
            )
            assert await relay.dispatch_once(aid)
            assert not await relay.dispatch_once(aid)
            assert [post["requestId"] for post in posts] == [first["id"]]
            prompt = posts[0]["text"]
            assert (
                prompt.index("Confirm each outbox item is posted before ACKing.")
                < prompt.index('ACK immediately with {"status":"dispatched"}')
                < prompt.index('After the final reply is posted, ACK with {"status":"handled"}')
            )
            second_path = f"/v1/deliveries/{second['id']}"
            blocked = (await api.get(second_path, headers=admin)).json()
            assert blocked["state"] == "queued" and blocked["attempts"] == 0
            accepted = (await api.get(delivery_path, headers=admin)).json()
            status = (await api.get(agent_path, headers=observe)).json()
            assert status["dispatched"] == 0 and status["accepted_unhandled"] == 1
            assert status["oldest_accepted_at"] == accepted["accepted_at"]
            assert status["oldest_dispatched_at"] is None
            assert accepted["dispatched_at"] is None
            assert (
                datetime.fromisoformat(status["oldest_accepted_at"]).utcoffset()
                is not None
            )

            response = await api.post(ack_path, headers=worker, json=async_ack)
            assert response.status_code == 200
            dispatched = response.json()
            assert (
                dispatched["state"] == "dispatched" and dispatched["handled_at"] is None
            )
            assert datetime.fromisoformat(
                dispatched["dispatched_at"]
            ) >= datetime.fromisoformat(accepted["accepted_at"])
            assert (
                await api.post(ack_path, headers=worker, json=async_ack)
            ).json() == dispatched
            roster = (await api.get("/v1/agents", headers=observe)).json()["agents"]
            assert roster[0]["dispatched"] == 1 and roster[0]["accepted_unhandled"] == 0
            assert (
                roster[0]["oldest_accepted_at"] is None
                and roster[0]["handled_total"] == 0
            )
            assert roster[0]["oldest_dispatched_at"] == dispatched["dispatched_at"]
            filtered = (
                await api.get(
                    agent_path + "/deliveries?state=dispatched", headers=observe
                )
            ).json()
            assert filtered["deliveries"] == [dispatched]
            resolution = await api.post(
                delivery_path + "/resolve",
                headers=admin,
                json={"resolution": "requeue", "evidence": "Check async receipt"},
            )
            assert (
                resolution.status_code == 409
                and resolution.json()["error"]["code"] == "not_unresolved"
            )
            assert await relay.dispatch_once(aid)
            assert [post["requestId"] for post in posts] == [first["id"], second["id"]]
            unblocked = (await api.get(second_path, headers=admin)).json()
            assert (
                unblocked["state"] == "accepted"
                and unblocked["message_id"] == newer["id"]
            )
            status = (await api.get(agent_path, headers=observe)).json()
            assert status["oldest_accepted_at"] == unblocked["accepted_at"]
            assert status["dispatched"] == status["accepted_unhandled"] == 1
            second_ack_path = second_path + "/ack"
            second_dispatch = (
                await api.post(second_ack_path, headers=worker, json=async_ack)
            ).json()
            assert second_dispatch["state"] == "dispatched"
            status = (await api.get(agent_path, headers=observe)).json()
            assert status["dispatched"] == 2
            assert status["oldest_dispatched_at"] == dispatched["dispatched_at"]
            assert (
                await api.post(second_ack_path, headers=worker, json={})
            ).json()["state"] == "handled"

            removed = await api.delete(agent_path, headers={**admin, "If-Match": '"1"'})
            assert removed.json()["status"] == "removing"
            reaction = delivery_path + "/reactions/" + quote("👀", safe="")
            assert (await api.put(reaction, headers=worker)).status_code == 200
            late = await api.post(
                agent_path + "/messages",
                headers={**worker, "Idempotency-Key": "async-result"},
                json={
                    "channel_id": channel,
                    "reply_to": source["id"],
                    "body": "Long job complete.",
                    "delivery_id": first["id"],
                },
            )
            assert late.status_code == 202
            assert await relay.flush_once(aid)
            reply = (
                await api.get("/v1/outbox/" + late.json()["id"], headers=worker)
            ).json()
            assert reply["state"] == "posted"
            assert (
                agent.read(channel)["messages"][-1]["id"] == reply["board_message_id"]
            )
            assert (await api.delete(reaction, headers=worker)).status_code == 200

            final_ack = {"status": "handled"}
            handled = (await api.post(ack_path, headers=admin, json=final_ack)).json()
            assert handled["state"] == "handled" and handled["handled_at"]
            assert handled["dispatched_at"] == dispatched["dispatched_at"]
            for payload in (final_ack, async_ack):
                assert (
                    await api.post(ack_path, headers=worker, json=payload)
                ).json() == handled
            final = (await api.get(agent_path, headers=observe)).json()
            assert (
                final["status"] == "removed"
                and final["handled_total"] == final["delivered_total"] == 2
            )
            assert final["dispatched"] == final["accepted_unhandled"] == 0
            assert final["oldest_accepted_at"] is final["oldest_dispatched_at"] is None
            events = (await api.get("/v1/events?after=0", headers=observe)).json()[
                "events"
            ]
            assert [
                event["type"] for event in events if event["delivery_id"] == first["id"]
            ] == ["delivery_accepted", "delivery_dispatched", "delivery_handled"]

    asyncio.run(check())


def test_relay_migrates_delivery_journal_without_dispatched_at(env, tmp_path):
    async def check():
        channel = env.op.create_channel("migration-work")["id"]
        _, token, _ = new_agent(env, "migration-worker", channel)
        folder = tmp_path / "relay"
        async with running(env, folder) as (relay, api, admin):
            reg, _ = await register(api, admin, env, token)
            aid, worker = reg["id"], await worker_for(reg)
            source = env.op.post(channel, "@migration-worker preserve this receipt")
            assert await relay.poll_once(aid)
            item = await pull(api, aid, worker)
            assert item["message_id"] == source["id"]
            agent_path = f"/v1/agents/{aid}"
            old_status = (await api.get(agent_path, headers=admin)).json()
        # Use the real journal with the new column removed to model the prior schema.
        with closing(sqlite3.connect(folder / "relay.db")) as db:
            db.execute("ALTER TABLE deliveries DROP COLUMN dispatched_at")
        async with running(env, folder) as (_, api, admin):
            assert (await api.get(agent_path, headers=admin)).json() == old_status
            kept = await pull(api, aid, worker)
            assert kept == item and kept["dispatched_at"] is None
            ack_path = f"/v1/deliveries/{item['id']}/ack"
            dispatched = (
                await api.post(ack_path, headers=worker, json={"status": "dispatched"})
            ).json()
            assert dispatched["state"] == "dispatched" and dispatched["dispatched_at"]
        async with running(env, folder) as (_, api, admin):
            assert (
                await api.get(ack_path.removesuffix("/ack"), headers=admin)
            ).json() == dispatched
            assert (
                await api.post(agent_path + "/next", headers=worker)
            ).status_code == 204

    asyncio.run(check())


def test_pause_remove_and_stale_poll_do_not_forward_new_work(env, tmp_path):
    async def check():
        channel = env.op.create_channel("pause-work")["id"]
        _, token, _ = new_agent(env, "pause-worker", channel)
        fetched, release = asyncio.Event(), asyncio.Event()
        hold = False
        async with httpx.AsyncClient() as upstream:

            async def boundary(request):
                response = await upstream.send(request)
                if hold and request.url.path == "/v1/activity":
                    fetched.set()
                    await release.wait()
                return response

            async with running(
                env, tmp_path / "relay", board_transport=httpx.MockTransport(boundary)
            ) as (relay, api, admin):
                reg, _ = await register(api, admin, env, token)
                aid = reg["id"]
                worker = await worker_for(reg)
                message = env.op.post(channel, "@pause-worker inspect")
                hold = True
                pending = asyncio.create_task(relay.poll_once(aid))
                await asyncio.wait_for(fetched.wait(), 3)
                path = "/v1/agents/" + aid
                assert (
                    await api.patch(path, json={"enabled": False}, headers=admin)
                ).status_code == 428
                paused = await api.patch(
                    path, json={"enabled": False}, headers={**admin, "If-Match": '"1"'}
                )
                assert paused.status_code == 200
                assert (
                    await api.patch(
                        path,
                        json={"enabled": True},
                        headers={**admin, "If-Match": '"1"'},
                    )
                ).status_code == 412
                release.set()
                assert not await pending
                assert (await api.get(path + "/deliveries", headers=admin)).json()[
                    "deliveries"
                ] == []
                await api.patch(
                    path, json={"enabled": True}, headers={**admin, "If-Match": '"2"'}
                )
                assert await relay.poll_once(aid)
                item = await pull(api, aid, worker)
                assert item["message"]["id"] == message["id"]
                queued = env.op.post(channel, "@pause-worker later")
                await relay.poll_once(aid)
                removed = await api.delete(path, headers={**admin, "If-Match": '"3"'})
                assert (
                    removed.json()["status"] == "removing"
                    and removed.json()["parked"] == 1
                )
                assert (
                    await api.post(path + "/next", headers=worker)
                ).status_code == 204
                parked = (
                    await api.get(path + "/deliveries?state=parked", headers=admin)
                ).json()["deliveries"]
                assert [receipt["message_id"] for receipt in parked] == [queued["id"]]
                rejected = await api.post(
                    f"/v1/deliveries/{parked[0]['id']}/ack",
                    json={"status": "dispatched"},
                    headers=worker,
                )
                assert rejected.status_code == 409
                await api.post(
                    f"/v1/deliveries/{item['id']}/ack",
                    json={"status": "handled"},
                    headers=worker,
                )
                assert (await api.get(path, headers=admin)).json()[
                    "status"
                ] == "removed"
                assert (
                    await api.patch(
                        path,
                        json={"enabled": True},
                        headers={**admin, "If-Match": '"4"'},
                    )
                ).status_code == 409
                assert queued["id"] > message["id"]

    asyncio.run(check())


def test_removal_recovers_an_interrupted_pull_on_restart(env, tmp_path):
    async def check():
        channel = env.op.create_channel("interrupted")["id"]
        _, token, _ = new_agent(env, "pull-worker", channel)
        async with httpx.AsyncClient() as upstream:
            async def interrupted(request):
                if request.url.path.startswith("/v1/messages/"):
                    removal = await api.delete(path, headers={**admin, "If-Match": '"1"'})
                    assert removal.json()["status"] == "removing"
                    raise asyncio.CancelledError()  # lost before handing work to a worker
                return await upstream.send(request)

            async with running(env, tmp_path / "relay", board_transport=httpx.MockTransport(interrupted)) as (relay, api, admin):
                reg, _ = await register(api, admin, env, token)
                path = "/v1/agents/" + reg["id"]
                env.op.post(channel, "@pull-worker inspect")
                assert await relay.poll_once(reg["id"])
                with pytest.raises(asyncio.CancelledError):
                    await relay.next_delivery(reg["id"])

        async with running(env, tmp_path / "relay") as (relay, api, admin):
            status = (await api.get(path, headers=admin)).json()
            assert status["status"] == "removed" and status["parked"] == 1
            assert not (await api.get(path + "/deliveries?state=queued", headers=admin)).json()["deliveries"]

    asyncio.run(check())


def test_restart_with_a_removed_board_preserves_the_queue_without_contacting_it(env, tmp_path):
    async def check():
        channel = env.op.create_channel("allowlist")["id"]
        _, token, _ = new_agent(env, "allow-worker", channel)
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            reg, data = await register(api, admin, env, token)
            aid = reg["id"]
            path = "/v1/agents/" + aid
            worker = await worker_for(reg)
            source = env.op.post(channel, "@allow-worker inspect")
            assert await relay.poll_once(aid)
            queued = (await api.get(path + "/deliveries", headers=admin)).json()["deliveries"][0]
            reply = {"channel_id": channel, "reply_to": source["id"], "body": "Queued reply"}
            out = (await api.post(path + "/messages", json=reply, headers={**admin, "Idempotency-Key": "reply"})).json()

        def blocked(request):
            pytest.fail("Contacted a board removed from the allowlist")

        async with running(env, tmp_path / "relay", allowed_boards=[], board_transport=httpx.MockTransport(blocked)) as (relay, api, admin):
            assert not await relay.poll_once(aid)
            assert not await relay.flush_once(aid)
            assert (await api.post(path + "/next", headers=worker)).status_code == 204
            assert (await api.get(f"/v1/deliveries/{queued['id']}?body=true", headers=worker)).status_code == 403
            assert (await api.post("/v1/agents", json=data, headers={**admin, "Idempotency-Key": "one"})).status_code == 403
            assert (await api.get(path, headers=admin)).json()["error_code"] == "board_not_allowed"
            assert (await api.get("/v1/outbox/" + out["id"], headers=admin)).json()["state"] == "queued"

        async with running(env, tmp_path / "relay") as (relay, api, admin):
            assert (await pull(api, aid, worker))["id"] == queued["id"]
            assert await relay.flush_once(aid)

    asyncio.run(check())


def test_http_adapter_ack_race_shared_session_and_ambiguous_restart(env, tmp_path):
    async def check():
        channel = env.op.create_channel("http-work")["id"]
        _, token, _ = new_agent(env, "http-worker", channel)
        _, other_token, _ = new_agent(env, "http-other", channel)
        posts = []
        ack_early = False
        malformed_receipt = False

        async def boundary(request):
            if request.method == "GET":
                return httpx.Response(200, json={"state": "waiting"})
            payload = json.loads(request.content)
            posts.append(payload)
            if ack_early:
                delivery_path = "/v1/deliveries/" + payload["requestId"]
                item = (await api.get(delivery_path, headers=admin)).json()
                assert item["state"] == "dispatching" and item["accepted_at"] is None
                result = await api.post(
                    delivery_path + "/ack",
                    headers=other_worker,
                    json={"status": "dispatched"},
                )
                assert result.status_code == 200
                receipt = result.json()
                assert receipt["state"] == "dispatched" and receipt["accepted_at"]
                return httpx.Response(200, json={"ok": True})
            if malformed_receipt:
                return httpx.Response(200, json=[])
            raise httpx.ReadTimeout("lost receipt", request=request)

        adapter = HTTPAdapter(
            {
                "shared": {
                    "status_url": "http://session/status",
                    "prompt_url": "http://session/prompt",
                }
            },
            transport=httpx.MockTransport(boundary),
        )
        options = {"adapters": {"session-api": adapter}}
        async with running(env, tmp_path / "relay", **options) as (relay, api, admin):
            reg, _ = await register(
                api, admin, env, token, name="shared", adapter_ref="session-api"
            )
            other, _ = await register(
                api,
                admin,
                env,
                other_token,
                name="other",
                adapter_ref="session-api",
                default_route={"session_ref": "shared"},
            )
            aid = reg["id"]
            worker, other_worker = await worker_for(reg), await worker_for(other)
            env.op.post(channel, "@http-worker inspect")
            env.op.post(channel, "@http-other inspect")
            await relay.poll_once(aid)
            await relay.poll_once(other["id"])
            assert await relay.dispatch_once(aid)
            assert not await relay.dispatch_once(other["id"])
            item = (
                await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)
            ).json()["deliveries"][0]
            assert item["state"] == "uncertain"
            assert not await relay.dispatch_once(aid)
            token_in_prompt = token in posts[0]["text"]
            assert not token_in_prompt and "?body=true" in posts[0]["text"]
        async with running(env, tmp_path / "relay", **options) as (relay, api, admin):
            assert not await relay.dispatch_once(aid) and len(posts) == 1
            path = "/v1/deliveries/" + item["id"] + "/resolve"
            resolution = {
                "resolution": "handled",
                "evidence": "Operator confirmed the receipt in the session log.",
            }
            assert (
                await api.post(path, headers=await worker_for(reg), json=resolution)
            ).status_code == 403
            assert (await api.post(path, headers=admin, json=resolution)).json()[
                "state"
            ] == "handled"
            # The HTTP response can arrive after the worker has already ACKed.
            ack_early = True
            assert await relay.dispatch_once(other["id"])
            other_path = "/v1/agents/" + other["id"]
            status = (await api.get(other_path, headers=admin)).json()
            assert status["delivered_total"] == status["dispatched"] == 1
            assert status["handled_total"] == status["accepted_unhandled"] == 0
            assert len(posts) == 2
            early_ack_path = f"/v1/deliveries/{posts[1]['requestId']}/ack"
            handled = await api.post(
                early_ack_path, headers=other_worker, json={"status": "handled"}
            )
            assert handled.json()["state"] == "handled"
            env.op.post(channel, "@http-worker malformed receipt")
            await relay.poll_once(aid)
            ack_early = False
            malformed_receipt = True
            assert await relay.dispatch_once(aid)
            unresolved = (
                await api.get(
                    f"/v1/agents/{aid}/deliveries?state=uncertain", headers=admin
                )
            ).json()["deliveries"]
            assert len(unresolved) == 1 and unresolved[0]["accepted_at"] is None
            # A worker's ACK resolves an ambiguous submission and releases the session.
            ack_path = "/v1/deliveries/" + unresolved[0]["id"] + "/ack"
            dispatched = await api.post(
                ack_path, headers=worker, json={"status": "dispatched"}
            )
            assert dispatched.status_code == 200
            receipt = dispatched.json()
            assert receipt["state"] == "dispatched" and receipt["accepted_at"]
            status = (await api.get("/v1/agents/" + aid, headers=admin)).json()
            assert status["uncertain"] == status["accepted_unhandled"] == 0
            assert status["dispatched"] == status["handled_total"] == 1
            assert status["delivered_total"] == 2
            handled = await api.post(ack_path, headers=worker, json={"status": "handled"})
            assert handled.status_code == 200 and handled.json()["state"] == "handled"
            status = (await api.get("/v1/agents/" + aid, headers=admin)).json()
            assert status["handled_total"] == status["delivered_total"] == 2

    asyncio.run(check())


@pytest.mark.parametrize("busy_mentions", [False, True])
def test_pause_during_session_readiness_check_prevents_submit(env, tmp_path, busy_mentions):
    async def check():
        channel = env.op.create_channel("status-work")["id"]
        _, token, _ = new_agent(env, "status-worker", channel)
        posts = []

        async def boundary(request):
            if request.method == "GET":
                r = await api.patch(
                    "/v1/agents/" + reg["id"],
                    headers={**admin, "If-Match": '"1"'},
                    json={"enabled": False},
                )
                assert r.status_code == 200
                return httpx.Response(200, json={"state": "working" if busy_mentions else "waiting"})
            posts.append(request)
            return httpx.Response(200, json={"ok": True})

        adapter = HTTPAdapter(
            {
                "fixed": {
                    "status_url": "http://session/status",
                    "prompt_url": "http://session/prompt",
                }
            },
            transport=httpx.MockTransport(boundary),
            busy_mentions=busy_mentions,
        )
        async with running(
            env, tmp_path / "relay", adapters={"session-api": adapter}
        ) as (relay, api, admin):
            reg, _ = await register(
                api,
                admin,
                env,
                token,
                adapter_ref="session-api",
                default_route={"session_ref": "fixed"},
            )
            env.op.post(channel, "@status-worker inspect")
            await relay.poll_once(reg["id"])
            assert await relay.dispatch_once(reg["id"])
            assert not posts
            status = (await api.get("/v1/agents/" + reg["id"], headers=admin)).json()
            assert status["parked"] == 1 and status["delivered_total"] == 0

    asyncio.run(check())


def test_busy_mentions_bypass_ordinary_work_and_keep_independent_acks(env, tmp_path):
    async def check():
        channel = env.op.create_channel("steering-work")["id"]
        identity, token, agent = new_agent(env, "steering-worker", channel)
        state, posts = "waiting", []

        async def boundary(request):
            if request.method == "GET":
                return httpx.Response(200, json={"state": state})
            posts.append(json.loads(request.content)["requestId"])
            return httpx.Response(200, json={"ok": True})

        adapter = HTTPAdapter(
            {"one": {"status_url": "http://session/status", "prompt_url": "http://session/prompt"}},
            busy_mentions=True, ready_states=("waiting", "idle", "working"),
            transport=httpx.MockTransport(boundary),
        )
        async with running(env, tmp_path / "relay", adapters={"session": adapter}) as (relay, api, admin):
            reg, _ = await register(api, admin, env, token, adapter_ref="session", wake="all", listen={"mode": "joined"})
            aid, worker = reg["id"], await worker_for(reg)
            async def rows():
                return {r["message_id"]: r for r in (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]}
            async def ack(item):
                response = await api.post(f"/v1/deliveries/{item['id']}/ack", headers=worker, json={"status": "handled"})
                assert response.status_code == 200

            work = env.op.post(channel, "Implement the feature")
            await relay.poll_once(aid)
            assert await relay.dispatch_once(aid)
            original = (await rows())[work["id"]]
            state = "working"
            agent.post(channel, "Working on it", reply_to=work["id"])
            reply = env.op.post(channel, "more discussion, no request to interrupt", reply_to=work["id"])
            ordinary = env.op.post(channel, "unrelated channel discussion")
            dm = env.op.open_dm(identity["id"])["id"]
            plain_dm = env.op.post(dm, "no mention here either")
            mention = env.op.post(channel, "@steering-worker change direction", reply_to=work["id"])
            await relay.poll_once(aid)
            assert await relay.dispatch_once(aid)
            current = await rows()
            assert current[mention["id"]]["state"] == "accepted" and current[mention["id"]]["steering"]
            assert current[original["message_id"]]["state"] == "accepted"
            assert all(current[m["id"]]["state"] == "queued" for m in (reply, ordinary, plain_dm))
            assert posts == [original["id"], current[mention["id"]]["id"]]
            # Even an accepted mention cannot hide a later course correction.
            dm_mention = env.op.post(dm, "@steering-worker status please")
            await relay.poll_once(aid)
            assert await relay.dispatch_once(aid)
            current = await rows()
            assert current[dm_mention["id"]]["state"] == "accepted"
            status = (await api.get(f"/v1/agents/{aid}", headers=admin)).json()
            assert status["accepted_unhandled"] == 3
            assert status["oldest_accepted_at"] == original["accepted_at"]
            await ack(current[mention["id"]])
            current = await rows()
            assert current[work["id"]]["state"] == current[dm_mention["id"]]["state"] == "accepted"
            await ack(current[dm_mention["id"]])
            await ack(current[work["id"]])
            # A permissive ready_states setting cannot make ordinary work steer.
            assert await relay.dispatch_once(aid)
            assert len(posts) == 3
            state = "waiting"
            async with asyncio.timeout(5):
                while True:
                    current = await rows()
                    if all(current[m["id"]]["state"] == "handled" for m in (reply, ordinary, plain_dm)):
                        break
                    await relay.dispatch_once(aid)
                    for item in (await rows()).values():
                        if item["state"] == "accepted":
                            await ack(item)
                    await asyncio.sleep(.02)
            assert len(posts) == 6 and len(set(posts)) == 6
            final = (await api.get(f"/v1/agents/{aid}", headers=admin)).json()
            assert final["handled_total"] == final["delivered_total"] == 6
            assert final["queued"] == final["accepted_unhandled"] == 0

    asyncio.run(check())


def test_busy_mention_rechecks_edits_and_current_activity_before_submit(env, tmp_path):
    async def check():
        channel = env.op.create_channel("steering-access", private=True)["id"]
        identity, token, _ = new_agent(env, "steering-access-worker", channel)
        posts, suppress = [], False
        seen, release = asyncio.Event(), asyncio.Event()
        async with httpx.AsyncClient() as upstream:
            async def board_boundary(request):
                response = await upstream.send(request)
                if suppress and request.url.path == "/v1/activity":
                    # A board may suppress a ping after its snapshot was queued
                    # (for example current trust), yet GET/source still lists it.
                    return httpx.Response(200, json={**response.json(), "messages": []})
                return response

            async def session_boundary(request):
                if request.method == "GET":
                    seen.set()
                    await release.wait()
                    return httpx.Response(200, json={"state": "working"})
                posts.append(request)
                return httpx.Response(200, json={"ok": True})

            adapter = HTTPAdapter({"one": {"status_url": "http://session/status", "prompt_url": "http://session/prompt"}}, busy_mentions=True, transport=httpx.MockTransport(session_boundary))
            async with running(env, tmp_path / "relay", adapters={"session": adapter}, board_transport=httpx.MockTransport(board_boundary)) as (relay, api, admin):
                reg, _ = await register(api, admin, env, token, adapter_ref="session")
                aid = reg["id"]
                source = env.op.post(channel, "@steering-access-worker change this")
                await relay.poll_once(aid)
                cursor = (await api.get(f"/v1/agents/{aid}", headers=admin)).json()["cursor"]
                pending = asyncio.create_task(relay.dispatch_once(aid))
                await asyncio.wait_for(seen.wait(), 3)
                env.op.edit(channel, source["id"], "actually, ordinary discussion")
                release.set()
                assert await pending
                changed = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"][0]
                assert changed["state"] == "queued" and not changed["mention"] and changed["error_code"] == "mention_changed"
                assert not posts
                assert (await api.get(f"/v1/agents/{aid}", headers=admin)).json()["cursor"] == cursor
                source = env.op.post(channel, "@steering-access-worker current ping eligibility")
                await relay.poll_once(aid)
                suppress = True
                await relay.dispatch_once(aid)
                assert not posts
                current = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"][-1]
                assert current["state"] == "queued" and current["error_code"] == "mention_changed"
                suppress = False
                env.op.post(channel, "@steering-access-worker loses access")
                await relay.poll_once(aid)
                env.op.remove_member(channel, identity["id"])
                assert not await relay.dispatch_once(aid)
                current = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"][-1]
                assert current["state"] == "failed" and not posts

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["disabled", "refused", "accepted"])
def test_launcher_busy_mention_capability_and_native_refusal(env, tmp_path, mode):
    from msgboard.relay.adapters import LauncherAdapter

    async def check():
        channel = env.op.create_channel("launcher-steering")["id"]
        _, token, _ = new_agent(env, "launcher-steering-worker", channel)
        submitted = []

        async def boundary(request):
            assert request.headers["X-AM-Request"] == "1"
            assert request.url.params["from"] == "controller"
            if request.method == "GET":
                if mode == "disabled":
                    assert request.url.path.endswith("/wait")
                else:
                    assert request.url.path == "/api/agents/session"
                return httpx.Response(200, json={"id": "session", "state": "working", "matched": False})
            submitted.append(json.loads(request.content)["requestId"])
            if mode == "refused":
                return httpx.Response(409, json={"code": "codex-task-busy"})
            return httpx.Response(200, json={"ok": True, "id": "session"})

        adapter = LauncherAdapter("http://127.0.0.1:9000", "controller", {"one": "session"}, busy_mentions=mode != "disabled", transport=httpx.MockTransport(boundary))
        async with running(env, tmp_path / "relay", adapters={"managed": adapter}) as (relay, api, admin):
            reg, _ = await register(api, admin, env, token, adapter_ref="managed")
            env.op.post(channel, "@launcher-steering-worker status")
            await relay.poll_once(reg["id"])
            assert await relay.dispatch_once(reg["id"])
            item = (await api.get(f"/v1/agents/{reg['id']}/deliveries", headers=admin)).json()["deliveries"][0]
            assert item["state"] == ("accepted" if mode == "accepted" else "queued")
            assert len(submitted) == (0 if mode == "disabled" else 1)
            if mode == "disabled":
                assert item["error_code"] == "busy_mentions_unsupported"
            elif mode == "refused":
                assert item["accepted_at"] is None and item["error_code"] == "session_busy"

    asyncio.run(check())


def test_busy_mention_uncertainty_and_separate_acks_survive_restart(env, tmp_path):
    async def check():
        channel = env.op.create_channel("steering-restart")["id"]
        _, token, _ = new_agent(env, "restart-steering-worker", channel)
        _, other_token, _ = new_agent(env, "restart-steering-other", channel)
        state, ambiguous, posts = "waiting", False, []

        async def boundary(request):
            if request.method == "GET":
                return httpx.Response(200, json={"state": state})
            posts.append(json.loads(request.content)["requestId"])
            if ambiguous:
                raise httpx.ReadTimeout("submission receipt lost", request=request)
            return httpx.Response(200, json={"ok": True})

        adapter = HTTPAdapter({"one": {"status_url": "http://session/status", "prompt_url": "http://session/prompt"}}, busy_mentions=True, transport=httpx.MockTransport(boundary))
        options = {"adapters": {"session": adapter}}
        async with running(env, tmp_path / "relay", **options) as (relay, api, admin):
            reg, _ = await register(api, admin, env, token, adapter_ref="session", wake="all", listen={"mode": "joined"})
            other, _ = await register(api, admin, env, other_token, name="other", adapter_ref="session", default_route={"session_ref": "one"})
            aid, worker = reg["id"], await worker_for(reg)
            source = env.op.post(channel, "ordinary initial work")
            await relay.poll_once(aid)
            assert await relay.dispatch_once(aid)
            state, ambiguous = "working", True
            mention = env.op.post(channel, "@restart-steering-worker change course")
            await relay.poll_once(aid)
            assert await relay.dispatch_once(aid)
            items = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]
            assert [(r["message_id"], r["state"]) for r in items] == [(source["id"], "accepted"), (mention["id"], "uncertain")]
            env.op.post(channel, "@restart-steering-other shared session")
            await relay.poll_once(other["id"])
            assert not await relay.dispatch_once(other["id"])
        async with running(env, tmp_path / "relay", **options) as (relay, api, admin):
            assert not await relay.dispatch_once(aid)
            assert not await relay.dispatch_once(other["id"])
            assert len(posts) == 2
            for item in reversed(items):
                r = await api.post(f"/v1/deliveries/{item['id']}/ack", headers=worker, json={"status": "handled"})
                assert r.status_code == 200
            status = (await api.get(f"/v1/agents/{aid}", headers=admin)).json()
            assert status["handled_total"] == status["delivered_total"] == 2
            ambiguous = False
            assert await relay.dispatch_once(other["id"])
            assert len(posts) == 3

    asyncio.run(check())


def test_busy_mention_bypasses_an_ordinary_readiness_wait(env, tmp_path):
    async def check():
        channel = env.op.create_channel("steering-readiness")["id"]
        _, token, _ = new_agent(env, "readiness-steering-worker", channel)
        waiting, release = asyncio.Event(), asyncio.Event()
        posts = []

        async def boundary(request):
            if request.url.path == "/wait":
                waiting.set()
                await release.wait()
                # A readiness response predating the steering input must not
                # submit ordinary work after that input changes the session.
                return httpx.Response(200, json={"state": "waiting"})
            if request.method == "GET":
                return httpx.Response(200, json={"state": "working"})
            posts.append(json.loads(request.content)["requestId"])
            return httpx.Response(200, json={"ok": True})

        adapter = HTTPAdapter({"one": {"status_url": "http://session/wait", "busy_status_url": "http://session/status", "prompt_url": "http://session/prompt"}}, busy_mentions=True, transport=httpx.MockTransport(boundary))
        async with running(env, tmp_path / "relay", adapters={"session": adapter}, run_workers=True, poll_wait=0) as (_relay, api, admin):
            reg, _ = await register(api, admin, env, token, adapter_ref="session", wake="all", listen={"mode": "joined"})
            aid = reg["id"]
            ordinary = env.op.post(channel, "ordinary discussion")
            try:
                await asyncio.wait_for(waiting.wait(), 3)
                mention = env.op.post(channel, "@readiness-steering-worker status")
                async with asyncio.timeout(5):
                    while True:
                        items = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]
                        if any(r["message_id"] == mention["id"] and r["state"] == "accepted" for r in items):
                            break
                        await asyncio.sleep(.02)
                assert len(posts) == 1
                by_message = {r["message_id"]: r for r in items}
                assert by_message[mention["id"]]["state"] == "accepted"
                assert by_message[ordinary["id"]]["accepted_at"] is None
            finally:
                release.set()
            async with asyncio.timeout(5):
                while True:
                    items = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]
                    if any(r["message_id"] == ordinary["id"] and r["state"] == "queued" for r in items):
                        break
                    await asyncio.sleep(.02)
            assert len(posts) == 1

    asyncio.run(check())


@pytest.mark.parametrize("inactive", ["paused", "auth_failed"])
def test_inactive_mentions_do_not_starve_a_shared_session(env, tmp_path, inactive):
    async def check():
        channel = env.op.create_channel("shared-priority")["id"]
        identity, token, _ = new_agent(env, "inactive-steering-worker", channel)
        _, other_token, _ = new_agent(env, "healthy-steering-worker", channel)
        posts = []

        async def boundary(request):
            if request.method == "GET":
                return httpx.Response(200, json={"state": "waiting"})
            posts.append(json.loads(request.content)["requestId"])
            return httpx.Response(200, json={"ok": True})

        adapter = HTTPAdapter({"one": {"status_url": "http://session/status", "prompt_url": "http://session/prompt"}}, busy_mentions=True, transport=httpx.MockTransport(boundary))
        async with running(env, tmp_path / "relay", adapters={"session": adapter}) as (relay, api, admin):
            first, _ = await register(api, admin, env, token, adapter_ref="session")
            env.op.post(channel, "@inactive-steering-worker queued")
            await relay.poll_once(first["id"])
            other, _ = await register(api, admin, env, other_token, name="other", adapter_ref="session", default_route={"session_ref": "one"}, wake="all", listen={"mode": "joined"})
            if inactive == "paused":
                response = await api.patch(f"/v1/agents/{first['id']}", headers={**admin, "If-Match": '"1"'}, json={"enabled": False})
                assert response.status_code == 200
            else:
                env.op.update_identity(identity["id"], disabled=True)
                assert not await relay.poll_once(first["id"])
            status = (await api.get(f"/v1/agents/{first['id']}", headers=admin)).json()
            assert status["status"] == inactive
            source = env.op.post(channel, "ordinary work for the healthy session")
            await relay.poll_once(other["id"])
            assert await relay.dispatch_once(other["id"])
            items = (await api.get(f"/v1/agents/{other['id']}/deliveries", headers=admin)).json()["deliveries"]
            assert len(items) == 1 and items[0]["message_id"] == source["id"] and items[0]["state"] == "accepted"
            assert posts == [items[0]["id"]]

    asyncio.run(check())


def test_removed_adapter_does_not_stop_roster_control_or_other_listeners(env, tmp_path):
    async def check():
        channel = env.op.create_channel("removed-adapter")["id"]
        _, token, _ = new_agent(env, "removed-push", channel)
        _, pull_token, _ = new_agent(env, "healthy-pull", channel)
        adapter = HTTPAdapter(
            {"one": {"status_url": "http://session/status", "prompt_url": "http://session/prompt"}},
            busy_mentions=True,
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={"state": "waiting", "ok": True})),
        )
        async with running(env, tmp_path / "relay", adapters={"old": adapter}) as (relay, api, admin):
            old, _ = await register(api, admin, env, token, adapter_ref="old")
            healthy, _ = await register(api, admin, env, pull_token, name="pull")
            pending = env.op.post(channel, "@removed-push keep this queued")
            await relay.poll_once(old["id"])
            original = (await api.get(f"/v1/agents/{old['id']}/deliveries", headers=admin)).json()["deliveries"][0]
        # The durable registrations outlive an operator configuration entry.
        async with running(env, tmp_path / "relay", adapters={}, run_workers=True, poll_wait=0) as (relay, api, admin):
            roster = await api.get("/v1/agents", headers=admin)
            assert roster.status_code == 200
            assert not next(a for a in roster.json()["agents"] if a["id"] == old["id"])["busy_mentions"]
            source = env.op.post(channel, "@healthy-pull still listening")
            async with asyncio.timeout(5):
                while True:
                    rows = (await api.get(f"/v1/agents/{healthy['id']}/deliveries", headers=admin)).json()["deliveries"]
                    broken = (await api.get(f"/v1/agents/{old['id']}", headers=admin)).json()
                    if rows and broken["status"] == "worker_failed":
                        break
                    await asyncio.sleep(.02)
            assert not relay.stop.is_set() and broken["error_code"] == "unknown_adapter"
            retained = (await api.get(f"/v1/agents/{old['id']}/deliveries", headers=admin)).json()["deliveries"][0]
            assert retained["id"] == original["id"] and retained["message_id"] == pending["id"]
            assert retained["state"] == "queued" and retained["attempts"] == 0
            worker = await worker_for(healthy)
            delivered = await pull(api, healthy["id"], worker)
            assert delivered["message"]["id"] == source["id"]
            ack = await api.post(f"/v1/deliveries/{delivered['id']}/ack", headers=worker, json={"status": "handled"})
            assert ack.status_code == 200
            removed = await api.delete(f"/v1/agents/{old['id']}", headers={**admin, "If-Match": f'"{broken["config_version"]}"'})
            assert removed.status_code == 202 and removed.json()["status"] == "removed"
            assert (await api.get("/v1/agents", headers=admin)).status_code == 200
            assert not relay.stop.is_set()

    asyncio.run(check())


def test_busy_refusal_backs_off_each_delivery_without_delaying_new_mentions(env, tmp_path):
    from msgboard.relay.adapters import LauncherAdapter

    async def check():
        channel = env.op.create_channel("busy-backoff")["id"]
        _, token, _ = new_agent(env, "backoff-worker", channel)
        posts, accept = [], set()

        async def boundary(request):
            if request.method == "GET":
                return httpx.Response(200, json={"id": "session", "state": "working"})
            payload = json.loads(request.content)
            posts.append({**payload, "at": datetime.now().timestamp()})
            if payload["requestId"] in accept:
                return httpx.Response(200, json={"ok": True, "id": "session"})
            return httpx.Response(409, json={"code": "codex-task-busy"})

        adapter = LauncherAdapter("http://127.0.0.1:9000", "controller", {"one": "session"}, busy_mentions=True, transport=httpx.MockTransport(boundary))
        options = {"adapters": {"managed": adapter}}
        async with running(env, tmp_path / "relay", **options) as (relay, api, admin):
            reg, _ = await register(api, admin, env, token, adapter_ref="managed")
            aid = reg["id"]
            async def rows():
                return {r["message_id"]: r for r in (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]}
            def due(item):
                return datetime.fromisoformat(item["retry_at"]).timestamp()

            old = env.op.post(channel, "@backoff-worker original request")
            await relay.poll_once(aid)
            assert await relay.dispatch_once(aid)
            first = (await rows())[old["id"]]
            assert first["state"] == "queued" and first["attempts"] == 1
            assert due(first) >= posts[0]["at"] + 2
            assert not await relay.dispatch_once(aid) and len(posts) == 1
            env.op.edit(channel, old["id"], "@backoff-worker revised direction")
            new = env.op.post(channel, "@backoff-worker a genuinely new mention")
            await relay.poll_once(aid)
            fresh = (await rows())[new["id"]]
            accept.add(fresh["id"])
            async with asyncio.timeout(5):
                while (await rows())[new["id"]]["state"] != "accepted":
                    await relay.dispatch_once(aid)
                    await asyncio.sleep(.02)
            accepted = (await rows())[new["id"]]
            assert accepted["attempts"] == 1
            worker = await worker_for(reg)
            ack = await api.post(f"/v1/deliveries/{accepted['id']}/ack", headers=worker, json={"status": "handled"})
            assert ack.status_code == 200
            async with asyncio.timeout(5):
                while (await rows())[old["id"]]["attempts"] < 2:
                    await relay.dispatch_once(aid)
                    await asyncio.sleep(.02)
            delayed = (await rows())[old["id"]]
            refusals = [p for p in posts if p["requestId"] == first["id"]]
            assert len(refusals) == delayed["attempts"] == 2
            assert "revised direction" in refusals[-1]["text"]
            assert due(delayed) >= refusals[-1]["at"] + 4
            assert delayed["state"] == "queued" and delayed["accepted_at"] is None
            assert not await relay.dispatch_once(aid) and len(posts) == 3
        async with running(env, tmp_path / "relay", **options) as (relay, api, admin):
            current = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]
            retained = next(r for r in current if r["id"] == delayed["id"])
            assert retained["retry_at"] == delayed["retry_at"] and retained["attempts"] == 2
            assert not await relay.dispatch_once(aid) and len(posts) == 3

    asyncio.run(check())


def test_source_access_rechecked_before_delivery(env, tmp_path):
    async def check():
        channel = env.op.create_channel("private-work", private=True)["id"]
        identity, token, _ = new_agent(env, "private-worker", channel)
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            reg, _ = await register(api, admin, env, token)
            env.op.post(channel, "@private-worker inspect confidential data")
            await relay.poll_once(reg["id"])
            env.op.remove_member(channel, identity["id"])
            denied = await api.post(
                f"/v1/agents/{reg['id']}/next", headers=await worker_for(reg)
            )
            assert denied.status_code == 404
            status = (await api.get("/v1/agents/" + reg["id"], headers=admin)).json()
            assert status["delivered_total"] == 0 and status["failed"] == 1
            failed = (
                await api.get(f"/v1/agents/{reg['id']}/deliveries?state=failed", headers=admin)
            ).json()["deliveries"][0]
            rejected = await api.post(
                f"/v1/deliveries/{failed['id']}/ack",
                json={"status": "dispatched"},
                headers=await worker_for(reg),
            )
            assert rejected.status_code == 409

    asyncio.run(check())


@pytest.mark.parametrize("ack_status", ["dispatched", "handled"])
def test_ack_survives_late_source_failure(env, tmp_path, ack_status):
    async def check():
        channel = env.op.create_channel("late-source", private=True)["id"]
        identity, token, _ = new_agent(env, "late-source-worker", channel)
        read_started, release_read = asyncio.Event(), asyncio.Event()
        held_path = None

        async with httpx.AsyncClient() as upstream:

            async def boundary(request):
                if request.url.path == held_path:
                    read_started.set()
                    await release_read.wait()
                return await upstream.send(request)

            async with running(
                env, tmp_path / "relay", board_transport=httpx.MockTransport(boundary)
            ) as (relay, api, admin):
                reg, _ = await register(api, admin, env, token)
                worker = await worker_for(reg)
                source = env.op.post(channel, "@late-source-worker inspect")
                assert await relay.poll_once(reg["id"])
                item = await pull(api, reg["id"], worker)
                held_path = f"/v1/messages/{source['id']}"
                delivery_path = f"/v1/deliveries/{item['id']}"
                next_path = f"/v1/agents/{reg['id']}/next"
                reread = asyncio.create_task(api.post(next_path, headers=worker))
                try:
                    await asyncio.wait_for(read_started.wait(), 3)
                    ack = await api.post(
                        delivery_path + "/ack",
                        headers=worker,
                        json={"status": ack_status},
                    )
                    assert ack.status_code == 200 and ack.json()["state"] == ack_status
                    env.op.remove_member(channel, identity["id"])
                finally:
                    release_read.set()
                assert (await asyncio.wait_for(reread, 3)).status_code == 404
                receipt = (await api.get(delivery_path, headers=admin)).json()
                assert receipt == ack.json()
                events = (await api.get("/v1/events?after=0", headers=admin)).json()[
                    "events"
                ]
                assert all(event["type"] != "delivery_failed" for event in events)

    asyncio.run(check())


@pytest.mark.parametrize("push", [False, True])
def test_transient_source_fetch_retries_before_submission(env, tmp_path, push):
    async def check():
        channel = env.op.create_channel("source-retry")["id"]
        _, token, _ = new_agent(env, "retry-worker", channel)
        faults, submissions = {}, []
        async with httpx.AsyncClient() as upstream:
            async def board_boundary(request):
                fault = faults.pop(request.url.path, None)
                if fault == "network":
                    raise httpx.ReadTimeout("upstream unavailable", request=request)
                if fault:
                    return httpx.Response(fault, headers={"Retry-After": "2"})
                return await upstream.send(request)

            async def session_boundary(request):
                if request.method == "GET":
                    return httpx.Response(200, json={"state": "waiting"})
                submissions.append(json.loads(request.content)["requestId"])
                return httpx.Response(200, json={"ok": True})

            adapter = HTTPAdapter({"one": {"status_url": "http://session/status", "prompt_url": "http://session/prompt"}}, transport=httpx.MockTransport(session_boundary))
            async with running(env, tmp_path / "relay", board_transport=httpx.MockTransport(board_boundary), adapters={"session": adapter}) as (relay, api, admin):
                reg, _ = await register(api, admin, env, token, adapter_ref="session" if push else "pull")
                aid, worker = reg["id"], await worker_for(reg)
                for fault in (503, 429, "network"):
                    source = env.op.post(channel, "@retry-worker inspect")
                    await relay.poll_once(aid)
                    path = "/v1/messages/" + str(source["id"])
                    faults[path] = fault
                    before = len(submissions)
                    started = datetime.now().timestamp()
                    if push:
                        assert not await relay.dispatch_once(aid)
                    else:
                        response = await api.post(f"/v1/agents/{aid}/next", headers=worker)
                        assert response.status_code == (503 if fault == "network" else fault)
                    rows = (await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]
                    queued = next(r for r in rows if r["message_id"] == source["id"])
                    assert queued["state"] == "queued" and queued["accepted_at"] is None
                    assert queued["error_code"].endswith("http_503" if fault == "network" else f"http_{fault}")
                    due = datetime.fromisoformat(queued["retry_at"].replace("Z", "+00:00")).timestamp()
                    assert due >= started + 2 and len(submissions) == before
                    # Observe the persisted retry deadline; no internal clock or
                    # database mutation can turn this into a successful retry.
                    if push:
                        assert not await relay.dispatch_once(aid)
                    else:
                        assert (await api.post(f"/v1/agents/{aid}/next", headers=worker)).status_code == 204
                    async with asyncio.timeout(5):
                        while datetime.now().timestamp() < due:
                            await asyncio.sleep(.02)
                    if push:
                        assert await relay.dispatch_once(aid)
                        assert submissions[before:] == [queued["id"]]
                    else:
                        item = await pull(api, aid, worker)
                        assert item["id"] == queued["id"] and item["message"]["id"] == source["id"]
                    ack = await api.post(f"/v1/deliveries/{queued['id']}/ack", headers=worker, json={"status": "handled"})
                    assert ack.status_code == 200 and ack.json()["state"] == "handled"
                    assert len((await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)).json()["deliveries"]) == len(rows)

    asyncio.run(check())


def test_outbox_restart_after_board_commit_posts_only_once(env, tmp_path):
    async def check():
        channel = env.op.create_channel("outbox-work")["id"]
        _, token, agent = new_agent(env, "outbox-worker", channel)
        async with httpx.AsyncClient() as upstream:

            async def interrupted(request):
                response = await upstream.send(request)
                if request.method == "POST" and request.url.path.endswith("/messages"):
                    raise asyncio.CancelledError()  # process lost after the board committed
                return response

            async with running(
                env,
                tmp_path / "relay",
                board_transport=httpx.MockTransport(interrupted),
            ) as (relay, api, admin):
                reg, _ = await register(api, admin, env, token)
                aid = reg["id"]
                source = env.op.post(channel, "@outbox-worker inspect")
                await relay.poll_once(aid)
                worker = await worker_for(reg)
                item = await pull(api, aid, worker)
                payload = {
                    "delivery_id": item["id"],
                    "channel_id": channel,
                    "reply_to": source["id"],
                    "body": "Done once.",
                }
                out = (
                    await api.post(
                        f"/v1/agents/{aid}/messages",
                        json=payload,
                        headers={**worker, "Idempotency-Key": "once"},
                    )
                ).json()
                with pytest.raises(asyncio.CancelledError):
                    await relay.flush_once(aid)
                assert len(agent.read(channel)["messages"]) == 2
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            assert await relay.flush_once(aid)
            receipt = (await api.get("/v1/outbox/" + out["id"], headers=admin)).json()
            messages = agent.read(channel)["messages"]
            assert receipt["state"] == "posted"
            assert (
                len(messages) == 2 and receipt["board_message_id"] == messages[1]["id"]
            )

    asyncio.run(check())


def test_relay_cli_and_background_workers(env, tmp_path):
    import subprocess
    import sys
    import time

    from msgboard.relay.client import RelayClient
    from tests.conftest import free_port

    channel = env.op.create_channel("cli-work")["id"]
    _, token, board_client = new_agent(env, "cli-worker", channel)
    folder = tmp_path / "relay"
    config = tmp_path / "relay.json"
    config.write_text(json.dumps({"allowed_boards": [env.url]}))
    command = [sys.executable, "-c", "from msgboard.relay.cli import main; main()"]
    result = subprocess.run(
        [*command, "init", "--data-dir", "relay"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (folder / "manage.token").stat().st_mode & 0o777 == 0o600
    denied = subprocess.run(
        [
            *command,
            "serve",
            "--data-dir",
            "relay",
            "--config",
            str(config),
            "--host",
            "0.0.0.0",
        ],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert denied.returncode != 0 and "only to loopback" in denied.stderr
    port = free_port()
    with (tmp_path / "server.log").open("w") as log:
        server = subprocess.Popen(
            [
                *command,
                "serve",
                "--data-dir",
                "relay",
                "--config",
                str(config),
                "--port",
                str(port),
            ],
            cwd=tmp_path,
            stdout=log,
            stderr=log,
        )
        try:
            with RelayClient(
                f"http://127.0.0.1:{port}",
                (folder / "manage.token").read_text().strip(),
            ) as controller:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        controller.agents()
                        break
                    except httpx.ConnectError:
                        assert time.monotonic() < deadline and server.poll() is None
                        time.sleep(0.05)
                registration = controller.request(
                    "POST",
                    "/agents",
                    headers={"Idempotency-Key": "cli"},
                    json={
                        "board_url": env.url,
                        "board_token": token,
                        "start": {"mode": "now"},
                        "default_route": {"session_ref": "cli"},
                    },
                )
                assert Path(registration["worker_token_file"]).is_absolute()
                aid = registration["id"]
                source = env.op.post(channel, "@cli-worker inspect")
                worker_token = (
                    Path(registration["worker_token_file"]).read_text().strip()
                )
                with RelayClient(f"http://127.0.0.1:{port}", worker_token) as worker:
                    item = worker.next(aid, wait=5)
                    assert item and item["message"]["id"] == source["id"]
                    out = worker.reply(
                        aid,
                        item,
                        "Completed through the relay.",
                        request_id="cli-reply",
                    )
                    cursor = controller.request("GET", "/events")["next_cursor"]
                    deadline = time.monotonic() + 10
                    while (
                        worker.request("GET", "/outbox/" + out["id"])["state"]
                        != "posted"
                    ):
                        assert time.monotonic() < deadline
                        cursor = controller.request(
                            "GET", "/events", params={"after": cursor, "wait": 2}
                        )["next_cursor"]
                    ack = [
                        *command,
                        "ack",
                        "--url",
                        f"http://127.0.0.1:{port}",
                        "--token-file",
                        registration["worker_token_file"],
                        "--delivery",
                        item["id"],
                    ]
                    for flags, expected in [
                        (["--status", "dispatched"], "dispatched"),
                        ([], "handled"),
                    ]:
                        result = subprocess.run(
                            [*ack, *flags], capture_output=True, text=True, check=True
                        )
                        assert json.loads(result.stdout)["state"] == expected
                assert len(board_client.read(channel)["messages"]) == 2
                assert controller.agents()["agents"][0]["handled_total"] == 1
        finally:
            server.terminate()
            server.wait(timeout=40)


def test_listening_wake_policy_scope_changes_and_worker_rotation(env, tmp_path):
    async def check():
        channel = env.op.create_channel("listen-work")["id"]
        _, token, _ = new_agent(env, "listen-worker", channel)
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            old = env.op.post(channel, "@listen-worker before registration")
            reg, data = await register(
                api, admin, env, token, listen={"mode": "joined"}
            )
            aid = reg["id"]
            worker = await worker_for(reg)
            ordinary = env.op.post(channel, "ordinary channel traffic")
            addressed = env.op.post(channel, "@listen-worker inspect")
            assert await relay.poll_once(aid)
            rows = (
                await api.get(f"/v1/agents/{aid}/deliveries", headers=admin)
            ).json()["deliveries"]
            assert [(r["message_id"], r["state"]) for r in rows] == [
                (ordinary["id"], "observed"),
                (addressed["id"], "queued"),
            ]
            assert all(r["message_id"] != old["id"] for r in rows)
            rejected = await api.post(
                f"/v1/deliveries/{rows[0]['id']}/ack",
                json={"status": "dispatched"},
                headers=worker,
            )
            assert rejected.status_code == 409
            path = "/v1/agents/" + aid
            bad_scope = await api.patch(
                path,
                json={"listen": {"mode": "addressed"}},
                headers={**admin, "If-Match": '"1"'},
            )
            assert bad_scope.status_code == 422
            await api.patch(
                path, json={"wake": "all"}, headers={**admin, "If-Match": '"1"'}
            )
            item = await pull(api, aid, worker)
            ack_path = f"/v1/deliveries/{item['id']}/ack"
            dispatched = await api.post(
                ack_path, json={"status": "dispatched"}, headers=worker
            )
            assert dispatched.json()["state"] == "dispatched"
            route = {"default_route": {"mode": "fixed", "session_ref": "new-worker"}}
            match = {**admin, "If-Match": '"2"'}
            busy = await api.patch(path, json=route, headers=match)
            assert busy.status_code == 409 and busy.json()["error"]["code"] == "agent_busy"
            handled = await api.post(ack_path, json={"status": "handled"}, headers=worker)
            assert handled.json()["state"] == "handled"
            # The old worker is still waiting for its next input when the session changes.
            waiting = asyncio.create_task(api.post(path + "/next?wait=3", headers=worker))
            await asyncio.sleep(0)  # let the request enter the ASGI app
            rebound = await api.patch(path, json=route, headers=match)
            assert rebound.status_code == 200
            assert rebound.json()["default_route"] == route["default_route"]
            assert (await api.get(path, headers=worker)).status_code == 401
            worker = await worker_for(reg)
            unaddressed = env.op.post(channel, "new ordinary traffic")
            assert await relay.poll_once(aid)
            assert (await waiting).status_code == 401
            pending = (await api.get(path + "/deliveries?state=queued", headers=admin)).json()
            assert pending["deliveries"][0]["attempts"] == 0
            assert (await pull(api, aid, worker))["message"]["id"] == unaddressed["id"]
            for changes in (
                {"board_url": "http://localhost.example.org"},
                {"board_token": "bad\nheader"},
                {"board_url": "https://not-configured.example.org"},
                {"board_token": "invalid-board-token"},
            ):
                rejected = await api.post(
                    "/v1/agents",
                    json={**data, **changes},
                    headers={**admin, "Idempotency-Key": "invalid"},
                )
                assert rejected.status_code in (401, 403, 422)
            assert (
                len((await api.get("/v1/agents", headers=admin)).json()["agents"]) == 1
            )

    asyncio.run(check())


def test_launcher_adapter_waits_attributes_and_checks_receipts(env, tmp_path):
    from msgboard.relay.adapters import load_adapters

    async def check():
        channel = env.op.create_channel("managed-work")["id"]
        targets = {
            "codex": "codex/session",
            "claude": "claude-session",
            "not-ready": "not-ready",
            "wrong-binding": "wrong-binding",
            "busy": "busy",
            "ambiguous": "ambiguous",
            "wrong-receipt": "wrong-receipt",
        }
        submitted = []

        async def remote(request):
            assert request.headers["X-AM-Request"] == "1"
            assert request.url.params["from"] == "relay/controller"
            target = request.url.path.removeprefix("/api/agents/").rsplit("/", 1)[0]
            if request.url.path.endswith("/wait"):
                assert request.url.params["settle"] == "15"
                assert request.url.params["timeout"] == "20"
                assert request.url.params["state"] == "waiting,idle"
                return httpx.Response(
                    200,
                    json={
                        "id": "different" if target == "wrong-binding" else target,
                        "state": "waiting",
                        "matched": target != "not-ready",
                    },
                )
            assert request.url.path.endswith("/prompt")
            payload = json.loads(request.content)
            assert request.headers["Idempotency-Key"] == payload["requestId"]
            assert "worker credential" in payload["text"]
            submitted.append(target)
            if target == "busy":
                return httpx.Response(
                    409, json={"code": "codex-task-busy", "error": "working"}
                )
            if target == "ambiguous":
                return httpx.Response(
                    409, json={"code": "input-not-ready", "data": {"typed": True}}
                )
            if target == "codex/session":
                assert b"codex%2Fsession" in request.url.raw_path
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "id": "different" if target == "wrong-receipt" else target,
                },
            )

        adapters = load_adapters(
            {
                "managed": {
                    "kind": "launcher",
                    "base_url": "http://127.0.0.1:9000",
                    "sender_session": "relay/controller",
                    "sessions": targets,
                }
            },
            transport=httpx.MockTransport(remote),
        )
        async with running(env, tmp_path / "relay", adapters=adapters) as (
            relay,
            api,
            admin,
        ):
            for index, ref in enumerate(targets):
                _, token, _ = new_agent(env, "managed-" + str(index), channel)
                reg, _ = await register(
                    api,
                    admin,
                    env,
                    token,
                    name=ref,
                    adapter_ref="managed",
                    default_route={"session_ref": ref},
                )
                env.op.post(channel, "@managed-" + str(index) + " inspect")
                await relay.poll_once(reg["id"])
                assert await relay.dispatch_once(reg["id"])
                item = (
                    await api.get(
                        "/v1/agents/" + reg["id"] + "/deliveries", headers=admin
                    )
                ).json()["deliveries"][0]
                if ref in ("codex", "claude"):
                    assert item["state"] == "accepted"
                    await api.post(
                        "/v1/deliveries/" + item["id"] + "/ack",
                        headers=await worker_for(reg),
                        json={"status": "handled"},
                    )
                elif ref in ("not-ready", "wrong-binding", "busy"):
                    assert item["state"] == "queued"
                else:
                    assert item["state"] == "uncertain"
                    before = len(submitted)
                    assert not await relay.dispatch_once(reg["id"])
                    assert len(submitted) == before
            assert submitted == [
                "codex/session",
                "claude-session",
                "busy",
                "ambiguous",
                "wrong-receipt",
            ]
        for changes in (
            {"sender_session": ""},
            {"sessions": {"self": "relay/controller"}},
            {"base_url": "http://localhost.example.org"},
            {"kind": "unknown"},
        ):
            with pytest.raises(ValueError):
                load_adapters(
                    {
                        "bad": {
                            "kind": "launcher",
                            "base_url": "http://localhost:9000",
                            "sender_session": "relay/controller",
                            "sessions": targets,
                            **changes,
                        }
                    }
                )

    asyncio.run(check())


def test_paused_legacy_import_preserves_policy_cursor_and_uncertainty(env, tmp_path):
    async def check():
        channel = env.op.create_channel("migration", private=True)["id"]
        identity, token, agent = new_agent(env, "migrating", channel)
        _, _, peer = new_agent(env, "peer", channel)
        old = env.op.post(channel, "@migrating old queued input")
        ambiguous = env.op.post(channel, "@migrating possibly submitted input")
        messages = agent.read(channel)["messages"]
        old_source = next(m for m in messages if m["id"] == old["id"])
        ambiguous_source = next(m for m in messages if m["id"] == ambiguous["id"])
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            reg, _ = await register(api, admin, env, token, enabled=False,
                listen={"mode": "joined"}, legacy_wake={"human_only_channels": [channel]},
                start={"mode": "after", "message_id": 0})
            worker = await worker_for(reg)
            assert not reg["enabled"] and not await relay.poll_once(reg["id"])
            path = f"/v1/agents/{reg['id']}/import"
            payload = {"cursor": ambiguous["id"], "queued": [old_source], "uncertain": [ambiguous_source], "evidence": "quiesced legacy listener snapshot"}
            h = {**admin, "If-Match": '"1"', "Idempotency-Key": "migration-import"}
            assert (await api.post(path, json=payload, headers=worker)).status_code == 403
            imported = await api.post(path, json=payload, headers=h)
            assert imported.status_code == 200, imported.text
            assert imported.json()["uncertain"] == 1
            assert (await api.post(path, json=payload, headers=h)).status_code == 200
            assert (await api.post(path, json={**payload, "cursor": 0}, headers=h)).status_code == 409
            # Resume doesn't replay ambiguous input or bypass its handling barrier.
            patch = await api.patch(f"/v1/agents/{reg['id']}", json={"enabled": True}, headers={**admin, "If-Match": '"2"'})
            assert patch.status_code == 200
            assert (await api.post(f"/v1/agents/{reg['id']}/next", headers=worker)).status_code == 204
            rows = (await api.get(f"/v1/agents/{reg['id']}/deliveries", headers=admin)).json()["deliveries"]
            ambiguous_delivery = next(d for d in rows if d["message_id"] == ambiguous["id"])
            assert (await api.post(f"/v1/deliveries/{ambiguous_delivery['id']}/resolve", json={"resolution": "handled", "evidence": "verified prior handling"}, headers=admin)).status_code == 200
            queued = await pull(api, reg["id"], worker)
            assert queued["message_id"] == old["id"]
            await api.post(f"/v1/deliveries/{queued['id']}/ack", json={"status": "handled"}, headers=worker)
            human = env.op.post(channel, "ordinary human channel post")
            own = agent.post(channel, "my own update")
            other = peer.post(channel, "ordinary agent chatter")
            addressed = peer.post(channel, "@migrating explicit question")
            assert await relay.poll_once(reg["id"])
            items = (await api.get(f"/v1/agents/{reg['id']}/deliveries", headers=admin)).json()["deliveries"]
            states = {d["message_id"]: d["state"] for d in items}
            assert states[human["id"]] == states[addressed["id"]] == "queued"
            assert states.get(own["id"]) in (None, "observed")
            assert states[other["id"]] == "observed"
            # The cursor already covers the imported items; later polls never duplicate them.
            assert len([d for d in items if d["message_id"] == old["id"]]) == 1
            assert (await api.post(path, json={**payload, "evidence": "another import"}, headers={**h, "If-Match": '"3"', "Idempotency-Key": "active-import"})).status_code == 409
    asyncio.run(check())


def test_strict_collector_scope_keeps_selected_public_and_own_dms_only(env, tmp_path):
    async def check():
        public = env.op.create_channel("strict-public")["id"]
        outside = env.op.create_channel("outside-public")["id"]
        private = env.op.create_channel("outside-private", private=True)["id"]
        identity, token, agent = new_agent(env, "native-collector", public)
        env.op.add_member(private, identity["id"])
        async with running(env, tmp_path / "relay") as (relay, api, admin):
            reg, _ = await register(api, admin, env, token, listen={"mode": "channels", "channel_ids": [public]}, wake="all")
            worker = await worker_for(reg)
            previous = env.op.post(outside, "@native-collector outside addressed source")
            assert await relay.poll_once(reg["id"])
            rows = (await api.get(f"/v1/agents/{reg['id']}/deliveries", headers=admin)).json()["deliveries"]
            delivery = next(d for d in rows if d["message_id"] == previous["id"])
            patched = await api.patch(f"/v1/agents/{reg['id']}", json={"strict_scope": True, "enabled": False}, headers={**admin, "If-Match": '"1"'})
            assert patched.status_code == 200 and patched.json()["strict_scope"]
            assert (await api.get(f"/v1/deliveries/{delivery['id']}?body=true", headers=worker)).status_code == 403
            filtered = await api.post(f"/v1/deliveries/{delivery['id']}/resolve", json={"resolution": "filtered", "evidence": "Source outside selected public scope, classified by metadata"}, headers=admin)
            assert filtered.status_code == 200 and filtered.json()["state"] == "observed"
            await api.patch(f"/v1/agents/{reg['id']}", json={"enabled": True}, headers={**admin, "If-Match": '"2"'})
            yes = env.op.post(public, "ordinary selected public source")
            no_public = env.op.post(outside, "@native-collector not selected")
            no_private = env.op.post(private, "@native-collector private source")
            dm = env.op.open_dm(identity["id"])["id"]
            direct = env.op.post(dm, "own DM stays available")
            assert await relay.poll_once(reg["id"])
            rows = (await api.get(f"/v1/agents/{reg['id']}/deliveries", headers=admin)).json()["deliveries"]
            ids = {d["message_id"] for d in rows}
            assert yes["id"] in ids and direct["id"] in ids
            assert no_public["id"] not in ids and no_private["id"] not in ids
            item = await pull(api, reg["id"], worker)
            assert item["message_id"] == yes["id"]
            await api.post(f"/v1/deliveries/{item['id']}/ack", json={"status": "handled"}, headers=worker)
            assert (await pull(api, reg["id"], worker))["message_id"] == direct["id"]
    asyncio.run(check())

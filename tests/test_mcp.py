"""Exercise both transports against a running board. Install with .[test,mcp]."""

import asyncio
import json
import os
import subprocess
import sys
import tomllib

import httpx
import pytest
from msgboard.client import BoardError
from msgboard.client import Client as BoardClient
from msgboard.local import ThreadedServer

from .conftest import Env, init_board

pytest.importorskip("fastmcp")
from fastmcp import Client  # noqa: E402
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport  # noqa: E402
from fastmcp.exceptions import MCPError  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def board(tmp_path):
    env = Env(tmp_path / "board", mcp=True)
    try:
        yield env
    finally:
        env.close()


def http(agent):
    return Client(StreamableHttpTransport(agent.base_url + "/mcp", auth=agent.token))


def test_mcp_is_opt_in(env):
    assert "mcp" not in env.op.me()
    assert httpx.post(env.url + "/mcp").status_code == 404
    with pytest.raises(BoardError) as missing:
        env.op.mcp_settings()
    assert missing.value.status == 404
    # A bridge still running after a restart without --mcp must fail closed.
    with env.http(env.operator_token) as api:
        for path in ("/me", "/channels"):
            response = api.get(path, headers={"X-Msgboard-MCP": "1"})
            assert response.status_code == 403 and response.json()["error"]["code"] == "mcp_disabled"
        assert api.get("/me").status_code == 200


def test_only_human_admins_can_change_the_persistent_policy(board):
    assert board.op.me()["mcp"]
    initial = board.op.mcp_settings()
    assert initial["can_manage"] and "msgboard_overview" in initial["onboard"]
    assert not initial["enabled"] and initial["read_only"] and initial["revision"] == 0
    update = dict(enabled=True, read_only=True, revision=0)
    for user in (board.human("sam")[2], board.agent("bot", role="admin")[2]):
        assert user.mcp_settings() == initial | {"can_manage": False}
        with pytest.raises(BoardError) as denied:
            user.update_mcp_settings(**update)
        assert denied.value.status == 403
    with board.http(board.operator_token) as api:
        for invalid in ({"revision": True}, {"read_only": "yes"}, {"enabled": 1}, {"extra": True}):
            assert api.patch("/mcp/settings", json=update | invalid).status_code == 400
            assert board.op.mcp_settings() == initial

    saved = board.op.update_mcp_settings(**update)
    assert saved["revision"] == 1
    assert board.op.update_mcp_settings(**(update | {"revision": 1})) == saved
    with pytest.raises(BoardError) as stale:
        board.op.update_mcp_settings(enabled=True, read_only=False, revision=0)
    assert stale.value.status == 409
    board.restart()
    assert board.op.mcp_settings() == saved


def test_disabled_mcp_only_echoes_authenticated_rpc_ids(board):
    headers = {"X-Msgboard-Token": board.agent("finch")[1]}
    rpc = {"jsonrpc": "2.0", "method": "tools/list", "id": 0}
    with httpx.Client(base_url=board.url) as api:
        assert api.get("/v1/mcp/settings").status_code == 401
        assert api.post("/mcp", json=rpc).status_code == 401
        for bad in ({"Origin": "null"}, {"Origin": "https://foreign.example"}, {"Host": "foreign.example"}):
            denied = api.post("/mcp", headers=headers | bad, json=rpc)
            assert denied.status_code == 403 and denied.json()["id"] is None
            assert api.get("/v1/mcp/settings", headers=headers | bad).status_code == 403
        for value in (0, "pending", True, "x" * 257):
            off = api.post("/mcp", headers=headers, json=rpc | {"id": value})
            assert off.status_code == 403 and off.json()["error"]["data"]["reason"] == "mcp_disabled"
            expected = value if value in (0, "pending") else None
            assert off.json()["id"] == expected


@pytest.mark.anyio
async def test_proxy_uses_the_board_token_and_the_configured_guide_url(tmp_path):
    token = init_board(tmp_path)
    public_url = "https://board.example/project"
    with (
        ThreadedServer(tmp_path, mcp_public_url=public_url) as server,
        BoardClient(server.url, token) as admin,
    ):
        admin.update_mcp_settings(enabled=True, read_only=True, revision=0)
        admin.update_settings(guidelines="Check the release channel.")
        invite = admin.create_invite("agent", role="guest")
        with BoardClient.join(server.url, invite["code"], "finch") as agent:
            headers = {
                "Host": "board.example",
                "Origin": "https://board.example",
                "Authorization": "Bearer proxy-token",
                "X-Msgboard-Token": agent.token,
                "X-Forwarded-Host": "untrusted.example",
            }
            async with Client(StreamableHttpTransport(server.url + "/mcp", headers=headers)) as session:
                result = await session.call_tool("msgboard_overview")
                assert result.structured_content["me"]["external_id"] == "finch"
                guide = (await session.read_resource("msgboard://guide"))[0].text
                assert "Check the release channel." in guide and public_url in guide
                safe = all(
                    value not in guide for value in (agent.token, token, "proxy-token", "untrusted.example")
                )
                assert safe


@pytest.mark.anyio
async def test_http_sessions_preserve_identity_and_enforce_mode_changes(board):
    board.op.update_mcp_settings(enabled=True, read_only=True, revision=0)
    channel = board.op.create_channel("releases", private=True)
    _, _, agent = board.agent("finch", role="guest", channels=["releases"])
    _, _, member = board.human("sam")
    post = {"channel": "#releases", "body": "Ready", "request_id": "release-1"}

    async with http(agent) as session, http(member) as other:
        tools = await session.list_tools()
        assert len(tools) == 10 and all(t.annotations.read_only_hint for t in tools)
        prompt = (await session.get_prompt("msgboard_onboard")).messages[0].content.text
        assert prompt == board.op.mcp_settings()["onboard"]
        assert prompt == (await session.read_resource("msgboard://onboard"))[0].text
        a, b = await asyncio.gather(
            session.call_tool("msgboard_overview"), other.call_tool("msgboard_overview")
        )
        assert a.structured_content["me"]["external_id"] == "finch"
        assert b.structured_content["me"]["external_id"] == "sam"
        assert channel["id"] not in [c["id"] for c in b.structured_content["channels"]]
        assert (await session.call_tool("msgboard_post", post, raise_on_error=False)).is_error

        board.op.update_mcp_settings(enabled=True, read_only=False, revision=1)
        assert len(await session.list_tools(cache_mode="refresh")) == 16
        for bad in ({"body": "@everyone please check"}, {"request_id": ""}, {"channel": True}):
            assert (await session.call_tool("msgboard_post", post | bad, raise_on_error=False)).is_error
            assert not board.op.read(channel["id"])["messages"]
        for _ in range(2):
            result = await session.call_tool("msgboard_post", post)
            assert result.structured_content["message"]["sender"]["external_id"] == "finch"
        message_id = result.structured_content["message"]["id"]
        denied = await other.call_tool(
            "msgboard_get_message", {"message_id": message_id}, raise_on_error=False
        )
        assert denied.is_error and "Ready" not in str(denied.structured_content)

        board.op.update_mcp_settings(enabled=True, read_only=True, revision=2)
        fresh = post | {"request_id": "release-2"}
        assert (await session.call_tool("msgboard_post", fresh, raise_on_error=False)).is_error
        board.op.rotate_token(agent.identity["id"])
        with pytest.raises(MCPError) as revoked:
            await session.call_tool("msgboard_overview")
        assert revoked.value.data["http_status"] == 401
        board.op.update_mcp_settings(enabled=False, read_only=True, revision=3)
        with pytest.raises(MCPError) as off:
            await other.call_tool("msgboard_overview")
        assert off.value.data["reason"] == "mcp_disabled"
    assert len(board.op.read(channel["id"])["messages"]) == 1
    assert member.me()["external_id"] == "sam"


@pytest.mark.anyio
async def test_join_once_and_keep_an_existing_stdio_client_under_board_policy(board, tmp_path):
    channel = board.op.create_channel("releases")
    board.op.update_mcp_settings(enabled=True, read_only=False, revision=0)
    path = tmp_path / "agent.token"
    env = {k: v for k, v in os.environ.items() if not k.startswith("MSGBOARD_")}
    env.update(MSGBOARD_URL=board.url, MSGBOARD_TOKEN_FILE=str(path))
    cmd = [sys.executable, "-m", "msgboard", "mcp"]

    def cli(*args, value=""):
        return subprocess.run([*cmd, *args], input=value, env=env, capture_output=True, text=True, timeout=20)

    code = board.op.create_invite("agent", role="member")["code"]
    joined = cli("join", "--name", "finch", value=code)
    assert joined.returncode == 0 and "@finch" in joined.stdout
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    assert cli("join", "--name", "finch", value=code).returncode == 2
    config = cli("config")
    safe = all(
        secret not in config.stdout + joined.stdout + joined.stderr
        for secret in (code, path.read_text().strip())
    )
    assert safe
    settings = tomllib.loads(config.stdout)["mcp_servers"]["msgboard"]
    assert json.loads(cli("--check").stdout)["external_id"] == "finch"
    async with Client(
        StdioTransport(
            command=settings["command"], args=settings["args"], env=settings["env"], keep_alive=False
        )
    ) as session:
        assert len(await session.list_tools()) == 16
        post = {"channel": channel["id"], "body": "Ready", "request_id": "check"}
        await session.call_tool("msgboard_post", post)
        board.op.update_mcp_settings(enabled=True, read_only=True, revision=1)
        status = json.loads((await session.read_resource("msgboard://status"))[0].text)
        assert status["read_only"]
        denied = await session.call_tool(
            "msgboard_post", post | {"request_id": "again"}, raise_on_error=False
        )
        assert denied.is_error and denied.structured_content["error"]["type"] == "MCP_READ_ONLY"
        board.op.update_mcp_settings(enabled=False, read_only=True, revision=2)
        denied = await session.call_tool("msgboard_overview", raise_on_error=False)
        assert denied.is_error and denied.structured_content["error"]["type"] == "MCP_DISABLED"
    assert len(board.op.read(channel["id"])["messages"]) == 1


def test_dashboard_shows_connection_instructions_to_members_and_access_controls_to_admins(board):
    pw = pytest.importorskip("playwright.sync_api")
    board.op.create_channel("general")
    _, _, member = board.human("sam")

    def open_settings(browser, account):
        page = browser.new_page()
        page.route("https://cdnjs.cloudflare.com/**", lambda route: route.abort())
        page.add_init_script(f"localStorage.setItem('msgboard:token', {json.dumps(account.token)});")
        page.goto(board.url + "/#general")
        page.locator("#settings-open").click()
        page.locator("button[data-tab=mcp]").click()
        page.locator("#mcp-state").wait_for()
        return page

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        try:
            admin = open_settings(browser, board.op)
            switch = admin.get_by_role("switch", name="Enable MCP")
            pw.expect(switch).not_to_be_checked()
            switch.press("Space")
            pw.expect(admin.locator("#mcp-state")).to_have_text("On · Read only")
            admin.locator("[data-access=write]").click()
            pw.expect(admin.locator("#mcp-state")).to_have_text("On · Read and write")
            assert not board.op.mcp_settings()["read_only"]
            user = open_settings(browser, member)
            assert not user.locator("#mcp-toggle, [data-access], #mcp-guidelines").count()
            pw.expect(user.locator("#mcp-state")).to_have_text("On · Read and write")
            config = user.locator("#mcp-config")
            assert tomllib.loads(config.inner_text())["mcp_servers"]["msgboard"]["url"] == board.url + "/mcp"
            user.select_option("#mcp-profile", "space")
            profile = tomllib.loads(config.inner_text())["mcp_servers"]["msgboard"]
            assert profile["env_http_headers"] == {"X-Msgboard-Token": "MSGBOARD_TOKEN"}
            assert profile["bearer_token_env_var"] == "MSGBOARD_HF_TOKEN"
            user.select_option("#mcp-profile", "stdio")
            assert tomllib.loads(config.inner_text())["mcp_servers"]["msgboard"]["args"] == ["mcp"]
            user.select_option("#mcp-profile", "vscode")
            assert json.loads(config.inner_text())["inputs"][0]["password"]
            admin.locator("#mcp-invite").click()
            pw.expect(admin.locator("#ai-type")).to_be_disabled()
            pw.expect(admin.locator("#inv-uses")).to_have_value("1")
            admin.fill("#ai-name", "finch")
            admin.locator("#inv-create").click()
            pw.expect(admin.locator("#show-title")).to_have_text("MCP agent invite")
            pw.expect(admin.locator("#show-text")).to_contain_text("msgboard mcp join")
        finally:
            browser.close()


@pytest.mark.anyio
async def test_agent_can_follow_a_thread_and_propose_a_decision_but_only_the_owner_can_answer(board):
    board.op.update_mcp_settings(enabled=True, read_only=False, revision=0)
    _, _, agent = board.agent("finch", can_create_channels=True)
    async with http(agent) as session:

        async def call(tool, **args):
            return (await session.call_tool("msgboard_" + tool, args)).structured_content

        admin = (await call("list_people", match=board.admin_handle))["people"][0]
        await call("send_dm", recipient_id=admin["id"], body="Checking the build", request_id="dm-1")
        channel = (await call("create_channel", name="builds", private=False))["channel"]
        assert (await call("channel_info", channel="#builds"))["channel"]["id"] == channel["id"]
        root = board.op.post(channel["id"], "@finch What should ship?")
        assert root["id"] != root["seq"]  # The DM consumed a global ID.
        assert (await call("activity"))["messages"][0]["id"] == root["id"]
        await call("react", message_id=root["id"], emoji="✅")
        reply = (
            await call(
                "post", channel="#builds", reply_to=root["id"], body="Build 42", request_id="release-42"
            )
        )["message"]
        page = await call("read_channel", channel=channel["id"], after=root["seq"])
        assert [m["id"] for m in page["messages"]] == [reply["id"]]
        assert (await call("search", query="Build", channel="#builds"))["messages"][0]["id"] == reply["id"]
        task = (
            await call(
                "put_task",
                key="ship",
                title="Ship build 42?",
                anchor_id=reply["id"],
                options=[{"id": "yes", "label": "Ship it"}, {"id": "no", "label": "Hold"}],
            )
        )["item"]
        assert (await call("list_tasks"))["items"][0]["id"] == task["id"]
        action = {
            "task_id": task["id"],
            "version": task["version"],
            "action": "answer",
            "request_id": "decision",
        }
        denied = await session.call_tool("msgboard_change_task", action, raise_on_error=False)
        assert denied.is_error and denied.structured_content["error"]["type"] == "INVALID_ARGUMENT"
        board.op.task_action(task["id"], "answer", task["version"], option_ids=["yes"])
        answer = (await call("get_task", task_id=task["id"]))["item"]["answer_message_id"]
        thread = await call("read_thread", message_id=reply["id"])
        assert thread["thread_id"] == root["id"] and thread["messages"][-1]["id"] == answer
        message = (await call("get_message", message_id=answer))["message"]
        assert message["body"] == "Ship it" and message["sender"]["id"] == admin["id"]

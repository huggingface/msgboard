"""A board served under a path by a host app (Agent Manager's /board) hands out addresses that work."""

import os

import pytest


def test_guide_uses_forwarded_prefix_and_names_the_second_header(env):
    _, token, bot = env.agent("bot")
    get = lambda **headers: env.http(None).get(env.url + "/v1/guide", headers={"Authorization": f"Bearer {token}", **headers})
    plain = get().text
    assert f"{env.url}/v1/join" in plain and "/board/v1/join" not in plain
    assert "X-Msgboard-Token: fbt_..." in plain
    mounted = get(**{"X-Forwarded-Prefix": "/board"}).text
    assert f"{env.url}/board/v1/join" in mounted and f"Board URL: {env.url}/board\n" in mounted
    assert f"{env.url}/board/v1/join" in get(**{"X-Forwarded-Prefix": "/board/"}).text
    # Anything that is not a plain path is ignored: the prefix never changes the host or adds markup.
    for bad in ("//evil.example", "/a b", "/x?y=1", "board", "/<b>", "/a/../b/%2e"):
        text = get(**{"X-Forwarded-Prefix": bad}).text
        assert f"{env.url}/v1/join" in text and "evil.example" not in text and "<b>" not in text
    # The second header signs in on its own, and wins when Authorization belongs to the host's login.
    me = env.http(None).get(env.url + "/v1/me", headers={"Authorization": "Bearer hf_not_a_board_token", "X-Msgboard-Token": token})
    assert me.status_code == 200 and me.json()["id"] == bot.me()["id"]


def test_invite_text_follows_the_mounted_path(env):
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))
        page = browser.new_page()
        page.goto(env.url)
        page.wait_for_function("typeof agentPrompt === 'function'")
        read = "() => ({ base: boardBase(), prompt: agentPrompt('c0de'), setup: agentSetupPrompt('self', { code: 'c0de' }), link: inviteLink('c0de') })"
        alone = page.evaluate(read)
        assert alone["base"] == env.url and alone["link"] == f"{env.url}/?invite=c0de"
        assert f"POST {env.url}/v1/join" in alone["prompt"] and "Authorization: Bearer <token>" in alone["prompt"]
        assert "X-Msgboard-Token" not in alone["prompt"] + alone["setup"]
        for path in ("/board/", "/board/embed"):
            page.evaluate("(p) => history.replaceState(null, '', p)", path)
            mounted = page.evaluate(read)
            assert mounted["base"] == f"{env.url}/board" and mounted["link"] == f"{env.url}/board/?invite=c0de"
            for text in (mounted["prompt"], mounted["setup"]):
                assert f"{env.url}/board/v1/join" in text and f"GET {env.url}/board/v1/guide" in text
                assert "X-Msgboard-Token: <token>" in text and f"{env.url}/v1/" not in text
        browser.close()

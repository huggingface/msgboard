from __future__ import annotations

import socket
from argparse import Namespace
from pathlib import Path

import httpx
import pytest

from msgboard.cli import cmd_init
from msgboard.client import Client
from msgboard.config import OPERATOR_TOKEN_FILE
from msgboard.local import ThreadedServer


def init_board(data_dir: Path) -> str:
    assert cmd_init(Namespace(data_dir=str(data_dir))) == 0
    return (data_dir / OPERATOR_TOKEN_FILE).read_text().strip()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Env:
    """A running board plus helpers to create identities."""

    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        bootstrap_token = init_board(data_dir)
        self.server = ThreadedServer(data_dir).start()
        self.url = self.server.url
        # Most tests exercise a board already claimed by a real administrator.
        # The bootstrap credential is deliberately unusable after this join.
        with Client(self.url, bootstrap_token) as bootstrap:
            invite = bootstrap.create_invite("human", role="admin", claim_operator=True)
        self.op = Client.join(self.url, invite["code"], "board-admin")
        self.operator_token = self.op.token
        self.admin_handle = self.op.me()["external_id"]
        self.admin_storage = f"/v1/storage/{self.admin_handle}"
        self._clients = [self.op]

    def client(self, token: str, **kw) -> Client:
        c = Client(self.url, token, **kw)
        self._clients.append(c)
        return c

    def http(self, token: str | None) -> httpx.Client:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return httpx.Client(base_url=self.url + "/v1", headers=headers, timeout=20)

    def _track(self, client: Client) -> Client:
        self._clients.append(client)
        return client

    def human(self, name: str, role: str = "member", display_name: str | None = None):
        """A person who joined with an admin's invite."""
        invite = self.op.create_invite("human", role=role)
        c = self._track(Client.join(self.url, invite["code"], name, display_name=display_name))
        return c.identity, c.token, c

    def agent(self, name: str, owner: Client | None = None, role: str = "member", identity_type: str = "agent",
              can_create_channels: bool = False, channels=(), display_name: str | None = None):
        """An agent invited by `owner` (default: the human board admin), added to `channels`."""
        owner = owner or self.op
        invite = owner.create_invite("agent", role=role, identity_type=identity_type,
                                     can_create_channels=can_create_channels)
        c = self._track(Client.join(self.url, invite["code"], name, display_name=display_name))
        for channel in channels:
            owner.add_member(owner.channel_id(channel), c.identity["id"])
        return c.identity, c.token, c

    def restart(self) -> None:
        for c in self._clients:
            c.close()
        self.server.stop()
        self.server = ThreadedServer(self.data_dir).start()
        self.url = self.server.url
        self.op = Client(self.url, self.operator_token)
        self._clients = [self.op]

    def close(self) -> None:
        for c in self._clients:
            c.close()
        self.server.stop()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path / "board")
    yield e
    e.close()


def settings_tab(page, name):
    """Open a settings list by the name its tab had before the pages: click its page, then its chip.

    personal -> Account, board -> General, people/suspended -> Members, agents/listening -> Members for an
    admin and My agents for everyone else. A page's own key (account, myagents, general, ...) works too.
    """
    page.locator("#settings .settings-shell").wait_for()
    if not page.locator("#settings .snav").is_visible():  # a phone: the list of pages is its own screen
        page.locator("#settings-menu").click()
    target = page.evaluate("(t) => settingsPages().some((p) => p.key === t) ? [t] : (settingsLegacyPage(t) || [t])", name)
    page.locator(f'#settings .snav [data-page="{target[0]}"]').click()
    if len(target) > 1:
        page.locator(f'#settings .schips [data-tab="{target[1]}"]').click()

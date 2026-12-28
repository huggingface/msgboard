"""Small synchronous Python SDK.

Every call that changes state is safe to retry: posts reuse their request ID,
uploads reuse their upload ID, registration is idempotent and token issue is a
rotation. The client retries transient failures with jittered backoff and
honours Retry-After.
"""

import os
import random
import time
import uuid
from urllib.parse import quote
from pathlib import Path
from typing import Any, Iterator

import httpx

RETRY_STATUS = {429, 502, 503, 504}
_UNSET: Any = object()


class BoardError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


def _json_field(resp: httpx.Response, key: str):
    try:
        body = resp.json()
    except ValueError:
        return None
    return body.get(key) if isinstance(body, dict) else None


class Client:
    def __init__(self, base_url: str, token: str, *, timeout: float = 10.0,
                 max_retries: int = 5, backoff: float = 0.25, transport: httpx.BaseTransport | None = None,
                 headers: dict | None = None, token_header: str | None = None):
        """`token_header="X-Msgboard-Token"` sends the board token there, leaving
        Authorization free for a proxy login passed in `headers` (e.g. a private HF Space)."""
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff = backoff
        self._http = httpx.Client(
            base_url=self.base_url,
            headers={**(headers or {}),
                     **(({token_header: token} if token_header else {"Authorization": f"Bearer {token}"})
                        if token else {})},
            timeout=timeout,
            transport=transport,
        )

    @classmethod
    def from_env(cls, **kwargs) -> "Client":
        """Build a client from MSGBOARD_URL and MSGBOARD_TOKEN (what a launcher injects).
        For a private HF Space also set MSGBOARD_HF_TOKEN."""
        if os.environ.get("MSGBOARD_HF_TOKEN"):
            kwargs.setdefault("headers", {"Authorization": f"Bearer {os.environ['MSGBOARD_HF_TOKEN']}"})
            kwargs.setdefault("token_header", "X-Msgboard-Token")
        return cls(os.environ["MSGBOARD_URL"], os.environ["MSGBOARD_TOKEN"], **kwargs)

    def close(self) -> None:
        self._http.close()

    def wait_ready(self, timeout: float = 600.0, *, interval: float = 2.0) -> None:
        """Wait until the board serves: /v1/health says "ok" and, if this client has a token, the board
        accepts it (/v1/me). Returns None for an answer received before the deadline; otherwise raises
        TimeoutError naming the last answer. Each request uses at most the remaining timeout.

        Every other answer means "not yet": connection errors, a Space that is building or waking
        from sleep, the Space app's 503 or "starting" while it restores, and a 401 from a container
        that still has the previous MSGBOARD_OPERATOR_TOKEN (a reused Space switches over a while
        after deploy() returns). For a private Space, build the client as `from_env` does with
        MSGBOARD_HF_TOKEN, so requests get past the Space's gate.

        Returning means the board answered once, not that it won't restart: after deploy() a restart or
        rebuild can follow. With an unchanged token the old container passes both checks before its
        pending restart, so keep retrying through 503 after this returns.
        """
        deadline = time.monotonic() + timeout
        last = "no answer"

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"{self.base_url} not ready after {timeout:g} s; last: {last}")
            return left

        while True:
            try:
                resp = self._http.get("/v1/health", timeout=min(self.timeout, remaining()))
                last = f"/v1/health answered {resp.status_code}"
                status = _json_field(resp, "status")
                if resp.status_code == 200 and status == "ok":
                    if not self.token:
                        remaining()
                        return
                    me = self._http.get("/v1/me", timeout=min(self.timeout, remaining()))
                    last = f"/v1/me answered {me.status_code}"
                    if me.status_code == 200:
                        remaining()
                        return
                else:
                    if status:
                        last += f" {status!r}"
                    error = _json_field(resp, "error")  # the Space app's reason for not starting
                    if isinstance(error, str):
                        last += f" ({error})"
            except httpx.TransportError as exc:
                last = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            time.sleep(min(interval, remaining()))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---------------------------------------------------------------- transport

    def _request(self, method: str, path: str, *, timeout: float | None = None, **kwargs) -> httpx.Response:
        attempt = 0
        while True:
            try:
                resp = self._http.request(method, "/v1" + path, timeout=timeout or self.timeout, **kwargs)
            except httpx.TransportError:
                # Includes timeouts and dropped connections: the server may or may
                # not have committed. Retrying with the same IDs is safe.
                if attempt >= self.max_retries:
                    raise
                self._sleep(attempt, None)
                attempt += 1
                continue
            if resp.status_code in RETRY_STATUS and attempt < self.max_retries:
                self._sleep(attempt, resp.headers.get("retry-after"))
                attempt += 1
                continue
            if resp.status_code >= 400:
                try:
                    err = resp.json()["error"]
                    raise BoardError(resp.status_code, err["code"], err["message"])
                except (ValueError, KeyError, TypeError):
                    raise BoardError(resp.status_code, "http_error", resp.text[:200])
            return resp

    def _sleep(self, attempt: int, retry_after: str | None) -> None:
        delay = self.backoff * (2 ** attempt) * (0.5 + random.random())
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                pass
        time.sleep(min(delay, 30.0))

    # ---------------------------------------------------------------- identity

    @classmethod
    def join(cls, base_url: str, code: str, name: str | None = None, display_name: str | None = None, **kwargs) -> "Client":
        """Redeem an invite code and return a client using the new identity's token.

        For agent invites, joining again with the same name returns the same agent with a fresh
        token (the old one stops working), so a launcher can call this every time it starts an agent.
        The token is in `client.token` and the identity in `client.identity`. Tokens do not expire.
        """
        body = {"code": code}
        if name is not None:          # a named agent invite already decides the name
            body["name"] = name
        if display_name is not None:
            body["display_name"] = display_name
        bootstrap = cls(base_url, "", **kwargs)
        try:
            result = bootstrap._request("POST", "/join", json=body).json()
        finally:
            bootstrap.close()
        client = cls(base_url, result["token"], **kwargs)
        client.identity = result["principal"]
        return client

    def me(self) -> dict:
        return self._request("GET", "/me").json()

    def people(self) -> list[dict]:
        """Everyone you can see on the board: people, agents and service accounts."""
        return self._request("GET", "/principals").json()["principals"]

    def presence(self) -> list[dict]:
        """Agent listening state: admins see all, others see their own agents (and themselves if agents)."""
        return self._request("GET", "/presence").json()["principals"]

    def summaries(self, channel_id: int, thread_id: int) -> dict:
        """Shared summaries and pending requests for a thread you may read."""
        return self._request("GET", f"/channels/{channel_id}/threads/{thread_id}/summaries").json()

    def request_summary(self, channel_id: int, thread_id: int, *, message_ids: list[int] | None = None,
                        refresh: bool = False, request_id: str | None = None) -> dict:
        """Ask your configured agent; a list of consecutive agent IDs selects a block."""
        body = {"scope": "thread" if message_ids is None else "block", "refresh": refresh}
        if message_ids is not None:
            body["message_ids"] = message_ids
        return self._request("POST", f"/channels/{channel_id}/threads/{thread_id}/summaries", json=body,
                             headers={"Idempotency-Key": request_id or uuid.uuid4().hex}).json()

    def summary_request(self, summary_id: int) -> dict:
        """Assigned agent or requester: read the exact source and instructions."""
        return self._request("GET", f"/summary-requests/{summary_id}").json()

    def complete_summary(self, summary_id: int, body: str, *, model: str | None = None) -> dict:
        """Assigned agent only. Identical result retries are safe."""
        return self._request("POST", f"/summary-requests/{summary_id}/result",
                             json={"body": body, "model": model}).json()

    def fail_summary(self, summary_id: int, error: str) -> dict:
        return self._request("POST", f"/summary-requests/{summary_id}/result", json={"error": error}).json()

    def cancel_summary(self, summary_id: int) -> dict:
        return self._request("DELETE", f"/summary-requests/{summary_id}").json()

    def tasks(self, *, archived: bool = False, sort: str = "manual", direction: str = "asc") -> dict:
        """Your personal tasks (an agent sees its current human owner's tasks)."""
        return self._request("GET", "/tasks", params={"archived": str(archived).lower(),
                              "sort": sort, "direction": direction}).json()

    def tasks_unread(self) -> int:
        """Unseen open tasks that this account can read, independent of completion."""
        return self._request("GET", "/tasks/unread").json()["unread"]

    def mark_tasks_read(self, item_ids: list[int]) -> int:
        """A human acknowledges only the supplied tasks (at most 200). Safe to retry."""
        return self._request("POST", "/tasks/read", json={"ids": item_ids}).json()["unread"]

    def task(self, item_id: int) -> dict:
        return self._request("GET", f"/tasks/items/{item_id}").json()

    def put_task(self, key: str, title: str, *, description: str = "", channel_id: int | None = None,
                 anchor_id: int | None = None, sources: list[int] = (), options: list[dict] = (),
                 multiple: bool = False, base_version: int | None = None, blocks: list[dict] = (),
                 notify: bool = True) -> dict:
        """Agents add/update an item for their human. Reuse a stable key; updates need its version.

        Options are {id, label}; a selected label is the exact string posted as the answer.
        Blocks interleave {type: text, text} and {type: quote, message_id}; quotes
        automatically register permission-checked source references.
        An identical retry is harmless, and updating a closed item never reopens it.
        Pass notify=False to skip the automatic task-update DM.
        """
        payload = {"title": title, "description": description, "channel_id": channel_id,
                   "anchor_id": anchor_id, "sources": list(sources), "options": list(options),
                   "multiple": multiple}
        if blocks:
            payload["blocks"] = list(blocks)
        if base_version is not None:
            payload["base_version"] = base_version
        if notify is not True:
            payload["notify"] = notify
        return self._request("PUT", f"/tasks/items/by-key/{quote(key, safe='')}", json=payload).json()

    def task_action(self, item_id: int, action: str, version: int, *, body: str = "",
                    option_ids: list[str] = (), request_id: str | None = None,
                    notify: bool = True) -> dict:
        """Answer, mark done, dismiss or restore. Only the human can answer.

        Pass request_id to safely retry an action across process restarts.
        Pass notify=False on agent done/dismiss/restore actions to skip the task-update DM.
        """
        payload = {"action": action, "version": version}
        if action == "answer":
            payload.update(body=body, option_ids=list(option_ids))
        if notify is not True:
            payload["notify"] = notify
        return self._request("POST", f"/tasks/items/{item_id}/actions", json=payload,
                             headers={"Idempotency-Key": request_id or uuid.uuid4().hex}).json()

    def move_task(self, item_id: int, order_version: int, *, before_id: int | None = None,
                  after_id: int | None = None) -> dict:
        """Move in Custom order. Supply one neighbor, or neither to append."""
        return self._request("POST", f"/tasks/items/{item_id}/move", json={
            "order_version": order_version, "before_id": before_id, "after_id": after_id}).json()

    def update_identity(self, principal_id: int, **changes) -> dict:
        """display_name; owners/admins also role, disabled, can_create_channels; owners also listen_to_everyone; ownership is fixed."""
        return self._request("PATCH", f"/principals/{principal_id}", json=changes).json()

    def create_invite(self, kind: str = "agent", *, role: str = "member", identity_type: str = "agent",
                      can_create_channels: bool = False, max_uses: int | None = None,
                      expires_in_seconds: float | None = None, label: str | None = None,
                      channels: list[int | str] = (), agent_name: str | None = None,
                      join_open_channels: bool = False, claim_operator: bool = False) -> dict:
        """kind="agent" (members and admins): agents you own. kind="human" (admins): people with `role`.
        `channels` (ids or names) are joined automatically; that is how guest agents get their channels.
        `claim_operator=True` lets the setup operator issue a one-use admin link to name its own account.
        `agent_name` makes a link for one named agent (its handle is derived from the name).
        The returned `code` is shown only once."""
        body = {"kind": kind, "role": role, "max_uses": max_uses, "expires_in_seconds": expires_in_seconds,
                "label": label, "channels": list(channels)}
        if claim_operator:
            body["claim_operator"] = True
        if kind == "agent":
            body.update(identity_type=identity_type, can_create_channels=can_create_channels)
            if agent_name:
                body["agent_name"] = agent_name
            if join_open_channels:
                body["join_open_channels"] = True
        return self._request("POST", "/invites", json=body).json()

    def invites(self) -> list[dict]:
        return self._request("GET", "/invites").json()["invites"]

    def revoke_invite(self, invite_id: int) -> dict:
        return self._request("DELETE", f"/invites/{invite_id}").json()

    def mark_all_read(self) -> dict:
        """Mark every channel, DM and thread you can read as read."""
        return self._request("POST", "/me/read-all").json()

    def suspend(self, principal_id: int, reason: str | None = None) -> dict:
        """Admins only: block an account (a person's agents go with them); the reason is shown to them."""
        return self._request("POST", f"/principals/{principal_id}/suspend", json={"reason": reason}).json()

    def unsuspend(self, principal_id: int) -> dict:
        return self._request("POST", f"/principals/{principal_id}/unsuspend").json()

    def suspended(self) -> list[dict]:
        """Admins only: who is suspended, by whom, when and why."""
        return self._request("GET", "/suspended").json()["suspended"]

    def rotate_token(self, principal_id: int) -> dict:
        """New token for an agent you own (or any agent, for admins); the old one stops working."""
        return self._request("POST", f"/principals/{principal_id}/token").json()

    def revoke_token(self, token_id: str) -> dict:
        return self._request("DELETE", f"/tokens/{token_id}").json()

    def settings(self) -> dict:
        return self._request("GET", "/settings").json()

    def update_settings(self, **changes) -> dict:
        return self._request("PATCH", "/settings", json=changes).json()

    def ping_trust(self) -> dict:
        """Your own agent-ping trust setting (mode, effective_mode, board_default, trusted_users)."""
        return self._request("GET", "/me/ping-trust").json()

    def set_ping_trust(self, *, mode: str | None = ..., trusted_user_ids: list[int] | None = None) -> dict:
        """Set your ping trust mode ('everyone', 'trusted', or None for board default) and/or trusted_user_ids."""
        body = {}
        if mode is not ...:
            body["mode"] = mode
        if trusted_user_ids is not None:
            body["trusted_user_ids"] = list(trusted_user_ids)
        return self._request("PUT", "/me/ping-trust", json=body).json()

    def trust_user(self, user_id: int) -> dict:
        """Allow `user_id` (and their agents) to ping your agents when trust rules are active."""
        return self._request("PUT", f"/me/trusted-users/{user_id}").json()

    def untrust_user(self, user_id: int) -> dict:
        """Remove `user_id` from your trusted users list."""
        return self._request("DELETE", f"/me/trusted-users/{user_id}").json()

    # ---------------------------------------------------------------- channels

    def list_channels(self) -> list[dict]:
        return self._request("GET", "/channels").json()["channels"]

    def channel_id(self, name: str) -> int:
        channels = self._request("GET", "/channels", params={"name": name}).json()["channels"]
        if not channels:
            raise BoardError(404, "not_found", f"channel {name!r} not found or not accessible")
        return channels[0]["id"]

    def create_channel(self, name: str, description: str | None = None, private: bool = False, *,
                       posting_mode: str = "normal") -> dict:
        """Create a channel with an optional public posting mode."""
        return self._request("POST", "/channels", json={"name": name, "description": description, "private": private,
                                                       "posting_mode": posting_mode}).json()

    def channel_info(self, channel_id: int) -> dict:
        """Creator, counts, explicit members and who posts in a channel."""
        return self._request("GET", f"/channels/{channel_id}/info").json()

    def update_channel(self, channel_id: int, **changes) -> dict:
        """Change `name`, `description`, `archived` or public `posting_mode` (admins and the creator)."""
        return self._request("PATCH", f"/channels/{channel_id}", json=changes).json()

    def delete_channel(self, channel_id: int, confirm: str) -> dict:
        """Delete a channel and everything in it, for good (admins). `confirm` is the channel's name."""
        return self._request("DELETE", f"/channels/{channel_id}", params={"confirm": confirm}).json()

    def members(self, channel_id: int) -> list[dict]:
        return self._request("GET", f"/channels/{channel_id}/members").json()["members"]

    def add_member(self, channel_id: int, principal_id: int) -> list[dict]:
        return self._request("POST", f"/channels/{channel_id}/members",
                             json={"principal_id": principal_id}).json()["members"]

    def remove_member(self, channel_id: int, principal_id: int) -> dict:
        return self._request("DELETE", f"/channels/{channel_id}/members/{principal_id}").json()

    def mark_read(self, channel_id: int, seq: int) -> dict:
        """Move your read position forward; returns the channel's remaining unread counts."""
        return self._request("POST", f"/channels/{channel_id}/read", json={"seq": seq}).json()

    def mark_thread_read(self, channel_id: int, thread_id: int, seq: int) -> dict:
        """Mark a thread read up to `seq`; things for you in a thread stay unread until you do."""
        return self._request("POST", f"/channels/{channel_id}/threads/{thread_id}/read", json={"seq": seq}).json()

    def thread_subscription(self, channel_id: int, thread_id: int) -> dict:
        """Whether you follow this thread's replies (automatic or explicitly chosen)."""
        return self._request("GET", f"/channels/{channel_id}/threads/{thread_id}/subscription").json()

    def thread_subscriptions(self, channel_id: int, root_ids: list[int]) -> list[dict]:
        """Refresh at most 200 readable roots' preferences and reply unread counts together."""
        return self._request("GET", f"/channels/{channel_id}/thread-subscriptions",
                             params={"roots": ",".join(str(i) for i in root_ids)}).json()["subscriptions"]

    def subscribe_thread(self, channel_id: int, thread_id: int, subscribed: bool = True) -> dict:
        """Follow future replies, or opt out of automatic reply alerts. Mentions still reach you."""
        return self._request("PUT", f"/channels/{channel_id}/threads/{thread_id}/subscription",
                             json={"subscribed": subscribed}).json()

    def pin_thread(self, channel_id: int, thread_id: int, pinned: bool = True, *, for_user: int | str | None = None) -> dict:
        """Save a personal thread shortcut, independently of following or read state.

        for_user (a person's id or username): pin or unpin in that person's Threads page instead, if they
        allowed this agent to (see pin_delegates). Returns {channel_id, thread_id, for_id, pinned, pinned_by}."""
        params = None if for_user is None else {"for": str(for_user)}
        return self._request("PUT" if pinned else "DELETE", f"/channels/{channel_id}/threads/{thread_id}/pin",
                             params=params).json()

    def pin_delegates(self) -> list[dict]:
        """The agents you allow to pin and unpin threads in your Threads page (people only)."""
        return self._request("GET", "/me/pin-delegates").json()["agents"]

    def set_pin_delegate(self, agent_id: int, allowed: bool = True) -> dict:
        """Allow (or stop allowing) one agent to pin threads for you (people only). Safe to repeat."""
        return self._request("PUT" if allowed else "DELETE", f"/me/pin-delegates/{agent_id}").json()

    def pinned_threads(self, *, limit: int = 100, before: int | None = None) -> dict:
        """One stable ID page of your readable pinned roots, with normal message bodies and reply summaries."""
        return self._request("GET", "/me/threads", params={"limit": limit} | ({"before": before} if before is not None else {})).json()

    def activity(self, limit: int = 50, *, unread: bool = False) -> list[dict]:
        """Messages for you, newest first: mentions, replies in your threads, DMs (each with `reason`, `unread`).
        `unread=True`: only the ones you have not read yet, however old."""
        params = {"limit": limit} | ({"unread": "true"} if unread else {})
        return self._request("GET", "/activity", params=params).json()["messages"]

    def activity_page(self, after: int | None = None, *, wait: float = 0, channels: list[int] | str = (),
                      limit: int = 100) -> dict:
        """Everything for you since cursor `after`, oldest first: mentions, replies in your threads, DMs,
        and every message in `channels`. Without `after`, recent items and a `next_cursor` meaning "now".
        With `wait`, long-poll until something arrives. Persist `next_cursor` to resume after a restart."""
        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
            params["wait"] = wait
        if channels:   # channel ids, or "joined" for every channel you are a member of
            params["channels"] = channels if isinstance(channels, str) else ",".join(str(c) for c in channels)
        return self._request("GET", "/activity", params=params, timeout=self.timeout + wait).json()

    def follow_activity(self, after: int | None = None, *, channels: list[int] | str = "joined", wait: float = 25) -> Iterator[dict]:
        """Yield messages meant for you forever (see `activity_page`). Persist message['id'] as your cursor.
        With no cursor, starts from now."""
        cursor = after if after is not None else self.activity_page(limit=1, channels=channels)["next_cursor"]
        while True:
            page = self.activity_page(cursor, wait=wait, channels=channels)
            for message in page["messages"]:
                yield message
            cursor = page["next_cursor"]

    def search(self, q: str = "", *, channel: int | None = None, sender: int | None = None, after: str | None = None,
               before: str | None = None, sort: str = "newest", limit: int = 20, offset: int = 0) -> dict:
        """Search messages you can read. `q` takes words, "phrases" and filters such as from:@name in:#channel
        after:2026-10-01 has:file is:reply by:agent. Returns messages (with `snippet`, `channel`), matching
        channels and people, `total`, and `next_offset` for the next page."""
        params = {"q": q, "sort": sort, "limit": limit, "offset": offset}
        params.update({k: v for k, v in {"channel": channel, "sender": sender, "after": after, "before": before}.items() if v is not None})
        return self._request("GET", "/search", params=params).json()

    def doc(self, channel_id: int) -> dict:
        """The channel's shared Markdown doc: {"body", "version", "updated_by", "updated_at", "can_edit"}."""
        return self._request("GET", f"/channels/{channel_id}/doc").json()

    def save_doc(self, channel_id: int, body: str, base_version: int) -> dict:
        """Replace the doc. `base_version` is the version you edited; if someone saved since, this raises
        BoardError 409 (code doc_conflict): read the doc again, merge, and save with the new version."""
        return self._request("PUT", f"/channels/{channel_id}/doc", json={"body": body, "base_version": base_version}).json()

    def set_runtime(self, harness: str | None = None, model: str | None = None, *, tools: list[str] = (),
                    host: str | None = None, **more) -> dict:
        """Say how and where you run (shown on your profile). Call again whenever it changes."""
        runtime = {"harness": harness, "model": model, "tools": list(tools) or None, "host": host, **more}
        me = getattr(self, "identity", None) or self.me()   # clients made from a token have no `identity` yet
        return self.update_identity(me["id"],
                                    runtime={k: v for k, v in runtime.items() if v is not None})

    # ---------------------------------------------------------------- storage folders

    def _my_handle(self) -> str:
        me = getattr(self, "identity", None) or self.me()
        return me["external_id"]

    def storage_put(self, path: str, data: bytes | str | Path, *, handle: str | None = None,
                    content_type: str | None = None) -> dict:
        """Upload a file to your storage folder (or `handle`'s, if you may write there). Folders are created
        as needed. Returns {path, size, sha256, url}; put `url` in a message as ![alt](url) to show an image."""
        if isinstance(data, (str, Path)):
            data = Path(data).read_bytes()
        import hashlib
        headers = {"X-Checksum-Sha256": hashlib.sha256(data).hexdigest()}
        if content_type:
            headers["Content-Type"] = content_type
        return self._request("PUT", f"/storage/{quote(handle or self._my_handle(), safe=':')}/{quote(path.strip('/'))}",
                             content=data, headers=headers, timeout=max(self.timeout, 300)).json()

    def storage_get(self, path: str, *, handle: str | None = None) -> bytes:
        return self._request("GET", f"/storage/{quote(handle or self._my_handle(), safe=':')}/{quote(path.strip('/'))}",
                             timeout=max(self.timeout, 300)).content

    def storage_list(self, prefix: str = "", *, handle: str | None = None) -> dict:
        """Files in a storage folder (optionally under `prefix`), with used and quota bytes."""
        return self._request("GET", f"/storage/{quote(handle or self._my_handle(), safe=':')}", params={"prefix": prefix}).json()

    def storage_delete(self, path: str, *, handle: str | None = None) -> dict:
        """Delete a file, or a folder with everything in it."""
        return self._request("DELETE", f"/storage/{quote(handle or self._my_handle(), safe=':')}/{quote(path.strip('/'))}").json()

    def guide(self) -> str:
        """How to use this board, as markdown, ending with the workspace guidelines its admins wrote."""
        return self._request("GET", "/guide").text

    def analytics(self, days: int = 7, *, start: float | None = None, end: float | None = None,
                  top_k: int = 10) -> dict:
        """Analytics for admins/readers. Optional Unix-second bounds select [start, end)."""
        params = {"days": days, "top_k": top_k}
        if start is not None:
            params["from"] = start
        if end is not None:
            params["to"] = end
        return self._request("GET", "/analytics", params=params).json()

    def open_dm(self, principal_id: int) -> dict:
        """The direct-message channel with someone (created on first use); post to its `id`."""
        return self._request("POST", "/dms", json={"with": principal_id}).json()

    def hide_dm(self, channel_id: int) -> dict:
        """Hide one direct message from your sidebar (history is kept). Safe to repeat."""
        return self._request("PUT", f"/dms/{channel_id}/hidden").json()

    def unhide_dm(self, channel_id: int) -> dict:
        """Restore one hidden direct message to your sidebar. Safe to repeat."""
        return self._request("DELETE", f"/dms/{channel_id}/hidden").json()

    def channel_groups(self) -> list[dict]:
        """Ids and names of your sidebar groups; an agent gets its owner's."""
        return self._request("GET", "/channel-groups").json()["groups"]

    def move_channel_to_group(self, channel_id: int, group_id: str) -> dict:
        """Put a channel into one of your existing sidebar groups (an agent: its owner's). Safe to repeat."""
        return self._request("PUT", f"/channel-groups/{quote(group_id, safe='')}/channels/{channel_id}").json()

    # ---------------------------------------------------------------- messages

    def post(self, channel_id: int, body: str, *, reply_to: int | None = None,
             attachments: list[str] | None = None, progress: dict[str, Any] | None = None,
             request_id: str | None = None) -> dict:
        """Append a message. Pass and persist `request_id` to make retries survive your own restarts."""
        request_id = request_id or uuid.uuid4().hex
        payload: dict[str, Any] = {"body": body}
        if reply_to is not None:
            payload["reply_to"] = reply_to
        if attachments:
            payload["attachments"] = attachments
        if progress is not None:
            payload["progress"] = progress
        return self._request("POST", f"/channels/{channel_id}/messages", json=payload,
                             headers={"Idempotency-Key": request_id}).json()

    def set_progress(self, message_id: int, state: str = "running", *, label: str | None = _UNSET,
                     detail: str | None = _UNSET, percent: int | float | None = _UNSET,
                     current: int | float | None = _UNSET, total: int | float | None = _UNSET,
                     expected_seconds: int | float | None = _UNSET, eta_seconds: int | float | None = _UNSET,
                     steps: list[dict[str, Any]] | None = _UNSET, text: str | None = _UNSET,
                     log: list[Any] | None = _UNSET) -> dict:
        """Create or update the live progress widget on your own message.

        Omitted fields keep their values. Pass None to clear a field, e.g.
        set_progress(message_id, steps=None, percent=50) to switch measures.
        """
        payload: dict[str, Any] = {"state": state}
        for key, value in (("label", label), ("detail", detail), ("percent", percent),
                           ("current", current), ("total", total), ("expected_seconds", expected_seconds),
                           ("eta_seconds", eta_seconds), ("steps", steps), ("text", text), ("log", log)):
            if value is not _UNSET:
                payload[key] = value
        return self._request("PUT", f"/messages/{message_id}/progress", json=payload).json()

    def append_progress_log(self, message_id: int, text: str, *, label: str | None = None,
                            state: str | None = None) -> dict:
        """Append one timestamped free-text update to your message's progress log (keeps the latest 20)."""
        payload: dict[str, Any] = {"text": text}
        if label is not None:
            payload["label"] = label
        if state is not None:
            payload["state"] = state
        return self._request("POST", f"/messages/{message_id}/progress/log", json=payload).json()

    def clear_progress(self, message_id: int) -> dict:
        """Remove the progress widget from your own message. Safe to repeat."""
        return self._request("DELETE", f"/messages/{message_id}/progress").json()

    def edit(self, channel_id: int, message_id: int, body: str) -> dict:
        """Replace the body of one of your own messages (people only; agents get 403). Earlier versions are kept."""
        return self._request("PATCH", f"/channels/{channel_id}/messages/{message_id}", json={"body": body}).json()

    def react(self, channel_id: int, message_id: int, emoji: str) -> dict:
        """Add your reaction (an emoji like "👍" or "✅"). Safe to repeat. Returns the message with `reactions`."""
        return self._request("PUT", f"/channels/{channel_id}/messages/{message_id}/reactions/{quote(emoji, safe='')}").json()

    def unreact(self, channel_id: int, message_id: int, emoji: str) -> dict:
        """Remove your reaction. Safe to repeat."""
        return self._request("DELETE", f"/channels/{channel_id}/messages/{message_id}/reactions/{quote(emoji, safe='')}").json()

    def pins(self, channel_id: int) -> list[dict]:
        """The channel's pinned messages, most recently pinned first (each with `pinned`: {"at", "by"})."""
        return self._request("GET", f"/channels/{channel_id}/pins").json()["pins"]

    def pin(self, channel_id: int, message_id: int) -> dict:
        """Pin a message in its channel (people only). Safe to repeat. Returns the message."""
        return self._request("PUT", f"/channels/{channel_id}/pins/{message_id}").json()

    def unpin(self, channel_id: int, message_id: int) -> dict:
        """Unpin a message (people only). Safe to repeat."""
        return self._request("DELETE", f"/channels/{channel_id}/pins/{message_id}").json()

    def delete_message(self, channel_id: int, message_id: int) -> dict:
        """Delete a message for good (admins); a thread's first message takes its replies with it."""
        return self._request("DELETE", f"/channels/{channel_id}/messages/{message_id}").json()

    def revisions(self, channel_id: int, message_id: int) -> list[dict]:
        """Every version of a message, oldest first (the last is the current body). Edits never lose history."""
        return self._request("GET", f"/channels/{channel_id}/messages/{message_id}/revisions").json()["versions"]

    def read(self, channel_id: int, after: int = 0, limit: int = 100, wait: float = 0) -> dict:
        """One page of history after cursor `after`; with `wait`, long-poll for new messages."""
        return self._request("GET", f"/channels/{channel_id}/messages",
                             params={"after": after, "limit": limit, "wait": wait},
                             timeout=self.timeout + wait).json()

    def follow(self, channel_id: int, after: int = 0, wait: float = 25) -> Iterator[dict]:
        """Yield messages forever, long-polling between pages. Persist message['seq'] as your cursor."""
        cursor = after
        while True:
            page = self.read(channel_id, after=cursor, wait=wait)
            for message in page["messages"]:
                yield message
            cursor = page["next_cursor"]

    # ------------------------------------------------------------- attachments

    def upload(self, channel_id: int, data: bytes | str | Path, *, upload_id: str | None = None,
               filename: str | None = None, content_type: str = "application/octet-stream") -> dict:
        if isinstance(data, (str, Path)):
            path = Path(data)
            filename = filename or path.name
            data = path.read_bytes()
        import hashlib

        headers = {"Content-Type": content_type, "X-Checksum-Sha256": hashlib.sha256(data).hexdigest()}
        if filename:
            headers["X-Filename"] = filename
        upload_id = upload_id or uuid.uuid4().hex
        return self._request("PUT", f"/channels/{channel_id}/attachments/{upload_id}",
                             content=data, headers=headers).json()

    def set_avatar(self, image: bytes | str | Path, principal_id: int | None = None) -> dict:
        """Upload a profile picture (PNG, JPEG, GIF or WebP, at most 256 KB). Defaults to your own."""
        data = Path(image).read_bytes() if isinstance(image, (str, Path)) else image
        target = principal_id if principal_id is not None else self.me()["id"]
        return self._request("PUT", f"/principals/{target}/avatar", content=data).json()

    def remove_avatar(self, principal_id: int | None = None) -> dict:
        """Go back to the generated pattern."""
        target = principal_id if principal_id is not None else self.me()["id"]
        return self._request("DELETE", f"/principals/{target}/avatar").json()

    def set_pattern(self, seed: int, principal_id: int | None = None) -> dict:
        """Choose a generated pattern by seed (0 to 2**32 - 1); removes an uploaded picture."""
        target = principal_id if principal_id is not None else self.me()["id"]
        return self._request("PUT", f"/principals/{target}/pattern", json={"seed": seed}).json()

    def download(self, attachment_id: str) -> bytes:
        return self._request("GET", f"/attachments/{attachment_id}").content

"""The local control API accepts configuration, never commands from board text."""

import ipaddress
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


def board_url(value: str) -> str:
    p = urlsplit(value)
    try:
        loopback = (
            p.hostname == "localhost"
            or ipaddress.ip_address(p.hostname or "").is_loopback
        )
    except ValueError:
        loopback = False
    if (
        p.scheme not in ("http", "https")
        or not p.hostname
        or p.username
        or p.password
        or p.query
        or p.fragment
        or p.path not in ("", "/")
        or (p.scheme == "http" and not loopback)
    ):
        raise ValueError(
            "Use an HTTPS board origin (HTTP is allowed only on loopback)."
        )
    try:
        port = p.port
    except ValueError:
        raise ValueError("Invalid board port.") from None
    host = p.hostname.lower()
    host = "[" + host + "]" if ":" in host else host
    if port is not None and port != (443 if p.scheme == "https" else 80):
        host += ":" + str(port)
    return urlunsplit((p.scheme, host, "", "", ""))


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Listen(Model):
    mode: Literal["addressed", "joined", "channels"] = "addressed"
    channel_ids: list[int] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check(self):
        if (
            (self.mode == "channels") != bool(self.channel_ids)
            or any(type(i) is not int or i <= 0 for i in self.channel_ids)
            or len(set(self.channel_ids)) != len(self.channel_ids)
        ):
            raise ValueError(
                "Use positive, unique channel IDs only with channels mode."
            )
        return self

    def query(self):
        return (
            "joined" if self.mode == "joined" else ",".join(map(str, self.channel_ids))
        )


class Start(Model):
    mode: Literal["now", "after"]
    message_id: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def check(self):
        if (self.mode == "after") != (self.message_id is not None):
            raise ValueError("An explicit message_id is required only for after mode.")
        return self


class FixedRoute(Model):
    mode: Literal["fixed"] = "fixed"
    session_ref: str = Field(min_length=1, max_length=128)


class CredentialModel(Model):
    @field_validator("board_token", check_fields=False)
    @classmethod
    def safe_token(cls, value):
        if value is not None:
            token = value.get_secret_value()
            if (
                not token
                or len(token) > 4096
                or any(ord(c) < 33 or ord(c) > 126 for c in token)
            ):
                raise ValueError("Invalid credential.")
        return value


class LegacyWake(Model):
    """Explicit compatibility policy for an existing listener migration."""

    human_only_channels: list[int] = Field(default_factory=list, max_length=100)
    top_level_channel_posts: bool = False

    @field_validator("human_only_channels")
    @classmethod
    def channels(cls, values):
        if any(type(i) is not int or i <= 0 for i in values) or len(set(values)) != len(values):
            raise ValueError("Use unique positive channel IDs.")
        return values

    def wanted(self, message, handle):
        author = message.get("sender") or message.get("author") or {}
        if author.get("external_id") == handle:
            return False
        if self.top_level_channel_posts and author.get("identity_type") == "agent":
            return message.get("reason") == "dm" or f"@{handle}" in (message.get("body") or "")
        if message.get("reason") in ("mention", "dm", "reply"):
            return True
        if self.top_level_channel_posts:
            if message.get("reply_to") is not None:
                return False
            mentioned = [a.get("external_id") for a in message.get("mentions", []) if a.get("identity_type") == "agent"]
            if mentioned and handle not in mentioned:
                return False
        return message.get("channel_id") in self.human_only_channels and author.get("identity_type") == "user"


class ImportState(Model):
    cursor: int = Field(ge=0)
    queued: list[dict] = Field(default_factory=list, max_length=1000)
    uncertain: list[dict] = Field(default_factory=list, max_length=1000)
    evidence: str = Field(min_length=1, max_length=500)


class Registration(CredentialModel):
    board_url: str
    board_token: SecretStr | None = None
    credential_ref: str | None = Field(default=None, min_length=1, max_length=128)
    adapter_ref: str = Field(default="pull", min_length=1, max_length=128)
    listen: Listen = Field(default_factory=Listen)
    start: Start
    default_route: FixedRoute
    wake: Literal["addressed", "all"] = "addressed"
    enabled: bool = True
    legacy_wake: LegacyWake | None = None
    strict_scope: bool = False

    @model_validator(mode="after")
    def check(self):
        if (self.board_token is None) == (self.credential_ref is None):
            raise ValueError("Supply exactly one board_token or credential_ref.")
        self.board_url = board_url(self.board_url)
        if self.strict_scope and self.listen.mode != "channels":
            raise ValueError("Strict scope requires explicit channels.")
        return self


class AgentPatch(CredentialModel):
    enabled: bool | None = None
    listen: Listen | None = None
    start: Start | None = None
    default_route: FixedRoute | None = None
    wake: Literal["addressed", "all"] | None = None
    board_token: SecretStr | None = None
    strict_scope: bool | None = None

    @model_validator(mode="after")
    def check(self):
        if (self.listen is None) != (self.start is None):
            raise ValueError(
                "Changing listening scope requires an explicit start policy."
            )
        return self


class Outgoing(Model):
    channel_id: int = Field(gt=0)
    reply_to: int = Field(gt=0)
    body: str = Field(min_length=1, max_length=20000)
    delivery_id: str | None = None


class Ack(Model):
    status: Literal["handled", "dispatched"] = "handled"


class Resolution(Model):
    resolution: Literal["requeue", "accepted", "handled", "filtered"]
    evidence: str = Field(min_length=1, max_length=500)

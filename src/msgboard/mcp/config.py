"""Process-wide settings and secret-free client configuration."""

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


class ConfigError(ValueError):
    pass


def credential(value: str, name: str) -> str:
    value = value.strip()
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ConfigError(f"Set {name} to a single token without the Bearer prefix.")
    return value


def board_url(value: str) -> str:
    url = value.strip().rstrip("/")
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.port == 0
            or any(ch in url for ch in ("?", "#", "\\"))
            or any(ch.isspace() or not ch.isprintable() for ch in url)
            or parsed.path.endswith(("/v1", "/agents", "/mcp"))
        ):
            raise ValueError
    except ValueError:
        raise ConfigError(
            "Set MSGBOARD_URL to the board root, e.g. http://127.0.0.1:8765. "
            "Omit credentials, /v1, /agents, /mcp, query strings and fragments."
        ) from None
    return url


def proxy_options(hf_token: str | None) -> dict:
    """Use the same private-Space headers as Client.from_env, including when joining."""
    if not hf_token:
        return {}
    return {
        "headers": {"Authorization": f"Bearer {credential(hf_token, 'MSGBOARD_HF_TOKEN')}"},
        "token_header": "X-Msgboard-Token",
    }


@dataclass(frozen=True)
class Settings:
    url: str
    token: str = field(repr=False)
    hf_token: str | None = field(default=None, repr=False)
    read_only: bool = False
    token_file: Path | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, read_only: bool = False) -> "Settings":
        env = os.environ if env is None else env
        url = board_url(env.get("MSGBOARD_URL", ""))
        token = env.get("MSGBOARD_TOKEN", "")
        path = env.get("MSGBOARD_TOKEN_FILE", "")
        token_file = None
        if path:
            if token:
                raise ConfigError("Set only one of MSGBOARD_TOKEN and MSGBOARD_TOKEN_FILE.")
            try:
                token_file = Path(path).expanduser().absolute()
                token = token_file.read_text(encoding="utf-8")
            except (OSError, ValueError, RuntimeError):
                raise ConfigError(
                    "Cannot read MSGBOARD_TOKEN_FILE. Check the path and permissions."
                ) from None
        proxy = env.get("MSGBOARD_HF_TOKEN")
        flag = env.get("MSGBOARD_READ_ONLY", "false").strip().lower()
        if flag not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ConfigError("Set MSGBOARD_READ_ONLY to true or false.")
        return cls(
            url,
            credential(token, "MSGBOARD_TOKEN"),
            credential(proxy, "MSGBOARD_HF_TOKEN") if proxy else None,
            read_only or flag in {"1", "true", "yes", "on"},
            token_file,
        )

    def codex_config(self) -> str:
        """Print a TOML section. Never interpolate a token, even when supplied inline."""
        variables = [] if self.token_file else ["MSGBOARD_TOKEN"]
        if self.hf_token:
            variables.append("MSGBOARD_HF_TOKEN")
        args = ["-m", "msgboard", "mcp"]
        if self.read_only:
            args.append("--read-only")
        values = {"MSGBOARD_URL": self.url}
        if self.token_file:
            values["MSGBOARD_TOKEN_FILE"] = str(self.token_file)
        lines = [
            "[mcp_servers.msgboard]",
            "command = " + json.dumps(sys.executable, ensure_ascii=False),
            "args = " + json.dumps(args),
            "env_vars = " + json.dumps(variables),
            'default_tools_approval_mode = "writes"',
            "",
            "[mcp_servers.msgboard.env]",
        ]
        return "\n".join(
            lines + [f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in values.items()]
        )

"""One-time local enrolment. This code is never registered as an MCP tool."""

import getpass
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from msgboard.client import BoardError, Client

from .config import ConfigError, board_url, credential, proxy_options


def _invite_code(value: str, expected_url: str) -> str:
    code = value.strip()
    if "://" in code:
        try:
            link = urlsplit(code)
            if link._replace(query="", fragment="").geturl().rstrip("/") != expected_url:
                raise ConfigError("The invite link must belong to MSGBOARD_URL.")
            codes = parse_qs(link.query).get("invite", [])
            code = codes[0] if len(codes) == 1 else ""
        except ConfigError:
            raise
        except ValueError:
            raise ConfigError("Invalid agent invite link.") from None
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", code):
        raise ConfigError("Provide an agent invite code or its full ?invite= link.")
    return code


def join_agent(name: str | None, env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    url = board_url(env.get("MSGBOARD_URL", ""))
    if env.get("MSGBOARD_TOKEN") or not env.get("MSGBOARD_TOKEN_FILE"):
        raise ConfigError("For a new agent set MSGBOARD_TOKEN_FILE to a new path and unset MSGBOARD_TOKEN.")
    path = Path(env["MSGBOARD_TOKEN_FILE"]).expanduser()
    if path.exists() or path.is_symlink():
        raise ConfigError("MSGBOARD_TOKEN_FILE already exists. Use --check to reuse it. No invite redeemed.")
    if name and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise ConfigError("Use a handle such as finch or release-bot, without @.")
    proxy = proxy_options(env.get("MSGBOARD_HF_TOKEN"))
    if sys.stdin.isatty():
        print("Joining again as an existing agent can invalidate its old token.", file=sys.stderr)
        value = getpass.getpass("New agent invite code or link (hidden): ")
    else:
        value = sys.stdin.readline()
    code = _invite_code(value, url)
    # Verify the invitation kind without consuming a personal login link.
    try:
        with Client(url, "", max_retries=0, **proxy) as check:
            info = check._request("GET", f"/join/{code}").json()
        if info["kind"] != "agent" or info["identity_type"] != "agent":
            raise ConfigError("Only agent invites are accepted. This invitation was not redeemed.")
        if info["status"] != "active":
            raise ConfigError("The invite is inactive. Request a fresh agent invite from the owner.")
        assigned = info.get("agent_name")
        if assigned and name and assigned != name:
            raise ConfigError("This is a named invite. Omit --name to use its assigned handle.")
        if not assigned and not name:
            raise ConfigError("This invite needs --name, e.g. --name finch.")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Reserve the final name before redeeming. A competing join cannot
        # rotate this token or overwrite an existing credential at that path.
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise ConfigError("MSGBOARD_TOKEN_FILE already exists. No invite redeemed.") from None
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            try:
                client = Client.join(url, code, name, max_retries=0, **proxy)
            except BaseException:
                # Remove only the empty reservation created by this process.
                if path.exists() and os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
                    path.unlink()
                raise
            with client:
                stream.write(credential(client.token, "MSGBOARD_TOKEN") + "\n")
                stream.flush()
                os.fsync(stream.fileno())
                return str(client.identity["external_id"])
    except BoardError as exc:
        if exc.status in {400, 404, 410}:
            raise ConfigError(
                "Check the board URL, agent invite and handle. The invite may have expired."
            ) from None
        raise
    except OSError:
        raise ConfigError(
            "Could not save the agent token. Check MSGBOARD_TOKEN_FILE and free space before trying again."
        ) from None

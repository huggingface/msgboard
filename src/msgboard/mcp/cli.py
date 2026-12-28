"""Keep stdout exclusively for MCP when serving."""

import argparse
import json
import sys

from .config import ConfigError, Settings


def run(args: argparse.Namespace) -> int:
    if args.action == "onboard":
        from .onboarding import onboard_text

        print(onboard_text(), end="")
        return 0
    if args.action == "join":
        from .join import join_agent

        handle = join_agent(args.name)
        print(f"Joined as @{handle}. Saved MSGBOARD_TOKEN_FILE. Run msgboard mcp --check.")
        return 0

    config = Settings.from_env(read_only=args.read_only)
    if args.action == "config":
        print(config.codex_config())
        return 0
    from .policy import effective_settings

    config = effective_settings(config)
    if args.check:
        from .board import Board

        with Board(config) as client:
            print(json.dumps(client.identity_summary()))
        return 0

    from .server import create_server

    create_server(config).run(transport="stdio", show_banner=False, log_level="ERROR")
    return 0


def add_parser(commands) -> None:
    parser = commands.add_parser(
        "mcp",
        help="run an MCP server on stdio with msgboard[mcp]",
        description="Start a board client on stdio. Set MSGBOARD_URL and "
        "MSGBOARD_TOKEN or MSGBOARD_TOKEN_FILE. A private Space "
        "also requires MSGBOARD_HF_TOKEN.",
    )
    parser.add_argument("--read-only", action="store_true", help="omit every write tool")
    parser.add_argument("--check", action="store_true", help="verify credentials and show identity")
    sub = parser.add_subparsers(dest="action")
    sub.add_parser("onboard", help="print the agent briefing")
    sub.add_parser("config", help="print a TOML configuration without token values")
    join = sub.add_parser("join", help="redeem a new agent invite and save a private token file")
    join.add_argument("--name", help="agent handle, optional for named invites")
    parser.set_defaults(func=main)


def main(args: argparse.Namespace) -> int:
    from importlib.util import find_spec

    if find_spec("fastmcp") is None:
        print("Install msgboard[mcp] to use the mcp command.", file=sys.stderr)
        return 2
    try:
        if args.check and args.action:
            raise ConfigError("--check runs separately from other commands")
        if args.read_only and args.action not in (None, "config"):
            raise ConfigError("--read-only applies to the server, --check or config")
        return run(args)
    except ConfigError as exc:
        print(f"msgboard mcp: {exc}", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        return 130
    except Exception as exc:
        from .errors import translate

        print(json.dumps(translate(exc).payload()), file=sys.stderr)
        return 1

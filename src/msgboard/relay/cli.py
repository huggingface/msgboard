"""Run a draft relay on loopback; configure session adapters in a trusted local file."""

import argparse
import asyncio
import ipaddress
import json
from pathlib import Path

import uvicorn

from .adapters import load_adapters
from .api import create_relay_app
from .client import RelayClient
from .service import Relay


def main(argv=None):
    parser = argparse.ArgumentParser(prog="msgboard-relay", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "serve"):
        p = commands.add_parser(name)
        p.add_argument(
            "--data-dir",
            required=True,
            help="private directory on persistent local disk",
        )
        if name == "serve":
            p.add_argument(
                "--config",
                required=True,
                help="operator-owned JSON with allowed_boards and optional adapters/credentials",
            )
            p.add_argument("--host", default="127.0.0.1")
            p.add_argument("--port", type=int, default=8877)
    for name in ("wait", "ack"):
        p = commands.add_parser(name)
        p.add_argument("--url", required=True)
        p.add_argument("--token-file", required=True)
        p.add_argument("--agent" if name == "wait" else "--delivery", required=True)
        if name == "ack":
            p.add_argument(
                "--status", choices=("handled", "dispatched"), default="handled"
            )
    a = parser.parse_args(argv)
    if a.command in ("wait", "ack"):
        with RelayClient(
            a.url, Path(a.token_file).expanduser().read_text().strip()
        ) as client:
            value = (
                client.next(a.agent)
                if a.command == "wait"
                else client.ack(a.delivery, status=a.status)
            )
            print(json.dumps(value))
        return 0
    if a.command == "init":
        relay = Relay(a.data_dir)
        folder = relay.store.folder
        asyncio.run(relay.close())
        print(
            f"Relay initialized in {folder}. Credentials: manage.token and observe.token (0600)."
        )
        return 0
    try:
        if a.host != "localhost" and not ipaddress.ip_address(a.host).is_loopback:
            parser.error("The draft control API binds only to loopback.")
    except ValueError:
        parser.error("The draft control API binds only to loopback.")
    config = json.loads(Path(a.config).expanduser().read_text())
    adapters = load_adapters(config.get("adapters", {}))
    credentials = {
        name: Path(path).expanduser().read_text().strip()
        for name, path in config.get("credentials", {}).items()
    }
    relay = Relay(
        a.data_dir,
        allowed_boards=config["allowed_boards"],
        adapters=adapters,
        credentials=credentials,
        relay_url=f"http://{a.host if ':' not in a.host else '[' + a.host + ']'}:{a.port}",
    )
    uvicorn.run(
        create_relay_app(relay),
        host=a.host,
        port=a.port,
        access_log=False,
        timeout_graceful_shutdown=40,
    )
    return 0

"""Minimal CLI entry points: ``python -m yard`` serves the API."""

from __future__ import annotations

import argparse
import os
import sys


def _parse_peers(values: list[str]) -> dict[str, str]:
    """Parse repeated ``--peer NAME=URL`` arguments into a mapping."""
    peers: dict[str, str] = {}
    for raw in values:
        if "=" not in raw:
            raise argparse.ArgumentTypeError(
                f"--peer expects NAME=URL, got {raw!r}"
            )
        name, url = raw.split("=", 1)
        name, url = name.strip(), url.strip()
        if not name or not url:
            raise argparse.ArgumentTypeError(
                f"--peer expects NAME=URL, got {raw!r}"
            )
        peers[name] = url
    return peers


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="yard", description="Virtual charge-yard dispatch")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the HTTP API with uvicorn")
    serve.add_argument(
        "--db",
        default=os.environ.get("YARD_DB", "yard.db"),
        help="SQLite file path (env YARD_DB; default yard.db)",
    )
    serve.add_argument("--host", default=os.environ.get("YARD_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.environ.get("YARD_PORT", "8000")))
    serve.add_argument(
        "--default-cap-w",
        type=int,
        default=int(os.environ.get("YARD_DEFAULT_CAP_W", "1000000")),
        help="cap used when the database is first created (default 1 MW)",
    )
    serve.add_argument(
        "--station-id",
        default=os.environ.get("YARD_STATION_ID", "yard"),
        help="name of this independent yard instance (env YARD_STATION_ID)",
    )
    serve.add_argument(
        "--peer",
        action="append",
        default=[],
        metavar="NAME=URL",
        help="the other station, repeated if needed, e.g. --peer yard-b=http://127.0.0.1:8002; "
        "also read from YARD_PEERS as comma-separated NAME=URL pairs",
    )

    args = parser.parse_args(argv)
    if args.command == "serve":
        import uvicorn

        from .api import create_app

        env_peers = os.environ.get("YARD_PEERS", "")
        peer_args = list(args.peer)
        if env_peers.strip():
            peer_args.extend(piece for piece in env_peers.split(",") if piece.strip())
        peers = _parse_peers(peer_args)

        application = create_app(
            args.db,
            default_cap_w=args.default_cap_w,
            station_id=args.station_id,
            peers=peers,
        )
        uvicorn.run(application, host=args.host, port=args.port)
        return 0
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())

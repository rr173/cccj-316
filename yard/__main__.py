"""Minimal CLI entry points: ``python -m yard`` serves the API."""

from __future__ import annotations

import argparse
import os
import sys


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

    args = parser.parse_args(argv)
    if args.command == "serve":
        import uvicorn

        from .api import create_app

        application = create_app(args.db, default_cap_w=args.default_cap_w)
        uvicorn.run(application, host=args.host, port=args.port)
        return 0
    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    sys.exit(main())

"""Command line: run the server, or prepare the spreadsheet."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from .config import storage_from_env
from .models import SHEETS
from .server import build_server
from .service import Pipeline
from .storage import StorageError


def main() -> int:
    parser = argparse.ArgumentParser(prog="freelance-pipeline-mcp")
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=["serve", "init"],
        help="serve: run the server (default). init: create missing sheets and columns, keeping existing data",
    )
    parser.add_argument("--http", action="store_true", help="Streamable HTTP instead of stdio; needs FPM_API_TOKEN")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address; 0.0.0.0 in a container")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    args = parser.parse_args()

    # In stdio mode stdout carries the protocol, so logs always go to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    try:
        storage = storage_from_env()
        if args.command == "init":
            for line in storage.init(SHEETS) or ["nothing to do, the sheets are ready"]:
                print(line)
            return 0
    except StorageError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not args.http:
        build_server(Pipeline(storage)).run()
        return 0

    import uvicorn

    from .http import build_http_app, check_token
    from .oauth import OwnerKeyProvider

    token = os.environ.get("FPM_API_TOKEN", "")
    hosts = [h.strip() for h in os.environ.get("FPM_ALLOWED_HOSTS", "").split(",") if h.strip()]
    public_url = os.environ.get("FPM_PUBLIC_URL", "").strip()
    try:
        check_token(token)
        # With a public URL the server also speaks OAuth, so claude.ai can add it as a connector.
        oauth = OwnerKeyProvider(token, public_url) if public_url else None
        app = build_http_app(build_server(Pipeline(storage), oauth), token, hosts, oauth)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", proxy_headers=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

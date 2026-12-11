"""The `duckets` command."""

from __future__ import annotations

import argparse
import ipaddress
import sys

from duckets.settings import Settings

NETWORK_REFUSED = "Serving on the network needs a password, which isn't available yet."


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="duckets")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the Duckets web app")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    args = parser.parse_args(argv)

    if args.command == "serve":
        overrides = {k: v for k, v in (("host", args.host), ("port", args.port)) if v is not None}
        settings = Settings(**overrides)
        if not _is_loopback(settings.host):
            print(NETWORK_REFUSED, file=sys.stderr)
            return 2
        import uvicorn

        from duckets.app import create_app

        uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())

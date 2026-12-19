"""The `duckets` command."""

from __future__ import annotations

import argparse
import ipaddress
import re
import sys
from pathlib import Path

from sqlalchemy import select

from duckets.households.settings import read_settings
from duckets.models.household import OPENING_MODES
from duckets.settings import Settings
from duckets.text import _LONG_NUMBER as _LONG_NUMBER
from duckets.text import mask_numbers

NETWORK_REFUSED = "Serving on the network needs a password, which isn't available yet."
_MAX_ACCOUNT_ID = 2**63 - 1
_ARGUMENT_HEAD = re.compile(r"argument (?:-{1,2})?[A-Za-z][\w-]*(?=: )")
_KNOWN_USAGE_MESSAGE = re.compile(
    r"argument (?:-{1,2})?[A-Za-z][\w-]*: expected (?:one argument|2 arguments)"
    r"|the following arguments are required: [A-Za-z][\w-]*(?:, [A-Za-z-][\w-]*)*"
)


def _read_quicken(args, settings, household) -> int:
    from duckets.importers import pipeline

    bundle = Path(args.file).expanduser() if args.file is not None else None
    if bundle is None:
        with household.factory() as session:
            if read_settings(session).quicken_path is None:
                print("No Quicken file is set. Use --file.", file=sys.stderr)
                return 2
    result = pipeline.read_quicken_now(household, settings, bundle=bundle)
    for line in pipeline.summary_lines(household, result):
        print(line)
    return 0 if result.ok else 1


def _import_snapshot(args, settings, factory) -> int:
    from duckets.importers.snapshot import (
        SnapshotRefused,
        commit_snapshot,
        parse_snapshot,
        preview_snapshot,
    )

    file, errors = parse_snapshot(Path(args.file).read_text(encoding="utf-8-sig"))
    if errors:
        print(f"{len(errors)} problems:")
        for error in errors:
            print(f"line {error.line}: {error.message}")
        return 1
    with factory() as session:
        try:
            if not args.commit:
                preview = preview_snapshot(session, file)
                for name, state in preview.accounts:
                    print(f"  {mask_numbers(name)} ({state})")
                print(f"{preview.added} holdings added, {preview.changed} changed.")
                print("Nothing was saved. Run again with --commit to save.")
                return 0
            run = commit_snapshot(session, file, file_label=Path(args.file).name)
            session.commit()
        except SnapshotRefused as refused:
            print(mask_numbers(str(refused)), file=sys.stderr)
            return 1
    print(f"Saved: {run.added} holdings added, {run.changed} changed.")
    return 0


def _refresh_prices(settings, household) -> int:
    from duckets.importers import pipeline

    if not settings.prices_enabled:
        print("Prices are turned off (DUCKETS_PRICES_ENABLED=false).")
        return 0
    result = pipeline.refresh_prices_now(household, settings)
    print(f"Prices: {result.fetched} fetched, {len(result.failed)} failed.")
    return 0


def _accounts(args, factory) -> int:
    from duckets.models.household import Account

    with factory() as session:
        if args.opening_mode is not None:
            account = session.get(Account, args.opening_mode[0])
            if account is None:
                print(f"No account with id {args.opening_mode[0]}.", file=sys.stderr)
                return 1
            mode = args.opening_mode[1]
            if mode == "quicken_lots" and account.tracking_mode == "holdings":
                print(
                    "An account tracked by holdings can't open from Quicken's lots.",
                    file=sys.stderr,
                )
                return 1
            account.opening_mode = mode
            session.commit()
            print(f"Account {account.id}: opening mode {mode}.")
            return 0
        pending = session.scalars(
            select(Account).where(Account.mapping_confirmed.is_(False)).order_by(Account.id)
        ).all()
        for account in pending:
            state = "included" if account.is_included else "excluded"
            print(
                f"{account.id}  {mask_numbers(account.name)} · {account.account_type} · "
                f"{account.tracking_mode} · {account.opening_mode} · {state}"
            )
        if args.confirm_all:
            for account in pending:
                account.mapping_confirmed = True
            session.commit()
            print(f"Confirmed {len(pending)} accounts.")
        else:
            print(f"{len(pending)} accounts to confirm.")
    return 0


def _run_command(args) -> int:
    from duckets.db import make_engine, migrate, session_factory
    from duckets.households.registry import stopgap_household

    settings = Settings()
    engine = make_engine(settings.db_path)
    try:
        migrate(engine)
        factory = session_factory(engine)
        household = stopgap_household(engine, factory)
        if args.command == "read-quicken":
            return _read_quicken(args, settings, household)
        if args.command == "import-snapshot":
            return _import_snapshot(args, settings, factory)
        if args.command == "refresh-prices":
            return _refresh_prices(settings, household)
        return _accounts(args, factory)
    finally:
        engine.dispose()


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _usage_error(parser: argparse.ArgumentParser, message: str) -> None:
    parser.print_usage(sys.stderr)
    parser.exit(2, f"{parser.prog}: error: {message}\n")


class _Parser(argparse.ArgumentParser):
    """argparse echoes the offending argument; a path or name in it must not reach the terminal."""

    def error(self, message: str):
        # Only whole messages of a known shape are kept; a suffix or prefix match could be
        # user text (a crafted file name), so everything else becomes fixed wording.
        if message.startswith("unrecognized arguments"):
            safe = "unrecognized arguments"
        elif _KNOWN_USAGE_MESSAGE.fullmatch(message):
            safe = message
        elif head := _ARGUMENT_HEAD.match(message):
            safe = f"{head.group()}: invalid value"
        else:
            safe = "invalid arguments"
        _usage_error(self, safe)


class _OpeningMode(argparse.Action):
    """`--opening-mode ID MODE`: two unlike values, so argparse's own choices can't check both."""

    def __call__(self, parser, namespace, values, option_string=None):
        account_id, mode = values
        if mode not in OPENING_MODES:
            _usage_error(
                parser,
                f"argument --opening-mode: invalid MODE (choose from {', '.join(OPENING_MODES)})",
            )
        digits = account_id.lstrip("0") or "0"
        if not (
            account_id.isascii()
            and account_id.isdecimal()
            and len(digits) <= len(str(_MAX_ACCOUNT_ID))
            and int(digits) <= _MAX_ACCOUNT_ID
        ):
            _usage_error(parser, "argument --opening-mode: ID must be a whole number")
        setattr(namespace, self.dest, (int(digits), mode))


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="duckets")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the Duckets web app")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    read = sub.add_parser("read-quicken", help="read the Quicken file and reconcile")
    read.add_argument("--file")
    snapshot = sub.add_parser("import-snapshot", help="preview or save a holdings snapshot CSV")
    snapshot.add_argument("file")
    snapshot.add_argument("--commit", action="store_true")
    sub.add_parser("refresh-prices", help="fetch current prices")
    accounts = sub.add_parser("accounts", help="review accounts that need confirming")
    accounts.add_argument("--confirm-all", action="store_true")
    accounts.add_argument("--opening-mode", nargs=2, metavar=("ID", "MODE"), action=_OpeningMode)
    args = parser.parse_args(argv)

    if args.command != "serve":
        try:
            return _run_command(args)
        except Exception as error:
            print(f"Unexpected error: {type(error).__name__}", file=sys.stderr)
            return 1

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

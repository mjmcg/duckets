"""The `duckets` command."""

from __future__ import annotations

import argparse
import getpass
import ipaddress
import os
import re
import ssl
import sys
import tempfile
import warnings
from collections.abc import Callable
from contextlib import ExitStack, closing
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy import select

from duckets.households.errors import (
    HouseholdBusy,
    HouseholdNameTaken,
    HouseholdUnavailable,
    UnknownHousehold,
    UpdateBackupFailed,
)
from duckets.households.owner import DataFolderBusy, OwnerLock
from duckets.households.registry import HouseholdRegistry, OpenHousehold
from duckets.households.settings import read_settings, set_finnhub_api_key, set_quicken_path
from duckets.households.store import HouseholdListError, valid_id
from duckets.keys import ServerKeyError, load_server_key
from duckets.models.household import OPENING_MODES
from duckets.services.security_log import MAINTENANCE, record_household
from duckets.settings import Settings
from duckets.text import _LONG_NUMBER as _LONG_NUMBER
from duckets.text import mask_numbers

if TYPE_CHECKING:
    from duckets.backups.archive import Backup

NETWORK_REFUSED = (
    "Duckets only listens on this computer until someone can sign in and HTTPS is set up "
    "(DUCKETS_TLS_CERT and DUCKETS_TLS_KEY, or DUCKETS_TRUSTED_PROXIES)."
)
NETWORK_TLS_REFUSED = (
    "A non-loopback bind needs a Duckets TLS certificate (DUCKETS_TLS_CERT and DUCKETS_TLS_KEY)."
)
TLS_FILES_UNREADABLE = "The TLS certificate or key file can't be read."
NETWORK_NAMES_WARNING = (
    "No approved names are set (DUCKETS_HOSTS), so requests from other computers will be refused."
)
SETTINGS_INVALID = "The settings are invalid; check the DUCKETS_ variables."
DATA_FOLDER_BUSY = "Duckets is already running on this data folder. Stop it, then try again."
HOUSEHOLD_NEEDED = "Name a household with --household (see: duckets households)."
NO_HOUSEHOLD = "No such household."
HOUSEHOLD_UNAVAILABLE = "This household can't be opened."
HOUSEHOLD_LIST_UNREADABLE = "The household list can't be read."
HOUSEHOLD_CREATE_FAILED = "The household couldn't be created."
DATA_FOLDER_UNUSABLE = "The data folder can't be used."
NOT_SET_UP = "No one has set up sign-in in this data folder. Check DUCKETS_DATA_DIR."
NO_SUCH_ADMIN = "No Admin has that email address."
BACKUP_FAILED = {
    "folder_missing": "The backup folder isn't there. Is its drive connected?",
    "folder_empty": "The backup folder is empty, and it wasn't before. Is its drive connected?",
    "folder_unusable": "Duckets can't write to the backup folder.",
    "no_space": "There isn't enough free space for a backup.",
    "copy_failed": "A file couldn't be copied. Try again.",
    "household_damaged": "This household is damaged. Restore it from a Full backup first.",
}
EXPORT_FAILED = BACKUP_FAILED | {"no_space": "There isn't enough free space to export it."}
PASSPHRASE_REFUSED = {
    "too_short": "Use at least 12 characters.",
    "too_long": "Use at most 1,024 characters.",
    "too_common": "Choose a less common passphrase.",
    "invalid": "That passphrase can't be used.",
}
FILE_NOT_WRITTEN = "Duckets can't write that file."
BACKUP_FOLDER_UNREADABLE = "Duckets can't read the backup folder."
BACKUP_ON_THE_SAME_DISK = (
    "This backup is on the same disk as your data, so losing that disk loses both. "
    "Set DUCKETS_BACKUP_DIR to a folder somewhere else."
)
BACKUP_FOLDER_WAS_EMPTY = (
    "The backup folder was empty, and it wasn't before. "
    "If its drive isn't connected, connect it and run this again."
)
RESTORE_REFUSED = {
    "unreadable": "That backup can't be read.",
    "not_in_backup": "That backup doesn't have this household.",
    "damaged": "This household's copy in that backup is damaged. Use another backup.",
    "other_key": "This backup was made with a different server key.",
    "newer": "This backup was made by a newer Duckets. Update Duckets, then try again.",
    "name_invalid": "That name can't be used. Give a different one with --name.",
    "name_taken": "Another household has that name. Give a different one with --name.",
    "name_not_needed": "This household keeps the name it has now.",
}
RESTORE_EVERYTHING_REFUSED = RESTORE_REFUSED | {
    "other_key": (
        "This backup was made with a different server key. Set DUCKETS_KEY_FILE to that key, then "
        "try again."
    ),
    "accounts_damaged": (
        "This backup's accounts file is damaged. Use another backup. Or start Duckets, set it up, "
        "then restore each household from this one."
    ),
    "not_empty": (
        "This data folder already has data in it. Rename it, or set DUCKETS_DATA_DIR to a new "
        "folder, then try again."
    ),
}
IMPORT_REFUSED = RESTORE_REFUSED | {
    "too_large": "That file is too big. Duckets imports up to 200 MB.",
    "wrong_passphrase": "That passphrase doesn't open this file, or it isn't a Household export.",
    "newer": "This file was made by a newer Duckets. Update Duckets, then try again.",
    "unreadable": "That file isn't a Household export, or it's damaged.",
}
IMPORT_FAILED = {
    "no_space": "There isn't enough free space to import it.",
    "copy_failed": "It couldn't be imported. Nothing was changed. Try again.",
}
RESTORED_NOT_OPENED = "Restored, but it can't be opened yet. Start Duckets and look at it."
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


def _import_snapshot(args, household: OpenHousehold) -> int:
    from duckets.importers import pipeline
    from duckets.importers.snapshot import (
        SnapshotRefused,
        parse_snapshot,
        preview_snapshot,
    )

    file, errors = parse_snapshot(Path(args.file).read_text(encoding="utf-8-sig"))
    if errors:
        print(f"{len(errors)} problems:")
        for error in errors:
            print(f"line {error.line}: {error.message}")
        return 1
    try:
        if not args.commit:
            with household.factory() as session:
                preview = preview_snapshot(session, file)
                for name, state in preview.accounts:
                    print(f"  {mask_numbers(name)} ({state})")
                print(
                    f"{preview.added} holdings added, {preview.changed} changed, "
                    f"{preview.removed} lots removed."
                )
                print("Nothing was saved. Run again with --commit to save.")
                return 0
        with household.writing(), household.factory() as session:
            result = pipeline.commit_snapshot_now(session, file, file_label=Path(args.file).name)
            session.commit()
    except HouseholdBusy:
        print("The household is busy; try again.", file=sys.stderr)
        return 1
    except SnapshotRefused as refused:
        print(mask_numbers(str(refused)), file=sys.stderr)
        return 1
    print(
        f"Saved: {result.added} holdings added, {result.changed} changed, "
        f"{result.removed} lots removed."
    )
    if not result.recalculated:
        print(
            "The numbers couldn't be recalculated; "
            "they will be on the next Quicken read or snapshot."
        )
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
        print(f"{len(pending)} accounts to confirm.")
    return 0


def _open_household(registry: HouseholdRegistry, requested: str | None) -> OpenHousehold | None:
    household_ids = registry.ids()
    if requested is None:
        if len(household_ids) != 1:
            print(HOUSEHOLD_NEEDED, file=sys.stderr)
            return None
        requested = household_ids[0]
    if not valid_id(requested) or requested not in household_ids:
        print(NO_HOUSEHOLD, file=sys.stderr)
        return None
    return registry.open(requested)


def _listed_id(registry: HouseholdRegistry, requested: str) -> str | None:
    if not valid_id(requested) or requested not in registry.ids():
        print(NO_HOUSEHOLD, file=sys.stderr)
        return None
    return requested


def _run_command(args, settings: Settings) -> int:
    registry = HouseholdRegistry(settings)
    try:
        household = _open_household(registry, args.household)
        if household is None:
            return 2
        with household.factory() as session:  # First: each one reads it without a sign-in.
            record_household(session, MAINTENANCE, "command_run", detail=args.command)
            session.commit()
        if args.command == "read-quicken":
            return _read_quicken(args, settings, household)
        if args.command == "import-snapshot":
            return _import_snapshot(args, household)
        if args.command == "refresh-prices":
            return _refresh_prices(settings, household)
        return _accounts(args, household.factory)
    finally:
        registry.close()


def _list_households(settings: Settings) -> int:
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        households = registry.households()
        if not households:
            print("No households yet. Create one with: duckets households create NAME")
            return 0
        for entry in households:
            print(f"{entry.id}  {mask_numbers(entry.name)}")
        return 0
    finally:
        registry.close()


def _create_household(args, registry: HouseholdRegistry) -> int:
    try:
        household_id = registry.create(
            args.name,
            lambda session: record_household(session, MAINTENANCE, "household_created"),
        )
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    except HouseholdNameTaken as error:
        print(str(error), file=sys.stderr)
        return 1
    except HouseholdUnavailable:
        print(HOUSEHOLD_CREATE_FAILED, file=sys.stderr)
        return 1
    print(household_id)
    return 0


def _remove_household(args, settings: Settings) -> int:
    from duckets.auth.directory import UserDirectory
    from duckets.backups.delete import delete_household, is_there
    from duckets.backups.full import BackupFailed
    from duckets.backups.restore import is_damaged

    household_id = args.household_id
    key = load_server_key(settings)
    if not valid_id(household_id):
        print(NO_HOUSEHOLD, file=sys.stderr)
        return 2
    accounts = settings.install_db_path
    # As in _backup: opening an empty one, or none, would fill it in as if it were new.
    if not accounts.exists() or accounts.stat().st_size == 0:
        print(NOT_SET_UP, file=sys.stderr)
        return 1
    with ExitStack() as stack:
        try:
            registry = HouseholdRegistry(settings)
            stack.callback(registry.close)
            if not is_there(registry, household_id):
                print(NO_HOUSEHOLD, file=sys.stderr)
                return 2
            if not args.yes:
                file = settings.households_dir / f"{household_id}.sqlite3"
                then = (
                    "It's damaged, so it can't be backed up, and what's in it will be gone for "
                    "good."
                    if is_damaged(file, key.for_household(household_id))
                    else "Your backups aren't changed. Duckets makes one more now and keeps it for "
                    "30 days, so make a Household export if you may want it later."
                )
                print(
                    f"This deletes household {household_id} from this Duckets. {then} Run again "
                    "with --yes.",
                    file=sys.stderr,
                )
                return 2
            directory = UserDirectory(settings)
        except (HouseholdUnavailable, OSError):
            print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
            return 2
        stack.callback(directory.close)
        try:
            deleted = delete_household(registry, directory, household_id)
        except HouseholdUnavailable:
            print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
            return 2
        except BackupFailed as failed:
            print(BACKUP_FAILED[failed.code], file=sys.stderr)
            return 1
    print(f"Deleted. The backup made first: {deleted.backup.name}")
    _say_what_was_left_out(deleted.backup)
    if deleted.file_left:
        print("Deleted, but its file couldn't be removed. Run this again.", file=sys.stderr)
        return 1
    return 0


def _say_what_was_left_out(backup: Backup) -> None:
    if backup.manifest.problems:
        ids = ", ".join(backup.manifest.problems)
        print(f"Damaged or missing, so not in this backup: {ids}", file=sys.stderr)


def _read_price_key() -> str | None:
    if sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass("Price key: ")
    else:
        value = sys.stdin.readline()
    value = value.strip()
    return value or None


def _set_household(args, registry: HouseholdRegistry) -> int:
    household_id = _listed_id(registry, args.household_id)
    if household_id is None:
        return 2
    price_key = None
    if args.price_key_stdin:
        try:
            price_key = _read_price_key()
        except getpass.GetPassWarning:
            print(
                "The key can't be typed here without showing it. Pipe it in instead.",
                file=sys.stderr,
            )
            return 2
        if price_key is None:
            print("No key on standard input.", file=sys.stderr)
            return 2

    household = registry.open(household_id)
    output = []
    changed = partial(record_household, actor=MAINTENANCE, action="setting_changed")
    with household.writing(), household.factory() as session:
        try:
            if args.time_zone is not None:
                from duckets.importers.pipeline import change_time_zone

                if change_time_zone(session, args.time_zone):
                    output.append("Time zone set.")
                else:
                    output.append(
                        "Time zone set. The numbers couldn't be recalculated; "
                        "they will be on the next Quicken read."
                    )
            if args.quicken_file is not None:
                try:
                    set_quicken_path(session, Path(args.quicken_file))
                except RuntimeError:
                    print("The Quicken file path can't be used.", file=sys.stderr)
                    return 2
                changed(session, detail="quicken_file_set")
                output.append("Quicken file set.")
            elif args.no_quicken_file:
                set_quicken_path(session, None)
                changed(session, detail="quicken_file_cleared")
                output.append("Quicken file cleared.")
            if args.price_key_stdin:
                set_finnhub_api_key(session, price_key)
                changed(session, detail="price_key_set")
                output.append("Price key set.")
            elif args.no_price_key:
                set_finnhub_api_key(session, None)
                changed(session, detail="price_key_cleared")
                output.append("Price key cleared.")
            session.commit()
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
    print("\n".join(output))
    return 0


def _read_passphrase(*, twice: bool) -> str | None:
    """A passphrase exactly as typed, or None once it has said why there isn't one."""
    if not sys.stdin.isatty():
        return sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            passphrase = getpass.getpass("Passphrase: ")
            if not twice or getpass.getpass("Passphrase again: ") == passphrase:
                return passphrase
        print("The two passphrases don't match.", file=sys.stderr)
    except getpass.GetPassWarning:
        print(
            "The passphrase can't be typed here without showing it. Pipe it in instead.",
            file=sys.stderr,
        )
    return None


def _into_new_file(requested: str, fill: Callable[[BinaryIO], int]) -> int:
    """Make a file only its owner can read, then fill it. Unless `fill` gives 0, it's removed.

    0 means it's finished and there. Say so after this, never in `fill`.
    """
    try:
        path = Path(requested).expanduser()
        file = open(path, "xb", opener=partial(os.open, mode=0o600))
    except FileExistsError:
        print("That file is already there. Choose another name.", file=sys.stderr)
        return 2
    except (OSError, RuntimeError):  # RuntimeError: there's no such home folder.
        print(FILE_NOT_WRITTEN, file=sys.stderr)
        return 2
    code = 1
    try:
        with file:
            code = fill(file)
        if code == 0:
            path.stat()  # Duckets may have emptied the folder it's in: then this fails.
    except OSError:  # Closing it can fail too: that writes what an earlier failure left.
        print(FILE_NOT_WRITTEN, file=sys.stderr)
        code = 2
    finally:
        if code != 0:
            path.unlink(missing_ok=True)
    return code


def _export_household(args, registry: HouseholdRegistry) -> int:
    household_id = _listed_id(registry, args.household_id)
    if household_id is None:
        return 2
    output: list[str] = []
    code = _into_new_file(args.file, partial(_fill_household_export, args, registry, output))
    if code == 0:
        print("\n".join(output))
    return code


def _fill_household_export(
    args, registry: HouseholdRegistry, output: list[str], file: BinaryIO
) -> int:
    """Write the export. What to say goes in `output`, for once the file is finished."""
    from duckets.auth.passwords import WeakPassword
    from duckets.backups import household
    from duckets.backups.full import BackupFailed

    passphrase = None
    if not args.no_encryption:
        passphrase = _read_passphrase(twice=True)
        if passphrase is None:
            return 2
    try:
        made = household.make_household_export(registry, args.household_id, passphrase)
    except WeakPassword as weak:
        print(PASSPHRASE_REFUSED[weak.code], file=sys.stderr)
        return 2
    except BackupFailed as failed:
        print(EXPORT_FAILED[failed.code], file=sys.stderr)
        return 1
    file.write(made)
    file.flush()
    os.fsync(file.fileno())  # A full disk may not say so before this.
    output.append(f"Household export made: {args.file}")
    if passphrase is None:
        output.append("It isn't encrypted: anyone with this file can read everything in it.")
    else:
        output.append("Only its passphrase opens it. Duckets doesn't keep the passphrase.")
    if len(made) > household.MAX_IMPORT_BYTES:
        output.append("It's over 200 MB, so Duckets can't import it back.")
    return 0


def _import_household(args, registry: HouseholdRegistry) -> int:
    from duckets.backups import importing
    from duckets.backups.full import BackupFailed

    try:
        path = Path(args.file).expanduser()
        if path.stat().st_size > importing.MAX_IMPORT_BYTES:  # Before it's all in memory.
            print(IMPORT_REFUSED["too_large"], file=sys.stderr)
            return 1
        data = path.read_bytes()
    except (OSError, RuntimeError):  # RuntimeError: there's no such home folder.
        print("That file can't be read.", file=sys.stderr)
        return 1
    passphrase = None
    if data and importing.needs_passphrase(data):
        passphrase = _read_passphrase(twice=False)
        if passphrase is None:
            return 2
    try:
        made = importing.import_household(registry, data, name=args.name, passphrase=passphrase)
    except importing.ImportRefused as refused:
        print(IMPORT_REFUSED[refused.code], file=sys.stderr)
        return 1
    except BackupFailed as failed:
        print(IMPORT_FAILED[failed.code], file=sys.stderr)
        return 1
    print(
        f"Imported as {mask_numbers(made.name)} ({made.id}). Only Admins can open it. Invite "
        "people to it, and enter its price key and Quicken file again if it had them."
    )
    return 0


def _make_spreadsheets(args, registry: HouseholdRegistry) -> int:
    household_id = _listed_id(registry, args.household_id)
    if household_id is None:
        return 2
    code = _into_new_file(args.file, partial(_fill_spreadsheets, registry, household_id))
    if code == 0:
        print(
            f"Exported to {args.file}. It isn't encrypted: anyone with this file can read it. "
            "Duckets can't read it back."
        )
    return code


def _fill_spreadsheets(registry: HouseholdRegistry, household_id: str, file: BinaryIO) -> int:
    from duckets.backups import household
    from duckets.backups.full import BackupFailed
    from duckets.backups.restore import is_damaged
    from duckets.households.settings import household_today
    from duckets.services.spreadsheets import make_spreadsheets

    try:
        opened = household._open(registry, household_id)  # Damage gets its own code.
        with opened.writing():
            if is_damaged(*household._file_and_key(registry, household_id)):
                raise BackupFailed("household_damaged")
            with opened.factory() as session:
                made = make_spreadsheets(session, household_today(session))
                record_household(session, MAINTENANCE, "spreadsheets_exported", detail="csv")
                session.commit()
    except BackupFailed as failed:
        print(EXPORT_FAILED[failed.code], file=sys.stderr)
        return 1
    file.write(made)
    file.flush()
    os.fsync(file.fileno())  # A full disk may not say so before this.
    return 0


def _write_households(args, settings: Settings) -> int:
    registry = HouseholdRegistry(settings)
    try:
        if args.household_command == "create":
            return _create_household(args, registry)
        if args.household_command == "export":
            return _export_household(args, registry)
        if args.household_command == "import":
            return _import_household(args, registry)
        if args.household_command == "spreadsheets":
            return _make_spreadsheets(args, registry)
        return _set_household(args, registry)
    finally:
        registry.close()


def _reset_admin(args, settings: Settings) -> int:
    from duckets.auth.directory import UserDirectory
    from duckets.services.people_access import create_reset

    load_server_key(settings)
    if not settings.install_db_path.exists():
        print(NOT_SET_UP, file=sys.stderr)
        return 1
    with ExitStack() as stack:
        try:
            # The registry holds the folder's lock, so this never runs beside a server.
            stack.callback(HouseholdRegistry(settings).close)
            directory = UserDirectory(settings)
        except (HouseholdUnavailable, OSError):
            print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
            return 2
        stack.callback(directory.close)
        user = directory.find(args.email)
        if user is None or not user.is_admin:
            print(NO_SUCH_ADMIN, file=sys.stderr)
            return 1
        token = create_reset(
            directory, approver=user.id, approver_session=None, user_id=user.id
        ).token
    address = _page_address(settings) or _local_address(settings, "localhost")
    print(
        "Start Duckets, then open this link within 24 hours to choose a new password or passkey:\n"
        f"{address}/reset/{token}\n"
        "If you open Duckets at another address, use that address with the same ending.\n"
        "Anyone with this link can take over the account. It works once."
    )
    return 0


def _backup(settings: Settings) -> int:
    from duckets.auth.directory import UserDirectory, record_install
    from duckets.backups.archive import Why
    from duckets.backups.full import BackupFailed, make_full_backup, same_disk, suddenly_empty

    load_server_key(settings)
    accounts = settings.install_db_path
    # An empty one has lost everybody, and opening it would fill it in as if it were new.
    if not accounts.exists() or accounts.stat().st_size == 0:
        print(NOT_SET_UP, file=sys.stderr)
        return 1
    with ExitStack() as stack:
        try:
            registry = HouseholdRegistry(settings)
            stack.callback(registry.close)
            directory = UserDirectory(settings)
        except (HouseholdUnavailable, OSError):
            print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
            return 2
        stack.callback(directory.close)
        try:
            with registry.maintaining():
                with directory.read() as connection:
                    was_empty = suddenly_empty(settings, connection)
                made = make_full_backup(registry, directory, Why.HAND)
        except HouseholdUnavailable:
            print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
            return 2
        except BackupFailed as failed:
            print(BACKUP_FAILED[failed.code], file=sys.stderr)
            return 1
        # These before the log, which can fail, and the look at the disks after it: so can that.
        print(f"Backup made: {made.name}")
        _say_what_was_left_out(made)
        with directory.transaction() as connection:
            record_install(connection, "backup_made", maintenance=True, detail=Why.HAND.value)
        if same_disk(made.path.parent, settings.data_dir):
            print(BACKUP_ON_THE_SAME_DISK, file=sys.stderr)
        if was_empty:
            print(BACKUP_FOLDER_WAS_EMPTY, file=sys.stderr)
    return 1 if made.manifest.problems else 0


def _list_backups(settings: Settings) -> int:
    from duckets.backups.archive import list_backups

    folder = settings.backup_folder
    try:
        backups = list_backups(settings)
        missing = folder != settings.default_backup_folder and not folder.exists()
    except OSError:
        print(BACKUP_FOLDER_UNREADABLE, file=sys.stderr)
        return 1
    if missing:
        print(BACKUP_FAILED["folder_missing"], file=sys.stderr)
    elif not backups:
        print("No backups yet. Make one with: duckets backup")
    for backup in backups:
        if backup.manifest is None:
            print(f"{backup.name}  can't be read")
            continue
        count = len(backup.manifest.households)
        incomplete = ", incomplete" if backup.manifest.problems else ""
        print(f"{backup.name}  {count} household{'' if count == 1 else 's'}{incomplete}")
    return 1 if missing else 0


def _find_backup(settings: Settings, requested: str) -> Backup | None:
    """A backup by its name in `duckets backups`, or by its path."""
    from duckets.backups.archive import UnreadableBackup, list_backups, read_backup

    try:
        path = Path(requested).expanduser()
        if path.name == requested:
            named = (backup.path for backup in list_backups(settings) if backup.name == requested)
            path = next(named, path)
        return read_backup(path)
    except (UnreadableBackup, RuntimeError):  # RuntimeError: there's no such home folder.
        print(RESTORE_REFUSED["unreadable"], file=sys.stderr)
    except OSError:
        print(BACKUP_FOLDER_UNREADABLE, file=sys.stderr)
    return None


def _list_inside(args, settings: Settings) -> int:
    from duckets.backups.restore import RestoreRefused, household_names

    key = load_server_key(settings)
    backup = _find_backup(settings, args.backup)
    if backup is None:
        return 1
    try:
        # Not the data folder's own working folder: a running server empties that one.
        with tempfile.TemporaryDirectory() as folder:
            names = household_names(backup, key, Path(folder))
    except RestoreRefused as refused:
        print(RESTORE_REFUSED[refused.code], file=sys.stderr)
        return 1
    for household_id, name in names.items():
        print(f"{household_id}  {"can't be read" if name is None else mask_numbers(name)}")
    return 0


def _restore(args, settings: Settings) -> int:
    from duckets.auth.directory import UserDirectory
    from duckets.backups.full import BackupFailed
    from duckets.backups.restore import (
        RestoredNotOpened,
        RestoreRefused,
        is_damaged,
        restore_household,
    )

    household_id = args.household
    if household_id is None:
        return _restore_everything(args, settings)
    key = load_server_key(settings)
    if not valid_id(household_id):
        print(NO_HOUSEHOLD, file=sys.stderr)
        return 2
    accounts = settings.install_db_path
    # As in _backup: opening an empty one, or none, would fill it in as if it were new.
    if not accounts.exists() or accounts.stat().st_size == 0:
        print(NOT_SET_UP, file=sys.stderr)
        return 1
    with ExitStack() as stack:
        try:
            registry = HouseholdRegistry(settings)
            stack.callback(registry.close)
            backup = _find_backup(settings, args.backup)
            if backup is None:
                return 1
            if not args.yes:
                today = settings.households_dir / f"{household_id}.sqlite3"
                then = (
                    "Today's copy is damaged, so it can't be backed up, and what's in it will be "
                    "gone for good."
                    if is_damaged(today, key.for_household(household_id))
                    else "Duckets backs up today's data first."
                )
                print(
                    f"This replaces household {household_id} with the one in the backup from "
                    f"{backup.made_at.astimezone():%Y-%m-%d %H:%M}. Everything done in it since "
                    f"is lost. {then} Run again with --yes.",
                    file=sys.stderr,
                )
                return 2
            directory = UserDirectory(settings)
        except (HouseholdUnavailable, OSError):
            print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
            return 2
        stack.callback(directory.close)
        try:
            restored = restore_household(registry, directory, backup, household_id, name=args.name)
        except HouseholdUnavailable:
            print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
            return 2
        except RestoreRefused as refused:
            print(RESTORE_REFUSED[refused.code], file=sys.stderr)
            return 1
        except BackupFailed as failed:
            print(BACKUP_FAILED[failed.code], file=sys.stderr)
            return 1
        except RestoredNotOpened:
            print(RESTORED_NOT_OPENED, file=sys.stderr)
            return 1
    print("Restored.\nWho can open it:")
    for person in restored.people:
        until = "" if person.viewer_until is None else f" until {person.viewer_until}"
        print(f"  {mask_numbers(person.name)}, {person.role.capitalize()}{until}")
    print("  and any Admin" if restored.people else "  any Admin")
    if restored.kept_out:
        print("Can't open it now. Invite them again, or change their last day, if they should:")
        for name in restored.kept_out:
            print(f"  {mask_numbers(name)}")
    return 0


def _restore_everything(args, settings: Settings) -> int:
    from duckets.backups.full import BackupFailed
    from duckets.backups.restore import RestoreRefused, has_data, restore_everything

    # Before the key and the registry: data made with another key would say so instead, and the
    # registry would back up an older folder first.
    if has_data(settings):
        OwnerLock.acquire(settings).release()  # Don't ask for a folder in use to be renamed.
        print(RESTORE_EVERYTHING_REFUSED["not_empty"], file=sys.stderr)
        return 1
    load_server_key(settings)
    backup = _find_backup(settings, args.backup)
    if backup is None:
        return 1
    made_at = backup.made_at.astimezone()
    if not args.yes:
        count = sum(map(backup.good_for, backup.manifest.households))
        print(
            f"This restores everything from the backup made {made_at:%Y-%m-%d %H:%M}: people, "
            f"roles, saved keys and {count} household{'' if count == 1 else 's'}. Run again with "
            "--yes.",
            file=sys.stderr,
        )
        return 2
    try:
        registry = HouseholdRegistry(settings)
    except (HouseholdUnavailable, OSError):
        print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
        return 2
    try:
        with closing(registry):
            restored = restore_everything(registry, backup)
    except HouseholdUnavailable:
        print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
        return 2
    except RestoreRefused as refused:
        print(RESTORE_EVERYTHING_REFUSED[refused.code], file=sys.stderr)
        return 1
    except BackupFailed as failed:
        print(BACKUP_FAILED[failed.code], file=sys.stderr)
        return 1
    count = restored.households
    print(
        f"Restored {count} household{'' if count == 1 else 's'}.\n"
        "Everyone needs to sign in again.\n"
        f"People, roles and passwords are as they were on {made_at:%Y-%m-%d}. Anyone removed "
        "since is back, Admins included: check Settings, Users.\n"
        "Passkeys work only at the address they were made for. If the address has changed, sign "
        "in with a password, or run: duckets reset-admin EMAIL"
    )
    if restored.left_out:
        ids = ", ".join(restored.left_out)
        print(
            f"Not restored, because its copy is damaged: {ids}\n"
            "Restore it from an older backup before you start Duckets: duckets restore BACKUP "
            "--household ID --yes",
            file=sys.stderr,
        )
        return 1
    return 0


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _TLSKeyPasswordRequired(Exception):
    pass


def _tls_password_unavailable() -> str:
    # OpenSSL must fail noninteractively if a private key asks for a password.
    raise _TLSKeyPasswordRequired()


def _load_tls_files(cert: Path, key: Path) -> ssl.SSLContext:
    try:
        cert = cert.resolve(strict=True)
        key = key.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise OSError("TLS paths cannot be resolved") from error
    if not cert.is_file() or not key.is_file():
        raise OSError("TLS paths must be regular files")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        certfile=str(cert),
        keyfile=str(key),
        password=_tls_password_unavailable,
    )
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return context


def _validated_tls_context_factory(context: ssl.SSLContext):
    def factory(config, _default_factory):
        protocols = getattr(getattr(config, "http_protocol_class", None), "alpn_protocols", None)
        if protocols:
            context.set_alpn_protocols(protocols)
        return context

    return factory


def _serve_host(host: str) -> str:
    if host in {"127.0.0.1", "localhost", "::1"}:
        return "localhost"
    if ":" in host:
        return f"[{host}]"
    return host


def _address_host(host: str) -> str:
    if ":" in host:
        return f"[{host}]"
    return host


def _local_address(settings: Settings, host: str) -> str:
    scheme = "https" if settings.tls_cert is not None else "http"
    return f"{scheme}://{host}:{settings.port}"


def _page_address(settings: Settings) -> str | None:
    """The address to open Duckets at, or None when the settings don't name one."""
    approved_remote_name = settings.hosts and (
        not _is_loopback(settings.host) or bool(settings.trusted_proxies)
    )
    if approved_remote_name:
        address = f"https://{_address_host(settings.hosts[0])}"
        if not settings.trusted_proxies:
            address = f"{address}:{settings.port}"
        return address
    if not _is_loopback(settings.host) or settings.trusted_proxies:
        return None
    return _local_address(settings, _serve_host(settings.host))


def _serve_banner(settings: Settings) -> str:
    address = _page_address(settings)
    if address is None:
        return f"Duckets is listening on {_address_host(settings.host)}:{settings.port}"
    return f"Duckets is running at {address}"


def _close_unserved_app(app) -> None:
    try:
        app.state.households.close()
    finally:
        app.state.directory.close()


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


def _validate_set_options(args, parser: argparse.ArgumentParser) -> None:
    if args.command != "households" or args.household_command != "set":
        return
    if args.quicken_file is not None and args.no_quicken_file:
        _usage_error(parser, "use only one of --quicken-file and --no-quicken-file")
    if args.price_key_stdin and args.no_price_key:
        _usage_error(parser, "use only one of --price-key-stdin and --no-price-key")
    if (
        args.time_zone is None
        and args.quicken_file is None
        and not args.no_quicken_file
        and not args.price_key_stdin
        and not args.no_price_key
    ):
        _usage_error(parser, "name at least one setting to change")


def _serve(args) -> int:
    overrides = {k: v for k, v in (("host", args.host), ("port", args.port)) if v is not None}
    try:
        settings = Settings(**overrides)
    except (SettingsError, ValidationError):
        print(SETTINGS_INVALID, file=sys.stderr)
        return 2
    if not 1 <= settings.port <= 65535:
        print(SETTINGS_INVALID, file=sys.stderr)
        return 2
    try:
        import uvicorn

        from duckets.app import create_app
        from duckets.auth.passkeys import usable_network_rp_ids

        app = create_app(settings)
    except (ServerKeyError, UpdateBackupFailed) as error:
        print(str(error), file=sys.stderr)
        return 2
    except DataFolderBusy:
        print(DATA_FOLDER_BUSY, file=sys.stderr)
        return 2
    except HouseholdUnavailable:
        print(DATA_FOLDER_UNUSABLE, file=sys.stderr)
        return 2
    except OSError as error:
        print(f"The data folder can't be used ({error.strerror}).", file=sys.stderr)
        return 2
    network_exposed = not _is_loopback(settings.host) or bool(settings.trusted_proxies)
    app.state.network_exposed = network_exposed
    if network_exposed:
        usable_rp_ids = usable_network_rp_ids(settings.hosts)
        try:
            sign_in_ready = app.state.directory.has_usable_sign_in(usable_rp_ids)
        except Exception:
            _close_unserved_app(app)
            raise
        if not sign_in_ready:
            _close_unserved_app(app)
            print(NETWORK_REFUSED, file=sys.stderr)
            return 2
    if not _is_loopback(settings.host) and settings.tls_cert is None:
        _close_unserved_app(app)
        print(NETWORK_TLS_REFUSED, file=sys.stderr)
        return 2
    tls_context = None
    if settings.tls_cert is not None and settings.tls_key is not None:
        try:
            tls_context = _load_tls_files(settings.tls_cert, settings.tls_key)
        except (OSError, ssl.SSLError, _TLSKeyPasswordRequired):
            _close_unserved_app(app)
            print(TLS_FILES_UNREADABLE, file=sys.stderr)
            return 2
    if network_exposed and not usable_network_rp_ids(settings.hosts):
        print(NETWORK_NAMES_WARNING, file=sys.stderr)

    print(_serve_banner(settings), flush=True)
    options = {
        "host": settings.host,
        "port": settings.port,
        "access_log": False,
        "proxy_headers": bool(settings.trusted_proxies),
    }
    if settings.trusted_proxies:
        options["forwarded_allow_ips"] = settings.trusted_proxies
    if tls_context is not None:
        options.update(
            ssl_certfile=settings.tls_cert,
            ssl_keyfile=settings.tls_key,
            ssl_context_factory=_validated_tls_context_factory(tls_context),
        )
    uvicorn.run(app, **options)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="duckets", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser(
        "serve",
        help="run the Duckets web app",
        description=(
            "A proxy named by DUCKETS_TRUSTED_PROXIES must set X-Forwarded-Proto and "
            "X-Forwarded-For, and pass the public Host."
        ),
        allow_abbrev=False,
    )
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)
    read = sub.add_parser(
        "read-quicken", help="read the Quicken file and reconcile", allow_abbrev=False
    )
    read.add_argument("--household")
    read.add_argument("--file")
    snapshot = sub.add_parser(
        "import-snapshot",
        help="preview or save a holdings snapshot CSV",
        allow_abbrev=False,
    )
    snapshot.add_argument("--household")
    snapshot.add_argument("file")
    snapshot.add_argument("--commit", action="store_true")
    refresh = sub.add_parser("refresh-prices", help="fetch current prices", allow_abbrev=False)
    refresh.add_argument("--household")
    accounts = sub.add_parser(
        "accounts", help="review accounts that need confirming", allow_abbrev=False
    )
    accounts.add_argument("--household")
    accounts.add_argument("--opening-mode", nargs=2, metavar=("ID", "MODE"), action=_OpeningMode)

    households = sub.add_parser("households", help="list and manage households", allow_abbrev=False)
    household_sub = households.add_subparsers(dest="household_command")
    household_create = household_sub.add_parser("create", allow_abbrev=False)
    household_create.add_argument("name")
    household_remove = household_sub.add_parser("remove", allow_abbrev=False)
    household_remove.add_argument("household_id")
    household_remove.add_argument("--yes", action="store_true")
    household_set = household_sub.add_parser("set", allow_abbrev=False)
    household_set.add_argument("household_id")
    household_set.add_argument("--time-zone")
    household_set.add_argument("--quicken-file")
    household_set.add_argument("--no-quicken-file", action="store_true")
    household_set.add_argument("--price-key-stdin", action="store_true")
    household_set.add_argument("--no-price-key", action="store_true")
    household_export = household_sub.add_parser("export", allow_abbrev=False)
    household_export.add_argument("household_id")
    household_export.add_argument("file")
    household_export.add_argument("--no-encryption", action="store_true")
    household_import = household_sub.add_parser("import", allow_abbrev=False)
    household_import.add_argument("file")
    household_import.add_argument("--name")
    household_spreadsheets = household_sub.add_parser("spreadsheets", allow_abbrev=False)
    household_spreadsheets.add_argument("household_id")
    household_spreadsheets.add_argument("file")
    reset = sub.add_parser(
        "reset-admin",
        help="print a link that resets an Admin's sign-in",
        allow_abbrev=False,
    )
    reset.add_argument("email")
    sub.add_parser("backup", help="back up everything to one encrypted file", allow_abbrev=False)
    backups = sub.add_parser(
        "backups", help="list the backups, or the households in one", allow_abbrev=False
    )
    backups.add_argument("backup", nargs="?")
    restore = sub.add_parser(
        "restore",
        help="put back a household from a backup, or everything into a new data folder",
        allow_abbrev=False,
    )
    restore.add_argument("backup")
    restore.add_argument("--household")
    restore.add_argument("--name")
    restore.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)
    _validate_set_options(args, household_set)

    if args.command == "serve":
        return _serve(args)
    try:
        settings = Settings()
        if args.command == "households":
            if args.household_command is None:
                return _list_households(settings)
            if args.household_command == "remove":
                return _remove_household(args, settings)
            return _write_households(args, settings)
        if args.command == "reset-admin":
            return _reset_admin(args, settings)
        if args.command == "backup":
            return _backup(settings)
        if args.command == "backups":
            return _list_backups(settings) if args.backup is None else _list_inside(args, settings)
        if args.command == "restore":
            return _restore(args, settings)
        return _run_command(args, settings)
    except (SettingsError, ValidationError):
        print(SETTINGS_INVALID, file=sys.stderr)
        return 2
    except (ServerKeyError, UpdateBackupFailed) as error:
        print(str(error), file=sys.stderr)
        return 2
    except DataFolderBusy:
        print(DATA_FOLDER_BUSY, file=sys.stderr)
        return 2
    except HouseholdListError:
        print(HOUSEHOLD_LIST_UNREADABLE, file=sys.stderr)
        return 1
    except UnknownHousehold:
        print(NO_HOUSEHOLD, file=sys.stderr)
        return 2
    except HouseholdUnavailable:
        print(HOUSEHOLD_UNAVAILABLE, file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Unexpected error: {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

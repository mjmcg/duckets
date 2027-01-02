"""The Backup page's addresses, all for Admins. The folder's path is shown to them, never logged."""

import logging
import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, BinaryIO

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection

from duckets import __version__
from duckets.api.access import check_again, needs
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.auth.directory import SignedOut, record_install
from duckets.backups.archive import (
    ACCOUNTS,
    Backup,
    Manifest,
    UnreadableBackup,
    Why,
    _name_parts,
    _open_regular_file,
    backup_files,
    backup_name,
    backup_paths,
)
from duckets.backups.check import _folder_is_missing
from duckets.backups.full import BackupFailed, _step, make_full_backup, same_disk
from duckets.backups.keep import to_delete
from duckets.backups.state import forget_folder, read_state, save_bad, save_keep
from duckets.backups.status import AWAY, look
from duckets.jobs import JobKind, JobStore, server_time
from duckets.models.access import Need
from duckets.settings import Settings
from duckets.text import mask_numbers

router = APIRouter(prefix="/backups")
logger = logging.getLogger("duckets")

_PIECE = 1024 * 1024


@router.get("", dependencies=[needs(Need.ADMIN, touch=False)])
def list_all(request: Request) -> JSONResponse:
    settings, jobs = request.app.state.settings, request.app.state.jobs
    with request.app.state.directory.read() as connection:
        seen = look(settings, connection)
        state = read_state(connection)
    names = _household_names(request)
    backups = []
    for backup in seen.backups:
        try:
            size = backup.path.stat().st_size
        except OSError:  # It went away since the look.
            continue
        backups.append(
            {
                "name": backup.name,
                "made_at": backup.made_at,
                "why": backup.why,
                "size": size,
                "state": _state(backup, state.bad),
                "can_delete": _can_delete(backup.name, backup.why, state.bad),
                "left_out": _left_out(backup.manifest, names),
            }
        )
    folder = settings.backup_folder
    answer = respond(
        {
            "folder": {
                "path": str(folder),
                "is_default": folder == settings.default_backup_folder,
                "same_disk": _same_disk(settings),
                "problem": seen.problem,
            },
            "backups": backups,
            "keep": {"daily": state.keep_daily, "weekly": state.keep_weekly},
            "daily": _run(jobs, JobKind.BACKUP),
            "check": _run(jobs, JobKind.CHECK),
        }
    )
    check_again(request)  # The folder can be slow, and access can be lost meanwhile.
    return answer


@router.get("/doing", dependencies=[needs(Need.ADMIN, touch=False)])
def what_is_being_done(request: Request) -> JSONResponse:
    """Asked every 2 seconds by a page that waits, so all of it comes from memory."""
    hand_work = request.app.state.hand_work
    doing = hand_work.current()  # Before `last`, or one that ends in between would be in neither.
    last = hand_work.last()
    return respond(
        {
            "doing": doing
            and {"what": doing.what, "step": doing.step, "household_id": doing.household_id},
            "last": last,
            "daily_running": request.app.state.jobs.is_running(JobKind.BACKUP, ""),
        }
    )


@router.get("/warning", dependencies=[needs(Need.ADMIN, touch=False)])
def warning(request: Request) -> JSONResponse:
    """Asked by every page, so it comes from the last look at the folder."""
    return respond({"warning": request.app.state.backup_warning.current(datetime.now(UTC))})


@router.post("", dependencies=[needs(Need.ADMIN)])
def back_up_now(request: Request) -> JSONResponse:
    app = request.app.state
    with app.hand_work.doing("backup"), app.households.maintaining():
        check_again(request)  # Access can be lost during the wait.
        made = make_full_backup(app.households, app.directory, Why.HAND)
        try:
            with app.directory.transaction() as connection:
                try:
                    _log(request, connection, "backup_made", "hand")
                except SignedOut:  # Meanwhile. The backup stays, so the log still says whose it is.
                    user_id = request.state.principal.user_id
                    record_install(connection, "backup_made", by_user=user_id, detail="hand")
        except Exception as error:  # The backup is there and good, so it still counts.
            logger.warning("Backup not logged: %s", type(error).__name__)
    app.backup_warning.refresh()
    left_out = _left_out(made.manifest, _household_names(request))
    check_again(request)  # The backup stays, but the names don't go to someone who lost access.
    return respond({"name": made.name, "left_out": left_out}, status=201)


@router.get("/{name}/file", dependencies=[needs(Need.ADMIN)])
def download(request: Request, name: str) -> Response:
    app = request.app.state
    paths = _paths(app.settings, name)
    try:
        file = _open_regular_file(paths[0]) if paths else None
    except (UnreadableBackup, FileNotFoundError):  # A link by now, or gone.
        file = None
    except OSError:
        raise BackupFailed("folder_unusable") from None
    if file is None:
        return _unknown_backup()
    try:
        size = os.fstat(file.fileno()).st_size
        with app.directory.transaction() as connection:
            check_again(request)
            _log(request, connection, "backup_downloaded", _time_in(name))
    except BaseException:
        file.close()
        raise
    # The open file, never the path again: something else could be there by now.
    return StreamingResponse(
        _pieces(file),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}"',
            "Content-Length": str(size),
        },
    )


@router.delete("/{name}", dependencies=[needs(Need.ADMIN)])
def delete(request: Request, name: str) -> Response:
    app = request.app.state
    settings = app.settings
    with app.households.maintaining():
        check_again(request)  # Before anything is said about the folder.
        paths = _paths(settings, name)
        if not paths:
            return _unknown_backup()
        _made_at, why = _name_parts(name)
        # Before the delete: if the folder drops out after it, nothing could undo that.
        in_set_folder = _step("folder_unusable", backup_files, settings.backup_folder)
        is_last = [path.name for path in in_set_folder] == [name]
        with app.directory.transaction() as connection:
            check_again(request)
            bad = read_state(connection).bad
            if not _can_delete(name, why, bad):
                return error_response(409, "not_deletable", "This backup can't be deleted.")
            _log(request, connection, "backup_deleted", _time_in(name))
            save_bad(connection, {each: mark for each, mark in bad.items() if each != name})
            try:
                # The set folder's goes last: if it fails, the next press still sees it there.
                for path in reversed(paths):
                    path.unlink(missing_ok=True)
            except OSError:
                raise BackupFailed("folder_unusable") from None
            if is_last:
                forget_folder(connection)
    app.backup_warning.refresh()
    return Response(status_code=204)


class _Keep(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    daily: int = Field(ge=1, le=90)
    weekly: int = Field(ge=0, le=52)


@router.put("/keep", dependencies=[needs(Need.ADMIN)])
def change_keep(request: Request, body: _Keep) -> JSONResponse:
    """Nothing is deleted here. The next daily backup does that."""
    new = (body.daily, body.weekly)
    with request.app.state.directory.transaction() as connection:
        check_again(request)
        state = read_state(connection)
        old = (state.keep_daily, state.keep_weekly)
        if new != old:
            save_keep(connection, *new)
            _log(request, connection, "backup_keep_changed", ",".join(map(str, old + new)))
    return respond({"daily": body.daily, "weekly": body.weekly})


@router.get("/keep/preview", dependencies=[needs(Need.ADMIN)])
def preview_keep(
    request: Request,
    daily: Annotated[int, Query(ge=1, le=90)],
    weekly: Annotated[int, Query(ge=0, le=52)],
) -> JSONResponse:
    """How many backups the next daily one would delete with these numbers."""
    app = request.app.state
    with app.directory.read() as connection:
        seen = look(app.settings, connection)
        state = read_state(connection)
    if seen.problem in AWAY:
        raise BackupFailed(seen.problem)
    deletes = 0
    if seen.problem is None:
        ids = app.households.ids()
        next_daily = _next_daily(seen.backups, ids)
        state = replace(state, keep_daily=daily, keep_weekly=weekly)
        backups = [*seen.backups, next_daily]
        deletes = len(to_delete(backups, state, ids, next_daily.made_at, _server_date))
    check_again(request)  # The folder can be slow, and access can be lost meanwhile.
    return respond({"deletes": deletes})


def _next_daily(backups: list[Backup], ids: Iterable[str]) -> Backup:
    """One that's good for everyone, made now, or tomorrow if there's one from today."""
    made_at = datetime.now(UTC).replace(microsecond=0)
    today = _server_date(made_at)
    if any(each.why is Why.DAILY and _server_date(each.made_at) == today for each in backups):
        made_at += timedelta(days=1)
    manifest = Manifest(made_at, Why.DAILY, __version__, tuple(ids), {})
    return Backup(Path(backup_name(made_at, Why.DAILY)), made_at, Why.DAILY, manifest)


def _server_date(at: datetime) -> date:
    return server_time(at).date()


def _paths(settings: Settings, name: str) -> list[Path]:
    """Every backup of this name. A folder that's away is its own answer: nobody can tell then."""
    try:
        if _folder_is_missing(settings):
            raise BackupFailed("folder_missing")
        return backup_paths(settings, name)
    except OSError:
        raise BackupFailed("folder_unusable") from None


def _unknown_backup() -> JSONResponse:
    return error_response(404, "unknown_backup", "No such backup.")


def _time_in(name: str) -> str:
    return name.split("-")[2]


def _pieces(file: BinaryIO) -> Iterator[bytes]:
    with file:
        while piece := file.read(_PIECE):
            yield piece


def _log(request: Request, connection: Connection, action: str, detail: str) -> None:
    session = request.state.principal.session_id
    record_install(connection, action, by_session=session, detail=detail)


def _household_names(request: Request) -> dict[str, str]:
    return {
        entry.id: mask_numbers(entry.name) for entry in request.app.state.households.households()
    }


def _left_out(manifest: Manifest | None, names: Mapping[str, str]) -> list[dict[str, str | None]]:
    """The households a backup doesn't have, by today's name. Null: no longer in Duckets."""
    problems = manifest.problems if manifest is not None else {}
    return [{"id": id_, "name": names.get(id_)} for id_ in problems if id_ != ACCOUNTS]


def _state(backup: Backup, bad: Mapping[str, str]) -> str:
    if backup.name in bad:
        return bad[backup.name]
    if backup.manifest is None:
        return "damaged"
    return "incomplete" if backup.manifest.problems else "good"


def _can_delete(name: str, why: Why, bad: Mapping[str, str]) -> bool:
    """One made with another key stays: with the old key it may still be good."""
    mark = bad.get(name)
    return mark == "damaged" or (why is Why.HAND and mark != "other_key")


def _same_disk(settings: Settings) -> bool | None:
    try:
        return same_disk(settings.backup_folder, settings.data_dir)
    except OSError:  # Nobody can tell.
        return None


def _run(jobs: JobStore, kind: JobKind) -> dict[str, object] | None:
    running, run = jobs.is_running(kind, ""), jobs.ended(kind, "")
    if run is None and not running:
        return None
    return {
        "running": running,
        "result": run and run.result,
        "ended_at": run and run.finished_at,
        "worked_at": run and run.succeeded_at,
        "tries": run.tries if run is not None else 0,
    }

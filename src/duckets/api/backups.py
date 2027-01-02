"""The Backup page's addresses, all for Admins. The folder's path is shown to them, never logged."""

from collections.abc import Mapping
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from duckets.api.access import check_again, needs
from duckets.api.encode import respond
from duckets.backups.archive import ACCOUNTS, Backup, Manifest, Why
from duckets.backups.full import same_disk
from duckets.backups.state import read_state
from duckets.backups.status import look
from duckets.jobs import JobKind, JobStore
from duckets.models.access import Need
from duckets.settings import Settings
from duckets.text import mask_numbers

router = APIRouter(prefix="/backups")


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

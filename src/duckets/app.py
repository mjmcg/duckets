"""The Duckets web application."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from duckets import __version__, web
from duckets.api import build_router, errors
from duckets.api.access import ConfirmRequired, PersonChanged, needs
from duckets.api.encode import respond
from duckets.api.limits import (
    MAX_BODY_BYTES,
    MAX_UPLOAD_BYTES,
    SNAPSHOT_PATH,
    BodyLimitMiddleware,
)
from duckets.api.security import (
    LocalOnlyMiddleware,
    RequestIntentMiddleware,
    SecurityHeadersMiddleware,
    allowed_hosts,
)
from duckets.auth.directory import DatabaseBusy, SignedOut, UserDirectory
from duckets.auth.limits import SIGN_IN_CONCURRENCY, SignInLimiter
from duckets.auth.sessions import SessionStore
from duckets.auth.setup import SetupCode
from duckets.backups.archive import backup_files
from duckets.backups.check import check_backups
from duckets.backups.handwork import HandWork
from duckets.backups.status import BackupWarning
from duckets.households.errors import HouseholdBusy, HouseholdUnavailable
from duckets.households.owner import synced_folder
from duckets.households.registry import HouseholdRegistry, OpenHousehold
from duckets.households.settings import read_settings
from duckets.importers.pipeline import ReadResult, read_quicken_now, refresh_prices_now
from duckets.jobs import (
    Due,
    JobKind,
    JobStore,
    backup_due,
    check_due,
    daily_backup,
    prices_due,
    quicken_due,
    server_time,
)
from duckets.models.access import Need, NotAllowed
from duckets.prices.calendar import market_open
from duckets.prices.service import PriceRefresh
from duckets.services.security_log import MAINTENANCE, record_household
from duckets.settings import Settings

TICK_SECONDS = 60
PRICE_INTERVAL_SECONDS = 900
BACKGROUND_WAIT_SECONDS = 30

logger = logging.getLogger("duckets")


class _UvicornErrorFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        exc_info = record.exc_info
        exception = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
        if exception is not None:
            record.msg = f"Unexpected error: {type(exception).__name__}"
        else:
            if exc_info:
                record.exc_info = None
                record.exc_text = None
            try:
                message = record.getMessage()
            except (IndexError, KeyError, TypeError, ValueError):
                return True
            if "Traceback (" not in message:
                return True
            record.msg = "Unexpected error"

        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


_UVICORN_ERROR_FILTER = _UvicornErrorFilter()


class DucketsApp(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        return SecurityHeadersMiddleware(ApiNoStoreMiddleware(super().build_middleware_stack()))


class ApiNoStoreMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not f"{scope.get('path', '')}/".startswith("/api/"):
            await self.app(scope, receive, send)
            return

        async def no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (name, value)
                    for name, value in message["headers"]
                    if name.lower() != b"cache-control"
                ]
                message["headers"].append((b"cache-control", b"no-store"))
            await send(message)

        await self.app(scope, receive, no_store)


@dataclass
class _BackgroundState:
    stop: threading.Event
    running: asyncio.Task[object] | None = None


async def _step(state: _BackgroundState, func, *args, **kwargs):
    """Run one blocking step off the event loop; a failure logs its class name only."""
    running = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    state.running = running
    try:
        result = await asyncio.shield(running)
    except asyncio.CancelledError:
        raise
    except HouseholdBusy:
        state.running = None
        raise
    except Exception as error:
        logger.error("Unexpected error: %s", type(error).__name__)
        state.running = None
        return None
    else:
        state.running = None
        return result


def _quicken_configured(household) -> bool:
    with household.factory() as session:
        return read_settings(session).quicken_path is not None


def _run_job[T](
    jobs: JobStore | None,
    kind: JobKind,
    household_id: str,
    work: Callable[[], T],
    result_of: Callable[[T], str],
    *,
    retry: bool = False,
) -> T:
    """Run a job and save how it went, in one call: closing cancels whatever would come after."""
    if jobs is None:
        return work()
    jobs.started(kind, household_id, datetime.now(UTC), retry=retry)
    result = "failed"
    try:
        answer = work()
        result = result_of(answer)
        return answer
    except HouseholdBusy:
        result = "busy"
        raise
    except HouseholdUnavailable:
        result = "unavailable"
        raise
    finally:
        jobs.finished(kind, household_id, datetime.now(UTC), result)


def _open_for_job(
    households: HouseholdRegistry,
    household_id: str,
    jobs: JobStore | None,
    kind: JobKind,
    retry: bool,
) -> OpenHousehold:
    """Open a household. If it can't be, that's how its job went."""
    try:
        return households.open(household_id)
    except HouseholdUnavailable:
        if jobs is not None:
            jobs.started(kind, household_id, datetime.now(UTC), retry=retry)
            jobs.finished(kind, household_id, datetime.now(UTC), "unavailable")
        raise


async def _open_household(
    state: _BackgroundState,
    households: HouseholdRegistry,
    household_id: str,
    jobs: JobStore | None,
    kind: JobKind,
    *,
    retry: bool = False,
):
    if state.stop.is_set():
        return None
    return await _step(state, _open_for_job, households, household_id, jobs, kind, retry)


def _record_automatic_sync(session: Session) -> None:
    record_household(session, MAINTENANCE, "quicken_sync_started", detail="automatic")


def _read_result(read: ReadResult) -> str:
    return "ok" if read.ok else read.reason or "failed"


async def _read_households(
    state: _BackgroundState,
    settings: Settings,
    households: HouseholdRegistry,
    household_ids: list[str],
    jobs: JobStore | None = None,
    *,
    retry: bool = False,
) -> None:
    for household_id in household_ids:
        household = await _open_household(
            state, households, household_id, jobs, JobKind.QUICKEN, retry=retry
        )
        if household is None or state.stop.is_set():
            if state.stop.is_set():
                return
            continue
        configured = await _step(state, _quicken_configured, household)
        if state.stop.is_set():
            return
        run = partial(_run_job, jobs, JobKind.QUICKEN, household_id, retry=retry)
        if configured is False:
            if retry:  # Its file was taken away since, so there's nothing left to try.
                await _step(state, run, lambda: "ok", str)
            continue
        read = partial(
            read_quicken_now,
            household,
            settings,
            wait=BACKGROUND_WAIT_SECONDS,
            stop=state.stop,
            record=_record_automatic_sync,
        )
        result = await _step(state, run, read, _read_result)
        if result is not None:
            logger.info(result.message)


def _price_result(refresh: PriceRefresh) -> str:
    return "failed" if refresh.failed and not refresh.fetched else "ok"


async def _refresh_households(
    state: _BackgroundState,
    settings: Settings,
    households: HouseholdRegistry,
    household_ids: list[str],
    jobs: JobStore | None = None,
) -> None:
    for household_id in household_ids:
        household = await _open_household(state, households, household_id, jobs, JobKind.PRICES)
        if state.stop.is_set():
            return
        if household is None:
            continue
        refresh = partial(
            refresh_prices_now,
            household,
            settings,
            wait=BACKGROUND_WAIT_SECONDS,
            stop=state.stop,
        )
        try:
            result = await _step(
                state, _run_job, jobs, JobKind.PRICES, household_id, refresh, _price_result
            )
        except HouseholdBusy:
            logger.info("Prices: a household was busy; it's tried on the next pass.")
            continue
        if result is not None:
            logger.info("Prices: %d fetched, %d failed.", result.fetched, len(result.failed))


def _has_backups(settings: Settings) -> bool:
    try:
        return any(
            backup_files(folder)
            for folder in (settings.backup_folder, settings.default_backup_folder)
        )
    except OSError:  # The check then says what's wrong with the folder.
        return True


async def _run_install_job(
    state: _BackgroundState,
    jobs: JobStore,
    warning: BackupWarning,
    kind: JobKind,
    due: Due,
    work: Callable[[], str],
) -> None:
    retry = due is Due.AGAIN
    result = await _step(state, _run_job, jobs, kind, "", work, str, retry=retry) or "failed"
    logger.log(logging.INFO if result == "ok" else logging.WARNING, "Job %s: %s", kind, result)
    await _step(state, warning.refresh)


async def _background(
    settings: Settings,
    households: HouseholdRegistry,
    directory: UserDirectory,
    jobs: JobStore,
    warning: BackupWarning,
    state: _BackgroundState,
) -> None:
    """Look at the clock once a minute, and run what's due, one job at a time."""
    await _step(state, warning.refresh)
    first, last_prices = True, None
    interval = timedelta(seconds=PRICE_INTERVAL_SECONDS)
    while not state.stop.is_set():
        household_ids = await _step(state, households.ids) or []
        now = datetime.now(UTC)
        due_ids = [
            household_id
            for household_id in household_ids
            if quicken_due(jobs.get(JobKind.QUICKEN, household_id), now, first=first)
        ]
        await _read_households(state, settings, households, due_ids, jobs, retry=not first)
        if state.stop.is_set():
            return

        now = datetime.now(UTC)
        if prices_due(last_prices, now, interval, market_open(now)):
            household_ids = await _step(state, households.ids) or []
            await _refresh_households(state, settings, households, household_ids, jobs)
            last_prices = datetime.now(UTC)
        if state.stop.is_set():
            return

        # Before the backup, which deletes old ones but never one this has marked.
        run = jobs.get(JobKind.CHECK, "")
        due = check_due(run, datetime.now(UTC), server_time, first=first)
        if due is not None and await _step(state, _has_backups, settings):
            work = partial(check_backups, households, directory, state.stop)
            await _run_install_job(state, jobs, warning, JobKind.CHECK, due, work)
        if state.stop.is_set():
            return

        run = jobs.get(JobKind.BACKUP, "")
        due = backup_due(run, datetime.now(UTC), server_time, first=first)
        if due is not None:
            work = partial(daily_backup, households, directory)
            await _run_install_job(state, jobs, warning, JobKind.BACKUP, due, work)

        first = False
        await asyncio.sleep(TICK_SECONDS)


async def _shutdown_background(
    task: asyncio.Task[None],
    state: _BackgroundState,
    households: HouseholdRegistry,
    directory: UserDirectory,
) -> None:
    state.stop.set()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as error:
        logger.error("Unexpected error: %s", type(error).__name__)

    running = state.running
    if running is not None:
        try:
            await asyncio.shield(running)
        except Exception as error:
            logger.error("Unexpected error: %s", type(error).__name__)
        finally:
            state.running = None
    try:
        await asyncio.to_thread(households.close)
    except Exception as error:
        logger.error("Unexpected error: %s", type(error).__name__)
    try:
        await asyncio.to_thread(directory.close)
    except Exception as error:
        logger.error("Unexpected error: %s", type(error).__name__)


async def _finish_shutdown(
    task: asyncio.Task[None],
    state: _BackgroundState,
    households: HouseholdRegistry,
    directory: UserDirectory,
) -> None:
    shutdown = asyncio.create_task(_shutdown_background(task, state, households, directory))
    cancellation = None
    while not shutdown.done():
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError as error:
            cancellation = error
    if cancellation is not None:
        raise cancellation


def _install_frontend(app: FastAPI, web_dist: Path) -> None:
    if not (web_dist / "index.html").is_file():

        @app.get(
            "/",
            response_class=PlainTextResponse,
            include_in_schema=False,
            dependencies=[needs(Need.PUBLIC)],
        )
        def frontend_not_built() -> str:
            return "Frontend not built. Run: npm --prefix frontend run build"

        return

    static = StaticFiles(directory=web_dist)
    not_found = app.router.default

    async def frontend_fallback(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if (
            scope["type"] != "http"
            or scope["method"] not in {"GET", "HEAD"}
            or path == "/api"
            or path.startswith("/api/")
            or path.rstrip("/") in {"/docs", "/redoc", "/openapi.json"}
        ):
            await not_found(scope, receive, send)
            return

        try:
            response = await static.get_response(static.get_path(scope), scope)
        except HTTPException as error:
            if error.status_code != 404 or scope["method"] != "GET":
                raise
            response = await static.get_response("index.html", scope)
        await response(scope, receive, send)

    # The default handler runs only after routing, including for routes added later.
    app.router.default = frontend_fallback


def create_app(settings: Settings | None = None, web_dist: Path | None = None) -> FastAPI:
    logging.getLogger("uvicorn.error").addFilter(_UVICORN_ERROR_FILTER)
    settings = settings or Settings()
    households = HouseholdRegistry(settings)
    directory = None
    try:
        directory = UserDirectory(settings)
        sessions = SessionStore(directory)
        sessions.purge_expired(datetime.now(UTC))
        jobs = JobStore(directory)
        warning = BackupWarning(settings, directory, jobs)
        limiter = SignInLimiter()
        setup_code = SetupCode() if not directory.has_users() else None
        sync_kind = synced_folder(settings.data_dir, Path.home())
        if sync_kind is not None:
            logger.warning(
                "The data folder is inside %s; Duckets may be damaged if it syncs while running.",
                sync_kind,
            )

        @asynccontextmanager
        async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
            state = _BackgroundState(threading.Event())
            if setup_code is not None and setup_code.active:
                setup_code.print()
            task = asyncio.create_task(
                _background(settings, households, directory, jobs, warning, state)
            )
            try:
                yield
            finally:
                await _finish_shutdown(task, state, households, directory)

        app = DucketsApp(
            title="Duckets",
            version=__version__,
            lifespan=lifespan,
            redirect_slashes=False,
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )
        app.state.settings = settings
        app.state.households = households
        app.state.directory = directory
        app.state.sessions = sessions
        app.state.jobs = jobs
        app.state.hand_work = HandWork()
        app.state.backup_warning = warning
        app.state.sign_in_limiter = limiter
        app.state.confirm_limiter = SignInLimiter()
        app.state.sign_in_semaphore = asyncio.Semaphore(SIGN_IN_CONCURRENCY)
        app.state.write_admission_lock = threading.Lock()
        app.state.write_admissions = {}
        app.state.setup_code = setup_code
        app.add_middleware(
            BodyLimitMiddleware,
            default=MAX_BODY_BYTES,
            uploads={SNAPSHOT_PATH: MAX_UPLOAD_BYTES},
        )
        app.add_middleware(RequestIntentMiddleware)
        app.add_middleware(
            LocalOnlyMiddleware,
            hosts=allowed_hosts(settings),
            trusted_proxies=settings.trusted_proxies,
        )
        errors.install(app)

        @app.exception_handler(DatabaseBusy)
        async def install_database_busy(_request: Request, _error: DatabaseBusy) -> JSONResponse:
            return errors.error_response(503, "busy_try_again", "Duckets is busy. Try again.")

        @app.exception_handler(SignedOut)
        async def signed_out(_request: Request, _error: SignedOut) -> JSONResponse:
            response = errors.error_response(
                401,
                "signed_out",
                "Sign in again to continue.",
            )
            response.delete_cookie(
                "duckets_session",
                httponly=True,
                secure=True,
                samesite="strict",
                path="/",
            )
            return response

        @app.exception_handler(NotAllowed)
        async def not_allowed(_request: Request, _error: NotAllowed) -> JSONResponse:
            return errors.error_response(403, "not_allowed", "You can't do that.")

        @app.exception_handler(ConfirmRequired)
        async def confirm_required(
            _request: Request,
            _error: ConfirmRequired,
        ) -> JSONResponse:
            return errors.error_response(
                403,
                "confirm_required",
                "Confirm it's you to continue.",
            )

        @app.exception_handler(PersonChanged)
        async def person_changed(_request: Request, _error: PersonChanged) -> JSONResponse:
            return errors.error_response(
                409,
                "person_changed",
                "Someone else has signed in here. Reload the page.",
            )

        app.include_router(build_router())

        @app.get("/api/health", dependencies=[needs(Need.PUBLIC)])
        def health() -> JSONResponse:
            return respond({"status": "ok", "version": __version__})

        @app.get(
            "/api/health/",
            include_in_schema=False,
            dependencies=[needs(Need.PUBLIC)],
        )
        def health_slash(request: Request) -> RedirectResponse:
            return RedirectResponse(request.url.replace(path="/api/health"), status_code=307)

        _install_frontend(
            app,
            web_dist if web_dist is not None else Path(web.__file__).parent / "dist",
        )
        return app
    except BaseException:
        if directory is not None:
            try:
                directory.close()
            except BaseException as error:
                logger.error("User directory cleanup failed: %s", type(error).__name__)
        try:
            households.close()
        except BaseException as error:
            logger.error("Household registry cleanup failed: %s", type(error).__name__)
        raise

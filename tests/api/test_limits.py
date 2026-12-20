import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated

from fastapi import Depends, Request
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.orm import Session

from duckets.api import deps

BODY_LIMIT = 1_048_576
DbSession = Annotated[Session, Depends(deps.get_session)]


def test_body_over_limit_refused_without_reading(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 0.05, raising=False)
    calls = []

    def write(_session: DbSession):
        calls.append("handled")
        return {"ok": True}

    api_app.add_api_route(
        "/api/households/{household_id}/test/body-limit",
        write,
        methods=["POST"],
    )

    with household.writing():
        response = api_client.post(
            f"/api/households/{household_id}/test/body-limit",
            content=b"x" * (BODY_LIMIT + 1),
        )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert calls == []


def test_chunked_body_counted(api_app):
    calls = []

    async def receive(request: Request):
        calls.append("handled")
        await request.body()
        return {"ok": True}

    api_app.add_api_route("/api/test/chunked", receive, methods=["POST"])

    async def content():
        yield b"x" * (BODY_LIMIT // 2)
        yield b"x" * (BODY_LIMIT // 2)
        yield b"x"
        raise AssertionError("The body was read after the limit")

    async def upload():
        async with AsyncClient(
            transport=ASGITransport(app=api_app, client=("127.0.0.1", 50000)),
            base_url="https://localhost",
            headers={"X-Duckets-Request": "1"},
        ) as client:
            return await client.post("/api/test/chunked", content=content())

    response = asyncio.run(upload())
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"
    assert calls == []


class _RecordingLock:
    def __init__(self):
        self._lock = threading.Lock()
        self._guard = threading.Lock()
        self.waiting = 0
        self.at_capacity = threading.Event()

    def acquire(self, *args, **kwargs):
        if self._lock.locked():
            with self._guard:
                self.waiting += 1
                if self.waiting == 8:
                    self.at_capacity.set()
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()

    def locked(self):
        return self._lock.locked()


def test_ninth_waiting_write_is_busy(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    lock = _RecordingLock()
    monkeypatch.setattr(household, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)

    def write(_session: DbSession):
        return {"ok": True}

    path = f"/api/households/{household_id}/test/waiting-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/waiting-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=9) as executor:
        with household.writing():
            waiting = [executor.submit(api_client.post, path) for _ in range(8)]
            assert lock.at_capacity.wait(3)
            refused = executor.submit(api_client.post, path).result(timeout=1)
            assert refused.status_code == 503
            assert refused.json()["error"]["code"] == "household_busy"

        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8

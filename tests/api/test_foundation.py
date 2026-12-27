import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from duckets.api.inputs import DecimalText
from duckets.app import create_app
from duckets.settings import Settings

LOCAL_URL = "http://127.0.0.1:8423"
LOOPBACK_CLIENT = ("127.0.0.1", 50000)
MUTATING_METHODS = ["POST", "PUT", "PATCH", "DELETE"]


@pytest.fixture
def web_dist(tmp_path):
    return tmp_path / "dist"


@pytest.fixture
def app(settings, web_dist):
    application = create_app(settings, web_dist=web_dist)
    yield application
    application.state.households.close()


@pytest.fixture
def client(app):
    test_client = TestClient(
        app,
        base_url="https://localhost",
        client=LOOPBACK_CLIENT,
    )
    yield test_client
    test_client.close()


@pytest.fixture
def built_client(settings, web_dist):
    (web_dist / "assets").mkdir(parents=True)
    (web_dist / "assets" / "app.js").write_text("console.log('app');", encoding="utf-8")
    (web_dist / "index.html").write_text("<p>app</p>", encoding="utf-8")
    application = create_app(settings, web_dist=web_dist)
    test_client = TestClient(
        application,
        base_url="https://localhost",
        client=LOOPBACK_CLIENT,
    )
    yield test_client
    test_client.close()
    application.state.households.close()


@pytest.fixture
def mutation_calls(app):
    calls = []

    def mutate():
        calls.append("called")
        return {"ok": True}

    app.add_api_route("/api/test/mutation", mutate, methods=MUTATING_METHODS)
    return calls


def test_decimal_serialized_as_string(app, client):
    from duckets.api.encode import respond

    def value():
        return respond({"v": Decimal("0.10"), "large": Decimal("12345678901234567.89")})

    app.add_api_route("/api/test/decimal", value)
    assert client.get("/api/test/decimal").json() == {
        "v": "0.10",
        "large": "12345678901234567.89",
    }


def test_decimal_values_round_trip_through_write_api(api_client, hh):
    path = f"{hh}/settings/household"
    saved = api_client.put(path, json={"concentration_threshold": "0.0000001"})
    assert saved.status_code == 200
    returned = saved.json()["concentration_threshold"]

    read_back = api_client.get(path)
    assert read_back.status_code == 200
    reread = read_back.json()["concentration_threshold"]
    resubmitted = api_client.put(path, json={"concentration_threshold": reread})

    assert resubmitted.status_code == 200
    assert returned == "0.0000001"
    assert reread == "0.0000001"


def test_dataclass_and_dates(app, client):
    from duckets.api.encode import respond

    @dataclass(frozen=True)
    class Record:
        day: date
        instant: datetime
        values: tuple[Decimal, int, bool, None]

    def record():
        return respond(
            Record(
                date(2026, 1, 2),
                datetime(2026, 1, 2, 3, 4, tzinfo=UTC),
                (Decimal("1.00"), 1, True, None),
            ),
            status=201,
        )

    app.add_api_route("/api/test/record", record)
    response = client.get("/api/test/record")
    assert response.status_code == 201
    assert response.json() == {
        "day": "2026-01-02",
        "instant": "2026-01-02T03:04:00+00:00",
        "values": ["1.00", 1, True, None],
    }


def test_unknown_encoding_type_raises():
    from duckets.api.encode import respond

    with pytest.raises(TypeError):
        respond({"v": [b"bytes"]})


def test_float_refused():
    from duckets.api.encode import respond

    with pytest.raises(TypeError):
        respond({"v": 1.23})


def test_today_leaves_the_request_session_idle(app):
    from duckets.api.deps import today

    app.state.directory.create_user("admin@example.test", "Admin")
    household_id = app.state.households.create("Today household")
    household = app.state.households.open(household_id)
    with household.factory() as session:
        assert not session.in_transaction()
        today(session)
        assert not session.in_transaction()


@pytest.mark.parametrize("fail", [False, True])
def test_request_dependencies_use_settings_and_close_session(settings, web_dist, monkeypatch, fail):
    from duckets.api import deps
    from duckets.api.access import needs
    from duckets.households import settings as household_settings
    from duckets.models.access import Need
    from tests.api.conftest import sign_in_admin

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 1, 2, 6, tzinfo=UTC)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(household_settings, "datetime", FixedDatetime)
    app = create_app(settings, web_dist=web_dist)
    app.state.directory.create_user("admin@example.test", "Admin")
    household_id = app.state.households.create("Dependency household")
    household = app.state.households.open(household_id)
    with household.writing(), household.factory() as session:
        household_settings.set_time_zone(session, "America/Los_Angeles")
        session.commit()
    engine = household.engine
    sessions = []
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE dependency_test (value INTEGER)"))

    @app.get("/api/households/{household_id}/test/dependencies", dependencies=[needs(Need.READ)])
    def use_dependencies(
        configured: Annotated[Settings, Depends(deps.get_settings)],
        session: Annotated[Session, Depends(deps.get_session)],
    ):
        sessions.append(session)
        session.execute(text("INSERT INTO dependency_test VALUES (1)"))
        if fail:
            raise ValueError("Synthetic request failed.")
        return {"day": deps.today(session).isoformat()}

    test_client, _ = sign_in_admin(app)
    try:
        response = test_client.get(f"/api/households/{household_id}/test/dependencies")
        if fail:
            assert response.status_code == 422
        else:
            assert response.status_code == 200
            assert response.json() == {"day": "2026-01-01"}
        assert len(sessions) == 1
        assert not sessions[0].in_transaction()
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT COUNT(*) FROM dependency_test")).scalar_one() == 0
            )
    finally:
        test_client.close()
        app.state.households.close()


@pytest.mark.parametrize("path", ["/api/health", "/assets/app.js"])
def test_foreign_host_refused(built_client, path):
    response = built_client.get(path, headers={"Host": "evil.example"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_host"


def test_rebinding_host_with_port_refused(client):
    response = client.get("/api/health", headers={"Host": "evil.example:8423"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_host"


def test_missing_host_refused(app):
    async def request_without_host():
        # TestClient fills in a Host header when it is missing.
        async with AsyncClient(transport=ASGITransport(app=app), base_url=LOCAL_URL) as client:
            request = client.build_request("GET", "/api/health")
            del request.headers["host"]
            return await client.send(request)

    response = asyncio.run(request_without_host())
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_host"


def test_ipv6_loopback_allowed(client):
    assert client.get("/api/health", headers={"Host": "[::1]:8423"}).status_code == 200


@pytest.mark.parametrize("host", ["localhost:8423", "LOCALHOST:8423"])
def test_localhost_allowed(client, host):
    assert client.get("/api/health", headers={"Host": host}).status_code == 200


def test_localhost_name_from_a_remote_address_refused(settings, web_dist):
    app = create_app(settings, web_dist=web_dist)
    test_client = TestClient(
        app,
        base_url="https://localhost",
        client=("203.0.113.9", 50000),
    )
    try:
        response = test_client.get("/api/health", headers={"Host": "localhost"})
    finally:
        test_client.close()
        app.state.households.close()
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_host"


def test_bound_loopback_host_accepted(settings, web_dist):
    settings = settings.model_copy(update={"host": "127.0.0.2"})
    app = create_app(settings, web_dist=web_dist)
    test_client = TestClient(
        app,
        base_url="http://127.0.0.2:8423",
        client=LOOPBACK_CLIENT,
    )
    try:
        response = test_client.get("/api/health")
    finally:
        test_client.close()
        app.state.households.close()
    assert response.status_code == 200


def test_settings_host_is_not_an_approved_name(settings, web_dist):
    settings = settings.model_copy(update={"host": "0.0.0.0"})
    app = create_app(settings, web_dist=web_dist)
    test_client = TestClient(
        app,
        base_url="http://0.0.0.0:8423",
        client=LOOPBACK_CLIENT,
    )
    try:
        assert test_client.get("/api/health").status_code == 400
    finally:
        test_client.close()
        app.state.households.close()


def test_approved_host_accepted(settings, web_dist):
    settings = settings.model_copy(update={"hosts": ["home.example.test"]})
    app = create_app(settings, web_dist=web_dist)
    test_client = TestClient(
        app,
        base_url="https://home.example.test",
        client=("203.0.113.9", 50000),
    )
    try:
        response = test_client.get("/api/health")
    finally:
        test_client.close()
        app.state.households.close()
    assert response.status_code == 200


@pytest.mark.parametrize(
    ("base_scheme", "forwarding", "host", "expected_status", "expected_code"),
    [
        (
            "http",
            {"X-Forwarded-Proto": "http", "X-Forwarded-For": "203.0.113.9"},
            "home.example.test",
            400,
            "https_required",
        ),
        (
            "http",
            {"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"},
            "home.example.test",
            200,
            None,
        ),
        ("http", {}, "localhost", 200, None),
        ("http", {}, "home.example.test", 400, "https_required"),
        ("https", {}, "home.example.test", 400, "https_required"),
        ("http", {"X-Forwarded-Proto": "http"}, "localhost", 400, "https_required"),
        ("http", {"X-Forwarded-For": "127.0.0.1"}, "localhost", 400, "https_required"),
        (
            "http",
            {"Forwarded": "for=127.0.0.1;proto=https"},
            "localhost",
            400,
            "https_required",
        ),
    ],
    ids=[
        "forwarded-http-proto",
        "trusted-https",
        "direct-loopback",
        "direct-approved-host",
        "https-without-forwarding",
        "loopback-proto-header-alone",
        "loopback-for-header-alone",
        "loopback-forwarded-header-alone",
    ],
)
def test_trusted_proxy_requires_https_except_for_direct_loopback(
    settings,
    web_dist,
    base_scheme,
    forwarding,
    host,
    expected_status,
    expected_code,
):
    settings = settings.model_copy(
        update={
            "hosts": ["home.example.test"],
            "trusted_proxies": ["127.0.0.1"],
        }
    )
    app = create_app(settings, web_dist=web_dist)
    proxied = ProxyHeadersMiddleware(app, trusted_hosts=settings.trusted_proxies)
    headers = {"Host": host, **forwarding}

    async def request():
        async with AsyncClient(
            transport=ASGITransport(app=proxied, client=LOOPBACK_CLIENT),
            base_url=f"{base_scheme}://localhost",
        ) as http:
            return await http.get("/api/health", headers=headers)

    try:
        response = asyncio.run(request())
    finally:
        app.state.households.close()

    assert response.status_code == expected_status
    if expected_code is not None:
        assert response.json()["error"]["code"] == expected_code


def test_untrusted_peer_cannot_claim_proxy_https(settings, web_dist):
    settings = settings.model_copy(
        update={
            "hosts": ["home.example.test"],
            "trusted_proxies": ["127.0.0.1"],
        }
    )
    app = create_app(settings, web_dist=web_dist)
    proxied = ProxyHeadersMiddleware(app, trusted_hosts=settings.trusted_proxies)

    async def request():
        async with AsyncClient(
            transport=ASGITransport(app=proxied, client=("203.0.113.9", 50000)),
            base_url="http://localhost",
        ) as http:
            return await http.get(
                "/api/health",
                headers={
                    "Host": "home.example.test",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "127.0.0.1",
                },
            )

    try:
        response = asyncio.run(request())
    finally:
        app.state.households.close()

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "https_required"


def test_local_only_defaults_missing_scheme_to_http():
    from duckets.api.security import LocalOnlyMiddleware

    async def request(host, client, headers):
        sent = []
        downstream = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        async def handler(_scope, _receive, sender):
            downstream.append(True)
            await sender({"type": "http.response.start", "status": 204, "headers": []})
            await sender({"type": "http.response.body", "body": b""})

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/health",
            "query_string": b"",
            "headers": [(b"host", host), *headers],
            "client": client,
        }
        middleware = LocalOnlyMiddleware(
            handler,
            hosts=frozenset({"localhost", "home.example.test"}),
            trusted_proxies=["127.0.0.1"],
        )
        await middleware(scope, receive, send)
        return sent, downstream

    direct_sent, direct_downstream = asyncio.run(request(b"localhost", LOOPBACK_CLIENT, []))
    assert direct_sent[0]["status"] == 204
    assert direct_downstream == [True]

    proxied_sent, proxied_downstream = asyncio.run(
        request(
            b"home.example.test",
            ("203.0.113.9", 50000),
            [(b"x-forwarded-proto", b"https")],
        )
    )
    assert proxied_sent[0]["status"] == 400
    assert b"https_required" in proxied_sent[1]["body"]
    assert proxied_downstream == []


def test_configured_ipv6_host_accepts_equivalent_spelling(settings, web_dist):
    settings = settings.model_copy(update={"hosts": ["2001:db8::1"]})
    app = create_app(settings, web_dist=web_dist)
    test_client = TestClient(
        app,
        base_url="https://example.test",
        client=("203.0.113.9", 50000),
    )
    try:
        response = test_client.get(
            "/api/health",
            headers={"Host": "[2001:0db8:0:0:0:0:0:1]:8423"},
        )
    finally:
        test_client.close()
        app.state.households.close()
    assert response.status_code == 200


def test_network_settings_are_normalized(settings):
    configured = Settings(
        data_dir=settings.data_dir,
        denylist=settings.denylist,
        hosts=["Duckets.Example"],
        tls_cert=Path("/tmp/duckets-cert.pem"),
        tls_key=Path("/tmp/duckets-key.pem"),
        trusted_proxies=["127.0.0.2"],
    )
    assert configured.hosts == ["duckets.example"]
    assert configured.tls_cert == Path("/tmp/duckets-cert.pem")
    assert configured.tls_key == Path("/tmp/duckets-key.pem")
    assert configured.trusted_proxies == ["127.0.0.2"]


@pytest.mark.parametrize("host", ["https://duckets.example", "duckets.example:8423", "bad host"])
def test_approved_host_setting_rejects_scheme_port_and_spaces(settings, host):
    with pytest.raises(ValidationError) as error:
        Settings(data_dir=settings.data_dir, denylist=settings.denylist, hosts=[host])
    assert error.value.errors()[0]["type"] == "value_error"


@pytest.mark.parametrize("host", ["straße.example", "\u212aexample.test"])
def test_approved_host_setting_rejects_non_ascii_names(settings, host):
    with pytest.raises(ValidationError) as error:
        Settings(data_dir=settings.data_dir, denylist=settings.denylist, hosts=[host])

    assert "hosts must be ASCII names; use the xn-- form" in str(error.value)


def test_approved_host_setting_lowercases_ascii_names(settings):
    configured = Settings(
        data_dir=settings.data_dir,
        denylist=settings.denylist,
        hosts=["Example.TEST"],
    )

    assert configured.hosts == ["example.test"]


@pytest.mark.parametrize("field", ["tls_cert", "tls_key"])
def test_tls_files_must_be_configured_together(settings, field):
    values = {field: Path(f"/tmp/{field}.pem")}
    with pytest.raises(ValidationError) as error:
        Settings(data_dir=settings.data_dir, denylist=settings.denylist, **values)
    assert error.value.errors()[0]["type"] == "value_error"


def test_trusted_proxy_must_be_an_exact_address(settings):
    with pytest.raises(ValidationError) as error:
        Settings(
            data_dir=settings.data_dir,
            denylist=settings.denylist,
            trusted_proxies=["127.0.0.0/8"],
        )
    assert error.value.errors()[0]["type"] == "value_error"


@pytest.mark.parametrize("method", MUTATING_METHODS)
def test_mutation_without_header_refused(client, mutation_calls, method):
    response = client.request(method, "/api/test/mutation")
    assert not mutation_calls
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "missing_request_header"


@pytest.mark.parametrize("value", ["yes", "01", "1 "])
def test_mutation_wrong_header_value_refused(client, mutation_calls, value):
    response = client.post("/api/test/mutation", headers={"X-Duckets-Request": value})
    assert not mutation_calls
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "missing_request_header"


@pytest.mark.parametrize("method", MUTATING_METHODS)
def test_mutation_with_header_allowed(client, mutation_calls, method):
    response = client.request(method, "/api/test/mutation", headers={"X-Duckets-Request": "1"})
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert mutation_calls == ["called"]


def test_host_refusal_precedes_header_refusal(client, mutation_calls):
    response = client.post("/api/test/mutation", headers={"Host": "evil.example"})
    assert not mutation_calls
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unknown_host"


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_get_needs_no_header(app, client, method):
    app.add_api_route("/api/test/read", lambda: {"ok": True}, methods=[method])
    assert client.request(method, "/api/test/read").status_code == 200


def test_built_root_serves_index(built_client):
    response = built_client.get("/")
    assert response.status_code == 200
    assert response.text == "<p>app</p>"
    assert response.headers["content-type"].startswith("text/html")


def test_spa_fallback_serves_index(built_client):
    index = built_client.get("/accounts/3")
    assert index.status_code == 200
    assert index.text == "<p>app</p>"
    assert index.headers["content-type"].startswith("text/html")

    asset = built_client.get("/assets/app.js")
    assert asset.status_code == 200
    assert asset.text == "console.log('app');"
    assert built_client.head("/assets/app.js").status_code == 200
    assert built_client.head("/accounts/3").status_code == 404


@pytest.mark.parametrize("path", ["/api", "/api/nope"])
def test_unknown_api_path_is_json_404(built_client, path):
    response = built_client.get(path)
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Not Found"}}
    assert response.headers["cache-control"] == "no-store"


def test_frontend_not_built_message(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "Frontend not built. Run: npm --prefix frontend run build"


def test_value_error_shape(app, client, caplog):
    def invalid():
        raise ValueError("account 123456789 is closed")

    app.add_api_route("/api/test/error", invalid)
    with caplog.at_level("WARNING", logger="duckets"):
        response = client.get("/api/test/error")
    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid", "message": "The request isn't valid."},
    }
    assert "Rejected input: ValueError" in caplog.messages
    assert "account 123456789 is closed" not in caplog.text


def test_value_error_from_duckets_is_masked(app, client):
    namespace = {"__name__": "duckets.test_probe"}
    exec(
        'def invalid():\n    raise ValueError("account 123456789 is closed")',
        namespace,
    )

    app.add_api_route("/api/test/duckets-error", namespace["invalid"])
    response = client.get("/api/test/duckets-error")

    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid", "message": "account …6789 is closed"},
    }


def test_validation_error_shape(app, client):
    def typed(limit: int):
        return limit

    app.add_api_route("/api/test/typed", typed)
    response = client.get("/api/test/typed", params={"limit": "bad"})
    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid", "message": "The request isn't valid."},
    }


@pytest.mark.parametrize(
    "value",
    ["NaN", "Infinity", "1e31", "1e-1000000000", "1e9999999999999999999"],
)
def test_number_error_names_field_not_value(app, client, value):
    class NumberInput(BaseModel):
        amount: DecimalText

    def number(body: NumberInput):
        return {"amount": str(body.amount)}

    app.add_api_route("/api/test/number", number, methods=["POST"])
    response = client.post(
        "/api/test/number",
        json={"amount": value},
        headers={"X-Duckets-Request": "1"},
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid_number",
            "message": "The request isn't valid.",
            "field": "amount",
        }
    }
    assert value not in response.text


@pytest.mark.parametrize("path", ["/api/health", "/assets/app.js"])
def test_security_headers_on_api_and_static(built_client, path):
    response = built_client.get(path)
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == (
        "default-src 'self'; img-src 'self' data:; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "same-origin"
    assert response.headers["strict-transport-security"] == "max-age=31536000"


def test_http_response_omits_hsts(client, app):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.headers["strict-transport-security"] == "max-age=31536000"

    test_client = TestClient(
        app,
        base_url="http://127.0.0.1:8423",
        client=LOOPBACK_CLIENT,
    )
    try:
        response = test_client.get("/api/health")
    finally:
        test_client.close()
    assert "strict-transport-security" not in response.headers


def test_no_cors_headers(built_client):
    def cors_response():
        return JSONResponse(
            {"ok": True},
            headers={"Access-Control-Allow-Origin": "*"},
        )

    built_client.app.add_api_route("/api/test/cors", cors_response)
    response = built_client.get("/api/test/cors")
    assert response.status_code == 200
    assert not {name for name in response.headers if name.lower().startswith("access-control-")}

    response = built_client.options("/api/test/cors")
    assert response.status_code == 405
    assert not {name for name in response.headers if name.lower().startswith("access-control-")}


def test_unexpected_error_has_fixed_body_and_security_headers(app, caplog):
    def fail():
        raise RuntimeError("Synthetic private response detail")

    app.add_api_route("/api/test/fail", fail)
    test_client = TestClient(
        app,
        base_url="https://localhost",
        client=LOOPBACK_CLIENT,
        raise_server_exceptions=False,
    )
    with caplog.at_level("ERROR", logger="duckets"):
        try:
            response = test_client.get("/api/test/fail")
        finally:
            test_client.close()
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert "Synthetic private response detail" not in response.text
    assert "Unexpected error: RuntimeError" in caplog.text
    assert "Synthetic private response detail" not in caplog.text


def test_http_exception_shape_and_headers(app, client):
    def refused():
        raise HTTPException(409, "Account 123456789 is closed.", headers={"Retry-After": "60"})

    app.add_api_route("/api/test/refused", refused)
    response = client.get("/api/test/refused")
    assert response.status_code == 409
    assert response.headers["retry-after"] == "60"
    assert response.json() == {
        "error": {"code": "http_409", "message": "Account …6789 is closed."},
    }


@pytest.mark.parametrize("path", ["/../pyproject.toml", "/%2e%2e/pyproject.toml", "/outside"])
def test_path_traversal_refused(built_client, web_dist, path):
    outside = web_dist.parent / "pyproject.toml"
    outside.write_text("outside the frontend", encoding="utf-8")
    (web_dist / "outside").symlink_to(outside)

    response = built_client.get(path)
    assert response.status_code in {200, 400, 404}
    assert "outside the frontend" not in response.text


def test_mask_numbers_moved():
    from duckets import cli
    from duckets.text import mask_numbers

    assert mask_numbers("Acct 123456789") == "Acct …6789"
    assert cli.mask_numbers is mask_numbers


def test_no_transaction_edit_or_undo_routes(api_app):
    paths = api_app.openapi()["paths"]
    household_prefix = "/api/households/{household_id}"
    retired_paths = sorted(
        path
        for path in paths
        if path.startswith((f"{household_prefix}/transactions", f"{household_prefix}/imports/{{"))
        or "import-exceptions" in path
        or "/ignored/" in path
        or path.endswith("/undo")
    )
    assert not retired_paths, "\n".join(retired_paths)

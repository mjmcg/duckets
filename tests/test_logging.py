import logging

import pytest
from fastapi.testclient import TestClient

from duckets.api.access import DirectoryUnavailable, needs
from duckets.app import _UvicornErrorFilter, create_app
from duckets.models.access import Need


def _close_app(app) -> None:
    app.state.households.close()
    app.state.directory.close()


def test_uvicorn_exception_log_names_class_without_details(settings, tmp_path, caplog):
    app = create_app(settings, web_dist=tmp_path / "dist")
    logger = logging.getLogger("uvicorn.error")
    try:
        with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
            try:
                raise RuntimeError("secret 1234")
            except RuntimeError:
                logger.exception("A request failed")
    finally:
        _close_app(app)

    (record,) = [record for record in caplog.records if record.name == "uvicorn.error"]
    assert record.getMessage() == "Unexpected error: RuntimeError"
    assert record.exc_info is None
    assert record.exc_text is None
    assert record.stack_info is None
    assert "secret 1234" not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize(
    "last_line",
    ["RuntimeError: secret 1234", "secret_value_Error: private detail"],
)
def test_uvicorn_traceback_message_uses_generic_message(settings, tmp_path, caplog, last_line):
    app = create_app(settings, web_dist=tmp_path / "dist")
    logger = logging.getLogger("uvicorn.error")
    try:
        with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
            logger.error(
                "Traceback (most recent call last):\n"
                '  File "server.py", line 1, in run\n'
                f"{last_line}"
            )
    finally:
        _close_app(app)

    (record,) = [record for record in caplog.records if record.name == "uvicorn.error"]
    assert record.getMessage() == "Unexpected error"
    assert record.args == ()
    assert last_line not in caplog.text
    assert "Traceback" not in caplog.text


def test_uvicorn_traceback_without_exception_class_uses_generic_message(settings, tmp_path, caplog):
    app = create_app(settings, web_dist=tmp_path / "dist")
    logger = logging.getLogger("uvicorn.error")
    try:
        with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
            logger.error("Traceback (most recent call last):\n  synthetic frame\nsecret: 1234")
    finally:
        _close_app(app)

    (record,) = [record for record in caplog.records if record.name == "uvicorn.error"]
    assert record.getMessage() == "Unexpected error"
    assert "secret" not in caplog.text


def test_uvicorn_ordinary_log_passes_through(settings, tmp_path, caplog):
    app = create_app(settings, web_dist=tmp_path / "dist")
    logger = logging.getLogger("uvicorn.error")
    try:
        with caplog.at_level(logging.INFO, logger="uvicorn.error"):
            logger.info("Listening on %s", "localhost")
    finally:
        _close_app(app)

    (record,) = [record for record in caplog.records if record.name == "uvicorn.error"]
    assert record.getMessage() == "Listening on localhost"
    assert record.msg == "Listening on %s"
    assert record.args == ("localhost",)


@pytest.mark.parametrize("exc_info", [False, True])
def test_uvicorn_non_exception_exc_info_passes_through(settings, tmp_path, caplog, exc_info):
    app = create_app(settings, web_dist=tmp_path / "dist")
    logger = logging.getLogger("uvicorn.error")
    try:
        with caplog.at_level(logging.INFO, logger="uvicorn.error"):
            logger.info("Listening on %s", "localhost", exc_info=exc_info)
    finally:
        _close_app(app)

    (record,) = [record for record in caplog.records if record.name == "uvicorn.error"]
    assert record.getMessage() == "Listening on localhost"
    assert record.msg == "Listening on %s"
    assert record.args == ("localhost",)
    assert not record.exc_info


def test_uvicorn_filter_does_not_raise_for_malformed_message_arguments():
    record = logging.LogRecord(
        "uvicorn.error",
        logging.ERROR,
        "server.py",
        1,
        "plain %s %s",
        (1,),
        None,
    )

    assert _UvicornErrorFilter().filter(record) is True


def test_create_app_attaches_one_uvicorn_error_filter(settings, tmp_path):
    logger = logging.getLogger("uvicorn.error")
    first = create_app(settings, web_dist=tmp_path / "first")
    _close_app(first)
    second = create_app(settings, web_dist=tmp_path / "second")
    try:
        app_filters = [item for item in logger.filters if type(item).__module__ == "duckets.app"]
        assert len(app_filters) == 1
        assert sum(item is app_filters[0] for item in logger.filters) == 1
    finally:
        _close_app(second)


def test_unhandled_exception_returns_fixed_500_body(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")

    @app.get("/api/test/fail", dependencies=[needs(Need.PUBLIC)])
    def fail() -> None:
        raise RuntimeError("secret 1234")

    try:
        client = TestClient(
            app,
            base_url="https://localhost",
            client=("127.0.0.1", 50000),
            raise_server_exceptions=False,
        )
        try:
            response = client.get("/api/test/fail")
        finally:
            client.close()
    finally:
        _close_app(app)

    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert "secret 1234" not in response.text


def test_directory_failure_logs_only_cause_class(settings, tmp_path, caplog):
    app = create_app(settings, web_dist=tmp_path / "dist")

    @app.get("/api/test/directory-failure", dependencies=[needs(Need.PUBLIC)])
    def fail() -> None:
        try:
            raise OSError("secret directory detail 1234")
        except OSError as error:
            raise DirectoryUnavailable() from error

    try:
        client = TestClient(
            app,
            base_url="https://localhost",
            client=("127.0.0.1", 50000),
            raise_server_exceptions=False,
        )
        with caplog.at_level(logging.WARNING, logger="duckets"):
            try:
                response = client.get("/api/test/directory-failure")
            finally:
                client.close()
    finally:
        _close_app(app)

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "busy_try_again"
    assert "Directory unavailable: OSError" in caplog.messages
    assert "secret directory detail 1234" not in caplog.text

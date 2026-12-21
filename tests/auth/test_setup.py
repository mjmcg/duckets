import threading
import time
from concurrent.futures import ThreadPoolExecutor


def test_setup_code_rotates_after_five_wrong_tries(monkeypatch, capsys):
    from duckets.auth import setup

    choices = iter("A" * 12 + "B" * 12)
    monkeypatch.setattr(setup.secrets, "choice", lambda _alphabet: next(choices))
    code = setup.SetupCode()

    for _attempt in range(5):
        assert code.check("not-the-code") is False
    assert code.code == "BBBBBBBBBBBB"
    assert capsys.readouterr().err == ("Duckets setup code: BBBB-BBBB-BBBB (first sign-up only)\n")


def test_setup_code_counts_non_ascii_as_a_wrong_try():
    from duckets.auth.setup import SetupCode

    code = SetupCode()
    assert code.check("é" * 12) is False


def test_setup_code_does_not_fold_non_ascii_into_the_alphabet(monkeypatch):
    from duckets.auth import setup

    choices = iter("S" * 12)
    monkeypatch.setattr(setup.secrets, "choice", lambda _alphabet: next(choices))
    code = setup.SetupCode()

    assert code.check("ſ" * 12) is False


def test_setup_code_accepts_lowercase_spaces_and_dashes(monkeypatch):
    from duckets.auth import setup

    choices = iter("A1B2C3D4E5F6")
    monkeypatch.setattr(setup.secrets, "choice", lambda _alphabet: next(choices))
    code = setup.SetupCode()

    assert code.check("\t\n a1b2 - c3d4 - e5f6 \r\n") is True


def test_setup_code_serializes_wrong_attempts(monkeypatch, capsys):
    from duckets.auth import setup

    codes = iter(("A" * 12, "B" * 12))
    monkeypatch.setattr(setup.SetupCode, "_new_code", staticmethod(lambda: next(codes)))
    code = setup.SetupCode()
    active = 0
    most_active = 0
    active_lock = threading.Lock()
    original_compare = setup.secrets.compare_digest

    def observe_compare(*args):
        nonlocal active, most_active
        with active_lock:
            active += 1
            most_active = max(most_active, active)
        time.sleep(0.02)
        with active_lock:
            active -= 1
        return original_compare(*args)

    monkeypatch.setattr(setup.secrets, "compare_digest", observe_compare)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(code.check, "XXXXXXXXXXXX") for _number in range(8)]
        assert all(future.result(timeout=5) is False for future in futures)

    assert most_active == 1
    assert code.code == "B" * 12
    assert code._wrong_tries == 3
    assert capsys.readouterr().err == ("Duckets setup code: BBBB-BBBB-BBBB (first sign-up only)\n")


def test_setup_passkey_options_check_users_off_the_event_loop(
    settings,
    tmp_path,
    monkeypatch,
):
    import asyncio

    from fastapi.testclient import TestClient

    from duckets.app import create_app

    app = create_app(settings, web_dist=tmp_path / "dist")
    original_has_users = app.state.directory.has_users
    on_event_loop = []

    def observe_has_users():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_event_loop.append(False)
        else:
            on_event_loop.append(True)
        return original_has_users()

    monkeypatch.setattr(app.state.directory, "has_users", observe_has_users)
    client = TestClient(
        app,
        base_url="https://localhost",
        headers={"X-Duckets-Request": "1"},
        client=("127.0.0.1", 50000),
    )
    with client:
        response = client.post(
            "/api/auth/setup/passkey-options",
            json={"code": app.state.setup_code.code},
        )

    assert response.status_code == 200
    assert on_event_loop == [False]

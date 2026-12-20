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

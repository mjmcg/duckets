from duckets.cli import main


def test_serve_refuses_network_bind(capsys):
    assert main(["serve", "--host", "0.0.0.0"]) == 2
    assert "needs a password" in capsys.readouterr().err

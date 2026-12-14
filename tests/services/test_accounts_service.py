import pytest

from duckets.models.portfolio import Security
from duckets.services.accounts import list_securities, update_security


@pytest.fixture
def security(session):
    row = Security(
        id=1,
        symbol="abc",
        name="Example Company Common Stock",
        security_type="stock",
        source="manual",
    )
    session.add(row)
    session.commit()
    return row


def test_update_security_no_changes(session, security):
    [before] = list_securities(session)

    result = update_security(session, security.id, {})

    assert result == before
    assert result.name == "Example Company Common Stock"
    assert result.name_set_by_user is False
    assert security.name == before.name
    assert security.name_set_by_user is False


@pytest.mark.parametrize("changes", [{"symbol": "X"}, {"name": "Ok", "symbol": "X"}])
def test_update_security_unknown_field(session, security, changes):
    with pytest.raises(ValueError, match=r"^Unknown security field\.$"):
        update_security(session, security.id, changes)

    assert security.name == "Example Company Common Stock"
    assert security.name_set_by_user is False
    assert security.symbol == "abc"


@pytest.mark.usefixtures("security")
@pytest.mark.parametrize("security_id", [404, True, 2**63])
def test_update_security_not_found(session, security_id):
    with pytest.raises(LookupError, match=r"^Security not found\.$"):
        update_security(session, security_id, {})


def test_update_security_does_not_commit(session, security):
    security_id = security.id

    result = update_security(session, security_id, {"name": "Example Stock"})
    assert result.name == "Example Stock"
    session.rollback()

    assert session.get_one(Security, security_id).name == "Example Company Common Stock"

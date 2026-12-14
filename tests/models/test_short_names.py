from duckets.models import Account, Security


def test_imported_name_defaults_to_name(session):
    account = Account(
        name="Example Brokerage",
        account_type="BROKERAGE",
        tracking_mode="holdings",
        source="manual",
    )
    security = Security(name="Example Fund", security_type="collective_fund", source="manual")
    session.add_all((account, security))
    session.flush()

    assert (account.imported_name, account.name_set_by_user) == ("Example Brokerage", False)
    assert (security.imported_name, security.name_set_by_user) == ("Example Fund", False)

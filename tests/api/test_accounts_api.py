import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, select, text

from duckets.account_kinds import KINDS
from duckets.dev.demo import DEMO_TODAY
from duckets.models.household import (
    Account,
    AccountOwner,
    AccountSource,
    Bucket,
    Household,
    Institution,
    Person,
)
from duckets.models.portfolio import Activity, HoldingSnapshot, Lot, Security
from duckets.models.results import EngineRun
from duckets.services import accounts
from duckets.services.standing import where_you_stand

BUCKETS = ["taxable", "tax_deferred", "tax_free", "employer", "real_estate"]
HOUSEHOLD_PATH = "/settings/household"
ONE_OWNER = "This kind of account can have only one owner."
ADULT_529 = "A 529 belongs to an adult."
PICK_OWNER = "Pick an owner first."
PICK_KIND = "Pick the kind of account first."
WRONG_PART = "This kind of account can't have that tax type."


def _owner_pairs(account):
    return sorted((owner.person_id, owner.share) for owner in account.owners)


def _store(db, account_id, kind, plan_type=None, *, owners=(), part=None, confirmed=True):
    """Put an account in this state behind the API's back, as an older version could have."""
    db.expire_all()
    account = db.get_one(Account, account_id)
    account.kind, account.plan_type, account.beneficiary_id = kind, plan_type, None
    account.mapping_confirmed = confirmed
    db.execute(delete(AccountOwner).where(AccountOwner.account_id == account_id))
    db.expire(account, ["owners"])
    for person_id in owners:
        db.add(
            AccountOwner(account_id=account_id, person_id=person_id, share=Decimal(1) / len(owners))
        )
    if part is None and kind is not None:
        part = KINDS[kind].parts[plan_type][0]
    if part is not None:
        bucket_key, source_kind = part
        db.execute(delete(AccountSource).where(AccountSource.account_id == account_id))
        db.expire(account, ["sources"])
        bucket_id = db.scalars(select(Bucket.id).where(Bucket.key == bucket_key)).one()
        db.add(
            AccountSource(
                account_id=account_id, bucket_id=bucket_id, kind=source_kind, source="quicken"
            )
        )
    db.commit()


def _saved(db, account_id):
    """What the database holds for an account, read again."""
    db.expire_all()
    account = db.get_one(Account, account_id)
    saved = {
        "name": account.name,
        "notes": account.notes,
        "type": (account.kind, account.plan_type),
        "beneficiary": account.beneficiary_id,
        "confirmed": account.mapping_confirmed,
        "owners": _owner_pairs(account),
        "parts": sorted(
            (row.id, row.bucket.key, row.kind, row.balance, row.source) for row in account.sources
        ),
    }
    db.rollback()
    return saved


def _parts(saved):
    return [(bucket_key, kind) for _, bucket_key, kind, _, _ in saved["parts"]]


def _child(db, name="Kit"):
    person = Person(household_id=1, name=name, birth_date=date(2015, 1, 2), is_dependent=True)
    db.add(person)
    db.commit()
    person_id = person.id
    db.rollback()
    return person_id


def _owners(*person_ids):
    share = str(Decimal(1) / len(person_ids))
    return [{"person_id": person_id, "share": share} for person_id in person_ids]


def _listed(client, hh, account_id):
    rows = client.get(f"{hh}/accounts").json()["accounts"]
    return next(row for row in rows if row["id"] == account_id)


def _send(client, hh, account_id, fields):
    """The PATCH, as a page that has just read the account sends it."""
    version = _listed(client, hh, account_id)["version"]
    return client.patch(f"{hh}/accounts/{account_id}", json={"version": version} | fields)


def _patch(client, hh, account_id, **fields):
    response = _send(client, hh, account_id, fields)
    assert response.status_code == 200, response.text
    return response.json()


def _refuse(client, db, hh, account_id, message, **fields):
    """The PATCH is refused with this message and saves nothing."""
    before = _saved(db, account_id)
    response = _send(client, hh, account_id, {"notes": "Not saved"} | fields)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "invalid"
    if message is not None:
        assert error["message"] == message
    assert _saved(db, account_id) == before


def test_accounts_list_masks_numbers(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.checking)
    account.name = "Checking 123456789"
    bank = Institution(name="Bank 987654321", source="manual")
    api_db.add(bank)
    api_db.flush()
    account.institution_id = bank.id
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    row = next(row for row in response.json()["accounts"] if row["id"] == account.id)
    assert row["name"] == "Checking …6789"
    assert row["institution"] == "Bank …4321"
    assert "123456789" not in response.text
    assert "987654321" not in response.text


def test_accounts_list_shape(api_client, api_db, demo_ids, hh):
    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    rows = response.json()["accounts"]
    ids = [row["id"] for row in rows]
    assert ids == sorted(ids)
    row = next(row for row in rows if row["id"] == demo_ids.joint_brokerage)
    account = api_db.get(Account, demo_ids.joint_brokerage)
    assert Decimal(row.pop("value")) == Decimal("30000")
    assert isinstance(row.pop("version"), str)
    assert row == {
        "id": account.id,
        "name": "Joint brokerage",
        "account_type": "BROKERAGENORMAL",
        "kind": "brokerage",
        "plan_type": None,
        "beneficiary_id": None,
        "one_owner": False,
        "to_check": False,
        "holds_investments": True,
        "institution": None,
        "tracking_mode": "holdings",
        "opening_mode": "full_history",
        "is_included": True,
        "is_closed": False,
        "mapping_confirmed": True,
        "employer_id": None,
        "owners": [
            {"person_id": demo_ids.alex, "share": "0.5"},
            {"person_id": demo_ids.sam, "share": "0.5"},
        ],
        "sources": [
            {
                "id": account.sources[0].id,
                "kind": "whole",
                "bucket_key": "taxable",
                "balance": None,
            }
        ],
        "access_rule": None,
        "imported_name": "Joint brokerage",
        "name_set_by_user": False,
        "source_label": "Snapshot",
    }


def test_patch_owners_must_total_one(api_client, api_db, demo_ids, hh):
    response = _send(
        api_client,
        hh,
        demo_ids.joint_brokerage,
        {
            "is_included": False,
            "owners": [
                {"person_id": demo_ids.alex, "share": "0.5"},
                {"person_id": demo_ids.sam, "share": "0.4"},
            ],
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    account = api_db.get(Account, demo_ids.joint_brokerage)
    assert account.is_included is True
    assert _owner_pairs(account) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


def test_refused_patch_leaves_session_clean(api_db, demo_ids):
    changes = {"is_included": False, "owners": [(demo_ids.alex, Decimal("0.5"))]}

    with pytest.raises(ValueError, match=r"total 0\.5, not 1"):
        accounts.update_account(api_db, demo_ids.joint_brokerage, changes, DEMO_TODAY)

    api_db.commit()
    api_db.expire_all()
    account = api_db.get_one(Account, demo_ids.joint_brokerage)
    assert account.is_included is True
    assert _owner_pairs(account) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


def test_patch_owners_replaced(api_client, api_db, demo_ids, hh):
    fields = {"owners": [{"person_id": demo_ids.alex, "share": "1"}]}
    response = _send(api_client, hh, demo_ids.joint_brokerage, fields)
    assert response.status_code == 200
    assert response.json()["owners"] == [{"person_id": demo_ids.alex, "share": "1"}]
    api_db.expire_all()
    assert _owner_pairs(api_db.get(Account, demo_ids.joint_brokerage)) == [
        (demo_ids.alex, Decimal(1))
    ]


def test_patch_share_as_number_refused(api_client, api_db, demo_ids, hh):
    response = _send(
        api_client,
        hh,
        demo_ids.joint_brokerage,
        {
            "owners": [
                {"person_id": demo_ids.alex, "share": 0.5},
                {"person_id": demo_ids.sam, "share": "0.5"},
            ]
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    assert _owner_pairs(api_db.get(Account, demo_ids.joint_brokerage)) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


@pytest.mark.parametrize("shares", [("1.5", "-0.5"), ("1", "0")])
def test_patch_refuses_non_ownership_shares(api_client, api_db, demo_ids, shares, hh):
    response = _send(
        api_client,
        hh,
        demo_ids.joint_brokerage,
        {
            "owners": [
                {"person_id": demo_ids.alex, "share": shares[0]},
                {"person_id": demo_ids.sam, "share": shares[1]},
            ]
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    assert _owner_pairs(api_db.get(Account, demo_ids.joint_brokerage)) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


def test_patch_refuses_bucket_key(api_client, api_db, demo_ids, hh):
    # The kind decides the bucket.
    _refuse(api_client, api_db, hh, demo_ids.checking, None, bucket_key="tax_free")
    with pytest.raises(ValueError, match=r"^Unknown account field\.$"):
        accounts.update_account(api_db, demo_ids.checking, {"bucket_key": "tax_free"}, DEMO_TODAY)


def test_check_off_in_one_request(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    _store(api_db, account_id, "bank", confirmed=False)
    row = _patch(
        api_client, hh, account_id, owners=_owners(demo_ids.alex, demo_ids.sam), confirmed=True
    )
    assert (row["mapping_confirmed"], row["to_check"], row["one_owner"]) == (True, False, False)
    saved = _saved(api_db, account_id)
    assert saved["confirmed"] is True
    assert saved["owners"] == [(demo_ids.alex, Decimal("0.5")), (demo_ids.sam, Decimal("0.5"))]

    # Everything at once, for an account nobody knew anything about.
    child = _child(api_db)
    _store(api_db, account_id, None, part=("real_estate", "whole"), confirmed=False)
    row = _patch(
        api_client,
        hh,
        account_id,
        confirmed=True,
        beneficiary_id=child,
        owners=_owners(demo_ids.sam),
        kind="education_529",
        name="College",
    )
    assert (row["kind"], row["plan_type"], row["beneficiary_id"]) == ("education_529", None, child)
    assert (row["mapping_confirmed"], row["to_check"], row["one_owner"]) == (True, False, True)
    saved = _saved(api_db, account_id)
    assert (saved["name"], saved["type"]) == ("College", ("education_529", None))
    assert (saved["beneficiary"], saved["confirmed"]) == (child, True)
    assert saved["owners"] == [(demo_ids.sam, Decimal(1))]
    assert _parts(saved) == [("tax_free", "whole")]


@pytest.mark.parametrize(
    ("kind", "plan_type", "part"),
    [
        (kind, plan_type, parts[0])
        for kind, rule in KINDS.items()
        for plan_type, parts in rule.parts.items()
    ],
)
def test_kind_sets_tax_part(api_client, api_db, demo_ids, kind, plan_type, part, hh):
    account_id = demo_ids.checking
    _store(api_db, account_id, None, owners=[demo_ids.alex], part=("employer", "whole"))
    row = _patch(api_client, hh, account_id, kind=kind, plan_type=plan_type)
    assert (row["kind"], row["plan_type"]) == (kind, plan_type)
    assert [(s["bucket_key"], s["kind"], s["balance"]) for s in row["sources"]] == [(*part, None)]
    saved = _saved(api_db, account_id)
    assert saved["type"] == (kind, plan_type)
    # The account's only part is changed where it is, so it still says where it came from.
    assert [part[1:] for part in saved["parts"]] == [(*part, None, "quicken")]
    # Its one owner and its confirmation stay.
    assert (saved["owners"], saved["confirmed"]) == ([(demo_ids.alex, Decimal(1))], True)


def test_account_without_a_part_gets_one_with_its_kind(api_client, api_db, demo_ids, hh):
    _store(api_db, demo_ids.checking, None, owners=[demo_ids.alex])
    api_db.execute(delete(AccountSource).where(AccountSource.account_id == demo_ids.checking))
    api_db.commit()
    _patch(api_client, hh, demo_ids.checking, kind="bank")
    assert _parts(_saved(api_db, demo_ids.checking)) == [("taxable", "whole")]


def test_plan_type_must_fit_kind(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    message = "That plan type doesn't fit this kind of account."
    _store(api_db, account_id, None, owners=[demo_ids.alex], part=("taxable", "whole"))
    _refuse(api_client, api_db, hh, account_id, message, plan_type="401k")
    _store(api_db, account_id, "bank", owners=[demo_ids.alex])
    for fields in (
        {"plan_type": "401k"},
        {"kind": "hsa", "plan_type": "health_care"},
        {"kind": "fsa", "plan_type": "roth_ira"},
        {"kind": "retirement", "plan_type": "made_up"},
    ):
        _refuse(api_client, api_db, hh, account_id, message, **fields)
    for kind in ("made_up", None):
        _refuse(api_client, api_db, hh, account_id, "Unknown kind of account.", kind=kind)
    _patch(api_client, hh, account_id, kind="fsa", plan_type="health_care")
    # A new kind without a plan type has none, and null clears one.
    assert _patch(api_client, hh, account_id, kind="retirement")["plan_type"] is None
    assert _patch(api_client, hh, account_id, plan_type="sep")["plan_type"] == "sep"
    assert _patch(api_client, hh, account_id, plan_type=None)["plan_type"] is None
    assert _saved(api_db, account_id)["type"] == ("retirement", None)


def test_split_kept_when_allowed(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.alex_401k
    _store(api_db, account_id, None)
    _patch(api_client, hh, account_id, kind="retirement", plan_type="401k")
    before = _saved(api_db, account_id)["parts"]
    assert [part[1:4] for part in before] == [
        ("tax_deferred", "pre_tax", Decimal("70000")),
        ("tax_free", "roth", Decimal("30000")),
    ]
    _patch(api_client, hh, account_id, plan_type="403b")
    assert _saved(api_db, account_id)["parts"] == before
    _patch(api_client, hh, account_id, plan_type="roth_ira")
    assert [part[1:] for part in _saved(api_db, account_id)["parts"]] == [
        ("tax_free", "roth", None, "manual")
    ]


@pytest.mark.parametrize("kind", [kind for kind, rule in KINDS.items() if rule.one_owner])
def test_joint_owner_refused(api_client, api_db, demo_ids, kind, hh):
    account_id = demo_ids.checking
    joint = _owners(demo_ids.alex, demo_ids.sam)
    _store(api_db, account_id, kind, owners=[demo_ids.alex])
    _refuse(api_client, api_db, hh, account_id, ONE_OWNER, owners=joint)
    _refuse(api_client, api_db, hh, account_id, ONE_OWNER, owners=joint, confirmed=True)
    # The same when the request that sends them also makes it this kind.
    _store(api_db, account_id, "bank", owners=[demo_ids.alex])
    _refuse(api_client, api_db, hh, account_id, ONE_OWNER, owners=joint, kind=kind)
    # Making it a kind that allows two is fine.
    _store(api_db, account_id, kind, owners=[demo_ids.alex])
    _patch(api_client, hh, account_id, owners=joint, kind="bank")
    assert len(_saved(api_db, account_id)["owners"]) == 2


@pytest.mark.parametrize(
    ("before", "fields"),
    [
        (("bank", None), {"kind": "hsa"}),
        (("retirement", "traditional_ira"), {"plan_type": "roth_ira"}),
    ],
)
def test_type_change_clears_joint_owners(api_client, api_db, demo_ids, before, fields, hh):
    account_id = demo_ids.checking
    _store(api_db, account_id, *before, owners=[demo_ids.alex, demo_ids.sam])
    row = _patch(api_client, hh, account_id, **fields)
    assert (row["owners"], row["mapping_confirmed"], row["to_check"]) == ([], False, True)
    api_db.expire_all()
    query = select(AccountOwner.person_id).where(AccountOwner.account_id == account_id)
    assert api_db.scalars(query).all() == []
    assert api_db.get_one(Account, account_id).mapping_confirmed is False


def test_tax_part(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.alex_401k
    # With no kind, no tax type fits yet.
    _store(api_db, account_id, None)
    _refuse(api_client, api_db, hh, account_id, PICK_KIND, tax_part="roth")
    _patch(api_client, hh, account_id, tax_part="roth", kind="retirement", plan_type="401k")
    roth = _saved(api_db, account_id)["parts"]
    assert [part[1:] for part in roth] == [("tax_free", "roth", None, "manual")]
    _patch(api_client, hh, account_id, tax_part="roth")
    assert _saved(api_db, account_id)["parts"] == roth
    _patch(api_client, hh, account_id, tax_part="after_tax")
    assert _parts(_saved(api_db, account_id)) == [("tax_deferred", "after_tax")]
    for tax_part in ("whole", "made_up", None):
        _refuse(api_client, api_db, hh, account_id, WRONG_PART, tax_part=tax_part)
    _refuse(
        api_client,
        api_db,
        hh,
        account_id,
        WRONG_PART,
        plan_type="traditional_ira",
        tax_part="roth",
    )
    _patch(api_client, hh, account_id, kind="brokerage", tax_part="whole")
    assert _parts(_saved(api_db, account_id)) == [("taxable", "whole")]


@pytest.mark.parametrize(
    ("fields", "part"),
    [
        ({"tax_part": "roth"}, ("tax_free", "roth")),
        ({"kind": "brokerage"}, ("taxable", "whole")),
        ({"plan_type": "roth_ira"}, ("tax_free", "roth")),
    ],
)
def test_only_part_keeps_its_details(api_client, api_db, demo_ids, hh, fields, part):
    details = {
        "balance": Decimal("70000"),
        "source": "quicken",
        "source_ref": "example",
        "source_note": "From the plan's statement",
        "as_of": date(2026, 1, 2),
        "last_checked": date(2026, 2, 1),
    }

    def stored(account_id):
        api_db.expire_all()
        rows = [
            (row.id, (row.bucket.key, row.kind), {name: getattr(row, name) for name in details})
            for row in api_db.get_one(Account, account_id).sources
        ]
        api_db.rollback()
        return rows

    account_id = demo_ids.checking
    _store(api_db, account_id, "retirement", "401k", owners=[demo_ids.alex])
    (only,) = api_db.get_one(Account, account_id).sources
    for name, value in details.items():
        setattr(only, name, value)
    api_db.commit()
    ((part_id, before, _),) = stored(account_id)
    assert before == ("tax_deferred", "pre_tax")

    _patch(api_client, hh, account_id, **fields)
    assert stored(account_id) == [(part_id, part, details)]

    # A split has no one part to keep, so it becomes one new part without its details.
    assert len(stored(demo_ids.alex_401k)) == 2
    _patch(api_client, hh, demo_ids.alex_401k, **fields)
    ((_, new_part, new_details),) = stored(demo_ids.alex_401k)
    assert (new_part, new_details) == (part, dict.fromkeys(details) | {"source": "manual"})


def test_same_type_sent_again_changes_nothing(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.alex_401k
    _patch(api_client, hh, account_id, kind="retirement", plan_type="401k")
    before = _saved(api_db, account_id)
    for fields in (
        {"kind": "retirement", "plan_type": "401k"},
        {"kind": "retirement"},
        {"plan_type": "401k"},
    ):
        _patch(api_client, hh, account_id, **fields)
        assert _saved(api_db, account_id) == before
    # Not even what the type wouldn't allow today.
    joint = [demo_ids.alex, demo_ids.sam]
    _store(
        api_db,
        demo_ids.checking,
        "retirement",
        "roth_ira",
        owners=joint,
        part=("taxable", "whole"),
    )
    before = _saved(api_db, demo_ids.checking)
    _patch(api_client, hh, demo_ids.checking, kind="retirement", plan_type="roth_ira")
    assert _saved(api_db, demo_ids.checking) == before


def test_confirm_refused(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    joint = [demo_ids.alex, demo_ids.sam]

    def refuse(message, **fields):
        _refuse(api_client, api_db, hh, account_id, message, confirmed=True, **fields)

    _store(api_db, account_id, "bank", confirmed=False)
    refuse(PICK_OWNER)
    _store(api_db, account_id, "bank", owners=joint, confirmed=False)
    refuse(PICK_OWNER, owners=[])
    # This request's kind change clears the owners.
    refuse(PICK_OWNER, kind="hsa")
    _store(api_db, account_id, None, owners=joint, part=("taxable", "whole"), confirmed=False)
    refuse(PICK_KIND)
    _store(api_db, account_id, "retirement", "traditional_ira", owners=joint, confirmed=False)
    refuse(ONE_OWNER)
    _store(api_db, account_id, "education_529", owners=[_child(api_db)], confirmed=False)
    refuse(ADULT_529)
    _store(api_db, account_id, "bank", owners=joint)
    for value in (False, None, "true", 1):
        _refuse(api_client, api_db, hh, account_id, None, confirmed=value)
    # The only route that could confirm an account nobody owns is gone.
    response = api_client.post(f"{hh}/accounts/confirm", json={"account_ids": [account_id]})
    assert response.status_code in (404, 405)


def test_dependent_cannot_own_529(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    child = _child(api_db)
    _store(api_db, account_id, "education_529", owners=[demo_ids.alex])
    _refuse(api_client, api_db, hh, account_id, ADULT_529, owners=_owners(child))
    # A dependent may share or own other kinds; becoming a 529 clears them.
    for owners in ([child], [demo_ids.alex, child]):
        _store(api_db, account_id, "bank", owners=[demo_ids.alex])
        _patch(api_client, hh, account_id, owners=_owners(*owners))
        _refuse(
            api_client,
            api_db,
            hh,
            account_id,
            None,
            owners=_owners(*owners),
            kind="education_529",
        )
        row = _patch(api_client, hh, account_id, kind="education_529")
        assert (row["owners"], row["mapping_confirmed"]) == ([], False)
        saved = _saved(api_db, account_id)
        assert (saved["owners"], saved["confirmed"]) == ([], False)


def test_beneficiary_rules(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    child, other = _child(api_db), _child(api_db, "Lee")
    not_dependent = "A 529's beneficiary must be a dependent."
    not_529 = "Only a 529 has a beneficiary."

    def refuse(message, **fields):
        _refuse(api_client, api_db, hh, account_id, message, **fields)

    _store(api_db, account_id, "education_529", owners=[demo_ids.alex])
    for value in (demo_ids.sam, 404):
        refuse(not_dependent, beneficiary_id=value)
    refuse(None, beneficiary_id=True)
    assert _patch(api_client, hh, account_id, beneficiary_id=child)["beneficiary_id"] == child
    # Leaving it out keeps it.
    assert _patch(api_client, hh, account_id, notes="x")["beneficiary_id"] == child

    # Someone who has become an adult can be sent again, but not chosen anew.
    api_db.get_one(Person, child).is_dependent = False
    api_db.commit()
    _patch(api_client, hh, account_id, beneficiary_id=child)
    assert _saved(api_db, account_id)["beneficiary"] == child
    _patch(api_client, hh, account_id, beneficiary_id=other)
    refuse(not_dependent, beneficiary_id=child)
    _patch(api_client, hh, account_id, beneficiary_id=None)
    assert _saved(api_db, account_id)["beneficiary"] is None

    # It goes when the account stops being a 529, and no other kind can have one.
    _patch(api_client, hh, account_id, beneficiary_id=other)
    refuse(not_529, kind="bank", beneficiary_id=other)
    assert _patch(api_client, hh, account_id, kind="bank")["beneficiary_id"] is None
    assert _saved(api_db, account_id)["beneficiary"] is None
    refuse(not_529, beneficiary_id=other)
    _patch(api_client, hh, account_id, beneficiary_id=None)
    _store(api_db, account_id, None, owners=[demo_ids.alex], part=("taxable", "whole"))
    refuse(not_529, beneficiary_id=other)


def _add_investment(db, account_id, record):
    security_id = db.scalars(select(Security.id).order_by(Security.id)).first()
    ids = {"account_id": account_id, "security_id": security_id}
    ten = Decimal("10")
    db.add(
        {
            "lot": lambda: Lot(
                origin="quicken",
                acquired=DEMO_TODAY,
                quantity=ten,
                cost_basis=ten,
                open_quantity=ten,
                source="manual",
                **ids,
            ),
            "holding": lambda: HoldingSnapshot(
                date=DEMO_TODAY, origin="snapshot", quantity=ten, **ids
            ),
            "activity": lambda: Activity(
                date=DEMO_TODAY, activity_type="buy", quantity=ten, source="manual", **ids
            ),
        }[record]()
    )
    db.commit()


@pytest.mark.parametrize("record", ["lot", "holding", "activity", None])
@pytest.mark.parametrize("kind", ["bank", "brokerage", None])
def test_holds_investments(api_client, api_db, demo_ids, record, kind, hh):
    account_id = demo_ids.checking
    _store(api_db, account_id, kind, owners=[demo_ids.alex], part=("taxable", "whole"))
    if record is not None:
        _add_investment(api_db, account_id, record)
    holds = record is not None
    assert _listed(api_client, hh, account_id)["holds_investments"] is holds
    # The answer to a change says so too, whatever the kind allows and though it's closed.
    assert _patch(api_client, hh, account_id, notes="x")["holds_investments"] is holds
    api_db.get_one(Account, account_id).is_closed = True
    api_db.commit()
    assert _patch(api_client, hh, account_id, notes="y")["holds_investments"] is holds


@pytest.mark.parametrize("record", ["lot", "holding", "activity"])
def test_securities_block_kind(api_client, api_db, demo_ids, record, hh):
    account_id = demo_ids.checking
    message = "This account holds investments, so it can't be that kind."
    _store(api_db, account_id, "brokerage", owners=[demo_ids.alex])
    _add_investment(api_db, account_id, record)
    for kind, rule in KINDS.items():
        if not rule.securities:
            _refuse(api_client, api_db, hh, account_id, message, kind=kind)
    _patch(api_client, hh, account_id, kind="hsa")
    # An account that's already such a kind can still be saved with it, but not confirmed.
    for kind, rule in KINDS.items():
        if not rule.securities:
            _store(api_db, account_id, kind, owners=[demo_ids.alex])
            row = _patch(api_client, hh, account_id, kind=kind, notes=kind)
            assert row["to_check"] is _listed(api_client, hh, account_id)["to_check"] is True
            assert _saved(api_db, account_id)["notes"] == kind
            _refuse(api_client, api_db, hh, account_id, message, confirmed=True)
            _refuse(api_client, api_db, hh, account_id, message, confirmed=True, kind=kind)
    # With a new kind in the same request, the new one counts.
    row = _patch(api_client, hh, account_id, confirmed=True, kind="brokerage")
    assert row["to_check"] is _listed(api_client, hh, account_id)["to_check"] is False
    _refuse(api_client, api_db, hh, account_id, message, confirmed=True, kind="bank")


@contextmanager
def _looks_for_securities(db):
    """The queries that look for an account's investments, as they happen."""
    queries = []

    def note(_connection, _cursor, statement, *_args):
        if "FROM activity" in statement:
            queries.append(statement)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", note)
    try:
        yield queries
    finally:
        event.remove(bind, "before_cursor_execute", note)


def test_list_looks_for_securities_once(api_db, demo_ids):
    with _looks_for_securities(api_db) as queries:
        assert len(accounts.list_accounts(api_db, DEMO_TODAY)) == 7
    assert len(queries) == 1


@pytest.mark.parametrize(
    ("kind", "closed"), [("brokerage", False), ("bank", True), (None, False), ("bank", False)]
)
def test_change_looks_for_one_accounts_securities_once(api_db, demo_ids, kind, closed):
    account_id = demo_ids.joint_brokerage
    _store(api_db, account_id, kind, owners=[demo_ids.alex], part=("taxable", "whole"))
    api_db.get_one(Account, account_id).is_closed = closed
    api_db.commit()

    with _looks_for_securities(api_db) as queries:
        row = accounts.update_account(api_db, account_id, {"notes": "x"}, DEMO_TODAY)

    [query] = queries
    assert "activity.account_id = ?" in query
    listed = accounts.list_accounts(api_db, DEMO_TODAY)
    assert row == next(other for other in listed if other.id == account_id)
    assert row.to_check is (not closed and kind != "brokerage")


def test_part_that_does_not_fit_is_to_check(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    whole, roth = ("taxable", "whole"), ("tax_free", "roth")

    def to_check(row):
        assert row["to_check"] is _listed(api_client, hh, row["id"])["to_check"]
        return row["to_check"]

    # A tax type the kind doesn't allow, or the right one in the wrong tax group.
    for part in (roth, ("real_estate", "whole")):
        _store(api_db, account_id, "bank", owners=[demo_ids.alex], part=part)
        assert _saved(api_db, account_id)["confirmed"] is True
        assert to_check(_patch(api_client, hh, account_id, notes="x")) is True
        _refuse(api_client, api_db, hh, account_id, WRONG_PART, confirmed=True)
        # The right tax type in the same request puts it right.
        assert to_check(_patch(api_client, hh, account_id, confirmed=True, tax_part="whole")) is (
            False
        )
        assert _parts(_saved(api_db, account_id)) == [whole]

    # So does a kind that allows the part it has.
    _store(api_db, account_id, "bank", owners=[demo_ids.alex], part=roth)
    row = _patch(
        api_client, hh, account_id, confirmed=True, kind="retirement", plan_type="roth_ira"
    )
    assert to_check(row) is False
    assert _parts(_saved(api_db, account_id)) == [roth]

    # A split is judged part by part, and nothing is dropped to make it fit.
    split = demo_ids.alex_401k
    assert to_check(_patch(api_client, hh, split, notes="x")) is False
    api_db.get_one(Account, split).plan_type = "traditional_ira"
    api_db.commit()
    assert to_check(_patch(api_client, hh, split, notes="x")) is True
    _refuse(api_client, api_db, hh, split, WRONG_PART, confirmed=True)
    assert to_check(_patch(api_client, hh, split, confirmed=True, plan_type="401k")) is False
    assert [part[1:4] for part in _saved(api_db, split)["parts"]] == [
        ("tax_deferred", "pre_tax", Decimal("70000")),
        ("tax_free", "roth", Decimal("30000")),
    ]


@pytest.mark.parametrize(
    ("kind", "plan_type", "part"),
    [("bank", None, ("taxable", "whole")), ("retirement", "roth_ira", ("tax_free", "roth"))],
)
def test_confirming_adds_a_missing_part(api_client, api_db, demo_ids, kind, plan_type, part, hh):
    account_id = demo_ids.checking

    def without_part(kind, plan_type=None, owners=(demo_ids.alex,)):
        _store(api_db, account_id, kind, plan_type, owners=owners)
        api_db.execute(delete(AccountSource).where(AccountSource.account_id == account_id))
        api_db.commit()

    def net_worth():
        api_db.expire_all()
        standing = where_you_stand(api_db, DEMO_TODAY)
        api_db.rollback()
        return standing.net_worth, [note.code for note in standing.notes]

    # A refused confirmation adds nothing.
    without_part(kind, plan_type, owners=())
    _refuse(api_client, api_db, hh, account_id, PICK_OWNER, confirmed=True)
    without_part(None)
    _refuse(api_client, api_db, hh, account_id, PICK_KIND, confirmed=True)

    without_part(kind, plan_type)
    row = _patch(api_client, hh, account_id, notes="x")
    assert row["to_check"] is _listed(api_client, hh, account_id)["to_check"] is True
    assert row["sources"] == []
    assert net_worth() == (Decimal("429000"), ["NO_BUCKET"])
    row = _patch(api_client, hh, account_id, confirmed=True)
    assert row["to_check"] is _listed(api_client, hh, account_id)["to_check"] is False
    parts = _saved(api_db, account_id)["parts"]
    assert [saved[1:] for saved in parts] == [(*part, None, "manual")]
    assert net_worth() == (Decimal("439000"), [])


def test_confirming_keeps_a_split(api_client, api_db, demo_ids, hh):
    before = _saved(api_db, demo_ids.alex_401k)
    assert len(before["parts"]) == 2
    _patch(api_client, hh, demo_ids.alex_401k, confirmed=True)
    assert _saved(api_db, demo_ids.alex_401k) == before


def test_cash_does_not_block_kind(api_client, api_db, demo_ids, hh):
    _store(api_db, demo_ids.checking, "brokerage", owners=[demo_ids.alex])
    api_db.add(
        Activity(
            account_id=demo_ids.checking,
            date=DEMO_TODAY,
            activity_type="deposit",
            amount=Decimal("10"),
            source="manual",
        )
    )
    api_db.commit()
    row = _patch(api_client, hh, demo_ids.checking, kind="bank", confirmed=True)
    assert (row["kind"], row["to_check"]) == ("bank", False)


def test_old_joint_ira_can_be_renamed(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    joint = [demo_ids.alex, demo_ids.sam]
    _store(api_db, account_id, "retirement", "traditional_ira", owners=joint)
    before = _saved(api_db, account_id)
    row = _patch(api_client, hh, account_id, name="Old IRA")
    assert (row["name"], row["to_check"]) == ("Old IRA", True)
    assert _saved(api_db, account_id) == before | {"name": "Old IRA"}


def test_refused_patch_changes_nothing(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    joint = [demo_ids.alex, demo_ids.sam]
    child = _child(api_db)
    _store(api_db, account_id, "education_529", owners=[demo_ids.alex])
    _patch(api_client, hh, account_id, beneficiary_id=child)
    before = _saved(api_db, account_id)
    good = {"name": "Good name", "notes": "Good note"}
    for bad in (
        {"owners": [(demo_ids.alex, Decimal("0.5")), (demo_ids.sam, Decimal("0.5"))]},
        {"owners": [(404, Decimal(1))]},
        {"owners": [(child, Decimal(1))]},
        {"kind": "bank", "beneficiary_id": child},
        {"kind": "bank", "tax_part": "roth"},
        {"kind": "retirement", "owners": [], "confirmed": True},
    ):
        for changes in (good | bad, bad | good, dict(reversed((good | bad).items()))):
            with pytest.raises(ValueError):
                accounts.update_account(api_db, account_id, changes, DEMO_TODAY)
            # A caller that commits after a refusal still saves none of it.
            api_db.commit()
            assert _saved(api_db, account_id) == before
    for fields in (
        {"name": "Good name", "owners": _owners(*joint)},
        {"owners": _owners(*joint), "name": "Good name"},
    ):
        _refuse(api_client, api_db, hh, account_id, ONE_OWNER, **fields)


def test_to_check(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    alex, joint = [demo_ids.alex], [demo_ids.alex, demo_ids.sam]
    child = _child(api_db)

    def listed():
        rows = api_client.get(f"{hh}/accounts").json()["accounts"]
        row = next(row for row in rows if row["id"] == account_id)
        return row["to_check"], row["one_owner"]

    for kind, plan_type, owners, confirmed, expected in (
        ("bank", None, joint, True, (False, False)),
        ("bank", None, joint, False, (True, False)),
        ("bank", None, [], True, (True, False)),
        (None, None, alex, True, (True, False)),
        ("retirement", "roth_ira", alex, True, (False, True)),
        ("retirement", "roth_ira", joint, True, (True, True)),
        ("education_529", None, alex, True, (False, True)),
        ("education_529", None, [child], True, (True, True)),
    ):
        part = ("taxable", "whole") if kind is None else None
        _store(api_db, account_id, kind, plan_type, owners=owners, part=part, confirmed=confirmed)
        assert listed() == expected
        assert _patch(api_client, hh, account_id, notes="x")["to_check"] is expected[0]
    api_db.get_one(Account, account_id).is_closed = True
    api_db.commit()
    assert listed() == (False, True)


def test_holdings_account_refuses_quicken_lots(api_client, api_db, demo_ids, hh):
    response = _send(api_client, hh, demo_ids.checking, {"opening_mode": "quicken_lots"})
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid",
            "message": "An account tracked by holdings can't open from Quicken's lots.",
        }
    }
    assert api_db.get(Account, demo_ids.checking).opening_mode == "full_history"


def test_transactions_account_persists_quicken_lots(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.checking)
    assert account.opening_mode == "full_history"
    account.tracking_mode = "transactions"
    api_db.commit()

    response = _send(api_client, hh, demo_ids.checking, {"opening_mode": "quicken_lots"})
    assert response.status_code == 200
    api_db.expire_all()
    assert account.opening_mode == "quicken_lots"
    assert response.json()["opening_mode"] == "quicken_lots"


def test_patch_unknown_account_404(api_client, hh):
    fields = {"version": "any", "is_included": False}
    response = api_client.patch(f"{hh}/accounts/404", json=fields)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "fields",
    [
        {"nickname": "Another account"},
        {"is_included": None},
        {"is_included": "false"},
        {"owners": None},
        {"opening_mode": None},
        {"opening_mode": "unknown"},
        {"bucket_key": None},
        {"employer_id": 404},
        {"owners": [{"person_id": 404, "share": "1"}]},
        {"owners": [{"person_id": "1", "share": "1"}]},
        {"owners": [{"person_id": 1, "share": "1", "name": "Alex"}]},
        {"owners": [{"person_id": 1, "share": "0.5"}, {"person_id": 1, "share": "0.5"}]},
    ],
)
def test_patch_unknown_field_refused(api_client, api_db, demo_ids, fields, hh):
    response = _send(api_client, hh, demo_ids.checking, {"notes": "Not saved", **fields})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    assert api_db.get(Account, demo_ids.checking).notes is None


def test_patch_mapping_fields(api_client, api_db, demo_ids, hh):
    rule = "Available at retirement"
    response = _send(
        api_client,
        hh,
        demo_ids.checking,
        {
            "is_included": False,
            "employer_id": demo_ids.acme,
            "notes": "Imported from demo",
            "access_rule": rule,
        },
    )
    assert response.status_code == 200
    assert response.json()["is_included"] is False
    assert response.json()["employer_id"] == demo_ids.acme
    assert "notes" not in response.json()
    api_db.expire_all()
    account = api_db.get(Account, demo_ids.checking)
    assert account.access_rule == rule
    assert response.json()["access_rule"] == rule
    assert account.notes == "Imported from demo"
    api_db.rollback()

    fields = {"employer_id": None, "notes": None, "access_rule": "  "}
    response = _send(api_client, hh, demo_ids.checking, fields)
    assert response.status_code == 200
    assert response.json()["employer_id"] is None
    assert response.json()["is_included"] is False
    api_db.expire_all()
    assert account.access_rule is None
    assert response.json()["access_rule"] is None
    assert account.notes is None


def test_bucket_order(api_client, api_db, hh):
    ordered = list(reversed(BUCKETS))
    response = api_client.put(f"{hh}/buckets/order", json={"keys": ordered})
    assert response.status_code == 200
    assert response.json() == {"keys": [*ordered, "liabilities"]}
    api_db.expire_all()
    assert list(api_db.scalars(select(Bucket.key).order_by(Bucket.sort_order))) == [
        *ordered,
        "liabilities",
    ]
    api_db.rollback()
    assert api_client.put(f"{hh}/buckets/order", json={"keys": BUCKETS[:-1]}).status_code == 422


def test_threshold_bounds(api_client, api_db, hh):
    expected = {
        "concentration_threshold": "0.10",
        "time_zone": "America/New_York",
        "quicken_path_set": False,
        "finnhub_api_key_set": False,
    }
    assert api_client.get(f"{hh}{HOUSEHOLD_PATH}").json() == expected
    for value in ("0.2", "1"):
        response = api_client.put(f"{hh}{HOUSEHOLD_PATH}", json={"concentration_threshold": value})
        assert response.status_code == 200
        assert response.json() == expected | {
            "concentration_threshold": value,
            "recalculated": True,
        }
    for value in ("0", "1.01", "-0.1", "abc", 0.2):
        response = api_client.put(f"{hh}{HOUSEHOLD_PATH}", json={"concentration_threshold": value})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid"
    for value in ("NaN", "Infinity", "1e3"):
        response = api_client.put(f"{hh}{HOUSEHOLD_PATH}", json={"concentration_threshold": value})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_number"
        assert response.json()["error"]["field"] == "concentration_threshold"
    assert api_db.get(Household, 1).concentration_threshold == Decimal(1)


def test_mutations_need_header(api_app, api_db, demo_ids, hh):
    client = TestClient(
        api_app,
        base_url="http://127.0.0.1:8423",
        client=("127.0.0.1", 50000),
    )
    try:
        response = client.patch(f"{hh}/accounts/{demo_ids.checking}", json={"is_included": False})
    finally:
        client.close()
    assert response.status_code == 403
    assert api_db.get(Account, demo_ids.checking).is_included is True


def test_remove_snapshot_route_reruns_the_engine(api_client, api_db, demo_ids, hh, monkeypatch):
    monkeypatch.setattr("duckets.importers.pipeline.household_today", lambda _session: DEMO_TODAY)
    url = f"{hh}/accounts/{demo_ids.checking}/snapshots/{DEMO_TODAY.isoformat()}"

    response = api_client.delete(url)

    assert response.status_code == 200
    assert response.json() == {"removed": 0, "recalculated": True}
    api_db.expire_all()
    assert (
        api_db.scalars(
            select(HoldingSnapshot).where(
                HoldingSnapshot.account_id == demo_ids.checking,
                HoldingSnapshot.date == DEMO_TODAY,
                HoldingSnapshot.origin == "snapshot",
            )
        ).first()
        is None
    )


def test_removing_a_day_with_no_snapshot_is_404(api_client, demo_ids, hh):
    response = api_client.delete(f"{hh}/accounts/{demo_ids.checking}/snapshots/2000-01-01")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "nothing_to_remove"


@pytest.mark.parametrize("account_id", [2**63, -(2**63) - 1])
def test_removing_a_snapshot_with_an_out_of_range_account_id_is_404(api_client, account_id, hh):
    response = api_client.delete(f"{hh}/accounts/{account_id}/snapshots/2026-01-01")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "nothing_to_remove"


def test_account_service_leaves_commit_to_caller(api_db, demo_ids):
    from duckets.services.accounts import set_concentration_threshold, update_account

    result = update_account(api_db, demo_ids.checking, {"is_included": False}, DEMO_TODAY)
    assert result.is_included is False
    assert set_concentration_threshold(api_db, Decimal("0.2")) == Decimal("0.2")
    api_db.rollback()
    assert api_db.get(Account, demo_ids.checking).is_included is True
    assert api_db.get(Household, 1).concentration_threshold == Decimal("0.10")


def test_rename_and_revert_account(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.joint_brokerage)
    imported = "Example Joint Brokerage Account"
    account.name = imported
    account.imported_name = imported
    api_db.commit()

    row = _patch(api_client, hh, account.id, name="  Joint  ")
    assert (row["name"], row["imported_name"], row["name_set_by_user"]) == ("Joint", imported, True)
    assert _patch(api_client, hh, account.id, notes="Synthetic note")["name"] == "Joint"
    _patch(api_client, hh, account.id, name=None)
    api_db.refresh(account)
    assert (account.name, account.imported_name, account.name_set_by_user) == (
        imported,
        imported,
        False,
    )


@pytest.mark.parametrize("resource", ["accounts", "securities"])
def test_rename_limits(api_client, api_db, demo_ids, resource, hh):
    from duckets.models import Security

    security = Security(name="Example Stock", security_type="stock", source="manual")
    api_db.add(security)
    api_db.commit()
    record_id = demo_ids.checking if resource == "accounts" else security.id

    def rename(name):
        if resource == "accounts":
            return _send(api_client, hh, record_id, {"name": name})
        return api_client.patch(f"{hh}/securities/{record_id}", json={"name": name})

    for name in ("", "   ", "a" * 26):
        response = rename(name)
        assert response.status_code == 422
        assert response.json()["error"]["message"] == "Names are 1 to 25 characters."
    assert rename(24).status_code == 422
    response = rename(f" {'a' * 25} ")
    assert response.status_code == 200
    assert response.json()["name"] == "a" * 25


def test_rename_and_revert_security(api_client, api_db, hh):
    from duckets.models import Security

    security = Security(
        symbol="abc",
        name="Example Long Collective Fund 123456789",
        security_type="collective_fund",
        source="manual",
    )
    api_db.add(security)
    api_db.commit()
    url = f"{hh}/securities/{security.id}"
    response = api_client.patch(url, json={"name": "  Fund 987654321  "})
    assert response.status_code == 200
    expected = {
        "id": security.id,
        "symbol": "abc",
        "name": "Fund …4321",
        "imported_name": "Example Long Collective Fund …6789",
        "name_set_by_user": True,
        "security_type": "collective_fund",
    }
    assert response.json() == expected
    assert api_client.get(f"{hh}/securities").json() == {"securities": [expected]}
    api_db.refresh(security)
    assert security.name == "Fund 987654321"
    api_db.rollback()
    reverted = api_client.patch(url, json={"name": None})
    assert reverted.status_code == 200
    assert reverted.json() == expected | {
        "name": expected["imported_name"],
        "name_set_by_user": False,
    }
    missing = api_client.patch(f"{hh}/securities/404", json={"name": "Unknown"})
    assert missing.status_code == 404
    assert missing.json()["error"]["message"] == "Security not found."
    assert api_client.patch(url, json={"symbol": "X"}).status_code == 422


def test_account_names_masked_after_rename(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.checking)
    account.imported_name = "Example Checking 123456789"
    api_db.commit()
    response = _send(api_client, hh, account.id, {"name": "Cash 987654321"})
    assert response.status_code == 200
    for payload in (response, api_client.get(f"{hh}/accounts")):
        assert "Cash …4321" in payload.text
        assert "Example Checking …6789" in payload.text
        assert "987654321" not in payload.text
        assert "123456789" not in payload.text


def test_securities_sort_by_casefolded_name_then_id(api_client, api_db, hh):
    from duckets.models import Security

    rows = [
        Security(name=name, security_type="stock", source="manual")
        for name in ("Zulu", "alpha", "ALPHA")
    ]
    api_db.add_all(rows)
    api_db.commit()
    result = api_client.get(f"{hh}/securities")
    assert result.status_code == 200
    assert [row["id"] for row in result.json()["securities"]] == [rows[i].id for i in (1, 2, 0)]


def test_accounts_list_values(api_client, api_db, demo_ids, monkeypatch, hh):
    monkeypatch.setattr("duckets.api.accounts.today", lambda settings: DEMO_TODAY, raising=False)
    api_db.get_one(Account, demo_ids.checking).is_closed = True
    api_db.get_one(Account, demo_ids.alex_brokerage).is_included = False
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    rows = response.json()["accounts"]
    assert all(isinstance(row["value"], str) for row in rows)
    assert {row["id"]: Decimal(row["value"]) for row in rows} == {
        demo_ids.joint_brokerage: Decimal("30000"),
        demo_ids.checking: Decimal("0"),  # Closed: its $10,000 doesn't count today.
        demo_ids.alex_401k: Decimal("50000"),
        demo_ids.sam_roth: Decimal("20000"),
        demo_ids.alex_brokerage: Decimal("8000"),
        demo_ids.credit_card: Decimal("-2000"),
        demo_ids.mortgage: Decimal("-300000"),
    }
    assert {row["source_label"] for row in rows} == {"Snapshot"}


def test_accounts_list_value_is_not_rounded(api_client, api_db, demo_ids, hh):
    cash = api_db.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == demo_ids.checking,
            HoldingSnapshot.origin == "snapshot",
        )
    ).one()
    cash.quantity = Decimal("10000.123456")
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    row = next(row for row in response.json()["accounts"] if row["id"] == demo_ids.checking)
    assert row["value"] == "10000.123456"


def test_accounts_list_without_engine_run(api_client, api_db, demo_ids, hh):
    for run in api_db.scalars(select(EngineRun)):
        run.status = "failed"
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    rows = response.json()["accounts"]
    assert len(rows) == 7
    assert all(row["value"] is None for row in rows)
    assert {row["source_label"] for row in rows} == {"Snapshot"}


def test_account_source_labels(api_db):
    cases = (
        ("quicken", "holdings", ("quicken", "snapshot"), "Quicken"),
        ("quicken", "holdings", ("snapshot",), "Snapshot"),
        ("quicken", "transactions", (), "Quicken"),
        ("manual", "holdings", (), "Hand-entered"),
        ("manual", "transactions", ("snapshot",), "Quicken"),
        ("quicken", "holdings", (), "Quicken"),
    )
    expected = {}
    for index, (source, mode, origins, label) in enumerate(cases):
        account = Account(
            name=f"Synthetic account {index}",
            account_type="brokerage",
            source=source,
            tracking_mode=mode,
        )
        api_db.add(account)
        api_db.flush()
        expected[account.id] = label
        api_db.add_all(
            HoldingSnapshot(
                account_id=account.id, date=DEMO_TODAY, origin=origin, quantity=Decimal("10")
            )
            for origin in origins
        )
    api_db.commit()

    assert {row.id: row.source_label for row in accounts.list_accounts(api_db, DEMO_TODAY)} == (
        expected
    )


PRE_TAX, ROTH = ("tax_deferred", "pre_tax", "1250.50"), ("tax_free", "roth", "300")


def _mix(*parts, **fields):
    """A mix's amounts, as PUT .../sources takes them."""
    return {
        "sources": [
            {"bucket_key": bucket_key, "kind": kind, "balance": balance}
            for bucket_key, kind, balance in parts
        ],
        "source_note": "From a made-up statement",
        "as_of": "2026-01-02",
    } | fields


def test_mix_in_one_request(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.checking
    child = _child(api_db)
    _store(api_db, account_id, "education_529", owners=[demo_ids.sam], confirmed=False)
    _patch(api_client, hh, account_id, beneficiary_id=child)
    row = _patch(
        api_client,
        hh,
        account_id,
        name="Work",
        owners=_owners(demo_ids.alex),
        kind="retirement",
        plan_type="401k",
        sources=_mix(PRE_TAX, ROTH, last_checked="2026-02-01"),
        confirmed=True,
    )
    # The answer is the account as the last step left it.
    assert row == _listed(api_client, hh, account_id)
    assert (row["mapping_confirmed"], row["to_check"]) == (True, False)
    saved = _saved(api_db, account_id)
    assert (saved["name"], saved["type"]) == ("Work", ("retirement", "401k"))
    assert (saved["owners"], saved["beneficiary"]) == ([(demo_ids.alex, Decimal(1))], None)
    assert [part[1:] for part in saved["parts"]] == [
        ("tax_deferred", "pre_tax", Decimal("1250.50"), "manual"),
        ("tax_free", "roth", Decimal("300"), "manual"),
    ]
    dates = {
        (part.source_note, part.as_of, part.last_checked)
        for part in api_db.get_one(Account, account_id).sources
    }
    assert dates == {("From a made-up statement", date(2026, 1, 2), date(2026, 2, 1))}


@pytest.mark.parametrize("confirmed", [True, False])
def test_mix_alone_changes_only_the_parts(api_client, api_db, demo_ids, confirmed, hh):
    account_id = demo_ids.alex_401k
    _store(
        api_db,
        account_id,
        "retirement",
        "401k",
        owners=[demo_ids.alex],
        confirmed=confirmed,
    )
    before = _saved(api_db, account_id)
    row = _patch(api_client, hh, account_id, sources=_mix(PRE_TAX, ROTH))
    assert row == _listed(api_client, hh, account_id)
    assert row["to_check"] is not confirmed
    after = _saved(api_db, account_id)
    assert _parts(after) == [PRE_TAX[:2], ROTH[:2]]
    assert after | {"parts": None} == before | {"parts": None}


@pytest.mark.parametrize(
    ("message", "mix", "fields"),
    [
        ("Source balance must be non-negative.", _mix(PRE_TAX, ("tax_free", "roth", "-1")), {}),
        (WRONG_PART, _mix(PRE_TAX, ("taxable", "roth", "300")), {}),
        ("At least one source is required.", _mix(), {}),
        ("Each source kind can be listed only once.", _mix(PRE_TAX, PRE_TAX), {}),
        ("Source note cannot be blank.", _mix(PRE_TAX, ROTH, source_note=" "), {}),
        (PICK_OWNER, _mix(PRE_TAX, ROTH), {"owners": None}),
        ("An account can only be confirmed.", _mix(PRE_TAX, ROTH), {"confirmed": False}),
    ],
)
@pytest.mark.parametrize("confirmed", [True, False])
def test_mix_refused_keeps_nothing(
    api_client, api_db, demo_ids, message, mix, fields, confirmed, hh
):
    account_id = demo_ids.checking
    child = _child(api_db)
    both = [demo_ids.alex, demo_ids.sam]
    asked = {
        "name": "Not saved",
        "owners": _owners(demo_ids.sam),
        "kind": "retirement",
        "plan_type": "401k",
        "sources": mix,
        "confirmed": True,
    } | fields
    if asked["owners"] is None:  # A new type clears two owners, so there's none to confirm.
        del asked["owners"]
        _store(api_db, account_id, "bank", owners=both, confirmed=confirmed)
    else:
        _store(api_db, account_id, "education_529", owners=both[:1], confirmed=confirmed)
        _patch(api_client, hh, account_id, beneficiary_id=child)
    listed = _listed(api_client, hh, account_id)
    _refuse(api_client, api_db, hh, account_id, message, **asked)
    assert _listed(api_client, hh, account_id) == listed


def test_mix_refused_leaves_a_flagged_account_to_check(api_client, api_db, demo_ids, hh):
    # Checked off as a bank account, then an import found investments in it.
    account_id = demo_ids.checking
    _store(api_db, account_id, "bank", owners=[demo_ids.alex])
    _add_investment(api_db, account_id, "lot")
    asked = {"kind": "retirement", "plan_type": None, "confirmed": True}
    bad = _mix(PRE_TAX, ("tax_free", "roth", "-1"))
    assert _saved(api_db, account_id)["confirmed"] is True
    message = "Source balance must be non-negative."
    _refuse(api_client, api_db, hh, account_id, message, sources=bad, **asked)
    assert _listed(api_client, hh, account_id)["to_check"] is True
    row = _patch(api_client, hh, account_id, sources=_mix(PRE_TAX, ROTH), **asked)
    assert row["to_check"] is _listed(api_client, hh, account_id)["to_check"] is False


def test_mix_must_be_whole_and_the_only_tax_part(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.alex_401k
    both = "Send either a tax type or the amounts, not both."
    mix = _mix(PRE_TAX, ROTH)
    for part in ("roth", None):
        _refuse(api_client, api_db, hh, account_id, both, sources=mix, tax_part=part)
    for wrong in (
        None,
        mix["sources"],
        {key: mix[key] for key in ("sources", "source_note")},
        mix | {"bucket": "taxable"},
        _mix(PRE_TAX, ("tax_free", "roth", 300)),
    ):
        _refuse(api_client, api_db, hh, account_id, None, sources=wrong)


def test_mix_needs_the_right_to_write_and_an_account_there(
    api_client, client_as, api_db, demo_ids, hh
):
    account_id = demo_ids.alex_401k
    before = _saved(api_db, account_id)
    version = _listed(api_client, hh, account_id)["version"]
    mix = {"version": version, "sources": _mix(PRE_TAX, ROTH)}
    body = mix | {"name": "Not saved", "confirmed": True}
    refused = client_as("viewer").patch(f"{hh}/accounts/{account_id}", json=body)
    assert refused.status_code == 403
    other = api_client.post("/api/households", json={"name": "Another"}).json()["id"]
    # Another household's number for an account is nothing here, with other changes or without.
    for url in (f"/api/households/{other}/accounts/{account_id}", f"{hh}/accounts/900"):
        for sent in (body, mix):
            answer = api_client.patch(url, json=sent)
            assert (answer.status_code, answer.json()) == (
                404,
                {"error": {"code": "not_found", "message": "Account not found."}},
            )
    assert _saved(api_db, account_id) == before
    saved = client_as("editor").patch(f"{hh}/accounts/{account_id}", json=body | {"name": "Ours"})
    assert (saved.status_code, saved.json()["name"]) == (200, "Ours")


def test_mix_leaves_nothing_in_the_logs(api_app, api_client, api_db, demo_ids, caplog, hh):
    def events():
        api_db.expire_all()
        household = api_db.execute(text("SELECT * FROM security_event ORDER BY id")).all()
        api_db.rollback()
        with api_app.state.directory.read() as connection:
            install = connection.exec_driver_sql("SELECT * FROM security_event ORDER BY id").all()
        return household, install

    before = events()
    account_id = demo_ids.alex_401k
    name, note = "Zanzibar Quokka", "Wombat statement"
    with caplog.at_level("DEBUG"):
        for balance, status in (("-4321.09", 422), ("4321.09", 200)):
            mix = _mix(PRE_TAX, ("tax_free", "roth", balance), source_note=note)
            body = {"name": name, "sources": mix, "confirmed": True}
            answer = _send(api_client, hh, account_id, body)
            assert answer.status_code == status
    assert events() == before  # As for every change to an account.
    for private in (name, note, "4321.09", "1250.50"):
        assert private not in caplog.text


def test_patch_returns_value_and_source(api_client, demo_ids, monkeypatch, hh):
    monkeypatch.setattr("duckets.api.accounts.today", lambda settings: DEMO_TODAY, raising=False)
    body = _patch(api_client, hh, demo_ids.joint_brokerage, notes="x")
    assert isinstance(body["value"], str)
    assert Decimal(body["value"]) == Decimal("30000")
    assert body["source_label"] == "Snapshot"


CHANGED = {
    "error": {
        "code": "changed_since_opened",
        "message": "This account has changed since you opened it.",
    }
}


def _set(name, value):
    return lambda db, account, ids: setattr(account, name, value)


def _set_part(name, value):
    return lambda db, account, ids: setattr(account.sources[0], name, value)


def _set_shares(db, account, ids):
    for owner, share in zip(account.owners, ("0.6", "0.4"), strict=True):
        owner.share = Decimal(share)


def _set_bucket(db, account, ids):
    employer = db.scalars(select(Bucket).where(Bucket.key == "employer")).one()
    account.sources[0].bucket = employer


# One of each thing an account stores that a reader is shown.
_CHANGES = {
    "name": _set("name", "Theirs"),
    "imported name": _set("imported_name", "THEIRS"),
    "who named it": _set("name_set_by_user", True),
    "an owner gone": lambda db, account, ids: _store(
        db, account.id, "brokerage", owners=[ids.alex]
    ),
    "shares": _set_shares,
    "kind": _set("kind", "hsa"),
    "plan": _set("plan_type", "401k"),
    "account type": _set("account_type", "CASH"),
    "tracking": _set("tracking_mode", "transactions"),
    "a part's kind": _set_part("kind", "roth"),
    "a part's bucket": _set_bucket,
    "an amount": _set_part("balance", Decimal("1")),
    "a part's note": _set_part("source_note", "Theirs"),
    "only the statement's date": _set_part("as_of", date(2026, 1, 3)),
    "when it was last checked": _set_part("last_checked", date(2026, 1, 3)),
    "history": _set("opening_mode", "quicken_lots"),
    "beneficiary": lambda db, account, ids: setattr(account, "beneficiary_id", ids.sam),
    "employer": lambda db, account, ids: setattr(account, "employer_id", ids.acme),
    "included": _set("is_included", False),
    "closed": _set("is_closed", True),
    "access rule": _set("access_rule", "Theirs"),
    "confirmed": _set("mapping_confirmed", False),
}


@pytest.mark.parametrize("what", _CHANGES)
def test_changed_since_opened(api_client, api_db, demo_ids, what, hh):
    account_id = demo_ids.joint_brokerage
    opened = _listed(api_client, hh, account_id)["version"]
    _CHANGES[what](api_db, api_db.get_one(Account, account_id), demo_ids)
    api_db.commit()
    before = _saved(api_db, account_id)
    url = f"{hh}/accounts/{account_id}"
    # Alone, and with a mix: neither writes any of it.
    for fields in ({"notes": "x"}, {"kind": "retirement", "sources": _mix(PRE_TAX, ROTH)}):
        answer = api_client.patch(url, json={"version": opened, "name": "Mine"} | fields)
        assert (answer.status_code, answer.json()) == (409, CHANGED)
        assert _saved(api_db, account_id) == before
    assert _listed(api_client, hh, account_id)["version"] != opened


def test_prices_and_the_day_leave_the_version(api_client, api_db, demo_ids, monkeypatch, hh):
    account_id = demo_ids.checking
    opened = _listed(api_client, hh, account_id)
    cash = select(HoldingSnapshot).where(HoldingSnapshot.account_id == account_id)
    for holding in api_db.scalars(cash):
        holding.quantity += 1
    api_db.commit()
    _add_investment(api_db, account_id, "lot")
    monkeypatch.setattr("duckets.api.accounts.today", lambda session: date(2031, 1, 1))
    now = _listed(api_client, hh, account_id)
    assert now["value"] != opened["value"]
    assert (opened["to_check"], now["to_check"]) == (False, True)
    assert now["version"] == opened["version"]


def test_saves_in_a_row(api_client, demo_ids, hh):
    """Each answer has the version the next save needs, and it's the one the list has."""
    account_id = demo_ids.checking
    url = f"{hh}/accounts/{account_id}"
    seen = [_listed(api_client, hh, account_id)["version"]]
    for fields in (
        {"name": "One"},
        {"owners": _owners(demo_ids.alex)},
        {"kind": "retirement", "plan_type": "401k", "sources": _mix(PRE_TAX, ROTH)},
        {"sources": _mix(PRE_TAX, ROTH, as_of="2026-01-03")},
        {"tax_part": "roth", "opening_mode": "full_history", "confirmed": True},
    ):
        answer = api_client.patch(url, json={"version": seen[-1]} | fields)
        assert answer.status_code == 200, answer.text
        version = answer.json()["version"]
        assert version == _listed(api_client, hh, account_id)["version"]
        assert version not in seen
        seen.append(version)


@pytest.mark.parametrize("sent", [{}, {"version": None}, {"version": 1}, {"version": ["x"]}])
def test_version_is_required_and_text(api_client, api_db, demo_ids, sent, hh):
    before = _saved(api_db, demo_ids.checking)
    answer = api_client.patch(f"{hh}/accounts/{demo_ids.checking}", json={"name": "Mine"} | sent)
    assert (answer.status_code, answer.json()["error"]["code"]) == (422, "invalid")
    assert _saved(api_db, demo_ids.checking) == before


def test_version_gives_nothing_away(api_client, api_db, demo_ids, hh):
    """A hash can be guessed at, so what a reader isn't shown isn't in it."""
    account = api_db.get_one(Account, demo_ids.checking)

    def version(name, imported_name, notes):
        account.name, account.imported_name, account.notes = name, imported_name, notes
        api_db.commit()
        return _listed(api_client, hh, demo_ids.checking)["version"]

    first = version("Checking 111116789", "CHECKING 111116789", None)
    assert version("Checking 222226789", "CHECKING 333336789", "Private") == first


def test_two_writers_with_one_version(api_client, client_as, api_db, demo_ids, monkeypatch, hh):
    """Nothing can be written between one save's comparison and its commit."""
    url = f"{hh}/accounts/{demo_ids.checking}"
    version = _listed(api_client, hh, demo_ids.checking)["version"]
    editor = client_as("editor")
    writes, compared, go_on = [], threading.Event(), threading.Event()
    update = accounts.update_account

    def held(session, account_id, changes, today):
        writes.append(changes["name"])
        compared.set()
        assert go_on.wait(20)
        return update(session, account_id, changes, today)

    monkeypatch.setattr(accounts, "update_account", held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(api_client.patch, url, json={"version": version, "name": "First"})
            assert compared.wait(20)
            second = pool.submit(editor.patch, url, json={"version": version, "name": "Second"})
            # One that skips Duckets' own lock is stopped by the first one's transaction.
            with api_db.get_bind().connect() as other:
                other.exec_driver_sql("PRAGMA busy_timeout=300")
                other.exec_driver_sql("UPDATE account SET name = 'Third'")
                with pytest.raises(Exception, match="locked"):
                    other.commit()
            assert not second.done()
            assert writes == ["First"]
        finally:
            go_on.set()
        assert first.result(20).status_code == 200
        answer = second.result(20)
    assert (answer.status_code, answer.json()) == (409, CHANGED)
    assert writes == ["First"]
    assert _saved(api_db, demo_ids.checking)["name"] == "First"

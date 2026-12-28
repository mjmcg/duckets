"""Read and update the household's account mappings and security names without committing."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TypeGuard

from sqlalchemy import select, union
from sqlalchemy.orm import Session, selectinload

from duckets.account_kinds import KINDS, WRONG_PART, owner_problem
from duckets.models.employer import Employer
from duckets.models.household import (
    OPENING_MODES,
    Account,
    AccountOwner,
    AccountSource,
    Bucket,
    Household,
    Institution,
    Person,
    validate_owner_shares,
)
from duckets.models.portfolio import Activity, HoldingSnapshot, Lot, Security
from duckets.models.results import EngineRun
from duckets.services.valuation import latest_engine_run, value_account
from duckets.text import mask_numbers

PICK_KIND = "Pick the kind of account first."


@dataclass(frozen=True)
class OwnerShare:
    person_id: int
    share: Decimal


@dataclass(frozen=True)
class SourceRow:
    id: int
    kind: str
    bucket_key: str
    balance: Decimal | None


@dataclass(frozen=True)
class AccountRow:
    id: int
    name: str
    account_type: str
    institution: str | None
    tracking_mode: str
    opening_mode: str
    is_included: bool
    is_closed: bool
    mapping_confirmed: bool
    employer_id: int | None
    owners: tuple[OwnerShare, ...]
    sources: tuple[SourceRow, ...]
    access_rule: str | None
    imported_name: str
    name_set_by_user: bool
    value: Decimal | None
    source_label: str
    kind: str | None
    plan_type: str | None
    beneficiary_id: int | None
    one_owner: bool
    to_check: bool
    holds_investments: bool
    version: str


@dataclass(frozen=True)
class SecurityRow:
    id: int
    symbol: str | None
    name: str
    imported_name: str
    name_set_by_user: bool
    security_type: str


def _holding_origins(session: Session, account_id: int | None = None) -> set[tuple[int, str]]:
    query = (
        select(HoldingSnapshot.account_id, HoldingSnapshot.origin)
        .where(HoldingSnapshot.origin.in_(("quicken", "snapshot")))
        .distinct()
    )
    if account_id is not None:
        query = query.where(HoldingSnapshot.account_id == account_id)
    return {(id_, origin) for id_, origin in session.execute(query)}


def _with_securities(session: Session, account_id: int | None = None) -> set[int]:
    """The accounts that have a lot, or a holding or activity with a security."""
    queries = []
    for model in (Lot, HoldingSnapshot, Activity):
        query = select(model.account_id).where(model.security_id.is_not(None))
        if account_id is not None:
            query = query.where(model.account_id == account_id)
        queries.append(query)
    return set(session.scalars(union(*queries)))


def _source_label(account: Account, origins: set[tuple[int, str]]) -> str:
    if (account.id, "quicken") in origins:
        return "Quicken"
    if account.tracking_mode == "holdings" and (account.id, "snapshot") in origins:
        return "Snapshot"
    if account.tracking_mode == "transactions" or account.source == "quicken":
        return "Quicken"
    return "Hand-entered"


def _owner_problem(session: Session, account: Account) -> str | None:
    # By id: an owner added in this request has no .person until it's flushed.
    return owner_problem(
        account.kind,
        [session.get_one(Person, owner.person_id).is_dependent for owner in account.owners],
    )


def _parts_fit(account: Account) -> bool:
    """Whether the account's kind and plan type allow every part it has."""
    if account.kind is None:
        return True
    allowed = KINDS[account.kind].parts.get(account.plan_type, ())
    return all((source.bucket.key, source.kind) in allowed for source in account.sources)


def _to_check(session: Session, account: Account, with_securities: set[int]) -> bool:
    """Whether a person must still look at this account; worked out, never stored."""
    return not account.is_closed and (
        not account.mapping_confirmed
        or not account.owners
        or not account.sources
        or account.kind is None
        or not _parts_fit(account)
        or (account.id in with_securities and not KINDS[account.kind].securities)
        or _owner_problem(session, account) is not None
    )


def _version(account: Account) -> str:
    """What the account stores, as one opaque text: an edit sends back the one it started from.

    A hash can be guessed at, so it has only what a reader can see: names as they're shown, and
    not `notes`. What's worked out from prices or the day isn't in it either.
    """
    stored = [
        mask_numbers(account.name),
        mask_numbers(account.imported_name),
        account.name_set_by_user,
        sorted((owner.person_id, str(owner.share)) for owner in account.owners),
        account.kind,
        account.plan_type,
        account.account_type,
        account.tracking_mode,
        [
            (
                part.kind,
                part.bucket.key,
                part.balance,
                part.source_note,
                part.as_of,
                part.last_checked,
            )
            for part in sorted(account.sources, key=lambda part: part.id)
        ],
        account.opening_mode,
        account.beneficiary_id,
        account.employer_id,
        account.is_included,
        account.is_closed,
        account.access_rule,
        account.mapping_confirmed,
    ]
    return hashlib.sha256(json.dumps(stored, default=str).encode()).hexdigest()


def _account_row(
    session: Session,
    account: Account,
    institution: str | None,
    run: EngineRun | None,
    today: date,
    origins: set[tuple[int, str]],
    with_securities: set[int],
) -> AccountRow:
    return AccountRow(
        id=account.id,
        name=mask_numbers(account.name),
        account_type=account.account_type,
        institution=mask_numbers(institution) if institution is not None else None,
        tracking_mode=account.tracking_mode,
        opening_mode=account.opening_mode,
        is_included=account.is_included,
        is_closed=account.is_closed,
        mapping_confirmed=account.mapping_confirmed,
        employer_id=account.employer_id,
        owners=tuple(
            OwnerShare(owner.person_id, owner.share)
            for owner in sorted(account.owners, key=lambda owner: owner.person_id)
        ),
        sources=tuple(
            SourceRow(source.id, source.kind, source.bucket.key, source.balance)
            for source in sorted(account.sources, key=lambda source: source.id)
        ),
        access_rule=account.access_rule,
        imported_name=mask_numbers(account.imported_name),
        name_set_by_user=account.name_set_by_user,
        value=value_account(session, account.id, run, today).total if run is not None else None,
        source_label=_source_label(account, origins),
        kind=account.kind,
        plan_type=account.plan_type,
        beneficiary_id=account.beneficiary_id,
        one_owner=account.kind is not None and KINDS[account.kind].one_owner,
        to_check=_to_check(session, account, with_securities),
        holds_investments=account.id in with_securities,
        version=_version(account),
    )


def list_accounts(session: Session, today: date) -> list[AccountRow]:
    query = (
        select(Account, Institution.name)
        .outerjoin(Institution, Account.institution_id == Institution.id)
        .options(
            selectinload(Account.owners).joinedload(AccountOwner.person),
            selectinload(Account.sources).joinedload(AccountSource.bucket),
        )
        .order_by(Account.id)
    )
    run = latest_engine_run(session)
    origins = _holding_origins(session)
    with_securities = _with_securities(session)
    return [
        _account_row(session, account, institution, run, today, origins, with_securities)
        for account, institution in session.execute(query)
    ]


def _sqlite_id(value: object) -> TypeGuard[int]:
    return type(value) is int and -(2**63) <= value < 2**63


def _choose_name(value: object, imported_name: str) -> tuple[str, bool]:
    if value is None:
        return imported_name, False
    if not isinstance(value, str) or not 1 <= len(name := value.strip()) <= 25:
        raise ValueError("Names are 1 to 25 characters.")
    return name, True


def _security_row(security: Security) -> SecurityRow:
    return SecurityRow(
        security.id,
        security.symbol,
        mask_numbers(security.name),
        mask_numbers(security.imported_name),
        security.name_set_by_user,
        security.security_type,
    )


def list_securities(session: Session) -> list[SecurityRow]:
    securities = sorted(
        session.scalars(select(Security)), key=lambda row: (row.name.casefold(), row.id)
    )
    return [_security_row(security) for security in securities]


def update_security(
    session: Session, security_id: int, changes: Mapping[str, object]
) -> SecurityRow:
    security = session.get(Security, security_id) if _sqlite_id(security_id) else None
    if security is None:
        raise LookupError("Security not found.")
    if changes.keys() - {"name"}:
        raise ValueError("Unknown security field.")
    if "name" in changes:
        security.name, security.name_set_by_user = _choose_name(
            changes["name"], security.imported_name
        )
        session.flush()
    return _security_row(security)


def _replace_owners(session: Session, account: Account, value: object) -> None:
    if not isinstance(value, list):
        raise ValueError("Owners must be a list.")
    previous = {owner.person_id: owner for owner in account.owners}
    owners: dict[int, AccountOwner] = {}
    for pair in value:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError("Each owner needs a person and a share.")
        person_id, share = pair
        if not _sqlite_id(person_id) or session.get(Person, person_id) is None:
            raise ValueError("An owner was not found.")
        if person_id in owners:
            raise ValueError("Each person can be listed only once.")
        if not isinstance(share, Decimal) or not share.is_finite() or not 0 < share <= 1:
            raise ValueError("An owner share must be greater than zero and at most one.")
        owner = previous.pop(person_id, None)
        if owner is None:
            owner = AccountOwner(person_id=person_id)
        owner.share = share
        owners[person_id] = owner
    for owner in previous.values():
        # The before-flush ownership check reattaches orphans unless marked deleted.
        session.delete(owner)
    account.owners = list(owners.values())
    validate_owner_shares(account)


def _apply_kind(session: Session, account: Account, changes: Mapping[str, object]) -> None:
    """Apply the kind, tax part, beneficiary and confirmation, once every other field is set."""
    kind = changes.get("kind", account.kind)
    if "kind" in changes and (not isinstance(kind, str) or kind not in KINDS):
        raise ValueError("Unknown kind of account.")
    new_kind = kind != account.kind
    plan_type = changes.get("plan_type", None if new_kind else account.plan_type)
    allowed = KINDS[kind].parts.get(plan_type) if kind is not None else None
    if allowed is None and (kind is not None or plan_type is not None):
        raise ValueError("That plan type doesn't fit this kind of account.")
    if (
        (new_kind or "confirmed" in changes)
        and kind is not None
        and not KINDS[kind].securities
        and _with_securities(session, account.id)
    ):
        raise ValueError("This account holds investments, so it can't be that kind.")
    new_type = new_kind or plan_type != account.plan_type
    account.kind, account.plan_type = kind, plan_type

    parts = [(source.bucket.key, source.kind) for source in account.sources]
    part = None
    if "tax_part" in changes:
        if allowed is None:
            raise ValueError(PICK_KIND)
        part = next((part for part in allowed if part[1] == changes["tax_part"]), None)
        if part is None:
            raise ValueError(WRONG_PART)
    elif new_type and not _parts_fit(account):
        part = allowed[0]
    elif not parts and kind is not None and (new_type or "confirmed" in changes):
        part = allowed[0]  # An account with no part isn't counted in net worth.
    if part is not None and parts != [part]:
        bucket = session.scalars(select(Bucket).where(Bucket.key == part[0])).one()
        if len(account.sources) == 1:
            # The same money under another tax type: its balance, note and dates still hold.
            account.sources[0].bucket, account.sources[0].kind = bucket, part[1]
        else:
            account.sources = [AccountSource(kind=part[1], bucket=bucket, source="manual")]

    beneficiary_id = changes.get("beneficiary_id", account.beneficiary_id)
    if kind != "education_529":
        if changes.get("beneficiary_id") is not None:
            raise ValueError("Only a 529 has a beneficiary.")
        beneficiary_id = None
    elif beneficiary_id is not None and beneficiary_id != account.beneficiary_id:
        person = session.get(Person, beneficiary_id) if _sqlite_id(beneficiary_id) else None
        if person is None or not person.is_dependent:
            raise ValueError("A 529's beneficiary must be a dependent.")
    account.beneficiary_id = beneficiary_id

    problem = _owner_problem(session, account)
    if problem is not None and "owners" in changes:
        raise ValueError(problem)
    if problem is not None and new_type:
        _replace_owners(session, account, [])
        account.mapping_confirmed = False
        problem = None
    if "confirmed" in changes:
        if changes["confirmed"] is not True:
            raise ValueError("An account can only be confirmed.")
        if not account.owners:
            raise ValueError("Pick an owner first.")
        if kind is None:
            raise ValueError(PICK_KIND)
        if problem is not None:
            raise ValueError(problem)
        if not _parts_fit(account):
            raise ValueError(WRONG_PART)
        account.mapping_confirmed = True


def _get_account(session: Session, account_id: int) -> Account:
    account = session.get(Account, account_id) if _sqlite_id(account_id) else None
    if account is None:
        raise LookupError("Account not found.")
    return account


def account_version(session: Session, account_id: int) -> str:
    return _version(_get_account(session, account_id))


def update_account(
    session: Session, account_id: int, changes: Mapping[str, object], today: date
) -> AccountRow:
    account = _get_account(session, account_id)

    with session.begin_nested(), session.no_autoflush:
        for field, value in changes.items():
            match field:
                case "name":
                    account.name, account.name_set_by_user = _choose_name(
                        value, account.imported_name
                    )
                case "owners":
                    _replace_owners(session, account, value)
                case "is_included":
                    if not isinstance(value, bool):
                        raise ValueError("Inclusion must be true or false.")
                    account.is_included = value
                case "employer_id":
                    if value is not None and (
                        not _sqlite_id(value) or session.get(Employer, value) is None
                    ):
                        raise ValueError("Employer not found.")
                    account.employer_id = value
                case "opening_mode":
                    if not isinstance(value, str) or value not in OPENING_MODES:
                        raise ValueError("Unknown opening mode.")
                    if account.tracking_mode == "holdings" and value == "quicken_lots":
                        raise ValueError(
                            "An account tracked by holdings can't open from Quicken's lots."
                        )
                    account.opening_mode = value
                case "access_rule":
                    if value is not None and not isinstance(value, str):
                        raise ValueError("The access rule must be text or null.")
                    account.access_rule = value if value and value.strip() else None
                case "notes":
                    if value is not None and not isinstance(value, str):
                        raise ValueError("Notes must be text or null.")
                    account.notes = value
                case "kind" | "plan_type" | "tax_part" | "beneficiary_id" | "confirmed":
                    pass  # They depend on each other and on the owners: _apply_kind, below.
                case _:
                    raise ValueError("Unknown account field.")
        _apply_kind(session, account, changes)
        session.flush()

    institution = (
        session.get(Institution, account.institution_id)
        if account.institution_id is not None
        else None
    )
    return _account_row(
        session,
        account,
        institution.name if institution else None,
        latest_engine_run(session),
        today,
        _holding_origins(session, account.id),
        _with_securities(session, account.id),
    )


def bucket_order(session: Session) -> list[str]:
    return list(session.scalars(select(Bucket.key).order_by(Bucket.sort_order, Bucket.id)))


def concentration_threshold(session: Session) -> Decimal:
    return session.scalars(select(Household)).one().concentration_threshold


def set_concentration_threshold(session: Session, value: Decimal) -> Decimal:
    if not value.is_finite() or not 0 < value <= 1:
        raise ValueError("The concentration threshold must be greater than zero and at most one.")
    household = session.scalars(select(Household)).one()
    household.concentration_threshold = value
    session.flush()
    return value

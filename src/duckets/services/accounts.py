"""Read and update the household's account mappings and security names without committing."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TypeGuard

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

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
from duckets.models.portfolio import HoldingSnapshot, Security
from duckets.models.results import EngineRun
from duckets.services.valuation import latest_engine_run, value_account
from duckets.text import mask_numbers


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


def _source_label(account: Account, origins: set[tuple[int, str]]) -> str:
    if (account.id, "quicken") in origins:
        return "Quicken"
    if account.tracking_mode == "holdings" and (account.id, "snapshot") in origins:
        return "Snapshot"
    if account.tracking_mode == "transactions" or account.source == "quicken":
        return "Quicken"
    return "Hand-entered"


def _account_row(
    session: Session,
    account: Account,
    institution: str | None,
    run: EngineRun | None,
    today: date,
    origins: set[tuple[int, str]],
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
    )


def list_accounts(session: Session, today: date) -> list[AccountRow]:
    query = (
        select(Account, Institution.name)
        .outerjoin(Institution, Account.institution_id == Institution.id)
        .options(
            selectinload(Account.owners),
            selectinload(Account.sources).joinedload(AccountSource.bucket),
        )
        .order_by(Account.id)
    )
    run = latest_engine_run(session)
    origins = _holding_origins(session)
    return [
        _account_row(session, account, institution, run, today, origins)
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


def update_account(
    session: Session, account_id: int, changes: Mapping[str, object], today: date
) -> AccountRow:
    account = session.get(Account, account_id) if _sqlite_id(account_id) else None
    if account is None:
        raise LookupError("Account not found.")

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
                case "bucket_key":
                    if len(account.sources) != 1:
                        raise ValueError(
                            "Only an account with one source can change bucket. "
                            "Edit its sources instead."
                        )
                    if not isinstance(value, str):
                        raise ValueError("Unknown bucket.")
                    bucket = session.scalar(select(Bucket).where(Bucket.key == value))
                    if bucket is None:
                        raise ValueError("Unknown bucket.")
                    account.sources[0].bucket = bucket
                case _:
                    raise ValueError("Unknown account field.")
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
    )


def confirm_accounts(session: Session, account_ids: list[int]) -> int:
    accounts: list[Account] = []
    for account_id in dict.fromkeys(account_ids):
        account = session.get(Account, account_id) if _sqlite_id(account_id) else None
        if account is None:
            raise ValueError("An account to confirm was not found.")
        accounts.append(account)
    for account in accounts:
        account.mapping_confirmed = True
    session.flush()
    return len(accounts)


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

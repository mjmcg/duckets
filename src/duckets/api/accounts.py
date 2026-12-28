"""Accounts, mappings, and household settings."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from duckets.api.access import needs
from duckets.api.deps import get_session, today
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.api.hand_entry import _Sources
from duckets.api.inputs import DecimalText
from duckets.households.settings import read_settings
from duckets.importers.pipeline import change_time_zone, remove_snapshot_now
from duckets.models.access import Need
from duckets.models.household import reorder_buckets
from duckets.services import accounts, hand_entry
from duckets.services.accounts import _sqlite_id

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Owner(_Input):
    person_id: int
    share: DecimalText


class _AccountPatch(_Input):
    version: str
    name: str | None = None
    owners: list[_Owner] | None = None
    is_included: bool | None = None
    employer_id: int | None = None
    opening_mode: str | None = None
    access_rule: str | None = None
    notes: str | None = None
    kind: str | None = None
    plan_type: str | None = None
    tax_part: str | None = None
    beneficiary_id: int | None = None
    confirmed: bool | None = None
    sources: _Sources = Field(default=None)


class _SecurityPatch(_Input):
    name: str | None


class _BucketOrder(_Input):
    keys: list[str]


class _HouseholdSettings(_Input):
    concentration_threshold: DecimalText = Field(default=None)
    time_zone: str = Field(default=None)


@router.get("/accounts", dependencies=[needs(Need.READ)])
def list_accounts(session: DbSession) -> JSONResponse:
    return respond({"accounts": accounts.list_accounts(session, today(session))})


@router.patch("/accounts/{account_id}", dependencies=[needs(Need.WRITE)])
def update_account(account_id: int, patch: _AccountPatch, session: DbSession) -> JSONResponse:
    apart = {"version", "name", "owners", "sources"}
    changes = patch.model_dump(exclude_unset=True, exclude=apart)
    if "name" in patch.model_fields_set:
        changes["name"] = patch.name
    if "owners" in patch.model_fields_set:
        changes["owners"] = (
            [(owner.person_id, owner.share) for owner in patch.owners]
            if patch.owners is not None
            else None
        )
    mix = patch.sources
    if mix is not None and "tax_part" in changes:
        raise ValueError("Send either a tax type or the amounts, not both.")
    try:
        # In the write's own transaction, so nothing can change the account in between.
        if accounts.account_version(session, account_id) != patch.version:
            return error_response(
                409, "changed_since_opened", "This account has changed since you opened it."
            )
        if mix is not None:
            # The type first, because it decides which parts fit, and the check last. All or none.
            last = {"confirmed": changes.pop("confirmed")} if "confirmed" in changes else {}
            if changes:
                accounts.update_account(session, account_id, changes, today(session))
            parts = [
                hand_entry.SourceInput(part.kind, part.bucket_key, part.balance)
                for part in mix.sources
            ]
            hand_entry.replace_sources(session, account_id, parts, mix.provenance(), today(session))
            changes = last
        row = accounts.update_account(session, account_id, changes, today(session))
    except LookupError as error:
        raise HTTPException(404, "Account not found.") from error
    session.commit()
    return respond(row)


@router.delete(
    "/accounts/{account_id}/snapshots/{day}",
    dependencies=[needs(Need.WRITE)],
)
def remove_account_snapshot(account_id: int, day: date, session: DbSession) -> JSONResponse:
    if not _sqlite_id(account_id):
        return error_response(
            404,
            "nothing_to_remove",
            "No snapshot for that account on that day.",
        )
    try:
        result = remove_snapshot_now(session, account_id, day)
    except LookupError:
        return error_response(
            404,
            "nothing_to_remove",
            "No snapshot for that account on that day.",
        )
    session.commit()
    return respond({"removed": result.removed, "recalculated": result.recalculated})


@router.get("/securities", dependencies=[needs(Need.READ)])
def list_securities(session: DbSession) -> JSONResponse:
    return respond({"securities": accounts.list_securities(session)})


@router.patch("/securities/{security_id}", dependencies=[needs(Need.WRITE)])
def update_security(security_id: int, patch: _SecurityPatch, session: DbSession) -> JSONResponse:
    try:
        row = accounts.update_security(session, security_id, {"name": patch.name})
    except LookupError as error:
        raise HTTPException(404, "Security not found.") from error
    session.commit()
    return respond(row)


@router.put("/buckets/order", dependencies=[needs(Need.WRITE)])
def set_bucket_order(order: _BucketOrder, session: DbSession) -> JSONResponse:
    reorder_buckets(session, order.keys)
    keys = accounts.bucket_order(session)
    session.commit()
    return respond({"keys": keys})


@router.get("/settings/household", dependencies=[needs(Need.READ)])
def household_settings(session: DbSession) -> JSONResponse:
    return respond(_household_settings_response(session))


@router.put("/settings/household", dependencies=[needs(Need.ADMIN)])
def set_household_settings(settings: _HouseholdSettings, session: DbSession) -> JSONResponse:
    if "concentration_threshold" in settings.model_fields_set:
        accounts.set_concentration_threshold(session, settings.concentration_threshold)
    recalculated = True
    if "time_zone" in settings.model_fields_set:
        recalculated = change_time_zone(session, settings.time_zone)
    session.commit()
    return respond(_household_settings_response(session) | {"recalculated": recalculated})


def _household_settings_response(session: Session) -> dict[str, object]:
    settings = read_settings(session)
    return {
        "concentration_threshold": settings.concentration_threshold,
        "time_zone": settings.time_zone,
        "quicken_path_set": settings.quicken_path is not None,
        "finnhub_api_key_set": settings.finnhub_api_key is not None,
    }

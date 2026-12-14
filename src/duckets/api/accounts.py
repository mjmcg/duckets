"""Accounts, mappings, and household settings."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from duckets.api.deps import get_session, get_settings, today
from duckets.api.encode import respond
from duckets.api.inputs import DecimalText
from duckets.models.household import reorder_buckets
from duckets.services import accounts
from duckets.settings import Settings

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Owner(_Input):
    person_id: int
    share: DecimalText


class _AccountPatch(_Input):
    name: str | None = None
    owners: list[_Owner] | None = None
    is_included: bool | None = None
    employer_id: int | None = None
    opening_mode: str | None = None
    access_rule: str | None = None
    notes: str | None = None
    bucket_key: str | None = None


class _SecurityPatch(_Input):
    name: str | None


class _Confirm(_Input):
    account_ids: list[int]


class _BucketOrder(_Input):
    keys: list[str]


class _HouseholdSettings(_Input):
    concentration_threshold: DecimalText


@router.get("/accounts")
def list_accounts(session: DbSession, settings: AppSettings) -> JSONResponse:
    return respond({"accounts": accounts.list_accounts(session, today(settings))})


@router.patch("/accounts/{account_id}")
def update_account(
    account_id: int, patch: _AccountPatch, session: DbSession, settings: AppSettings
) -> JSONResponse:
    changes = patch.model_dump(exclude_unset=True, exclude={"name", "owners"})
    if "name" in patch.model_fields_set:
        changes["name"] = patch.name
    if "owners" in patch.model_fields_set:
        changes["owners"] = (
            [(owner.person_id, owner.share) for owner in patch.owners]
            if patch.owners is not None
            else None
        )
    try:
        row = accounts.update_account(session, account_id, changes, today(settings))
    except LookupError as error:
        raise HTTPException(404, "Account not found.") from error
    session.commit()
    return respond(row)


@router.get("/securities")
def list_securities(session: DbSession) -> JSONResponse:
    return respond({"securities": accounts.list_securities(session)})


@router.patch("/securities/{security_id}")
def update_security(security_id: int, patch: _SecurityPatch, session: DbSession) -> JSONResponse:
    try:
        row = accounts.update_security(session, security_id, {"name": patch.name})
    except LookupError as error:
        raise HTTPException(404, "Security not found.") from error
    session.commit()
    return respond(row)


@router.post("/accounts/confirm")
def confirm_accounts(confirm: _Confirm, session: DbSession) -> JSONResponse:
    count = accounts.confirm_accounts(session, confirm.account_ids)
    session.commit()
    return respond({"confirmed": count})


@router.put("/buckets/order")
def set_bucket_order(order: _BucketOrder, session: DbSession) -> JSONResponse:
    reorder_buckets(session, order.keys)
    keys = accounts.bucket_order(session)
    session.commit()
    return respond({"keys": keys})


@router.get("/settings/household")
def household_settings(session: DbSession) -> JSONResponse:
    return respond({"concentration_threshold": accounts.concentration_threshold(session)})


@router.put("/settings/household")
def set_household_settings(settings: _HouseholdSettings, session: DbSession) -> JSONResponse:
    value = accounts.set_concentration_threshold(session, settings.concentration_threshold)
    session.commit()
    return respond({"concentration_threshold": value})

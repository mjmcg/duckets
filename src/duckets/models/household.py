"""The household: people, institutions, buckets, accounts and their tax sources."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint, false, select, text
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from duckets.account_kinds import KINDS, PLAN_TYPES
from duckets.db.base import Base, Provenance, Timestamps
from duckets.db.types import Money, Quantity

TRACKING_MODES = ("transactions", "holdings")
OPENING_MODES = ("full_history", "quicken_lots")
SOURCE_KINDS = ("whole", "pre_tax", "roth", "after_tax")
LIABILITIES = "liabilities"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Household(Base):
    __tablename__ = "household"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    concentration_threshold: Mapped[Decimal] = mapped_column(
        Quantity, default=Decimal("0.10"), server_default=text("'0.10'")
    )
    uid: Mapped[str] = mapped_column(String(16), default="", server_default=text("''"))
    time_zone: Mapped[str] = mapped_column(
        String(64), default="America/New_York", server_default=text("'America/New_York'")
    )
    quicken_path: Mapped[str | None] = mapped_column(String(1024))
    finnhub_api_key: Mapped[str | None] = mapped_column(String(200))


class Person(Base):
    __tablename__ = "person"

    id: Mapped[int] = mapped_column(primary_key=True)
    household_id: Mapped[int] = mapped_column(ForeignKey("household.id"))
    name: Mapped[str] = mapped_column(String(200))
    birth_date: Mapped[date]
    planned_retirement: Mapped[date | None]
    is_dependent: Mapped[bool] = mapped_column(default=False, server_default=false())


class Institution(Provenance, Base):
    __tablename__ = "institution"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))


class Bucket(Base):
    __tablename__ = "bucket"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(32), unique=True)
    label: Mapped[str] = mapped_column(String(100))
    sort_order: Mapped[int]
    is_liability: Mapped[bool] = mapped_column(default=False)


class Account(Provenance, Timestamps, Base):
    __tablename__ = "account"
    __table_args__ = (
        UniqueConstraint("source", "source_ref"),
        CheckConstraint(_in("tracking_mode", TRACKING_MODES), name="tracking_mode"),
        CheckConstraint(_in("opening_mode", OPENING_MODES), name="opening_mode"),
        CheckConstraint(_in("kind", tuple(KINDS)), name="kind"),
        CheckConstraint(_in("plan_type", PLAN_TYPES), name="plan_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    institution_id: Mapped[int | None] = mapped_column(ForeignKey("institution.id"))
    employer_id: Mapped[int | None] = mapped_column(ForeignKey("employer.id"))
    name: Mapped[str] = mapped_column(String(200))
    imported_name: Mapped[str] = mapped_column(
        String(200), default=lambda context: context.get_current_parameters()["name"]
    )
    name_set_by_user: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Quicken's own word, refreshed on every read; only the engine goes by it.
    account_type: Mapped[str] = mapped_column(String(32))
    # Duckets' kind (account_kinds.py), which a person can change. None: nobody knows yet.
    kind: Mapped[str | None] = mapped_column(String(16))
    plan_type: Mapped[str | None] = mapped_column(String(16))
    beneficiary_id: Mapped[int | None] = mapped_column(ForeignKey("person.id"))
    cost_basis_method: Mapped[str | None] = mapped_column(String(32))
    is_closed: Mapped[bool] = mapped_column(default=False)
    is_included: Mapped[bool] = mapped_column(default=True)
    tracking_mode: Mapped[str] = mapped_column(String(16))
    mapping_confirmed: Mapped[bool] = mapped_column(default=False, server_default=false())
    opening_mode: Mapped[str] = mapped_column(
        String(16), default="full_history", server_default=text("'full_history'")
    )
    notes: Mapped[str | None]
    access_rule: Mapped[str | None]

    owners: Mapped[list[AccountOwner]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )
    sources: Mapped[list[AccountSource]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )


class AccountOwner(Base):
    __tablename__ = "account_owner"

    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"), primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"), primary_key=True)
    share: Mapped[Decimal] = mapped_column(Quantity)

    account: Mapped[Account] = relationship(back_populates="owners")
    person: Mapped[Person] = relationship()


class AccountSource(Provenance, Base):
    """The part of an account with one tax treatment, placed in one bucket."""

    __tablename__ = "account_source"
    __table_args__ = (
        UniqueConstraint("source", "source_ref"),
        CheckConstraint(_in("kind", SOURCE_KINDS), name="kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"))
    bucket_id: Mapped[int] = mapped_column(ForeignKey("bucket.id"))
    kind: Mapped[str] = mapped_column(String(16))
    balance: Mapped[Decimal | None] = mapped_column(Money)

    account: Mapped[Account] = relationship(back_populates="sources")
    bucket: Mapped[Bucket] = relationship()


def validate_owner_shares(account: Account, exclude: Collection[object] = ()) -> None:
    """An owned account's shares must total exactly 1. An account with no owners yet is allowed
    (it is waiting for the household to map it). Owners in exclude (being deleted) don't count."""
    owners = [o for o in account.owners if o not in exclude]
    if not owners:
        return
    total = sum((o.share for o in owners), Decimal(0))
    if total != 1:
        raise ValueError(f"ownership shares of account {account.name!r} total {total}, not 1")


def reorder_buckets(session: Session, keys_in_order: list[str]) -> None:
    """Set the household's bucket order. Liabilities always stay last."""
    buckets = {b.key: b for b in session.scalars(select(Bucket))}
    movable = {k for k in buckets if k != LIABILITIES}
    if len(keys_in_order) != len(set(keys_in_order)) or set(keys_in_order) != movable:
        raise ValueError(f"bucket order must list each of {sorted(movable)} exactly once")
    for position, key in enumerate(keys_in_order, 1):
        buckets[key].sort_order = position
    buckets[LIABILITIES].sort_order = len(keys_in_order) + 1
    session.flush()

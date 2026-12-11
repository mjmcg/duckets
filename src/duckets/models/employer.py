"""Employers, equity awards and their tranches, deferred compensation plans and payouts."""

from __future__ import annotations

from collections.abc import Collection
from datetime import date
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from duckets.db.base import Base, Provenance
from duckets.db.types import Money, Quantity
from duckets.models.household import _in

AWARD_TYPES = ("rsu", "psu", "sar", "option", "espp")
STRIKE_TYPES = ("sar", "option")
TRANCHE_STATUSES = ("unvested", "vested", "released", "exercised", "forfeited")


class Employer(Base):
    __tablename__ = "employer"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    security_id: Mapped[int | None] = mapped_column(ForeignKey("security.id"))


class EquityAward(Provenance, Base):
    __tablename__ = "equity_award"
    __table_args__ = (
        UniqueConstraint("source", "source_ref"),
        CheckConstraint(_in("award_type", AWARD_TYPES), name="award_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"))
    employer_id: Mapped[int] = mapped_column(ForeignKey("employer.id"))
    award_type: Mapped[str] = mapped_column(String(8))
    grant_date: Mapped[date]
    units: Mapped[Decimal] = mapped_column(Quantity)
    strike: Mapped[Decimal | None] = mapped_column(Money)
    expires: Mapped[date | None]
    notes: Mapped[str | None]

    tranches: Mapped[list[AwardTranche]] = relationship(
        back_populates="award", cascade="all, delete-orphan", order_by="AwardTranche.vest_date"
    )


class AwardTranche(Base):
    __tablename__ = "award_tranche"
    __table_args__ = (CheckConstraint(_in("status", TRANCHE_STATUSES), name="status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    award_id: Mapped[int] = mapped_column(ForeignKey("equity_award.id"))
    vest_date: Mapped[date]
    units: Mapped[Decimal] = mapped_column(Quantity)
    status: Mapped[str] = mapped_column(String(16))

    award: Mapped[EquityAward] = relationship(back_populates="tranches")


class DeferredCompPlan(Provenance, Base):
    """Balance is hand-entered, or tracked in an imported account; exactly one of the two."""

    __tablename__ = "deferred_comp_plan"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("person.id"))
    employer_id: Mapped[int] = mapped_column(ForeignKey("employer.id"))
    name: Mapped[str] = mapped_column(String(200))
    balance: Mapped[Decimal | None] = mapped_column(Money)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("account.id"))
    payout_trigger: Mapped[str | None]

    payouts: Mapped[list[DeferredCompPayout]] = relationship(
        back_populates="plan", cascade="all, delete-orphan", order_by="DeferredCompPayout.year"
    )


class DeferredCompPayout(Base):
    __tablename__ = "deferred_comp_payout"
    __table_args__ = (UniqueConstraint("plan_id", "year"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("deferred_comp_plan.id"))
    year: Mapped[int]
    amount: Mapped[Decimal] = mapped_column(Money)

    plan: Mapped[DeferredCompPlan] = relationship(back_populates="payouts")


def validate_award(award: EquityAward, exclude: Collection[object] = ()) -> None:
    if award.award_type in STRIKE_TYPES and award.strike is None:
        raise ValueError(f"a {award.award_type} award needs a strike price")
    if award.award_type not in STRIKE_TYPES and award.strike is not None:
        raise ValueError(f"a {award.award_type} award has no strike price")
    total = sum((t.units for t in award.tranches if t not in exclude), Decimal(0))
    if award.units is not None and total > award.units:
        raise ValueError(f"tranches total {total} units, more than the award's {award.units}")


def validate_deferred_comp(plan: DeferredCompPlan) -> None:
    if (plan.balance is None) == (plan.account_id is None):
        raise ValueError("a deferred comp plan needs either a balance or an account, not both")

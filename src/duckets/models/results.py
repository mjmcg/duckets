"""Stored engine runs, account valuations, diagnostics and reconciliation."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from duckets.db.base import Base
from duckets.db.types import Money, Quantity, UtcDateTime
from duckets.models.household import _in

ENGINE_RUN_STATUSES = ("running", "ok", "failed")
RECONCILIATION_STATUSES = (
    "match",
    "units_differ",
    "cost_differ",
    "only_in_quicken",
    "only_in_engine",
)


class EngineRun(Base):
    __tablename__ = "engine_run"
    __table_args__ = (CheckConstraint(_in("status", ENGINE_RUN_STATUSES), name="status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    as_of: Mapped[date]
    status: Mapped[str] = mapped_column(String(16))
    import_run_id: Mapped[int | None] = mapped_column(ForeignKey("import_run.id"))
    summary: Mapped[str | None] = mapped_column(Text)


class AccountValuation(Base):
    __tablename__ = "account_valuation"
    __table_args__ = (UniqueConstraint("engine_run_id", "account_id", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    engine_run_id: Mapped[int] = mapped_column(ForeignKey("engine_run.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"))
    date: Mapped[date]
    cash: Mapped[Decimal] = mapped_column(Money)
    market_value: Mapped[Decimal] = mapped_column(Money)
    cost_basis: Mapped[Decimal] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String(24))


class EngineDiagnostic(Base):
    __tablename__ = "engine_diagnostic"

    id: Mapped[int] = mapped_column(primary_key=True)
    engine_run_id: Mapped[int] = mapped_column(ForeignKey("engine_run.id"))
    code: Mapped[str] = mapped_column(String(48))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("account.id"))
    subject: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)


class ReconciliationRow(Base):
    """A holdings comparison for one security, or for cash when security_id is NULL."""

    __tablename__ = "reconciliation_row"
    __table_args__ = (CheckConstraint(_in("status", RECONCILIATION_STATUSES), name="status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    engine_run_id: Mapped[int] = mapped_column(ForeignKey("engine_run.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"))
    security_id: Mapped[int | None] = mapped_column(ForeignKey("security.id"))
    quicken_units: Mapped[Decimal | None] = mapped_column(Quantity)
    engine_units: Mapped[Decimal | None] = mapped_column(Quantity)
    quicken_cost: Mapped[Decimal | None] = mapped_column(Money)
    engine_cost: Mapped[Decimal | None] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String(24))

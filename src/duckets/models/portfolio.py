"""Securities, prices, activities, lots, holdings and import runs."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    literal_column,
)
from sqlalchemy.orm import Mapped, mapped_column

from duckets.db.base import Base, Provenance, Timestamps
from duckets.db.types import Money, Quantity, UtcDateTime
from duckets.models.household import _in

SECURITY_TYPES = ("stock", "etf", "mutual_fund", "bond", "cash", "collective_fund", "other")
ACTIVITY_TYPES = (
    "buy", "sell", "dividend", "reinvest", "interest", "deposit", "withdrawal", "transfer_in",
    "transfer_out", "split", "fee", "tax", "add_shares", "remove_shares", "other",
    "return_of_capital", "capital_gain", "short_sell", "buy_to_cover",
)  # fmt: skip
LOT_ORIGINS = ("quicken", "snapshot", "engine")
IMPORT_STATUSES = ("running", "ok", "failed", "undone")
IMPORT_CHANGE_ACTIONS = ("add", "change", "remove")


class Security(Provenance, Base):
    __tablename__ = "security"
    __table_args__ = (
        UniqueConstraint("source", "source_ref"),
        CheckConstraint(_in("security_type", SECURITY_TYPES), name="security_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str | None] = mapped_column(String(32))
    quote_symbol: Mapped[str | None] = mapped_column(String(32))
    cusip: Mapped[str | None] = mapped_column(String(12))
    name: Mapped[str] = mapped_column(String(200))
    imported_name: Mapped[str] = mapped_column(
        String(200), default=lambda context: context.get_current_parameters()["name"]
    )
    name_set_by_user: Mapped[bool] = mapped_column(default=False, server_default=false())
    security_type: Mapped[str] = mapped_column(String(16))
    currency: Mapped[str] = mapped_column(String(3), default="USD")


class Price(Base):
    __tablename__ = "price"
    __table_args__ = (UniqueConstraint("security_id", "date", "provider"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("security.id"))
    date: Mapped[date]
    close: Mapped[Decimal] = mapped_column(Money)
    provider: Mapped[str] = mapped_column(String(32))
    fetched_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Activity(Provenance, Timestamps, Base):
    __tablename__ = "activity"
    __table_args__ = (
        UniqueConstraint("source", "source_ref"),
        CheckConstraint(_in("activity_type", ACTIVITY_TYPES), name="activity_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"))
    security_id: Mapped[int | None] = mapped_column(ForeignKey("security.id"))
    date: Mapped[date]
    activity_type: Mapped[str] = mapped_column(String(24))
    subtype: Mapped[str | None] = mapped_column(String(24))
    quantity: Mapped[Decimal | None] = mapped_column(Quantity)
    unit_price: Mapped[Decimal | None] = mapped_column(Money)
    amount: Mapped[Decimal | None] = mapped_column(Money)
    fee: Mapped[Decimal | None] = mapped_column(Money)
    transfer_pair_id: Mapped[int | None] = mapped_column(ForeignKey("activity.id"))
    memo: Mapped[str | None]
    payee: Mapped[str | None] = mapped_column(Text)
    is_placeholder: Mapped[bool] = mapped_column(default=False, server_default=false())
    acquired: Mapped[date | None]
    edited_fields: Mapped[str] = mapped_column(Text, server_default="[]")


class SourceTransaction(Base):
    """The source's latest transaction values, independent of register edits."""

    __tablename__ = "source_transaction"
    __table_args__ = (
        UniqueConstraint("source", "source_ref"),
        CheckConstraint(_in("state", ("linked", "deleted", "ignored", "held")), name="state"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    source_ref: Mapped[str] = mapped_column(String(128))
    account_ref: Mapped[str] = mapped_column(String(128))
    values: Mapped[str] = mapped_column(Text)
    activity_id: Mapped[int | None] = mapped_column(ForeignKey("activity.id"), index=True)
    state: Mapped[str] = mapped_column(String(16))


class Category(Base):
    __tablename__ = "category"
    __table_args__ = (
        Index(
            "uq_category_parent_name",
            func.coalesce(literal_column("parent_id"), 0),
            literal_column("name").collate("NOCASE"),
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    name_set_by_user: Mapped[bool] = mapped_column(default=False, server_default=false())


class SourceCategory(Base):
    __tablename__ = "source_category"
    __table_args__ = (UniqueConstraint("source", "source_ref"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    source_ref: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(200))
    parent_ref: Mapped[str | None] = mapped_column(String(128))
    category_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    category_set_by_user: Mapped[bool] = mapped_column(default=False, server_default=false())


class ActivityLine(Base):
    __tablename__ = "activity_line"
    __table_args__ = (UniqueConstraint("activity_id", "sequence"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    activity_id: Mapped[int] = mapped_column(ForeignKey("activity.id"))
    sequence: Mapped[int]
    category_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    amount: Mapped[Decimal | None] = mapped_column(Money)
    is_transfer: Mapped[bool]


class Tag(Base):
    __tablename__ = "tag"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100, collation="NOCASE"), unique=True)


class SourceTag(Base):
    __tablename__ = "source_tag"
    __table_args__ = (UniqueConstraint("source", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(100, collation="NOCASE"))
    tag_id: Mapped[int | None] = mapped_column(ForeignKey("tag.id"))


class ActivityTag(Base):
    __tablename__ = "activity_tag"

    activity_id: Mapped[int] = mapped_column(ForeignKey("activity.id"), primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tag.id"), primary_key=True)


class LotAssignment(Base):
    """The quantity sold by an activity from a purchase activity's lot."""

    __tablename__ = "lot_assignment"
    __table_args__ = (UniqueConstraint("activity_id", "lot_activity_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    activity_id: Mapped[int] = mapped_column(ForeignKey("activity.id"))
    lot_activity_id: Mapped[int] = mapped_column(ForeignKey("activity.id"))
    quantity: Mapped[Decimal] = mapped_column(Quantity)


class PositionMethod(Base):
    """A holding's cost-basis method, overriding the account's."""

    __tablename__ = "position_method"

    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"), primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("security.id"), primary_key=True)
    method: Mapped[str] = mapped_column(String(24))


class Lot(Provenance, Base):
    """A tax lot. Quicken's, a snapshot's and the engine's lots are kept side by side."""

    __tablename__ = "lot"
    __table_args__ = (
        UniqueConstraint("source", "source_ref"),
        CheckConstraint(_in("origin", LOT_ORIGINS), name="origin"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"))
    security_id: Mapped[int] = mapped_column(ForeignKey("security.id"))
    origin: Mapped[str] = mapped_column(String(16))
    acquired: Mapped[date]
    quantity: Mapped[Decimal] = mapped_column(Quantity)
    cost_basis: Mapped[Decimal] = mapped_column(Money)
    open_quantity: Mapped[Decimal] = mapped_column(Quantity)


class HoldingSnapshot(Base):
    """Units held in an account on a date. security_id NULL is the account's cash."""

    __tablename__ = "holding_snapshot"
    __table_args__ = (
        CheckConstraint(_in("origin", LOT_ORIGINS), name="origin"),
        # NULLs are distinct in a plain UNIQUE, so cash rows need the COALESCE.
        Index(
            "uq_holding_snapshot_key",
            "account_id",
            func.coalesce(literal_column("security_id"), 0),
            "date",
            "origin",
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"))
    security_id: Mapped[int | None] = mapped_column(ForeignKey("security.id"))
    date: Mapped[date]
    quantity: Mapped[Decimal] = mapped_column(Quantity)
    cost_basis: Mapped[Decimal | None] = mapped_column(Money)
    market_value: Mapped[Decimal | None] = mapped_column(Money)
    origin: Mapped[str] = mapped_column(String(16))


class ImportRun(Base):
    """One run of an importer. file_label is a display name, never a full path."""

    __tablename__ = "import_run"
    __table_args__ = (CheckConstraint(_in("status", IMPORT_STATUSES), name="status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    file_label: Mapped[str | None] = mapped_column(String(200))
    added: Mapped[int] = mapped_column(default=0)
    changed: Mapped[int] = mapped_column(default=0)
    removed: Mapped[int] = mapped_column(default=0)
    status: Mapped[str] = mapped_column(String(16))
    summary: Mapped[str | None]
    undoable: Mapped[bool] = mapped_column(default=False, server_default=false())


class ImportChange(Base):
    """A row's first touch, before-image and key written for Undo conflict checks."""

    __tablename__ = "import_change"
    __table_args__ = (
        CheckConstraint(_in("action", IMPORT_CHANGE_ACTIONS), name="action"),
        Index("ix_import_change_table_row_key", "table", "row_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    import_run_id: Mapped[int] = mapped_column(ForeignKey("import_run.id"), index=True)
    table: Mapped[str] = mapped_column(String(64))
    row_key: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(String(16))
    before: Mapped[str | None] = mapped_column(Text)
    # Also stores the written link fields when an import changes a taxonomy link.
    added_key: Mapped[str | None] = mapped_column(Text)

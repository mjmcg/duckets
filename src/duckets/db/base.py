"""Declarative base and shared mixins."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import MetaData, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column

from duckets.db.types import UtcDateTime, utcnow

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class Timestamps:
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, onupdate=utcnow)


class Provenance:
    """Where a record came from. Imports set source and source_ref; hand entry sets the rest.

    (source, source_ref) is unique, so a re-import updates instead of duplicating. Hand-entered
    rows have source_ref NULL, and SQLite treats NULLs as distinct, so they can repeat.
    """

    source: Mapped[str] = mapped_column(String(32))
    source_ref: Mapped[str | None] = mapped_column(String(128))
    source_note: Mapped[str | None]
    as_of: Mapped[date | None]
    last_checked: Mapped[date | None]

    @declared_attr.directive
    def __table_args__(cls):
        return (UniqueConstraint("source", "source_ref"),)

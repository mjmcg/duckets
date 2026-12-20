"""Install and household access principals."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from sqlalchemy import CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from duckets.db.base import Base


class Need(StrEnum):
    PUBLIC = "public"
    SIGNED_IN = "signed_in"
    READ = "read"
    WRITE = "write"
    OWNER = "owner"
    ADMIN = "admin"


class Role(StrEnum):
    OWNER = "owner"
    MEMBER = "member"
    VIEW_ONLY = "view_only"


class NotAllowed(Exception):
    code = "not_allowed"


class Membership(Base):
    __tablename__ = "membership"

    user_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    role: Mapped[str] = mapped_column(String(16))
    viewer_until: Mapped[date | None]
    created_at: Mapped[str] = mapped_column(String(32))

    __table_args__ = (
        CheckConstraint(
            "length(user_id) = 16 AND user_id NOT GLOB '*[^0-9a-f]*'",
            name="user_id",
        ),
        CheckConstraint("role IN ('owner', 'member', 'view_only')", name="role"),
    )


class InstallAdmin(Base):
    __tablename__ = "install_admin"

    user_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    added_at: Mapped[str] = mapped_column(String(32))

    __table_args__ = (
        CheckConstraint(
            "length(user_id) = 16 AND user_id NOT GLOB '*[^0-9a-f]*'",
            name="user_id",
        ),
    )


class Invite(Base):
    __tablename__ = "invite"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    email_key: Mapped[str] = mapped_column(String(254))
    role: Mapped[str] = mapped_column(String(16))
    viewer_until: Mapped[date | None]
    created_by: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[str] = mapped_column(String(32))
    used_at: Mapped[str | None] = mapped_column(String(32))

    __table_args__ = (
        CheckConstraint(
            "length(id) = 16 AND id NOT GLOB '*[^0-9a-f]*'",
            name="id",
        ),
        CheckConstraint("role IN ('owner', 'member', 'view_only')", name="role"),
        CheckConstraint("length(code_hash) = 64", name="code_hash"),
    )


@dataclass(frozen=True)
class Principal:
    user_id: str
    session_id: str
    is_admin: bool
    role: Role | None

"""Write a household's security log. The install's is in `auth/directory.py`."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import insert
from sqlalchemy.orm import Session

from duckets.db.types import utcnow
from duckets.models import SecurityEvent


@dataclass(frozen=True)
class Actor:
    id: str
    name: str
    session_id: str | None
    device: str


# A command on the server, where nobody signs in, or Duckets itself (detail `automatic`).
MAINTENANCE = object()


def record_household(
    session: Session,
    actor: Actor | object,
    action: str,
    *,
    subject_id: str | None = None,
    subject_name: str | None = None,
    detail: str | None = None,
) -> None:
    """Add one row, in the caller's transaction. Never pass an email: this log holds none."""
    if actor is not MAINTENANCE and not isinstance(actor, Actor):
        raise ValueError("a security event needs an actor")
    who = (
        {
            "actor_kind": "user",
            "actor_id": actor.id,
            "actor_name": actor.name,
            "session_id": actor.session_id,
            "device": actor.device,
        }
        if isinstance(actor, Actor)
        else {"actor_kind": "maintenance"}
    )
    # Written now, not at the commit: a failure must come before anything else is saved.
    session.execute(
        insert(SecurityEvent).values(
            at=utcnow().isoformat(timespec="microseconds"),
            action=action,
            subject_id=subject_id,
            subject_name=subject_name,
            detail=detail,
            **who,
        )
    )

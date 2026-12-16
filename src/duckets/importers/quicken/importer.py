"""Pass a Quicken read through Statement, resolve, and commit."""

from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from duckets.db.base import utcnow
from duckets.importers import commit as commit_stage
from duckets.importers.denylist import add_account_numbers
from duckets.importers.resolve import resolve
from duckets.models.portfolio import ImportRun

from .reader import QuickenData
from .statement import quicken_statement


def import_quicken(
    session: Session,
    data: QuickenData,
    *,
    file_label: str,
    read_at: datetime,
    denylist: Path | None,
) -> ImportRun:
    """Import without taking ownership of the caller's transaction."""
    started_at = utcnow()
    try:
        denylist_added = (
            add_account_numbers(denylist, [a.account_number for a in data.accounts])
            if denylist is not None
            else 0
        )
        statement = quicken_statement(data, read_at.date())
        plan = resolve(session, statement)
    except Exception as error:
        return commit_stage.record_failed_run(
            session, source="quicken", file_label=file_label, started_at=started_at, error=error
        )
    return commit_stage.commit(
        session,
        plan,
        file_label=file_label,
        started_at=started_at,
        fetched_at=read_at,
        denylist_added=denylist_added,
    )

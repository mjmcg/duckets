"""People, role, invite and recovery operations."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from duckets.auth.directory import (
    EmailTaken,
    InvalidEmail,
    UnknownUser,
    User,
    UserDirectory,
    _require_session,
    record_install,
    validated_email_key,
)
from duckets.auth.passkeys import Passkey
from duckets.auth.sessions import SessionRecord, SessionStore
from duckets.households.errors import HouseholdUnavailable, UnknownHousehold
from duckets.households.registry import HouseholdRegistry, OpenHousehold
from duckets.households.settings import household_today
from duckets.models.access import NotAllowed, Principal, Role
from duckets.services.security_log import Actor, record_household

ADMIN_CHANGE_WAIT_SECONDS = 30
_TOKEN_LIFETIME = timedelta(hours=24)


class WriteAdmission(Protocol):
    def release(self) -> None: ...


class _NoWriteAdmission:
    def release(self) -> None:
        pass


class _AdmissionLease:
    def __init__(self, admission: WriteAdmission) -> None:
        self._admission = admission
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._admission.release()


def _no_write_admission(_household: OpenHousehold) -> WriteAdmission:
    return _NoWriteAdmission()


def _admit_households(
    households: list[OpenHousehold],
    admit: Callable[[OpenHousehold], WriteAdmission],
) -> list[tuple[OpenHousehold, WriteAdmission]]:
    admitted = []
    try:
        for household in households:
            admitted.append((household, _AdmissionLease(admit(household))))
    except BaseException:
        for _household, admission in admitted:
            admission.release()
        raise
    return admitted


@contextmanager
def _admitted_writing(
    household: OpenHousehold,
    admission: WriteAdmission,
    *,
    timeout: float | None = 30,
) -> Iterator[None]:
    taken = False
    try:
        with household.writing(timeout=timeout):
            admission.release()
            taken = True
            yield
    finally:
        if not taken:
            admission.release()


@contextmanager
def _household_writers(
    households: list[OpenHousehold],
    admit: Callable[[OpenHousehold], WriteAdmission],
) -> Iterator[None]:
    admissions = _admit_households(households, admit)
    try:
        with ExitStack() as stack:
            for household, admission in admissions:
                stack.enter_context(_admitted_writing(household, admission))
            yield
    finally:
        for _household, admission in admissions:
            admission.release()


class InvalidReset(Exception):
    code = "reset_invalid"


class AlreadyInHousehold(Exception):
    code = "already_in_household"


class AccessChanged(Exception):
    code = "access_changed"


class InvalidAccessInput(Exception):
    code = "invalid"

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class UnknownPerson(Exception):
    code = "unknown_user"


class InvalidInvite(Exception):
    code = "invite_invalid"


class SignInFirst(Exception):
    code = "sign_in_first"


@dataclass(frozen=True)
class ResetGrant:
    token: str
    user_id: str
    email: str
    created_by: str
    expires_at: datetime


@dataclass(frozen=True)
class InviteGrant:
    id: str
    token: str
    code: str
    email: str
    role: Role
    viewer_until: date | None
    expires_at: datetime


@dataclass(frozen=True)
class InviteDetails:
    household_id: str
    household_name: str
    email: str
    role: Role
    viewer_until: date | None
    created_by: str
    invite_id: str


@dataclass(frozen=True)
class AdminInviteDetails:
    email: str
    created_by: str
    invite_id: str
    code: str


@dataclass(frozen=True)
class AdminInviteGrant:
    id: str
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class HouseholdAuthority:
    is_admin: bool
    role: Role | None
    viewer_until: date | str | None
    has_directory_link: bool


def effective_household_authority(
    session: Session,
    directory: UserDirectory,
    household_id: str,
    user: User,
) -> HouseholdAuthority:
    membership = (
        session.execute(
            text(
                """
                SELECT role, viewer_until
                FROM membership
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user.id},
        )
        .mappings()
        .first()
    )
    has_directory_link = household_id in directory.household_ids(user.id)
    if membership is None or (not user.is_admin and not has_directory_link):
        role = None
        viewer_until = None
    else:
        role = Role(membership["role"])
        viewer_until = membership["viewer_until"]
    return HouseholdAuthority(
        is_admin=user.is_admin,
        role=role,
        viewer_until=viewer_until,
        has_directory_link=has_directory_link,
    )


def create_admin_invite(
    directory: UserDirectory,
    *,
    approver: str,
    approver_session: str,
    email: str,
) -> AdminInviteGrant:
    try:
        email_value = validated_email_key(email)
    except InvalidEmail:
        raise InvalidAccessInput("The request isn't valid.") from None
    existing = directory.find(email_value)
    if existing is not None and existing.is_admin:
        raise AlreadyInHousehold()
    now = datetime.now(UTC)
    invite_id = secrets.token_hex(8)
    code = secrets.token_urlsafe(32)
    expires_at = now + _TOKEN_LIFETIME
    with directory.transaction() as connection:
        _require_admin(connection, approver, approver_session)
        connection.exec_driver_sql(
            """
            INSERT INTO admin_invite
                (id, code_hash, email_key, created_by, expires_at, used_at)
            VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (
                invite_id,
                token_hash(code),
                email_value,
                approver,
                _stamp(expires_at),
            ),
        )
        record_install(
            connection,
            "admin_invite_created",
            by_session=approver_session,
            subject_email=email_value,
        )
    return AdminInviteGrant(invite_id, f"admin.{code}", expires_at)


def list_admin_invites(directory: UserDirectory) -> list[dict[str, object]]:
    with directory.read() as connection:
        rows = connection.exec_driver_sql(
            """
            SELECT id, email_key AS email, expires_at
            FROM admin_invite
            WHERE used_at IS NULL AND expires_at > ?
            ORDER BY expires_at, id
            """,
            (_stamp(datetime.now(UTC)),),
        )
        return [dict(row) for row in rows.mappings()]


def revoke_admin_invite(
    directory: UserDirectory,
    *,
    approver: str,
    approver_session: str,
    invite_id: str,
) -> bool:
    with directory.transaction() as connection:
        _require_admin(connection, approver, approver_session)
        now = _stamp(datetime.now(UTC))
        email = connection.exec_driver_sql(
            """
            UPDATE admin_invite
            SET used_at = ?
            WHERE id = ? AND used_at IS NULL AND expires_at > ?
            RETURNING email_key
            """,
            (now, invite_id, now),
        ).scalar_one_or_none()
        if email is None:
            return False
        record_install(
            connection,
            "admin_invite_removed",
            by_session=approver_session,
            subject_email=email,
        )
    return True


def read_admin_invite(
    directory: UserDirectory,
    token: str,
) -> AdminInviteDetails:
    if not token.startswith("admin."):
        raise InvalidInvite()
    code = token.removeprefix("admin.")
    if not code:
        raise InvalidInvite()
    with directory.read() as connection:
        row = (
            connection.exec_driver_sql(
                """
                SELECT id, email_key, created_by
                FROM admin_invite
                WHERE code_hash = ?
                  AND used_at IS NULL
                  AND expires_at > ?
                """,
                (token_hash(code), _stamp(datetime.now(UTC))),
            )
            .mappings()
            .first()
        )
    if row is None:
        raise InvalidInvite()
    return AdminInviteDetails(
        email=row["email_key"],
        created_by=row["created_by"],
        invite_id=row["id"],
        code=code,
    )


def accept_admin_invite(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    token: str,
    *,
    signed_user_id: str | None,
    session_id: str | None,
    device: str,
    display_name: str | None,
    password_hash: str | None,
) -> tuple[str, bool]:
    """Make the invited person an Admin. `session_id` is None for someone new."""
    invite = read_admin_invite(directory, token)
    with (
        registry.changing_admins(ADMIN_CHANGE_WAIT_SECONDS),
        directory.transaction() as connection,
    ):
        if not _is_admin(connection, invite.created_by):
            raise NotAllowed()
        user_id = connection.exec_driver_sql(
            "SELECT id FROM user WHERE email = ?",
            (invite.email,),
        ).scalar_one_or_none()
        if signed_user_id != user_id:
            raise SignInFirst()
        if session_id is not None:
            _require_session(connection, user_id, session_id)
        created = user_id is None
        if created and (display_name is None or password_hash is None):
            raise InvalidAccessInput("Enter a display name and password.")
        now = _stamp(datetime.now(UTC))
        consumed = connection.exec_driver_sql(
            """
            UPDATE admin_invite
            SET used_at = ?
            WHERE id = ? AND used_at IS NULL AND code_hash = ?
              AND expires_at > ?
            """,
            (now, invite.invite_id, token_hash(invite.code), now),
        )
        if consumed.rowcount != 1:
            raise InvalidInvite()
        if created:
            user_id = directory.create_user(
                invite.email,
                display_name,
                password_hash=password_hash,
                connection=connection,
            )
        was_admin = _is_admin(connection, user_id)
        directory._set_admin(connection, user_id, True)
        if not was_admin:
            record_install(
                connection,
                "admin_added",
                by_session=session_id,
                by_user=user_id,
                device=device,
                subject_id=user_id,
                detail="invite",
            )
    return user_id, created


def list_people(session: Session, directory: UserDirectory) -> list[dict[str, object]]:
    memberships = (
        session.execute(text("SELECT user_id, role, viewer_until FROM membership")).mappings().all()
    )
    people = {}
    for row in memberships:
        user = directory.get(row["user_id"])
        if user is None:
            continue
        people[user.id] = {
            "id": user.id,
            "email": user.email,
            "display_name": user.display_name,
            "role": row["role"],
            "viewer_until": row["viewer_until"],
        }
    for user in directory.list_users():
        if not user.is_admin:
            continue
        people[user.id] = {
            "id": user.id,
            "email": user.email,
            "display_name": user.display_name,
            "role": "admin",
            "viewer_until": None,
        }
    return sorted(people.values(), key=lambda person: person["display_name"].casefold())


def set_admin(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    *,
    approver: str,
    approver_session: str,
    user_id: str,
    value: bool,
) -> None:
    with (
        registry.changing_admins(ADMIN_CHANGE_WAIT_SECONDS),
        directory.transaction() as connection,
    ):
        if not _is_admin(connection, approver):
            raise NotAllowed()
        _require_session(connection, approver, approver_session)
        was_admin = _is_admin(connection, user_id)
        directory._set_admin(connection, user_id, value)
        if was_admin != value:
            record_install(
                connection,
                "admin_added" if value else "admin_removed",
                by_session=approver_session,
                subject_id=user_id,
            )


def delete_account(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    *,
    approver: str,
    approver_session: str,
    user_id: str,
    confirmed: bool,
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
) -> None:
    from duckets.api.access import ConfirmRequired  # That module imports this one.

    with registry.changing_admins(ADMIN_CHANGE_WAIT_SECONDS):
        with directory.read() as connection:
            scope = set(_target_household_ids(registry, connection, user_id))
        try:
            households = [
                registry.open(household_id)
                for household_id in registry.ids()
                if household_id in scope
            ]
            with (
                _household_writers(households, admit),
                directory.transaction() as connection,
            ):
                # Every refusal comes before the first household changes.
                if not _is_admin(connection, approver):
                    raise NotAllowed()
                _require_session(connection, approver, approver_session)
                directory._require_another_admin(connection, user_id)
                if set(_target_household_ids(registry, connection, user_id)) != {
                    household.id for household in households
                }:
                    raise NotAllowed()
                # Read here, not in the route: they may have become an Admin during the wait.
                if not confirmed and _is_admin(connection, user_id):
                    raise ConfirmRequired()
                with ExitStack() as stack:
                    sessions = [
                        stack.enter_context(household.factory()) for household in households
                    ]
                    actor = _actor(connection, approver_session)
                    name = connection.exec_driver_sql(
                        "SELECT display_name FROM user WHERE id = ?", (user_id,)
                    ).scalar_one()
                    for session in sessions:
                        _delete_account_from_household(session, user_id, actor, name)
                    record_install(
                        connection,
                        "account_deleted",
                        by_session=approver_session,
                        subject_id=user_id,
                    )
                    directory.delete_user(user_id, connection=connection)
                    # Nothing is saved until every delete has worked.
                    with _household_storage():
                        for session in sessions:
                            session.commit()
        except (OSError, SQLAlchemyError):
            raise HouseholdUnavailable() from None


@contextmanager
def _household_storage() -> Iterator[None]:
    """Name a household's failure here; the directory would take a locked one for its own."""
    try:
        yield
    except (OSError, SQLAlchemyError):
        raise HouseholdUnavailable() from None


def _actor(connection: Connection, session_id: str) -> Actor:
    row = connection.exec_driver_sql(
        """
        SELECT u.id, u.display_name, s.id, s.device
        FROM session AS s
        JOIN user AS u ON u.id = s.user_id
        WHERE s.id = ?
        """,
        (session_id,),
    ).one()
    return Actor(*row)


def _delete_account_from_household(session: Session, user_id: str, actor: Actor, name: str) -> None:
    with _household_storage():
        removed = session.execute(
            text("DELETE FROM membership WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
        if removed.rowcount == 1:
            record_household(session, actor, "user_removed", subject_id=user_id, subject_name=name)


def create_invite(
    session: Session,
    directory: UserDirectory,
    household_id: str,
    principal: Principal,
    email: str,
    role_value: str,
    viewer_until: date | None,
) -> InviteGrant:
    try:
        email_value = validated_email_key(email)
        role = Role(role_value)
    except (InvalidEmail, ValueError):
        raise InvalidAccessInput("The request isn't valid.") from None
    if role is not Role.VIEWER and viewer_until is not None:
        raise InvalidAccessInput("Only a Viewer can have a last day.")
    if role is Role.VIEWER and viewer_until is not None:
        if viewer_until < household_today(session):
            raise InvalidAccessInput("The last day can't be in the past.")

    user = directory.find(email_value)
    if user is not None:
        authority = effective_household_authority(session, directory, household_id, user)
        if authority.is_admin or authority.role is not None:
            raise AlreadyInHousehold()

    now = datetime.now(UTC)
    expires_at = now + _TOKEN_LIFETIME
    invite_id = secrets.token_hex(8)
    code = secrets.token_urlsafe(32)
    session.execute(
        text(
            """
            INSERT INTO invite
            (
                id, code_hash, email_key, role, viewer_until,
                created_by, expires_at, used_at
            )
            VALUES (
            :id, :code_hash, :email_key, :role, :viewer_until,
            :created_by, :expires_at, NULL
            )
            """
        ),
        {
            "id": invite_id,
            "code_hash": token_hash(code),
            "email_key": email_value,
            "role": role.value,
            "viewer_until": _day(viewer_until),
            "created_by": principal.user_id,
            "expires_at": _stamp(expires_at),
        },
    )
    return InviteGrant(
        id=invite_id,
        token=f"{household_id}.{code}",
        code=code,
        email=email_value,
        role=role,
        viewer_until=viewer_until,
        expires_at=expires_at,
    )


def read_household_invite(
    registry: HouseholdRegistry,
    token: str,
) -> InviteDetails:
    household_id, code = _split_household_invite(token)
    try:
        household = registry.open(household_id)
    except UnknownHousehold:
        raise InvalidInvite() from None
    with household.factory() as session:
        row = (
            session.execute(
                text(
                    """
                    SELECT
                        i.id,
                        i.email_key,
                        i.role,
                        i.viewer_until,
                        i.created_by,
                        h.name
                    FROM invite AS i
                    JOIN household AS h ON h.id = 1
                    WHERE i.code_hash = :code_hash
                      AND i.used_at IS NULL
                      AND i.expires_at > :now
                    """
                ),
                {
                    "code_hash": token_hash(code),
                    "now": _stamp(datetime.now(UTC)),
                },
            )
            .mappings()
            .first()
        )
    if row is None:
        raise InvalidInvite()
    return InviteDetails(
        household_id=household_id,
        household_name=row["name"],
        email=row["email_key"],
        role=Role(row["role"]),
        viewer_until=_date(row["viewer_until"]),
        created_by=row["created_by"],
        invite_id=row["id"],
    )


def invite_signup_needed(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    token: str,
    signed_user_id: str | None,
) -> bool:
    invite = (
        read_admin_invite(directory, token)
        if token.startswith("admin.")
        else read_household_invite(registry, token)
    )
    existing = directory.find(invite.email)
    if existing is not None:
        if signed_user_id != existing.id:
            raise SignInFirst()
        return False
    if signed_user_id is not None:
        raise SignInFirst()
    return True


def accept_household_invite(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    token: str,
    *,
    signed_user_id: str | None,
    session_id: str | None,
    device: str,
    display_name: str | None,
    password_hash: str | None,
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
) -> tuple[str, bool]:
    """Let the invited person in. `session_id` is None for someone new."""
    invite = read_household_invite(registry, token)
    existing = directory.find(invite.email)
    if existing is not None:
        if signed_user_id != existing.id:
            raise SignInFirst()
        user_id = existing.id
        create_user = False
    else:
        if signed_user_id is not None:
            raise SignInFirst()
        if display_name is None or password_hash is None:
            raise InvalidAccessInput("Enter a display name and password.")
        user_id = ""
        create_user = True

    household = registry.open(invite.household_id)
    admission = _AdmissionLease(admit(household))
    created = False
    link_added = False

    def clean_failed_acceptance(error: BaseException) -> None:
        cleanup_errors = []
        if created:
            try:
                directory.delete_user(user_id)
            except BaseException as cleanup_error:
                cleanup_errors.append(cleanup_error)
        elif link_added:
            try:
                directory.remove_household(user_id, invite.household_id)
            except BaseException as cleanup_error:
                cleanup_errors.append(cleanup_error)
        if cleanup_errors:
            raise BaseExceptionGroup(
                "invite acceptance failed and directory cleanup failed",
                [error, *cleanup_errors],
            ) from None

    cleanup_handled = False
    try:
        if create_user:
            try:
                user_id = directory.create_user(
                    invite.email,
                    display_name,
                    password_hash=password_hash,
                )
            except EmailTaken:
                raise SignInFirst() from None
            created = True
        with _admitted_writing(household, admission), household.factory() as session:
            try:
                accepted_user = directory.get(user_id)
                if accepted_user is None:
                    raise UnknownUser()
                if session_id is not None:  # They may have been signed out during the wait.
                    with directory.read() as connection:
                        _require_session(connection, user_id, session_id)
                accepted_authority = effective_household_authority(
                    session,
                    directory,
                    invite.household_id,
                    accepted_user,
                )
                if accepted_authority.is_admin or accepted_authority.role is not None:
                    raise AlreadyInHousehold()
                if (
                    not accepted_authority.has_directory_link
                    and session.execute(
                        text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                        {"user_id": user_id},
                    ).first()
                    is not None
                ):
                    session.execute(
                        text("DELETE FROM membership WHERE user_id = :user_id"),
                        {"user_id": user_id},
                    )
                    session.commit()
                link_added = directory.add_household(user_id, invite.household_id)
                creator = directory.get(invite.created_by)
                if creator is None or not creator.is_admin:
                    raise NotAllowed()
                if (
                    invite.role is Role.VIEWER
                    and invite.viewer_until is not None
                    and invite.viewer_until < household_today(session)
                ):
                    raise InvalidAccessInput("The last day can't be in the past.")
                consumed = session.execute(
                    text(
                        """
                        UPDATE invite
                        SET used_at = :used_at
                        WHERE id = :id AND used_at IS NULL
                          AND code_hash = :code_hash
                          AND expires_at > :now
                        """
                    ),
                    {
                        "used_at": _stamp(datetime.now(UTC)),
                        "id": invite.invite_id,
                        "code_hash": token_hash(_split_household_invite(token)[1]),
                        "now": _stamp(datetime.now(UTC)),
                    },
                )
                if consumed.rowcount != 1:
                    raise InvalidInvite()
                session.execute(
                    text(
                        """
                        INSERT INTO membership
                            (user_id, role, viewer_until, created_at)
                        VALUES (:user_id, :role, :viewer_until, :created_at)
                        """
                    ),
                    {
                        "user_id": user_id,
                        "role": invite.role.value,
                        "viewer_until": _day(invite.viewer_until),
                        "created_at": _stamp(datetime.now(UTC)),
                    },
                )
                record_household(
                    session,
                    Actor(user_id, accepted_user.display_name, session_id, device),
                    "invite_accepted",
                    subject_id=invite.invite_id,
                    detail=invite.role.value,
                )
                session.commit()
            except BaseException as error:
                cleanup_handled = True
                clean_failed_acceptance(error)
                raise
    except BaseException as error:
        if not cleanup_handled:
            clean_failed_acceptance(error)
        raise
    finally:
        admission.release()
    return user_id, created


def list_invites(session: Session) -> list[dict[str, object]]:
    rows = session.execute(
        text(
            """
            SELECT id, email_key AS email, role, viewer_until, expires_at
            FROM invite
            WHERE used_at IS NULL AND expires_at > :now
            ORDER BY expires_at, id
            """
        ),
        {"now": _stamp(datetime.now(UTC))},
    )
    return [dict(row) for row in rows.mappings()]


def remove_invite(session: Session, invite_id: str) -> bool:
    result = session.execute(
        text("DELETE FROM invite WHERE id = :id AND used_at IS NULL AND expires_at > :now"),
        {"id": invite_id, "now": _stamp(datetime.now(UTC))},
    )
    return result.rowcount == 1


def change_user(
    session: Session,
    person: dict[str, object],
    *,
    was: tuple[str, date | None],
    role_value: str | None,
    role_supplied: bool,
    viewer_until: date | None,
    viewer_until_supplied: bool,
) -> tuple[bool, bool]:
    """Change someone in `list_people`, if they're still as `was` says the asker saw them.

    Return whether they were already in the household, and whether the end date changed.
    """
    user_id = person["id"]
    membership = (
        session.execute(
            text(
                """
                SELECT role, viewer_until
                FROM membership
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )
    current_role = Role(membership["role"]) if membership is not None else None
    current_date = _date(membership["viewer_until"]) if membership is not None else None
    asked_role = role_value if role_supplied else current_role
    if viewer_until_supplied:
        next_date = viewer_until
    else:
        next_date = current_date if asked_role == current_role else None
    # Asking for what's stored overwrites nothing newer, and a retry can add a missing link.
    # But an Admin's stored role is hidden, so a page that shows it is from before they were one.
    already_saved = (
        person["role"] != "admin"
        and membership is not None
        and (asked_role, next_date) == (current_role, current_date)
    )
    if not already_saved and was != (person["role"], _date(person["viewer_until"])):
        raise AccessChanged()

    if role_supplied:
        try:
            next_role = Role(role_value)
        except (TypeError, ValueError):
            raise InvalidAccessInput("The request isn't valid.") from None
    else:
        next_role = current_role
    if next_role is None:
        raise InvalidAccessInput("Choose a role for this person.")

    if viewer_until_supplied and viewer_until is not None and next_role is not Role.VIEWER:
        raise InvalidAccessInput("Only a Viewer can have a last day.")
    if (
        viewer_until_supplied
        and viewer_until is not None
        and viewer_until < household_today(session)
    ):
        raise InvalidAccessInput("The last day can't be in the past.")

    session.execute(
        text(
            """
            INSERT INTO membership (user_id, role, viewer_until, created_at)
            VALUES (:user_id, :role, :viewer_until, :created_at)
            ON CONFLICT(user_id) DO UPDATE SET
                role = excluded.role,
                viewer_until = excluded.viewer_until
            """
        ),
        {
            "user_id": user_id,
            "role": next_role.value,
            "viewer_until": _day(next_date),
            "created_at": _stamp(datetime.now(UTC)),
        },
    )
    return membership is not None, next_date != current_date


def remove_household_user(session: Session, user_id: str) -> None:
    removed = session.execute(
        text("DELETE FROM membership WHERE user_id = :user_id"),
        {"user_id": user_id},
    )
    if removed.rowcount != 1:
        raise UnknownPerson()


def ensure_household_user(session: Session, directory: UserDirectory, user_id: str) -> None:
    role = session.execute(
        text("SELECT role FROM membership WHERE user_id = :user_id"),
        {"user_id": user_id},
    ).scalar_one_or_none()
    user = directory.get(user_id)
    if user is None or (role is None and not user.is_admin):
        raise UnknownPerson()


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def create_reset(
    directory: UserDirectory,
    *,
    approver: str,
    approver_session: str | None,
    user_id: str,
) -> ResetGrant:
    """Make a reset link. `approver_session` is None only for the command on the server."""
    with directory.transaction() as connection:
        _require_admin(connection, approver, approver_session)
        user = (
            connection.exec_driver_sql(
                "SELECT id, email FROM user WHERE id = ?",
                (user_id,),
            )
            .mappings()
            .first()
        )
        if user is None:
            raise UnknownUser()
        now = datetime.now(UTC)
        token = secrets.token_urlsafe(32)
        expires_at = now + _TOKEN_LIFETIME
        connection.exec_driver_sql(
            """
            UPDATE reset_token
            SET used_at = ?
            WHERE user_id = ? AND used_at IS NULL
            """,
            (_stamp(now), user_id),
        )
        connection.exec_driver_sql(
            """
            INSERT INTO reset_token
                (id, user_id, created_by, token_hash, expires_at, used_at)
            VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (
                secrets.token_hex(8),
                user_id,
                approver,
                token_hash(token),
                _stamp(expires_at),
            ),
        )
        record_install(
            connection,
            "reset_link_created",
            by_session=approver_session,
            maintenance=approver_session is None,
            subject_id=user_id,
        )
    return ResetGrant(token, user["id"], user["email"], approver, expires_at)


def read_reset(directory: UserDirectory, token: str) -> ResetGrant:
    with directory.read() as connection:
        row = (
            connection.exec_driver_sql(
                """
                SELECT r.user_id, r.created_by, r.expires_at, u.email
                FROM reset_token AS r
                JOIN user AS u ON u.id = r.user_id
                WHERE r.token_hash = ?
                  AND r.used_at IS NULL
                """,
                (token_hash(token),),
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or datetime.fromisoformat(row["expires_at"]) <= datetime.now(UTC)
            or not _is_admin(connection, row["created_by"])
        ):
            raise InvalidReset()
    return ResetGrant(
        token=token,
        user_id=row["user_id"],
        email=row["email"],
        created_by=row["created_by"],
        expires_at=datetime.fromisoformat(row["expires_at"]),
    )


def finish_reset(
    sessions: SessionStore,
    token: str,
    password_hash: str | None,
    device: str,
    *,
    address: str,
    passkey: Passkey | None = None,
) -> tuple[str, str, SessionRecord]:
    if (password_hash is None) == (passkey is None):
        raise ValueError("Choose one reset sign-in method.")
    new_token = secrets.token_urlsafe(32)
    session_id = secrets.token_hex(8)
    device = device.strip()[:100] or "Unknown browser"
    with sessions.directory.transaction() as connection:
        now = datetime.now(UTC)
        row = (
            connection.exec_driver_sql(
                """
                SELECT id, user_id, created_by, expires_at
                FROM reset_token
                WHERE token_hash = ?
                  AND used_at IS NULL
                """,
                (token_hash(token),),
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or datetime.fromisoformat(row["expires_at"]) <= now
            or not _is_admin(connection, row["created_by"])
        ):
            raise InvalidReset()
        result = connection.exec_driver_sql(
            """
            UPDATE reset_token
            SET used_at = ?
            WHERE id = ? AND used_at IS NULL
            """,
            (_stamp(now), row["id"]),
        )
        if result.rowcount != 1:
            raise InvalidReset()
        connection.exec_driver_sql(
            """
            UPDATE user
            SET password_hash = ?, updated_at = ?
            WHERE id = ?
            """,
            (password_hash, _stamp(now), row["user_id"]),
        )
        connection.exec_driver_sql("DELETE FROM passkey WHERE user_id = ?", (row["user_id"],))
        connection.exec_driver_sql(
            "DELETE FROM totp_credential WHERE user_id = ?",
            (row["user_id"],),
        )
        connection.exec_driver_sql(
            "DELETE FROM totp_pending WHERE user_id = ?",
            (row["user_id"],),
        )
        if passkey is not None:
            sessions.directory._insert_passkey(connection, row["user_id"], passkey)
        connection.exec_driver_sql(
            "DELETE FROM session WHERE user_id = ?",
            (row["user_id"],),
        )
        record = sessions._insert_session(
            connection,
            token=new_token,
            session_id=session_id,
            user_id=row["user_id"],
            kind="browser",
            device=device,
            now=now,
            how="reset",
            address=address,
        )
    return new_token, row["user_id"], record


def _is_admin(connection: Connection, user_id: str) -> bool:
    return bool(
        connection.exec_driver_sql(
            "SELECT is_admin FROM user WHERE id = ?",
            (user_id,),
        ).scalar_one_or_none()
    )


def _require_admin(connection: Connection, approver: str, approver_session: str | None) -> None:
    if not _is_admin(connection, approver):
        raise NotAllowed()
    if approver_session is not None:
        _require_session(connection, approver, approver_session)


def _target_household_ids(
    registry: HouseholdRegistry,
    connection: Connection,
    target: str,
) -> list[str]:
    registered = set(registry.ids())
    return [
        row[0]
        for row in connection.exec_driver_sql(
            "SELECT household_id FROM user_household WHERE user_id = ?",
            (target,),
        ).all()
        if row[0] in registered
    ]


def session_user_id(directory: UserDirectory, session_id: str) -> str | None:
    now = datetime.now(UTC)
    with directory.read() as connection:
        return connection.exec_driver_sql(
            """
            SELECT user_id
            FROM session
            WHERE id = ?
              AND started_at > ?
              AND last_used_at > ?
            """,
            (
                session_id,
                _stamp(now - timedelta(days=30)),
                _stamp(now - timedelta(hours=12)),
            ),
        ).scalar_one_or_none()


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _split_household_invite(token: str) -> tuple[str, str]:
    try:
        household_id, code = token.split(".", 1)
    except ValueError:
        raise InvalidInvite() from None
    if not code or len(household_id) != 16:
        raise InvalidInvite()
    return household_id, code


def _date(value: object) -> date | None:
    if value is None or isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise InvalidInvite()


def _day(value: date | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return date.fromisoformat(value).isoformat()
    return value.isoformat()

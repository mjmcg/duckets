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
    LastAdmin,
    UnknownUser,
    User,
    UserDirectory,
    validated_email_key,
)
from duckets.auth.passkeys import Passkey
from duckets.auth.sessions import SessionRecord, SessionStore
from duckets.households.errors import HouseholdUnavailable, UnknownHousehold
from duckets.households.registry import HouseholdRegistry, OpenHousehold
from duckets.households.settings import household_today
from duckets.models.access import NotAllowed, Principal, Role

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


def _admit_stable_households(
    registry: HouseholdRegistry,
    admit: Callable[[OpenHousehold], WriteAdmission],
) -> list[tuple[OpenHousehold, WriteAdmission]]:
    while True:
        household_ids = registry.ids()
        households = [registry.open(household_id) for household_id in household_ids]
        if any(not registry.is_unlocked(household.id) for household in households):
            raise HouseholdsLocked()
        admitted = _admit_households(households, admit)
        transferred = False
        try:
            if registry.ids() == household_ids:
                transferred = True
                return admitted
        finally:
            if not transferred:
                for _household, admission in admitted:
                    admission.release()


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
) -> Iterator[ExitStack]:
    admissions = _admit_households(households, admit)
    try:
        with ExitStack() as stack:
            for household, admission in admissions:
                stack.enter_context(_admitted_writing(household, admission))
            yield stack
    finally:
        for _household, admission in admissions:
            admission.release()


class InvalidReset(Exception):
    code = "reset_invalid"


class AlreadyInHousehold(Exception):
    code = "already_in_household"


class InvalidAccessInput(Exception):
    code = "invalid"

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class UnknownPerson(Exception):
    code = "unknown_user"


class HouseholdsLocked(Exception):
    code = "households_locked"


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
    trusted_admin = (
        session.execute(
            text(
                """
                SELECT 1
                FROM install_admin
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user.id},
        ).first()
        is not None
    )
    has_directory_link = household_id in directory.household_ids(user.id)
    effective_admin = user.is_admin and trusted_admin
    if membership is None or (not effective_admin and not has_directory_link):
        role = None
        viewer_until = None
    else:
        role = Role(membership["role"])
        viewer_until = membership["viewer_until"]
    return HouseholdAuthority(
        is_admin=effective_admin,
        role=role,
        viewer_until=viewer_until,
        has_directory_link=has_directory_link,
    )


def _removes_last_live_admin(
    session: Session,
    directory: UserDirectory,
    user_id: str,
) -> bool:
    live_admins = []
    for row in session.execute(text("SELECT user_id FROM install_admin")).all():
        user = directory.get(row[0])
        if user is not None and user.is_admin:
            live_admins.append(user.id)
    return user_id in live_admins and len(live_admins) <= 1


def create_admin_invite(
    directory: UserDirectory,
    approver: str,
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
    return AdminInviteGrant(invite_id, f"admin.{code}", expires_at)


def revoke_admin_invite(directory: UserDirectory, invite_id: str) -> bool:
    with directory.transaction() as connection:
        now = _stamp(datetime.now(UTC))
        result = connection.exec_driver_sql(
            """
            UPDATE admin_invite
            SET used_at = ?
            WHERE id = ? AND used_at IS NULL AND expires_at > ?
            """,
            (now, invite_id, now),
        )
    return result.rowcount == 1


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
    display_name: str | None,
    password_hash: str | None,
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
) -> tuple[str, bool]:
    invite = read_admin_invite(directory, token)
    approver = directory.get(invite.created_by)
    if approver is None or not approver.is_admin:
        raise NotAllowed()
    with registry.changing_admins(ADMIN_CHANGE_WAIT_SECONDS):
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

        admitted = _admit_stable_households(registry, admit)
        created = False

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

            def finish_promotion(connection: Connection) -> None:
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
                updated = connection.exec_driver_sql(
                    """
                    UPDATE user
                    SET is_admin = 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, user_id),
                )
                if updated.rowcount != 1:
                    raise UnknownUser()

            _grant_admin_trust(
                registry,
                directory,
                approver=approver.id,
                user_id=user_id,
                finish=finish_promotion,
                admitted=admitted,
            )
        except BaseException:
            if created:
                directory.delete_user(user_id)
            raise
        finally:
            for _household, admission in admitted:
                admission.release()
        return user_id, created


def list_people(session: Session, directory: UserDirectory) -> list[dict[str, object]]:
    memberships = (
        session.execute(text("SELECT user_id, role, viewer_until FROM membership")).mappings().all()
    )
    admin_ids = {row[0] for row in session.execute(text("SELECT user_id FROM install_admin")).all()}
    people = {}
    for row in memberships:
        user = directory.get(row["user_id"])
        if user is None:
            continue
        people[user.id] = {
            "id": user.id,
            "display_name": user.display_name,
            "role": row["role"],
            "viewer_until": row["viewer_until"],
        }
    for user_id in admin_ids:
        user = directory.get(user_id)
        if user is None or not user.is_admin:
            continue
        people[user.id] = {
            "id": user.id,
            "display_name": user.display_name,
            "role": "admin",
            "viewer_until": None,
        }
    return sorted(people.values(), key=lambda person: person["display_name"].casefold())


def admin_ids_for_new_household(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    creator: str,
) -> list[str]:
    for household_id in registry.ids():
        if not registry.is_unlocked(household_id):
            continue
        household = registry.open(household_id)
        with household.factory() as session:
            ids = [
                row[0]
                for row in session.execute(
                    text("SELECT user_id FROM install_admin ORDER BY user_id")
                ).all()
            ]
        if creator in ids:
            return [
                user_id
                for user_id in ids
                if (user := directory.get(user_id)) is not None and user.is_admin
            ]
    return [creator]


def set_admin(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    *,
    approver: str,
    user_id: str,
    value: bool,
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
) -> None:
    with registry.changing_admins(ADMIN_CHANGE_WAIT_SECONDS):
        user = directory.get(user_id)
        if user is None:
            raise UnknownUser()
        if not value:
            _remove_admin_trust(
                registry,
                directory,
                approver=approver,
                user_id=user_id,
                admit=admit,
            )
            return

        def finish_promotion(connection: Connection) -> None:
            updated = connection.exec_driver_sql(
                "UPDATE user SET is_admin = 1, updated_at = ? WHERE id = ?",
                (_stamp(datetime.now(UTC)), user_id),
            )
            if updated.rowcount != 1:
                raise UnknownUser()

        _grant_admin_trust(
            registry,
            directory,
            approver=approver,
            user_id=user_id,
            finish=finish_promotion,
            admit=admit,
        )


def _grant_admin_trust(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    *,
    approver: str,
    user_id: str,
    finish: Callable[[Connection], None],
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
    admitted: list[tuple[OpenHousehold, WriteAdmission]] | None = None,
) -> None:
    if admitted is None:
        households = [registry.open(household_id) for household_id in registry.ids()]
        if any(not registry.is_unlocked(household.id) for household in households):
            raise HouseholdsLocked()
        admissions = _admit_households(households, admit)
    else:
        admissions = admitted
        households = [household for household, _admission in admissions]
    try:
        with ExitStack() as stack:
            for household, admission in admissions:
                stack.enter_context(_admitted_writing(household, admission))
            sessions = [stack.enter_context(household.factory()) for household in households]
            added = []
            removed = []
            try:
                with directory.transaction() as connection:
                    if (
                        connection.exec_driver_sql(
                            "SELECT is_admin FROM user WHERE id = ?",
                            (approver,),
                        ).scalar_one_or_none()
                        != 1
                    ):
                        raise NotAllowed()
                    target_admin = connection.exec_driver_sql(
                        "SELECT is_admin FROM user WHERE id = ?",
                        (user_id,),
                    ).scalar_one_or_none()
                    if target_admin is None:
                        raise UnknownUser()
                    trusted = []
                    for household_session in sessions:
                        if (
                            household_session.execute(
                                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                                {"user_id": approver},
                            ).first()
                            is not None
                        ):
                            trusted.append(household_session)
                    finish(connection)
                    added_at = _stamp(datetime.now(UTC))
                    trusted_sessions = set(trusted)
                    for household_session in trusted:
                        inserted = household_session.execute(
                            text(
                                """
                                INSERT OR IGNORE INTO install_admin (user_id, added_at)
                                VALUES (:user_id, :added_at)
                                """
                            ),
                            {"user_id": user_id, "added_at": added_at},
                        )
                        if inserted.rowcount == 1:
                            added.append(household_session)
                    if not target_admin:
                        for household_session in sessions:
                            if household_session in trusted_sessions:
                                continue
                            old_added_at = household_session.execute(
                                text(
                                    """
                                    SELECT added_at
                                    FROM install_admin
                                    WHERE user_id = :user_id
                                    """
                                ),
                                {"user_id": user_id},
                            ).scalar_one_or_none()
                            if old_added_at is None:
                                continue
                            household_session.execute(
                                text("DELETE FROM install_admin WHERE user_id = :user_id"),
                                {"user_id": user_id},
                            )
                            removed.append((household_session, old_added_at))
                    for household_session in added:
                        household_session.commit()
                    for household_session, _old_added_at in removed:
                        household_session.commit()
            except BaseException as error:
                cleanup_errors = []
                for household_session in reversed(added):
                    try:
                        household_session.rollback()
                        household_session.execute(
                            text("DELETE FROM install_admin WHERE user_id = :user_id"),
                            {"user_id": user_id},
                        )
                        household_session.commit()
                    except BaseException as cleanup_error:
                        cleanup_errors.append(cleanup_error)
                for household_session, old_added_at in reversed(removed):
                    try:
                        household_session.rollback()
                        household_session.execute(
                            text(
                                """
                                INSERT OR IGNORE INTO install_admin (user_id, added_at)
                                VALUES (:user_id, :added_at)
                                """
                            ),
                            {"user_id": user_id, "added_at": old_added_at},
                        )
                        household_session.commit()
                    except BaseException as cleanup_error:
                        cleanup_errors.append(cleanup_error)
                if cleanup_errors:
                    raise BaseExceptionGroup(
                        "Admin promotion failed and household trust cleanup failed",
                        [error, *cleanup_errors],
                    ) from None
                raise
    finally:
        for _household, admission in admissions:
            admission.release()


def _remove_admin_trust(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    *,
    approver: str,
    user_id: str,
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
) -> None:
    households = [registry.open(household_id) for household_id in registry.ids()]
    if any(not registry.is_unlocked(household.id) for household in households):
        raise HouseholdsLocked()
    with directory.read() as connection:
        target_admin = connection.exec_driver_sql(
            "SELECT is_admin FROM user WHERE id = ?",
            (user_id,),
        ).scalar_one_or_none()
        if target_admin is None:
            raise UnknownUser()
        if (
            target_admin
            and approver != user_id
            and not _admin_trusted_for_target(
                registry,
                connection,
                approver,
                user_id,
            )
        ):
            raise NotAllowed()
    with _household_writers(households, admit) as stack:
        sessions = [stack.enter_context(household.factory()) for household in households]
        removed = []
        try:
            with directory.transaction() as connection:
                if (
                    connection.exec_driver_sql(
                        "SELECT is_admin FROM user WHERE id = ?",
                        (approver,),
                    ).scalar_one_or_none()
                    != 1
                ):
                    raise NotAllowed()
                target_admin = connection.exec_driver_sql(
                    "SELECT is_admin FROM user WHERE id = ?",
                    (user_id,),
                ).scalar_one_or_none()
                if target_admin is None:
                    raise UnknownUser()
                if (
                    target_admin
                    and approver != user_id
                    and not _admin_trusted_for_target(
                        registry,
                        connection,
                        approver,
                        user_id,
                    )
                ):
                    raise NotAllowed()
                if target_admin and (
                    connection.exec_driver_sql(
                        "SELECT COUNT(*) FROM user WHERE is_admin = 1"
                    ).scalar_one()
                    <= 1
                ):
                    raise LastAdmin()
                for household_session in sessions:
                    added_at = household_session.execute(
                        text(
                            """
                            SELECT added_at
                            FROM install_admin
                            WHERE user_id = :user_id
                            """
                        ),
                        {"user_id": user_id},
                    ).scalar_one_or_none()
                    if added_at is None:
                        continue
                    if _removes_last_live_admin(
                        household_session,
                        directory,
                        user_id,
                    ):
                        raise LastAdmin()
                    household_session.execute(
                        text("DELETE FROM install_admin WHERE user_id = :user_id"),
                        {"user_id": user_id},
                    )
                    removed.append((household_session, added_at))
                updated = connection.exec_driver_sql(
                    "UPDATE user SET is_admin = 0, updated_at = ? WHERE id = ?",
                    (_stamp(datetime.now(UTC)), user_id),
                )
                if updated.rowcount != 1:
                    raise UnknownUser()
                for household_session, _added_at in removed:
                    household_session.commit()
        except BaseException as error:
            cleanup_errors = []
            for household_session, added_at in reversed(removed):
                try:
                    household_session.rollback()
                    household_session.execute(
                        text(
                            """
                            INSERT OR IGNORE INTO install_admin (user_id, added_at)
                            VALUES (:user_id, :added_at)
                            """
                        ),
                        {"user_id": user_id, "added_at": added_at},
                    )
                    household_session.commit()
                except BaseException as cleanup_error:
                    cleanup_errors.append(cleanup_error)
            if cleanup_errors:
                raise BaseExceptionGroup(
                    "Admin demotion failed and household trust cleanup failed",
                    [error, *cleanup_errors],
                ) from None
            raise


def delete_account(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    *,
    approver: str,
    user_id: str,
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
) -> None:
    with registry.changing_admins(ADMIN_CHANGE_WAIT_SECONDS):
        user = directory.get(user_id)
        if user is None:
            raise UnknownUser()
        with directory.read() as connection:
            if not _admin_trusted_for_target(registry, connection, approver, user_id):
                raise NotAllowed()
            scope_ids = _target_household_ids(
                registry,
                connection,
                user_id,
                user.is_admin,
            )
        if user.is_admin and directory.admin_count() <= 1:
            raise LastAdmin()
        try:
            scope = set(scope_ids)
            scope_households = [
                registry.open(household_id)
                for household_id in registry.ids()
                if household_id in scope
            ]
            for household in scope_households:
                with household.factory() as session:
                    if _removes_last_live_admin(session, directory, user_id):
                        raise LastAdmin()
            with _household_writers(scope_households, admit):
                for household in scope_households:
                    with household.factory() as session:
                        if _removes_last_live_admin(session, directory, user_id):
                            raise LastAdmin()
                with directory.transaction() as connection:
                    if not _admin_trusted_for_delete(
                        registry,
                        connection,
                        approver,
                        user_id,
                        scope_households,
                    ):
                        raise NotAllowed()
                    if scope_households:
                        _delete_account_from_household(
                            scope_households[0],
                            directory,
                            user_id,
                            scope_matches_before_delete=lambda: _delete_scope_matches(
                                registry,
                                connection,
                                user_id,
                                scope_households,
                            ),
                        )
                        for household in scope_households[1:]:
                            _delete_account_from_household(household, directory, user_id)
                    elif not _delete_scope_matches(
                        registry,
                        connection,
                        user_id,
                        scope_households,
                    ):
                        raise NotAllowed()
                    directory.delete_user(user_id, connection=connection)
        except (OSError, SQLAlchemyError):
            raise HouseholdUnavailable() from None


def _delete_account_from_household(
    household: OpenHousehold,
    directory: UserDirectory,
    user_id: str,
    *,
    scope_matches_before_delete: Callable[[], bool] | None = None,
) -> None:
    with household.factory() as session:
        try:
            removes_last_admin = _removes_last_live_admin(session, directory, user_id)
        except (OSError, SQLAlchemyError):
            raise HouseholdUnavailable() from None
        if removes_last_admin:
            raise LastAdmin()
        if scope_matches_before_delete is not None and not scope_matches_before_delete():
            raise NotAllowed()
        try:
            session.execute(
                text("DELETE FROM membership WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            session.execute(
                text("DELETE FROM install_admin WHERE user_id = :user_id"),
                {"user_id": user_id},
            )
            session.commit()
        except (OSError, SQLAlchemyError):
            raise HouseholdUnavailable() from None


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
    if role is Role.OWNER and not principal.is_admin:
        raise NotAllowed()
    if role is not Role.VIEW_ONLY and viewer_until is not None:
        raise InvalidAccessInput("Viewer end dates apply only to View Only.")
    if role is Role.VIEW_ONLY and viewer_until is not None:
        if viewer_until < household_today(session):
            raise InvalidAccessInput("The Viewer end date can't be in the past.")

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
    display_name: str | None,
    password_hash: str | None,
    admit: Callable[[OpenHousehold], WriteAdmission] = _no_write_admission,
) -> tuple[str, bool]:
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
                creator_authority = (
                    effective_household_authority(
                        session,
                        directory,
                        invite.household_id,
                        creator,
                    )
                    if creator is not None
                    else None
                )
                if creator_authority is None or (
                    not creator_authority.is_admin
                    and (invite.role is Role.OWNER or creator_authority.role is not Role.OWNER)
                ):
                    raise NotAllowed()
                if (
                    invite.role is Role.VIEW_ONLY
                    and invite.viewer_until is not None
                    and invite.viewer_until < household_today(session)
                ):
                    raise InvalidAccessInput("The Viewer end date can't be in the past.")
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


def remove_invite(session: Session, invite_id: str) -> bool:
    result = session.execute(
        text("DELETE FROM invite WHERE id = :id"),
        {"id": invite_id},
    )
    return result.rowcount == 1


def change_user(
    session: Session,
    principal: Principal,
    user_id: str,
    *,
    role_value: str | None,
    role_supplied: bool,
    viewer_until: date | None,
    viewer_until_supplied: bool,
) -> bool:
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
    trusted_admin = session.execute(
        text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
        {"user_id": user_id},
    ).first()
    if membership is None and trusted_admin is None:
        raise UnknownPerson()
    if not principal.is_admin:
        if user_id == principal.user_id or trusted_admin is not None:
            raise UnknownPerson()
        if membership is None or membership["role"] not in {
            Role.MEMBER.value,
            Role.VIEW_ONLY.value,
        }:
            raise UnknownPerson()

    current_role = Role(membership["role"]) if membership is not None else None
    if role_supplied:
        try:
            next_role = Role(role_value)
        except (TypeError, ValueError):
            raise InvalidAccessInput("The request isn't valid.") from None
        if not principal.is_admin and next_role not in {Role.MEMBER, Role.VIEW_ONLY}:
            raise NotAllowed()
    else:
        next_role = current_role
    if next_role is None:
        raise InvalidAccessInput("Choose a role for this person.")

    if viewer_until_supplied and viewer_until is not None and next_role is not Role.VIEW_ONLY:
        raise InvalidAccessInput("Viewer end dates apply only to View Only.")
    if (
        viewer_until_supplied
        and viewer_until is not None
        and viewer_until < household_today(session)
    ):
        raise InvalidAccessInput("The Viewer end date can't be in the past.")

    current_date = membership["viewer_until"] if membership is not None else None
    next_date = (
        viewer_until
        if viewer_until_supplied
        else None
        if next_role is not current_role
        else current_date
    )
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
    return membership is not None


def remove_household_user(
    session: Session,
    directory: UserDirectory,
    principal: Principal,
    user_id: str,
) -> str:
    membership = session.execute(
        text("SELECT role FROM membership WHERE user_id = :user_id"),
        {"user_id": user_id},
    ).scalar_one_or_none()
    trusted_admin = session.execute(
        text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
        {"user_id": user_id},
    ).first()
    if membership is None and trusted_admin is None:
        raise UnknownPerson()
    if not principal.is_admin:
        if user_id == principal.user_id or trusted_admin is not None:
            raise UnknownPerson()
        if membership not in {Role.MEMBER.value, Role.VIEW_ONLY.value}:
            raise UnknownPerson()
    elif trusted_admin is not None and _removes_last_live_admin(
        session,
        directory,
        user_id,
    ):
        raise LastAdmin()
    session.execute(
        text("DELETE FROM membership WHERE user_id = :user_id"),
        {"user_id": user_id},
    )
    if principal.is_admin:
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
    return user_id


def ensure_household_user(
    session: Session,
    directory: UserDirectory,
    principal: Principal,
    user_id: str,
) -> None:
    membership = (
        session.execute(
            text("SELECT role FROM membership WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )
    trusted_admin = session.execute(
        text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
        {"user_id": user_id},
    ).first()
    user = directory.get(user_id)
    is_trusted_admin = trusted_admin is not None and user is not None and user.is_admin
    if user is None:
        raise UnknownPerson()
    if not principal.is_admin:
        if (
            user_id == principal.user_id
            or trusted_admin is not None
            or membership is None
            or membership["role"] not in {Role.MEMBER.value, Role.VIEW_ONLY.value}
        ):
            raise UnknownPerson()
    elif membership is None and not is_trusted_admin:
        raise UnknownPerson()


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def create_reset(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    approver: str,
    user_id: str,
) -> ResetGrant:
    with directory.transaction() as connection:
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
        if not _reset_issuer_trusted(registry, connection, approver, user_id):
            raise NotAllowed()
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
    return ResetGrant(token, user["id"], user["email"], approver, expires_at)


def read_reset(registry: HouseholdRegistry, directory: UserDirectory, token: str) -> ResetGrant:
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
            or not _reset_issuer_trusted(
                registry,
                connection,
                row["created_by"],
                row["user_id"],
            )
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
    registry: HouseholdRegistry,
    sessions: SessionStore,
    token: str,
    password_hash: str | None,
    device: str,
    *,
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
            or not _reset_issuer_trusted(
                registry,
                connection,
                row["created_by"],
                row["user_id"],
            )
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
        )
    return new_token, row["user_id"], record


def _admin_trusted_for_target(
    registry: HouseholdRegistry,
    connection: Connection,
    issuer: str,
    target: str,
) -> bool:
    issuer_is_admin = connection.exec_driver_sql(
        "SELECT is_admin FROM user WHERE id = ?",
        (issuer,),
    ).scalar_one_or_none()
    target_is_admin = connection.exec_driver_sql(
        "SELECT is_admin FROM user WHERE id = ?",
        (target,),
    ).scalar_one_or_none()
    if not issuer_is_admin or target_is_admin is None:
        return False
    household_ids = _target_household_ids(
        registry,
        connection,
        target,
        bool(target_is_admin),
    )
    trusted = True
    try:
        for household_id in household_ids:
            if not registry.is_unlocked(household_id):
                raise HouseholdUnavailable("Household is unavailable.")
            household = registry.open(household_id)
            with household.factory() as session:
                issuer_trusted = (
                    session.execute(
                        text(
                            """
                            SELECT 1
                            FROM install_admin
                            WHERE user_id = :user_id
                            """
                        ),
                        {"user_id": issuer},
                    ).first()
                    is not None
                )
                if not issuer_trusted:
                    trusted = False
    except (OSError, SQLAlchemyError, UnknownHousehold):
        raise HouseholdUnavailable("Household is unavailable.") from None
    return trusted


def _delete_scope_matches(
    registry: HouseholdRegistry,
    connection: Connection,
    target: str,
    writer_households: list[OpenHousehold],
) -> bool:
    target_is_admin = connection.exec_driver_sql(
        "SELECT is_admin FROM user WHERE id = ?",
        (target,),
    ).scalar_one_or_none()
    if target_is_admin is None:
        raise UnknownUser()
    required_ids = _target_household_ids(
        registry,
        connection,
        target,
        bool(target_is_admin),
    )
    return set(required_ids) == {household.id for household in writer_households}


def _admin_trusted_for_delete(
    registry: HouseholdRegistry,
    connection: Connection,
    issuer: str,
    target: str,
    writer_households: list[OpenHousehold],
) -> bool:
    if not _delete_scope_matches(
        registry,
        connection,
        target,
        writer_households,
    ):
        return False
    issuer_is_admin = connection.exec_driver_sql(
        "SELECT is_admin FROM user WHERE id = ?",
        (issuer,),
    ).scalar_one_or_none()
    return _admin_trusted_in_households(
        issuer,
        writer_households,
        issuer_is_admin=bool(issuer_is_admin),
    )


def _admin_trusted_in_households(
    issuer: str,
    households: list[OpenHousehold],
    *,
    issuer_is_admin: bool,
) -> bool:
    if not issuer_is_admin:
        return False
    trusted = True
    try:
        for household in households:
            with household.factory() as session:
                issuer_trusted = (
                    session.execute(
                        text(
                            """
                            SELECT 1
                            FROM install_admin
                            WHERE user_id = :user_id
                            """
                        ),
                        {"user_id": issuer},
                    ).first()
                    is not None
                )
                if not issuer_trusted:
                    trusted = False
    except (OSError, SQLAlchemyError):
        raise HouseholdUnavailable("Household is unavailable.") from None
    return trusted


def _target_household_ids(
    registry: HouseholdRegistry,
    connection: Connection,
    target: str,
    target_is_admin: bool,
) -> list[str]:
    registered_ids = registry.ids()
    if target_is_admin:
        return registered_ids
    registered = set(registered_ids)
    return [
        row[0]
        for row in connection.exec_driver_sql(
            "SELECT household_id FROM user_household WHERE user_id = ?",
            (target,),
        ).all()
        if row[0] in registered
    ]


def _reset_issuer_trusted(
    registry: HouseholdRegistry,
    connection: Connection,
    issuer: str,
    target: str,
) -> bool:
    return _admin_trusted_for_target(registry, connection, issuer, target)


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

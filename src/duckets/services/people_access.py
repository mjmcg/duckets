"""People, role, invite and recovery operations."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from duckets.auth.directory import (
    EmailTaken,
    InvalidEmail,
    UnknownUser,
    UserDirectory,
    validated_email_key,
)
from duckets.auth.passwords import hash_password
from duckets.auth.sessions import SessionRecord, SessionStore
from duckets.households.errors import UnknownHousehold
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import household_today
from duckets.models.access import NotAllowed, Principal, Role

_TOKEN_LIFETIME = timedelta(hours=24)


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
    token: str
    expires_at: datetime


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
                secrets.token_hex(8),
                token_hash(code),
                email_value,
                approver,
                _stamp(expires_at),
            ),
        )
    return AdminInviteGrant(f"admin.{code}", expires_at)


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
    password: str | None,
) -> tuple[str, bool]:
    invite = read_admin_invite(directory, token)
    approver = directory.get(invite.created_by)
    if approver is None or not approver.is_admin:
        raise NotAllowed()
    existing = directory.find(invite.email)
    if existing is not None:
        if signed_user_id != existing.id:
            raise SignInFirst()
        user_id = existing.id
        created = False
    else:
        if signed_user_id is not None:
            raise SignInFirst()
        if display_name is None or password is None:
            raise InvalidAccessInput("Enter a display name and password.")
        try:
            user_id = directory.create_user(invite.email, display_name, password)
        except EmailTaken:
            raise SignInFirst() from None
        created = True

    if any(not registry.is_unlocked(household_id) for household_id in registry.ids()):
        if created:
            directory.delete_user(user_id)
        raise HouseholdsLocked()

    trusted = []
    for household_id in registry.ids():
        household = registry.open(household_id)
        with household.factory() as session:
            if (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": approver.id},
                ).first()
                is not None
            ):
                trusted.append(household)
    try:
        for household in trusted:
            with household.writing(timeout=30), household.factory() as session:
                session.execute(
                    text(
                        """
                        INSERT OR IGNORE INTO install_admin (user_id, added_at)
                        VALUES (:user_id, :added_at)
                        """
                    ),
                    {
                        "user_id": user_id,
                        "added_at": _stamp(datetime.now(UTC)),
                    },
                )
                session.commit()
        with directory.transaction() as connection:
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
            connection.exec_driver_sql(
                """
                UPDATE user
                SET is_admin = 1, updated_at = ?
                WHERE id = ?
                """,
                (now, user_id),
            )
    except BaseException:
        if created:
            directory.delete_user(user_id)
        raise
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
) -> None:
    user = directory.get(user_id)
    if user is None:
        raise UnknownUser()
    if not value:
        directory.set_admin(user_id, False)
        for household_id in registry.ids():
            household = registry.open(household_id)
            with household.writing(timeout=30), household.factory() as session:
                session.execute(
                    text("DELETE FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": user_id},
                )
                session.commit()
        return

    opened = [registry.open(household_id) for household_id in registry.ids()]
    if any(not registry.is_unlocked(household.id) for household in opened):
        raise HouseholdsLocked()
    trusted = []
    for household in opened:
        with household.factory() as session:
            if (
                session.execute(
                    text(
                        """
                    SELECT 1
                    FROM install_admin
                    WHERE user_id = :user_id
                    """
                    ),
                    {"user_id": approver},
                ).first()
                is not None
            ):
                trusted.append(household)
    for household in trusted:
        with household.writing(timeout=30), household.factory() as session:
            session.execute(
                text(
                    """
                    INSERT OR IGNORE INTO install_admin (user_id, added_at)
                    VALUES (:user_id, :added_at)
                    """
                ),
                {
                    "user_id": user_id,
                    "added_at": _stamp(datetime.now(UTC)),
                },
            )
            session.commit()
    directory.set_admin(user_id, True)


def delete_account(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    user_id: str,
) -> None:
    from duckets.auth.directory import LastAdmin  # noqa: PLC0415

    with directory.transaction() as connection:
        row = connection.exec_driver_sql(
            "SELECT is_admin FROM user WHERE id = ?",
            (user_id,),
        ).first()
        if row is None:
            raise UnknownUser()
        if row[0] and (
            connection.exec_driver_sql("SELECT COUNT(*) FROM user WHERE is_admin = 1").scalar_one()
            <= 1
        ):
            raise LastAdmin()
        for household_id in registry.ids():
            household = registry.open(household_id)
            with household.writing(timeout=30), household.factory() as session:
                session.execute(
                    text("DELETE FROM membership WHERE user_id = :user_id"),
                    {"user_id": user_id},
                )
                session.execute(
                    text("DELETE FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": user_id},
                )
                session.commit()
        connection.exec_driver_sql("DELETE FROM user WHERE id = ?", (user_id,))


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
        membership = session.execute(
            text("SELECT 1 FROM membership WHERE user_id = :user_id"),
            {"user_id": user.id},
        ).first()
        if membership is not None or user.is_admin:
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


def accept_household_invite(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    token: str,
    *,
    signed_user_id: str | None,
    display_name: str | None,
    password: str | None,
) -> tuple[str, bool]:
    invite = read_household_invite(registry, token)
    existing = directory.find(invite.email)
    if existing is not None:
        if signed_user_id != existing.id:
            raise SignInFirst()
        user_id = existing.id
        created = False
    else:
        if signed_user_id is not None:
            raise SignInFirst()
        if display_name is None or password is None:
            raise InvalidAccessInput("Enter a display name and password.")
        try:
            user_id = directory.create_user(invite.email, display_name, password)
        except EmailTaken:
            raise SignInFirst() from None
        created = True

    household = registry.open(invite.household_id)
    try:
        with household.writing(timeout=30), household.factory() as session:
            creator = directory.get(invite.created_by)
            creator_admin = False
            if creator is not None:
                creator_admin = (
                    creator.is_admin
                    and session.execute(
                        text(
                            """
                        SELECT 1
                        FROM install_admin
                        WHERE user_id = :user_id
                        """
                        ),
                        {"user_id": creator.id},
                    ).first()
                    is not None
                )
            creator_owner = (
                creator is not None
                and session.execute(
                    text(
                        """
                    SELECT 1
                    FROM membership
                    WHERE user_id = :user_id AND role = 'owner'
                    """
                    ),
                    {"user_id": invite.created_by},
                ).first()
                is not None
            )
            if not creator_admin and (invite.role is Role.OWNER or not creator_owner):
                raise NotAllowed()
            if (
                invite.role is Role.VIEW_ONLY
                and invite.viewer_until is not None
                and invite.viewer_until < household_today(session)
            ):
                raise InvalidAccessInput("The Viewer end date can't be in the past.")

            membership = session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": user_id},
            ).first()
            accepted_user = directory.get(user_id)
            if membership is not None or (accepted_user is not None and accepted_user.is_admin):
                raise AlreadyInHousehold()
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
        directory.add_household(user_id, invite.household_id)
    except BaseException:
        if created:
            try:
                directory.delete_user(user_id)
            except BaseException:
                raise
        raise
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
) -> None:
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
            raise NotAllowed()
        if membership is None or membership["role"] not in {
            Role.MEMBER.value,
            Role.VIEW_ONLY.value,
        }:
            raise NotAllowed()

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

    if viewer_until_supplied and next_role is not Role.VIEW_ONLY:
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


def remove_household_user(
    session: Session,
    directory: UserDirectory,
    principal: Principal,
    user_id: str,
    household_id: str,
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
            raise NotAllowed()
        if membership not in {Role.MEMBER.value, Role.VIEW_ONLY.value}:
            raise NotAllowed()
    session.execute(
        text("DELETE FROM membership WHERE user_id = :user_id"),
        {"user_id": user_id},
    )
    if principal.is_admin:
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
    directory.remove_household(user_id, household_id)
    return user_id


def ensure_household_user(
    session: Session,
    directory: UserDirectory,
    user_id: str,
) -> None:
    membership = session.execute(
        text("SELECT 1 FROM membership WHERE user_id = :user_id"),
        {"user_id": user_id},
    ).first()
    trusted_admin = session.execute(
        text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
        {"user_id": user_id},
    ).first()
    user = directory.get(user_id)
    is_trusted_admin = trusted_admin is not None and user is not None and user.is_admin
    if membership is None and not is_trusted_admin:
        raise UnknownPerson()


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def create_reset(directory: UserDirectory, user_id: str) -> ResetGrant:
    user = directory.get(user_id)
    if user is None:
        raise UnknownUser()
    now = datetime.now(UTC)
    token = secrets.token_urlsafe(32)
    expires_at = now + _TOKEN_LIFETIME
    with directory.transaction() as connection:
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
                (id, user_id, token_hash, expires_at, used_at)
            VALUES (?, ?, ?, ?, NULL)
            """,
            (
                secrets.token_hex(8),
                user_id,
                token_hash(token),
                _stamp(expires_at),
            ),
        )
    return ResetGrant(token, user.id, user.email, expires_at)


def read_reset(directory: UserDirectory, token: str) -> ResetGrant:
    now = datetime.now(UTC)
    with directory.read() as connection:
        row = (
            connection.exec_driver_sql(
                """
                SELECT r.user_id, r.expires_at, u.email
                FROM reset_token AS r
                JOIN user AS u ON u.id = r.user_id
                WHERE r.token_hash = ?
                  AND r.used_at IS NULL
                  AND r.expires_at > ?
                """,
                (token_hash(token), _stamp(now)),
            )
            .mappings()
            .first()
        )
    if row is None:
        raise InvalidReset()
    return ResetGrant(
        token=token,
        user_id=row["user_id"],
        email=row["email"],
        expires_at=datetime.fromisoformat(row["expires_at"]),
    )


def finish_reset(
    sessions: SessionStore,
    token: str,
    password: str,
    device: str,
) -> tuple[str, str, SessionRecord]:
    password_hash = hash_password(password)
    now = datetime.now(UTC)
    new_token = secrets.token_urlsafe(32)
    session_id = secrets.token_hex(8)
    device = device.strip()[:100] or "Unknown browser"
    with sessions.directory.transaction() as connection:
        row = (
            connection.exec_driver_sql(
                """
                SELECT id, user_id
                FROM reset_token
                WHERE token_hash = ?
                  AND used_at IS NULL
                  AND expires_at > ?
                """,
                (token_hash(token), _stamp(now)),
            )
            .mappings()
            .first()
        )
        if row is None:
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


def _day(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None

"""Who is behind a household change, for its security log."""

from fastapi import Request

from duckets.services.security_log import Actor


def actor(request: Request) -> Actor:
    """The signed-in person, as the access check found them."""
    user, record = request.state.auth_user, request.state.auth_record
    return Actor(user.id, user.display_name, record.id, record.device)

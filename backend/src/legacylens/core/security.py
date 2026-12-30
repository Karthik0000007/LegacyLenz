"""Password hashing and short-lived access tokens."""

from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

ALGORITHM = "HS256"
ISSUER = "legacylens"
MIN_PASSWORD_LENGTH = 12

_hasher = PasswordHasher()
# Checked when an account does not exist, so response time does not reveal which emails do.
_UNKNOWN_USER_HASH = _hasher.hash("no-such-user-password")


class InvalidTokenError(Exception):
    """The token is malformed, expired or not signed by this server."""


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Passwords need at least {MIN_PASSWORD_LENGTH} characters")
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str | None) -> bool:
    try:
        matches = _hasher.verify(password_hash or _UNKNOWN_USER_HASH, password)
    except (VerificationError, InvalidHashError):
        return False
    return matches and password_hash is not None


def create_access_token(user_id: str, secret: str, minutes: int) -> str:
    """The token names the user only. Roles are read from the database on every request."""
    now = datetime.now(UTC)
    claims = {"sub": user_id, "iss": ISSUER, "iat": now, "exp": now + timedelta(minutes=minutes)}
    return jwt.encode(claims, secret, algorithm=ALGORITHM)


def read_access_token(token: str, secret: str) -> str:
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            issuer=ISSUER,
            options={"require": ["sub", "exp", "iat", "iss"]},
        )
    except jwt.InvalidTokenError as error:
        raise InvalidTokenError from error
    return str(claims["sub"])

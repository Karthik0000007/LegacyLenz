import jwt
import pytest

from legacylens.core import security
from legacylens.core.config import Settings

pytestmark = pytest.mark.security

SECRET = "k" * 40


def test_password_round_trip() -> None:
    hashed = security.hash_password("correct horse battery")
    assert "correct horse" not in hashed
    assert security.verify_password("correct horse battery", hashed)
    assert not security.verify_password("wrong", hashed)


def test_unknown_user_and_damaged_hash_never_verify() -> None:
    assert not security.verify_password("no-such-user-password", None)
    assert not security.verify_password("x", "not-a-hash")


def test_short_password_is_refused() -> None:
    with pytest.raises(ValueError, match="at least"):
        security.hash_password("short")


def test_token_round_trip() -> None:
    assert security.read_access_token(security.create_access_token("usr_1", SECRET, 5), SECRET) == (
        "usr_1"
    )


@pytest.mark.parametrize(
    "token",
    [
        "garbage",
        security.create_access_token("usr_1", SECRET, -1),
        security.create_access_token("usr_1", "z" * 40, 5),
        jwt.encode({"sub": "usr_1", "iss": "legacylens"}, SECRET, algorithm="HS256"),
        jwt.encode({"sub": "usr_1", "iss": "legacylens"}, None, algorithm="none"),
    ],
    ids=["malformed", "expired", "wrong_key", "no_expiry", "unsigned"],
)
def test_bad_tokens_are_rejected(token: str) -> None:
    with pytest.raises(security.InvalidTokenError):
        security.read_access_token(token, SECRET)


@pytest.mark.parametrize("secret", ["short", "change-me" * 5])
def test_weak_configuration_stops_startup(secret: str) -> None:
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(database_url="x", jwt_secret=secret, sandbox_token=SECRET)  # type: ignore[arg-type]

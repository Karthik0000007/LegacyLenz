import pytest

from legacylens.ingestion.secrets import REDACTED, redact

pytestmark = pytest.mark.security

# Built from pieces so that secret scanners do not flag this file.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
GITHUB = "ghp_" + "a1B2" * 9
JWT = "eyJhbGciOiJI" + ".eyJzdWIiOiIx" + ".c2lnbmF0dXJl"


@pytest.mark.parametrize(
    ("line", "secret", "rule"),
    [
        (f"key = {AWS}", AWS, "aws_access_key"),
        (f"# old token {GITHUB}", GITHUB, "github_token"),
        (f"Authorization: Bearer {JWT}", JWT, "jwt"),
        ("DB = 'mysql://root:hunter22@db/shop'", "hunter22", "url_password"),
        ("DB_PASSWORD = 'hunter22'", "hunter22", "assigned_secret"),
        ('  "apiKey": "abcd1234",', "abcd1234", "assigned_secret"),
        ("spring.datasource.password=hunter22", "hunter22", "assigned_secret"),
        ("password: str = 'hunter22'", "hunter22", "assigned_secret"),
    ],
)
def test_secret_is_removed_and_located(line: str, secret: str, rule: str) -> None:
    text, findings = redact(f"first\n{line}\nlast")
    assert secret not in text
    assert REDACTED in text
    assert (rule, 2) in [(f.rule, f.line) for f in findings]
    assert secret not in repr(findings)


def test_private_key_block_keeps_line_numbers() -> None:
    begin, end = "-----BEGIN RSA PRIVATE " + "KEY-----", "-----END RSA PRIVATE " + "KEY-----"
    text, findings = redact(f"a\n{begin}\nMIIE\nabcd\n{end}\nb")
    assert text.split("\n") == ["a", *[REDACTED] * 4, "b"]
    assert [(f.rule, f.line) for f in findings] == [("private_key", 2)]


@pytest.mark.parametrize(
    "line",
    [
        "password = get_password()",
        "token = os.environ['TOKEN']",
        "def reset_password(user):",
        "password_hash VARCHAR(255) NOT NULL,",
        "See https://example.com/docs:guide",
        "パスワードを入力してください",
    ],
)
def test_ordinary_code_is_unchanged(line: str) -> None:
    assert redact(line) == (line, [])

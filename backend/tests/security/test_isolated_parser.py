import subprocess
import time

import pytest

from legacylens.evidence import isolated
from legacylens.evidence.isolated import ParserFailedError, ParserProcess
from legacylens.evidence.scan import scan_file


def test_result_is_identical_to_direct_parsing() -> None:
    data = "import os\npassword = 'hunter22'\ndef 注文(): ...\n".encode()
    with ParserProcess(30) as parser:
        assert parser.scan("a.py", "python", data) == scan_file("a.py", "python", data)


def test_slow_file_is_stopped_and_the_next_one_still_works() -> None:
    # A long operator chain takes far longer than the limit to analyze.
    slow = b"SELECT " + b"(" * 200 + b"1" + b")" * 200 + b";\n"
    with ParserProcess(0.02) as parser:
        started = time.monotonic()
        result = parser.scan("slow.sql", "sql", slow * 3000)
        assert (result.status, result.issues[0].code) == ("failed", "PARSE_TIMEOUT")
        assert time.monotonic() - started < 30
        parser._timeout = 30
        assert parser.scan("ok.py", "python", b"x = 1\n").status == "parsed"


def test_crash_costs_only_the_file() -> None:
    with ParserProcess(30) as parser:
        parser.scan("a.py", "python", b"x = 1\n")
        assert parser._process is not None
        parser._process.kill()
        parser._process.wait()
        assert parser.scan("b.py", "python", b"x = 1\n").issues[0].code == "PARSER_CRASHED"
        assert parser.scan("c.py", "python", b"x = 1\n").status == "parsed"


def test_error_in_a_parser_is_not_shown_with_source() -> None:
    with ParserProcess(30) as parser, pytest.raises(ParserFailedError, match=r"^AttributeError$"):
        parser.convert("SELECT 1", {"tables": "secret text"})


def test_the_process_gets_no_secrets_and_no_worker_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JWT_SECRET", "must-not-be-visible")
    check = (
        "import os, sys, legacylens.evidence.parser_process;"
        "print(sorted(os.environ), 'faiss' in sys.modules, 'sqlalchemy' in sys.modules,"
        "'httpx' in sys.modules)"
    )
    started: list[dict[str, str]] = []
    original = subprocess.Popen

    def spy(*arguments: object, **options: dict[str, str]) -> object:
        started.append(options["env"])
        return original(*arguments, **options)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", spy)
    with ParserProcess(30) as parser:
        assert parser.scan("a.py", "python", b"x = 1\n").status == "parsed"
    (environment,) = started
    assert "JWT_SECRET" not in environment
    monkeypatch.undo()
    command = [*isolated.COMMAND[: isolated.COMMAND.index("-m")], "-c", check]
    result = subprocess.run(  # noqa: S603
        command, env=environment, capture_output=True, text=True, check=True
    )
    assert "JWT_SECRET" not in result.stdout
    assert result.stdout.strip().endswith("False False False")


def test_other_encodings_can_be_loaded_inside_the_memory_limit() -> None:
    source = "# -*- coding: cp932 -*-\nPREFIX = '得意先'\n".encode("cp932")
    with ParserProcess(30) as parser:
        assert parser.scan("a.py", "python", source).status == "parsed"

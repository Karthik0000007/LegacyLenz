import pytest

from legacylens.evidence.claims import content_hash
from legacylens.evidence.scan import is_complete, scan_file, summarize
from legacylens.ingestion.text import decode_source

JAPANESE = "# 受注処理\ndef order():\n    return '注文を登録しました'\n"


@pytest.mark.parametrize(
    ("encoding", "expected"), [("utf-8", "utf-8"), ("cp932", "cp932"), ("euc_jp", "euc_jp")]
)
def test_japanese_encodings_are_detected(encoding: str, expected: str) -> None:
    decoded = decode_source(JAPANESE.encode(encoding))
    assert decoded is not None
    assert (decoded.text, decoded.encoding) == (JAPANESE, expected)


def test_line_endings_and_bom_are_normalized() -> None:
    decoded = decode_source(b"\xef\xbb\xbfa\r\nb\rc")
    assert decoded is not None
    assert decoded.text == "a\nb\nc"


def test_binary_content_is_unreadable() -> None:
    scan = scan_file("a.py", "python", b"\x00\x01")
    assert (scan.status, scan.issues[0].code) == ("unreadable", "ENCODING_UNSUPPORTED")


def test_shift_jis_file_is_scanned_with_correct_evidence() -> None:
    scan = scan_file("order.py", "python", JAPANESE.encode("cp932"))
    assert (scan.status, scan.encoding) == ("parsed", "cp932")
    chunk = next(c for c in scan.chunks if c.chunk_type == "function")
    assert (chunk.start_line, chunk.end_line) == (2, 3)
    assert chunk.content_hash == content_hash("\n".join(JAPANESE.split("\n")[1:3]))


def test_broken_file_is_still_citable() -> None:
    scan = scan_file("bad.py", "python", b"def broken(:\n")
    assert scan.status == "failed"
    assert [c.chunk_type for c in scan.chunks] == ["text"]


def test_summary_shows_what_was_not_covered() -> None:
    scans = [
        scan_file("a.py", "python", b"x = 1\n"),
        scan_file("b.py", "python", b"def broken(:\n"),
        scan_file("C.cob", None, b"MOVE A TO B."),
        scan_file("README.md", "markdown", b"password = 'hunter22'\n"),
    ]
    summary = summarize(scans)
    assert (summary["files_total"], summary["files_analyzable"], summary["files_parsed"]) == (
        4,
        2,
        1,
    )
    assert summary["files_by_language"]["python"] == {"parsed": 1, "failed": 1}
    assert summary["issues"][0]["path"] == "b.py"
    assert summary["secrets"] == [{"path": "README.md", "rule": "assigned_secret", "line": 1}]
    assert "hunter22" not in str(summary)
    assert not is_complete(summary)
    assert is_complete(summarize(scans[:1]))

"""Abuse cases for ZIP import. A rejected archive must leave nothing on disk."""

import hashlib
import stat
import zipfile
from pathlib import Path

import pytest

from legacylens.ingestion.archive import ArchiveError, ArchiveLimits, extract_archive

pytestmark = pytest.mark.security

LIMITS = ArchiveLimits(
    max_archive_bytes=1_000_000,
    max_total_bytes=200_000,
    max_files=20,
    max_file_bytes=100_000,
)


def make_zip(path: Path, entries: list[tuple[str | zipfile.ZipInfo, bytes]]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)
    return path


def special_entry(name: str, file_type: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (file_type | 0o777) << 16
    return info


def assert_rejected(archive: Path, dest: Path, code: str, limits: ArchiveLimits = LIMITS) -> None:
    with pytest.raises(ArchiveError) as caught:
        extract_archive(archive, dest, limits)
    assert caught.value.code == code
    assert not dest.exists()
    assert not list(dest.parent.glob(f"{dest.name}.partial*"))


def test_extracts_files_with_hashes(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "ok.zip", [("src/app.py", b"x = 1\n"), ("README.md", b"hi")])
    result = extract_archive(archive, tmp_path / "out", LIMITS)

    assert [f.path for f in result.files] == ["README.md", "src/app.py"]
    app = result.files[1]
    assert app.sha256 == hashlib.sha256(b"x = 1\n").hexdigest()
    assert app.size_bytes == 6
    assert (tmp_path / "out" / "src" / "app.py").read_bytes() == b"x = 1\n"


def test_keeps_japanese_file_names(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "ja.zip", [("設計/受注.sql", b"SELECT 1;")])
    result = extract_archive(archive, tmp_path / "out", LIMITS)
    assert result.files[0].path == "設計/受注.sql"
    assert (tmp_path / "out" / "設計" / "受注.sql").exists()


@pytest.mark.parametrize(
    "name",
    [
        "../evil.py",
        "src/../../evil.py",
        "/etc/passwd",
        "C:/Windows/evil.py",
        "C:evil.py",
        "..\\evil.py",
        "\\\\server\\share\\evil.py",
        "src/file.txt:stream",
        "src/CON",
        "src/aux.py",
        "src/trailing. ",
        "src/line\nbreak.py",
    ],
)
def test_rejects_unsafe_paths(tmp_path: Path, name: str) -> None:
    archive = make_zip(tmp_path / "bad.zip", [("ok.py", b"1"), (name, b"evil")])
    assert_rejected(archive, tmp_path / "out", "ARCHIVE_PATH_REJECTED")


@pytest.mark.parametrize("file_type", [stat.S_IFLNK, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFIFO])
def test_rejects_links_and_devices(tmp_path: Path, file_type: int) -> None:
    archive = make_zip(tmp_path / "s.zip", [(special_entry("link", file_type), b"/etc/passwd")])
    assert_rejected(archive, tmp_path / "out", "ARCHIVE_ENTRY_TYPE_REJECTED")


def test_unsafe_path_is_rejected_even_when_excluded(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "bad.zip", [("../node_modules/x.js", b"evil")])
    with pytest.raises(ArchiveError) as caught:
        extract_archive(archive, tmp_path / "out", LIMITS, exclude=lambda _: "excluded")
    assert caught.value.code == "ARCHIVE_PATH_REJECTED"


@pytest.mark.parametrize(
    "names", [["A.py", "a.py"], ["caf\u00e9.py", "cafe\u0301.py"], ["src", "src/app.py"]]
)
def test_rejects_colliding_paths(tmp_path: Path, names: list[str]) -> None:
    archive = make_zip(tmp_path / "dup.zip", [(name, b"1") for name in names])
    assert_rejected(archive, tmp_path / "out", "ARCHIVE_PATH_CONFLICT")


def test_rejects_too_many_files(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "many.zip", [(f"f{i}.py", b"") for i in range(21)])
    assert_rejected(archive, tmp_path / "out", "FILE_LIMIT_EXCEEDED")


def test_rejects_oversized_file(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "big.zip", [("big.sql", b"\0" * 100_001)])
    assert_rejected(archive, tmp_path / "out", "FILE_SIZE_EXCEEDED")


def test_rejects_zip_bomb_by_total_size(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "bomb.zip", [(f"{i}.txt", b"\0" * 90_000) for i in range(3)])
    assert_rejected(archive, tmp_path / "out", "ARCHIVE_EXPANDED_SIZE_EXCEEDED")


def test_rejects_large_archive(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "a.zip", [("a.py", b"1")])
    tiny = ArchiveLimits(10, 200_000, 20, 100_000)
    assert_rejected(archive, tmp_path / "out", "ARCHIVE_TOO_LARGE", tiny)


def test_rejects_non_zip(tmp_path: Path) -> None:
    fake = tmp_path / "fake.zip"
    fake.write_bytes(b"not a zip at all")
    assert_rejected(fake, tmp_path / "out", "ARCHIVE_INVALID")


def test_rejects_corrupt_entry(tmp_path: Path) -> None:
    archive = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as handle:
        handle.writestr("a.py", b"ORIGINAL")
    archive.write_bytes(archive.read_bytes().replace(b"ORIGINAL", b"TAMPERED", 1))
    assert_rejected(archive, tmp_path / "out", "ARCHIVE_INVALID")


def test_excluded_files_are_reported_not_extracted(tmp_path: Path) -> None:
    archive = make_zip(
        tmp_path / "ex.zip", [("app.py", b"1"), ("node_modules/huge.js", b"\0" * 150_000)]
    )
    result = extract_archive(
        archive,
        tmp_path / "out",
        LIMITS,
        exclude=lambda path: "default_exclusion" if path.startswith("node_modules/") else None,
    )
    assert [f.path for f in result.files] == ["app.py"]
    assert [(e.path, e.reason) for e in result.excluded] == [
        ("node_modules/huge.js", "default_exclusion")
    ]
    assert not (tmp_path / "out" / "node_modules").exists()


def test_never_overwrites_an_existing_snapshot(tmp_path: Path) -> None:
    archive = make_zip(tmp_path / "ok.zip", [("a.py", b"1")])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "keep.txt").write_text("keep")
    with pytest.raises(FileExistsError):
        extract_archive(archive, dest, LIMITS)
    assert (dest / "keep.txt").read_text() == "keep"

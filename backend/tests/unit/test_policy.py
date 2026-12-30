import zipfile
from pathlib import Path

import pytest

from legacylens.ingestion.archive import ArchiveError, ArchiveLimits, extract_archive
from legacylens.ingestion.policy import detect_language, find_wrapper_folder, read_import_policy


def make_zip(path: Path, files: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


def test_github_style_archive_is_unwrapped_and_filtered(tmp_path: Path) -> None:
    archive = make_zip(
        tmp_path / "a.zip",
        {
            "shop-main/.gitignore": "*.log\n/local/\n",
            "shop-main/.legacylensignore": "docs/old/\n",
            "shop-main/src/app.py": "x = 1",
            "shop-main/src/設計.sql": "SELECT 1;",
            "shop-main/local/settings.py": "x",
            "shop-main/docs/old/a.md": "old",
            "shop-main/node_modules/lib/i.js": "x",
            "shop-main/web/app.min.js": "x",
            "shop-main/logo.png": "x",
        },
    )
    root, exclude = read_import_policy(archive)
    result = extract_archive(
        archive, tmp_path / "out", ArchiveLimits(10**6, 10**6, 100, 10**6), exclude, root
    )
    assert [f.path for f in result.files] == [
        ".gitignore", ".legacylensignore", "src/app.py", "src/設計.sql",
    ]  # fmt: skip
    assert {e.path: e.reason for e in result.excluded} == {
        "docs/old/a.md": "legacylensignore",
        "local/settings.py": "gitignore",
        "logo.png": "unsupported_type",
        "node_modules/lib/i.js": "default_directory",
        "web/app.min.js": "generated_file",
    }


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["app/README.md", "app/src/x.py"], "app"),
        (["src/x.py", "src/y.py"], ""),
        (["a/README.md", "b/x.py"], ""),
        (["README.md"], ""),
        ([], ""),
    ],
)
def test_wrapper_folder_needs_a_project_marker(paths: list[str], expected: str) -> None:
    assert find_wrapper_folder(paths) == expected


def test_unreadable_archive_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "x.zip").write_bytes(b"nope")
    with pytest.raises(ArchiveError) as caught:
        read_import_policy(tmp_path / "x.zip")
    assert caught.value.code == "ARCHIVE_INVALID"


def test_language_detection() -> None:
    assert detect_language("A/B.JAVA") == "java"
    assert detect_language("Dockerfile") == "dockerfile"
    assert detect_language("photo.jpg") is None

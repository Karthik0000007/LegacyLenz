"""Extract an untrusted ZIP archive into an immutable snapshot directory.

Every entry is validated before anything is written. Sizes are enforced on the bytes
actually produced, because the sizes declared in ZIP headers can lie. Files are written to
a temporary sibling directory that becomes the snapshot only when the whole import succeeds.
"""

import hashlib
import re
import shutil
import stat
import tempfile
import unicodedata
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CHUNK_BYTES = 64 * 1024
ENCRYPTED_FLAG = 0x1
WINDOWS_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.IGNORECASE)


@dataclass(frozen=True)
class ArchiveLimits:
    max_archive_bytes: int
    max_total_bytes: int
    max_files: int
    max_file_bytes: int


@dataclass(frozen=True)
class ExtractedFile:
    path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ExcludedFile:
    path: str
    reason: str


@dataclass(frozen=True)
class ExtractionResult:
    files: list[ExtractedFile]
    excluded: list[ExcludedFile]


class ArchiveError(Exception):
    """The archive was rejected. `code` is stable and safe to return to clients."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def normalize_entry_path(raw: str) -> str:
    """Return a safe relative POSIX path, or raise if the entry could escape or confuse."""
    path = unicodedata.normalize("NFC", raw.replace("\\", "/"))
    if any(unicodedata.category(char) == "Cc" for char in path):
        raise ArchiveError("ARCHIVE_PATH_REJECTED", "An entry name contains control characters.")
    # A colon covers drive letters and NTFS alternate data streams.
    if path.startswith("/") or ":" in path:
        raise ArchiveError("ARCHIVE_PATH_REJECTED", "An entry uses an absolute or special path.")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if not parts:
        raise ArchiveError("ARCHIVE_PATH_REJECTED", "An entry has an empty path.")
    for part in parts:
        if part == ".." or part != part.rstrip(". ") or WINDOWS_RESERVED.match(part):
            raise ArchiveError("ARCHIVE_PATH_REJECTED", "An entry has an unsafe path segment.")
    return "/".join(parts)


def extract_archive(
    archive_path: Path,
    dest: Path,
    limits: ArchiveLimits,
    exclude: Callable[[str], str | None] = lambda _: None,
    root: str = "",
) -> ExtractionResult:
    """Validate and extract an archive.

    `exclude` returns a reason to skip a path, or None. `root` is a wrapping folder to remove
    from every path, such as the "project-main" folder in archives downloaded from GitHub.
    """
    if dest.exists():
        raise FileExistsError(f"Snapshot directory already exists: {dest.name}")
    if archive_path.stat().st_size > limits.max_archive_bytes:
        raise ArchiveError("ARCHIVE_TOO_LARGE", "The archive exceeds the upload size limit.")

    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = Path(tempfile.mkdtemp(prefix=f"{dest.name}.partial", dir=dest.parent))
    try:
        with zipfile.ZipFile(archive_path) as archive:
            selected, excluded = _select_entries(archive, limits, exclude, root)
            files = _write_entries(archive, selected, partial, limits)
        partial.rename(dest)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as error:
        raise ArchiveError("ARCHIVE_INVALID", "The file is not a readable ZIP archive.") from error
    finally:
        # After a successful rename the temporary directory no longer exists.
        shutil.rmtree(partial, ignore_errors=True)
    return ExtractionResult(files=files, excluded=excluded)


def _select_entries(
    archive: zipfile.ZipFile,
    limits: ArchiveLimits,
    exclude: Callable[[str], str | None],
    root: str,
) -> tuple[list[tuple[str, zipfile.ZipInfo]], list[ExcludedFile]]:
    selected: list[tuple[str, zipfile.ZipInfo]] = []
    excluded: list[ExcludedFile] = []
    seen_files: set[str] = set()
    seen_parents: set[str] = set()

    for info in archive.infolist():
        path = normalize_entry_path(info.orig_filename)
        _check_entry_type(info)
        if info.is_dir():
            continue
        if root:
            path = path.removeprefix(f"{root}/")

        # Compare case-insensitively so a snapshot means the same thing on every system.
        key = path.casefold()
        segments = key.split("/")
        parents = {"/".join(segments[:i]) for i in range(1, len(segments))}
        if key in seen_files or key in seen_parents or parents & seen_files:
            raise ArchiveError("ARCHIVE_PATH_CONFLICT", "Two entries resolve to the same path.")
        seen_files.add(key)
        seen_parents |= parents

        reason = exclude(path)
        if reason is not None:
            excluded.append(ExcludedFile(path=path, reason=reason))
            continue
        selected.append((path, info))
        if len(selected) > limits.max_files:
            raise ArchiveError("FILE_LIMIT_EXCEEDED", "The archive contains too many files.")

    selected.sort(key=lambda item: item[0])
    excluded.sort(key=lambda item: item.path)
    return selected, excluded


def _check_entry_type(info: zipfile.ZipInfo) -> None:
    file_type = stat.S_IFMT(info.external_attr >> 16)
    if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise ArchiveError("ARCHIVE_ENTRY_TYPE_REJECTED", "Links and device files are not allowed.")
    if info.flag_bits & ENCRYPTED_FLAG:
        raise ArchiveError("ARCHIVE_ENCRYPTED", "Encrypted archives are not supported.")


def _write_entries(
    archive: zipfile.ZipFile,
    selected: list[tuple[str, zipfile.ZipInfo]],
    root: Path,
    limits: ArchiveLimits,
) -> list[ExtractedFile]:
    files: list[ExtractedFile] = []
    total = 0
    for path, info in selected:
        target = root.joinpath(*path.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        with archive.open(info) as source, target.open("xb") as sink:
            while chunk := source.read(CHUNK_BYTES):
                size += len(chunk)
                total += len(chunk)
                if size > limits.max_file_bytes:
                    raise ArchiveError("FILE_SIZE_EXCEEDED", "A file exceeds the size limit.")
                if total > limits.max_total_bytes:
                    raise ArchiveError(
                        "ARCHIVE_EXPANDED_SIZE_EXCEEDED", "The expanded archive is too large."
                    )
                digest.update(chunk)
                sink.write(chunk)
        files.append(ExtractedFile(path=path, size_bytes=size, sha256=digest.hexdigest()))
    return files

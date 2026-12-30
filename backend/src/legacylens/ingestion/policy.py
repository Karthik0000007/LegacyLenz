"""Decide which files are imported and how deeply each one can be analyzed."""

import zipfile
from collections.abc import Callable
from pathlib import Path

import pathspec

from legacylens.ingestion.archive import ArchiveError, normalize_entry_path

IGNORE_FILES = (".gitignore", ".legacylensignore")
MAX_IGNORE_FILE_BYTES = 256 * 1024

EXCLUDED_DIRECTORIES = {
    ".git", ".hg", ".svn", ".idea", ".vscode", ".venv", "venv", "__pycache__", "node_modules",
    "target", "build", "dist", "vendor", ".gradle", ".mypy_cache", ".pytest_cache", ".tox",
}  # fmt: skip
GENERATED_SUFFIXES = (".min.js", ".min.css", ".bundle.js", ".map")

# Deep analysis extracts symbols and relationships. Text files can only be cited.
DEEP_LANGUAGES = {
    ".py": "python", ".java": "java", ".ts": "typescript", ".tsx": "tsx",
    ".js": "javascript", ".jsx": "javascript", ".sql": "sql",
}  # fmt: skip
TEXT_LANGUAGES = {
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".toml": "toml", ".xml": "xml",
    ".properties": "properties", ".md": "markdown", ".gradle": "gradle", ".txt": "text",
}  # fmt: skip
TEXT_FILE_NAMES = {"dockerfile": "dockerfile", "makefile": "makefile"}

# A single top-level folder is only a wrapper when it directly contains one of these.
PROJECT_MARKERS = {
    ".gitignore", ".legacylensignore", "readme.md", "readme.txt", "readme", "pyproject.toml",
    "requirements.txt", "setup.py", "package.json", "pom.xml", "build.gradle",
    "build.gradle.kts", "makefile",
}  # fmt: skip


def detect_language(path: str) -> str | None:
    file = Path(path)
    suffix = file.suffix.lower()
    return (
        DEEP_LANGUAGES.get(suffix)
        or TEXT_LANGUAGES.get(suffix)
        or TEXT_FILE_NAMES.get(file.name.lower())
    )


def has_deep_analysis(language: str | None) -> bool:
    return language in DEEP_LANGUAGES.values()


def find_wrapper_folder(paths: list[str]) -> str:
    """Return the folder that wraps the whole project, or an empty string."""
    tops = {path.split("/", 1)[0] for path in paths}
    if len(tops) != 1 or any("/" not in path for path in paths):
        return ""
    children = {path.split("/")[1].lower() for path in paths if path.count("/") == 1}
    return tops.pop() if children & PROJECT_MARKERS else ""


def read_import_policy(archive_path: Path) -> tuple[str, Callable[[str], str | None]]:
    """Return the wrapper folder and the exclusion rule for an archive.

    Only ignore files at the project root are honoured.
    """
    try:
        with zipfile.ZipFile(archive_path) as archive:
            entries = {
                normalize_entry_path(info.orig_filename): info
                for info in archive.infolist()
                if not info.is_dir()
            }
            root = find_wrapper_folder(list(entries))
            specs: list[tuple[str, pathspec.GitIgnoreSpec]] = []
            for name in IGNORE_FILES:
                info = entries.get(f"{root}/{name}" if root else name)
                if info is None:
                    continue
                with archive.open(info) as handle:
                    data = handle.read(MAX_IGNORE_FILE_BYTES + 1)
                if len(data) > MAX_IGNORE_FILE_BYTES:
                    raise ArchiveError("IGNORE_FILE_TOO_LARGE", f"{name} is too large.")
                lines = data.decode("utf-8", errors="replace").splitlines()
                specs.append((name.removeprefix("."), _compile_ignore(name, lines)))
    except (zipfile.BadZipFile, EOFError, NotImplementedError, RuntimeError) as error:
        raise ArchiveError("ARCHIVE_INVALID", "The file is not a readable ZIP archive.") from error

    def exclude(path: str) -> str | None:
        parts = path.lower().split("/")
        if EXCLUDED_DIRECTORIES.intersection(parts[:-1]):
            return "default_directory"
        if parts[-1].endswith(GENERATED_SUFFIXES):
            return "generated_file"
        for name, spec in specs:
            if spec.match_file(path):
                return name
        if detect_language(path) is None and parts[-1] not in IGNORE_FILES:
            return "unsupported_type"
        return None

    return root, exclude


def _compile_ignore(name: str, lines: list[str]) -> pathspec.GitIgnoreSpec:
    try:
        return pathspec.GitIgnoreSpec.from_lines(lines)
    except ValueError as error:
        raise ArchiveError("IGNORE_FILE_INVALID", f"{name} has an invalid pattern.") from error

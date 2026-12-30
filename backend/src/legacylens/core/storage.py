"""Files on disk. The database refers to them by id and hash, never by absolute path."""

import json
import re
import shutil
import time
from pathlib import Path
from uuid import uuid4

KINDS = {"snapshots": "source", "indexes": "index", "migrations": "artifacts"}
UPLOAD_LIFETIME_SECONDS = 24 * 60 * 60
_ID = re.compile(r"[a-z]+_[0-9a-f]{32}")


class StorageLimitError(Exception):
    """The project's quota or the free disk space is used up."""


class Storage:
    def __init__(self, data_dir: Path) -> None:
        self._root = data_dir

    def usage(self, project_id: str) -> dict[str, int]:
        """Bytes by kind of data."""
        folder = self.project(project_id)
        return {kind: _size(folder / name) for name, kind in KINDS.items()}

    def free_bytes(self) -> int:
        return shutil.disk_usage(self._root).free

    def check_space(
        self, project_id: str, needed: int, *, max_project_bytes: int, min_free_bytes: int
    ) -> None:
        """Refuse work that would not fit, before anything is written."""
        used = sum(self.usage(project_id).values())
        if used + needed > max_project_bytes or self.free_bytes() - needed < min_free_bytes:
            raise StorageLimitError(project_id)

    def remove_old_uploads(self) -> int:
        """Uploads are deleted after their import. This finds those of a crashed one."""
        oldest = time.time() - UPLOAD_LIFETIME_SECONDS
        removed = 0
        for path in (self._root / "uploads").glob("*.zip"):
            if path.stat().st_mtime < oldest:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def upload(self, upload_id: str) -> Path:
        return self._root / "uploads" / f"{_checked(upload_id)}.zip"

    def project(self, project_id: str) -> Path:
        return self._root / "projects" / _checked(project_id)

    def snapshot(self, project_id: str, repository_id: str) -> Path:
        return self.project(project_id) / "snapshots" / _checked(repository_id)

    def index(self, project_id: str, scan_run_id: str) -> Path:
        return self.project(project_id) / "indexes" / _checked(scan_run_id)

    def migration(self, project_id: str, run_id: str) -> Path:
        return self.project(project_id) / "migrations" / _checked(run_id)

    def write_json(self, path: Path, value: object) -> None:
        """Replace the file in one step, so that a crash never leaves half of it."""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f".{uuid4().hex}.tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)

    def read_file(self, project_id: str, repository_id: str, path: str) -> bytes | None:
        """Read one snapshot file, or None when it is missing or outside the snapshot."""
        root = self.snapshot(project_id, repository_id).resolve()
        target = root.joinpath(*path.split("/")).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return None
        return target.read_bytes()

    def delete_project(self, project_id: str) -> None:
        folder = self.project(project_id)
        if folder.exists():
            shutil.rmtree(folder)


def _size(folder: Path) -> int:
    total = 0
    for root, _, files in folder.walk():
        for name in files:
            try:
                total += (root / name).stat().st_size
            except FileNotFoundError:
                # Deleted while counting.
                continue
    return total


def _checked(identifier: str) -> str:
    if not _ID.fullmatch(identifier):
        raise ValueError("Invalid storage identifier")
    return identifier

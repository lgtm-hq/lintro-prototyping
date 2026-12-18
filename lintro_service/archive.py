"""Export one repository's store to a single file, and import it back.

The export format is the SQLite file itself, snapshotted with SQLite's online
backup API, so it is consistent even while the service is running. Import
validates the file (integrity check, schema version, recorded repository)
before copying it into a data directory that must not already hold that
repository.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

from lintro_service.config import REPO_PATTERN
from lintro_service.store import SCHEMA_VERSION, RepoStore, repo_store_path

__all__ = ["ArchiveError", "export_repo", "import_repo"]


class ArchiveError(RuntimeError):
    """An export or import was refused."""


def export_repo(*, data_dir: Path, repo: str, out: Path) -> Path:
    """Snapshot *repo*'s store into *out*.

    Args:
        data_dir: Service data root.
        repo: ``owner/name``.
        out: Destination file; must not exist.

    Returns:
        The written path.

    Raises:
        ArchiveError: When the repository has no store, *out* exists, or
            *out* cannot be written.
    """
    source = repo_store_path(data_dir, repo)
    if not source.is_file():
        raise ArchiveError(f"No store for {repo} under {data_dir}")
    if out.exists():
        raise ArchiveError(f"Refusing to overwrite {out}")
    with RepoStore(path=source, repo=repo) as store:
        try:
            store.backup_to(out)
        except (sqlite3.Error, OSError) as exc:
            raise ArchiveError(f"Cannot write {out}: {exc}") from exc
    return out


def _inspect(archive: Path) -> tuple[str, int]:
    """Return ``(repo, schema_version)`` of a valid archive.

    Args:
        archive: Candidate file.

    Returns:
        The recorded identity.

    Raises:
        ArchiveError: When the file is not a usable store.
    """
    uri = f"{archive.resolve().as_uri()}?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise ArchiveError(f"{archive} is not a SQLite file: {exc}") from exc
    try:
        check = db.execute("PRAGMA integrity_check").fetchone()
        if check is None or check[0] != "ok":
            raise ArchiveError(f"{archive} failed integrity_check: {check}")
        rows = dict(db.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.Error as exc:
        raise ArchiveError(f"{archive} is not a lintro service store: {exc}") from exc
    finally:
        db.close()
    repo = str(rows.get("repo", ""))
    try:
        version = int(rows.get("schema_version", "0"))
    except ValueError as exc:
        raise ArchiveError(f"{archive} has a bad schema_version") from exc
    if not REPO_PATTERN.match(repo):
        # The name becomes a path component: never trust it unvalidated.
        raise ArchiveError(f"{archive} records an invalid repository {repo!r}")
    return repo, version


def import_repo(*, archive: Path, data_dir: Path, expect_repo: str = "") -> str:
    """Restore an exported store into *data_dir*.

    Args:
        archive: File written by :func:`export_repo`.
        data_dir: Destination data root.
        expect_repo: When set, the archive must belong to this repository.

    Returns:
        The restored repository's ``owner/name``.

    Raises:
        ArchiveError: On a bad archive, a repository mismatch, an unknown
            schema version, or when the destination already holds the repo.
    """
    if not archive.is_file():
        raise ArchiveError(f"No archive at {archive}")
    repo, version = _inspect(archive)
    if expect_repo and repo != expect_repo:
        raise ArchiveError(f"Archive holds {repo}, not {expect_repo}")
    if version != SCHEMA_VERSION:
        raise ArchiveError(
            f"Archive schema {version}; this build reads {SCHEMA_VERSION}",
        )
    target = repo_store_path(data_dir, repo)
    repos_root = (data_dir / "repos").resolve()
    if target.resolve().parent != repos_root:
        raise ArchiveError(f"Refusing a target outside {repos_root}: {target}")
    if target.exists():
        raise ArchiveError(f"{target} already exists; import needs an empty slot")
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".sqlite.partial")
    shutil.copyfile(archive, partial)
    partial.replace(target)
    return repo

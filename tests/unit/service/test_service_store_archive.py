"""Per-repo SQLite isolation and the export/import round trip."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from assertpy import assert_that

from lintro_service.archive import ArchiveError, export_repo, import_repo
from lintro_service.store import RepoStore, RepoStoreError, RunRecord, repo_store_path
from tests.unit.service.conftest import REPO_A, REPO_B, SHA_1, SHA_2, MakeService, pull


def _row(repo: str, pr: int = 1) -> RunRecord:
    """Build a completed run row."""
    return RunRecord(
        repo=repo,
        pr_number=pr,
        head_sha=SHA_1,
        status="completed",
        started_at="2026-12-18T10:00:00+00:00",
        finished_at="2026-12-18T10:01:00+00:00",
        cost_usd=0.1,
    )


def test_store_refuses_another_repos_record(tmp_path: Path) -> None:
    """Repo A's store rejects a run that names repo B."""
    with RepoStore.open(data_dir=tmp_path, repo=REPO_A) as store:
        with pytest.raises(RepoStoreError, match="refused a record"):
            store.record_run(_row(REPO_B))
        assert_that(store.runs()).is_empty()


def test_store_file_cannot_be_reopened_as_another_repo(tmp_path: Path) -> None:
    """A file bound to repo A cannot be opened as repo B."""
    path = repo_store_path(tmp_path, REPO_A)
    RepoStore(path=path, repo=REPO_A).close()

    with pytest.raises(RepoStoreError, match="holds 'acme/alpha'"):
        RepoStore(path=path, repo=REPO_B)


def test_store_refuses_another_repos_review_state(tmp_path: Path) -> None:
    """Lintro review state that names repo B is refused by A's store."""
    with RepoStore.open(data_dir=tmp_path, repo=REPO_A) as store:
        with pytest.raises(RepoStoreError, match="refused state"):
            store.save_review_state(pr_number=1, state={"repo": REPO_B}, now="t")
        assert_that(store.load_review_state(pr_number=1)).is_none()


def test_export_import_round_trip(make_service: MakeService, tmp_path: Path) -> None:
    """Export one repo from a used data dir and restore it into an empty one."""
    service, github, _, _ = make_service()
    github.pulls[REPO_A] = [pull(1, SHA_1), pull(2, SHA_2)]
    github.pulls[REPO_B] = [pull(5, SHA_1)]
    service.poll_once()
    source_dir = service.config.data_dir
    with RepoStore.open(data_dir=source_dir, repo=REPO_A) as store:
        before = (
            store.runs(),
            store.load_review_state(pr_number=2),
            store.etag("pulls:open"),
        )

    archive = export_repo(
        data_dir=source_dir,
        repo=REPO_A,
        out=tmp_path / "alpha.sqlite",
    )
    restored_dir = tmp_path / "restored"
    restored = import_repo(archive=archive, data_dir=restored_dir)

    assert_that(restored).is_equal_to(REPO_A)
    with RepoStore.open(data_dir=restored_dir, repo=REPO_A) as store:
        after = (
            store.runs(),
            store.load_review_state(pr_number=2),
            store.etag("pulls:open"),
        )
    assert_that(after).is_equal_to(before)
    assert_that(sorted(p.name for p in (restored_dir / "repos").iterdir())).is_equal_to(
        ["acme__alpha.sqlite"],
    )


def test_import_refuses_occupied_slot_and_wrong_repo(tmp_path: Path) -> None:
    """Import never overwrites an existing store or crosses repositories."""
    with RepoStore.open(data_dir=tmp_path / "src", repo=REPO_A) as store:
        store.record_run(_row(REPO_A))
    archive = export_repo(
        data_dir=tmp_path / "src",
        repo=REPO_A,
        out=tmp_path / "a.sqlite",
    )

    with pytest.raises(ArchiveError, match="already exists"):
        import_repo(archive=archive, data_dir=tmp_path / "src")
    with pytest.raises(ArchiveError, match="not acme/beta"):
        import_repo(archive=archive, data_dir=tmp_path / "dst", expect_repo=REPO_B)
    assert_that((tmp_path / "dst").exists()).is_false()


def test_import_rejects_a_foreign_sqlite_file(tmp_path: Path) -> None:
    """A SQLite file that is not a service store is refused."""
    foreign = tmp_path / "foreign.sqlite"
    db = sqlite3.connect(foreign)
    db.execute("CREATE TABLE t (x)")
    db.commit()
    db.close()

    with pytest.raises(ArchiveError, match="not a lintro service store"):
        import_repo(archive=foreign, data_dir=tmp_path / "dst")

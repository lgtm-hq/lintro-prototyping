"""Regression tests for the findings of the Lintro review on PR #8."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from assertpy import assert_that

from lintro_service.archive import ArchiveError, export_repo, import_repo
from lintro_service.github import HttpGitHubClient
from lintro_service.runner import ReviewOutcome, ReviewRequest
from lintro_service.service import record_from_outcome
from lintro_service.store import RepoStore
from tests.unit.service.conftest import (
    FAKE_TOKEN,
    REPO_A,
    SHA_1,
    SHA_2,
    MakeService,
    pull,
)


@pytest.mark.parametrize("forged", ["x/../../../evil", "noslash", "../x", "x/.."])
def test_import_rejects_a_forged_repo_name(tmp_path: Path, forged: str) -> None:
    """An archive whose recorded repo is not owner/name is refused unwritten."""
    with RepoStore.open(data_dir=tmp_path / "src", repo=REPO_A):
        pass
    archive = export_repo(
        data_dir=tmp_path / "src",
        repo=REPO_A,
        out=tmp_path / "a.sqlite",
    )
    db = sqlite3.connect(archive)
    db.execute("UPDATE meta SET value = ? WHERE key = 'repo'", (forged,))
    db.commit()
    db.close()

    with pytest.raises(ArchiveError, match="invalid repository"):
        import_repo(archive=archive, data_dir=tmp_path / "dst" / "data")
    assert_that((tmp_path / "dst").exists()).is_false()


def _paged_client(pages: dict[int, list[dict[str, Any]]]) -> HttpGitHubClient:
    """Build a client whose ``_get`` serves canned pages."""
    client = HttpGitHubClient(token=FAKE_TOKEN)

    def fake_get(url: str, etag: str) -> tuple[int, dict[str, str], Any]:
        page = int(url.rsplit("page=", 1)[1])
        return 200, {"ETag": f'"p{page}"'}, pages.get(page, [])

    client._get = fake_get  # type: ignore[method-assign]
    return client


def _raw(number: int) -> dict[str, Any]:
    """One REST pull item from the same repository."""
    return {"number": number, "head": {"sha": SHA_1, "repo": {"full_name": REPO_A}}}


def test_paged_listing_keeps_no_etag() -> None:
    """With a second page, page 1's ETag is not kept, so no 304 hides page 2."""
    full = [_raw(n) for n in range(100)]
    paged = _paged_client({1: full, 2: [_raw(500)]}).list_open_pulls(
        repo=REPO_A,
        etag="",
    )
    single = _paged_client({1: [_raw(1)]}).list_open_pulls(repo=REPO_A, etag="")

    assert_that((len(paged.pulls), paged.etag, paged.requests)).is_equal_to(
        (101, "", 2),
    )
    assert_that(single.etag).is_equal_to('"p1"')


def test_error_envelope_still_charges_state_spend() -> None:
    """A failed run with an error envelope is charged its state spend delta."""
    request = ReviewRequest(
        repo=REPO_A,
        pr_number=1,
        head_sha=SHA_1,
        max_cost_usd=1.0,
        prior_state={"pr_spend_usd": 0.1},
    )
    error = {"error": {"kind": "provider_error", "completed_chunks": 0}}

    record = record_from_outcome(
        request=request,
        outcome=ReviewOutcome(2, error, {"pr_spend_usd": 0.35}),
        started_at="t0",
        finished_at="t1",
        posted=False,
    )

    assert_that((round(record.cost_usd, 4), record.retryable)).is_equal_to(
        (0.25, False),
    )


def test_killed_review_keeps_its_reservation_and_is_not_rerun(
    make_service: MakeService,
) -> None:
    """A review that dies mid-run leaves a running row that holds its cap."""
    service, github, runner, _ = make_service(per_run_cap_usd=0.8)
    github.pulls[REPO_A] = [pull(1, SHA_1)]

    def crash(request: ReviewRequest) -> ReviewOutcome:
        raise KeyboardInterrupt

    runner.outcome = crash
    with pytest.raises(KeyboardInterrupt):
        service.poll_once()
    runner.outcome = None
    github.version += 1
    again = service.poll_once()

    assert_that(again.reviewed).is_empty()
    with RepoStore.open(data_dir=service.config.data_dir, repo=REPO_A) as store:
        rows = store.runs()
        spent = store.spend_for_month("2026-12")
    assert_that([(r["status"], r["cost_usd"]) for r in rows]).is_equal_to(
        [("running", 0.8)],
    )
    assert_that(spent).is_equal_to(0.8)


def test_completed_review_replaces_its_placeholder(make_service: MakeService) -> None:
    """On success the reservation row becomes the real record."""
    service, github, _, _ = make_service()
    github.pulls[REPO_A] = [pull(1, SHA_1)]

    service.poll_once()

    with RepoStore.open(data_dir=service.config.data_dir, repo=REPO_A) as store:
        rows = store.runs()
    assert_that([(r["status"], r["cost_usd"]) for r in rows]).is_equal_to(
        [("completed", 0.25)],
    )


def test_gone_head_stops_forcing_unconditional_polls(make_service: MakeService) -> None:
    """A free failure on a head that was force-pushed away is abandoned."""
    service, github, runner, _ = make_service()
    github.pulls[REPO_A] = [pull(1, SHA_1)]
    runner.outcome = lambda request: ReviewOutcome(
        2,
        {"error": {"kind": "auth_failed", "completed_chunks": 0}},
        None,
    )
    service.poll_once()
    github.pulls[REPO_A] = [pull(1, SHA_2, draft=True)]
    github.version += 1
    service.poll_once()

    service.poll_once()

    alpha_etags = [etag for repo, etag in github.calls if repo == REPO_A]
    assert_that(alpha_etags).is_equal_to(["", "", f'"{REPO_A}-v2"'])

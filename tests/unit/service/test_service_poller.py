"""The polling loop against a fake GitHub and a fake review runner."""

from __future__ import annotations

from assertpy import assert_that

from lintro_service.runner import ReviewOutcome
from lintro_service.store import RepoStore
from tests.unit.service.conftest import REPO_A, REPO_B, SHA_1, SHA_2, MakeService, pull


def test_new_head_is_reviewed_once_and_recorded(make_service: MakeService) -> None:
    """A new head is reviewed and recorded; a second pass does nothing."""
    service, github, runner, _ = make_service()
    github.pulls[REPO_A] = [pull(7, SHA_1)]

    first = service.poll_once()
    second = service.poll_once()

    assert_that(first.reviewed).is_equal_to([(REPO_A, 7, SHA_1)])
    assert_that(second.reviewed).is_empty()
    assert_that(second.not_modified).contains(REPO_A, REPO_B)
    with RepoStore.open(data_dir=service.config.data_dir, repo=REPO_A) as store:
        rows = store.runs()
    assert_that(rows).is_length(1)
    assert_that(rows[0]).contains_entry(
        {"status": "completed"},
        {"verdict": "ready"},
        {"model": "claude-test"},
        {"provider": "anthropic"},
        {"input_tokens": 1200},
        {"output_tokens": 300},
        {"findings_count": 1},
        {"cost_usd": 0.25},
        {"posted": 0},
    )


def test_pushed_head_is_reviewed_again_with_prior_state(
    make_service: MakeService,
) -> None:
    """A new SHA on the same PR is reviewed and gets the stored lintro state."""
    service, github, runner, _ = make_service()
    github.pulls[REPO_A] = [pull(7, SHA_1)]
    service.poll_once()
    github.pulls[REPO_A] = [pull(7, SHA_2)]
    github.version += 1

    stats = service.poll_once()

    assert_that(stats.reviewed).is_equal_to([(REPO_A, 7, SHA_2)])
    assert_that(runner.requests[1].prior_state).is_equal_to(
        {"repo": REPO_A, "pr_number": 7, "pr_spend_usd": 0.25},
    )


def test_unchanged_listing_costs_one_conditional_request(
    make_service: MakeService,
) -> None:
    """After the first pass every poll sends the stored ETag."""
    service, github, _, _ = make_service()
    service.poll_once()
    service.poll_once()

    assert_that(github.calls[2:]).is_equal_to(
        [(REPO_A, f'"{REPO_A}-v1"'), (REPO_B, f'"{REPO_B}-v1"')],
    )


def test_drafts_ignored_and_forks_recorded_as_skipped(
    make_service: MakeService,
) -> None:
    """Drafts are left alone; fork heads get a skipped_fork row, no review."""
    service, github, runner, _ = make_service()
    github.pulls[REPO_A] = [pull(1, SHA_1, draft=True), pull(2, SHA_2, from_fork=True)]

    stats = service.poll_once()

    assert_that(runner.requests).is_empty()
    assert_that(stats.skipped).is_equal_to([(REPO_A, 2, SHA_2, "skipped_fork")])


def test_failed_run_is_recorded_and_not_retried(make_service: MakeService) -> None:
    """A failing review is stored as failed and the head is not re-run."""
    service, github, runner, _ = make_service()
    runner.outcome = lambda request: ReviewOutcome(2, None, None, "boom")
    github.pulls[REPO_A] = [pull(3, SHA_1)]
    service.poll_once()
    github.version += 1
    service.poll_once()

    with RepoStore.open(data_dir=service.config.data_dir, repo=REPO_A) as store:
        rows = store.runs()
    assert_that([(r["status"], r["reason"], r["exit_code"]) for r in rows]).is_equal_to(
        [("failed", "boom", 2)],
    )


def test_runs_land_only_in_their_own_repo_file(make_service: MakeService) -> None:
    """Reviews of two repos never write into each other's store."""
    service, github, _, _ = make_service()
    github.pulls[REPO_A] = [pull(1, SHA_1)]
    github.pulls[REPO_B] = [pull(9, SHA_2)]

    service.poll_once()

    for repo, number in ((REPO_A, 1), (REPO_B, 9)):
        with RepoStore.open(data_dir=service.config.data_dir, repo=repo) as store:
            rows = store.runs()
        assert_that([(r["repo"], r["pr_number"]) for r in rows]).is_equal_to(
            [(repo, number)],
        )

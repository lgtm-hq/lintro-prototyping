"""Free (non-billable) failures are retried with backoff, up to a limit."""

from __future__ import annotations

from datetime import UTC, datetime

from assertpy import assert_that

from lintro_service.retry import HeadAction, RetryPolicy, is_free_failure, next_action
from lintro_service.runner import ReviewOutcome, ReviewRequest
from lintro_service.store import RepoStore
from tests.unit.service.conftest import REPO_A, SHA_1, MakeService, envelope, pull

AUTH_FAILED = {
    "error": {"kind": "auth_failed", "message": "no key", "completed_chunks": 0},
}


def _auth_failure(request: ReviewRequest) -> ReviewOutcome:
    """Fail the way a missing provider key does."""
    return ReviewOutcome(2, AUTH_FAILED, None)


def test_free_failure_is_retried_after_backoff_then_succeeds(
    make_service: MakeService,
) -> None:
    """auth_failed waits out the backoff, then the head is reviewed again."""
    service, github, runner, clock = make_service(retry_base_seconds=300)
    github.pulls[REPO_A] = [pull(1, SHA_1)]
    runner.outcome = _auth_failure
    clock.now = "2026-12-18T10:00:00+00:00"
    service.poll_once()

    clock.now = "2026-12-18T10:04:00+00:00"
    early = service.poll_once()
    runner.outcome = None
    clock.now = "2026-12-18T10:05:00+00:00"
    due = service.poll_once()

    assert_that(early.reviewed).is_empty()
    assert_that(due.reviewed).is_equal_to([(REPO_A, 1, SHA_1)])
    with RepoStore.open(data_dir=service.config.data_dir, repo=REPO_A) as store:
        statuses = [(r["status"], r["retryable"]) for r in store.runs()]
    assert_that(statuses).is_equal_to([("failed", 1), ("completed", 0)])


def test_unchanged_listing_is_refetched_while_a_retry_is_pending(
    make_service: MakeService,
) -> None:
    """A pending retry bypasses the ETag so a 304 cannot hide the head."""
    service, github, runner, clock = make_service()
    github.pulls[REPO_A] = [pull(1, SHA_1)]
    runner.outcome = _auth_failure
    service.poll_once()

    service.poll_once()

    alpha_etags = [etag for repo, etag in github.calls if repo == REPO_A]
    assert_that(alpha_etags).is_equal_to(["", ""])


def test_retry_limit_gives_up_and_restores_conditional_polling(
    make_service: MakeService,
) -> None:
    """After max_attempts free failures the head is done and 304s resume."""
    service, github, runner, clock = make_service(
        retry_max_attempts=2,
        retry_base_seconds=60,
    )
    github.pulls[REPO_A] = [pull(1, SHA_1)]
    runner.outcome = _auth_failure
    for minute in ("00", "01", "03", "07"):
        clock.now = f"2026-12-18T10:{minute}:00+00:00"
        service.poll_once()

    assert_that(runner.requests).is_length(2)
    last_alpha_etag = [etag for repo, etag in github.calls if repo == REPO_A][-1]
    assert_that(last_alpha_etag).is_equal_to(f'"{REPO_A}-v1"')


def test_only_provably_free_failures_are_retryable() -> None:
    """A spend, a completed chunk, or a crash without an envelope is not free."""
    partial = {"error": {"kind": "rate_limited", "completed_chunks": 2}}

    verdicts = [
        is_free_failure(envelope=AUTH_FAILED, cost_usd=0.0, error=""),
        is_free_failure(envelope={}, cost_usd=0.0, error="checkout: git clone failed"),
        is_free_failure(envelope=AUTH_FAILED, cost_usd=0.01, error=""),
        is_free_failure(envelope=partial, cost_usd=0.0, error=""),
        is_free_failure(envelope={}, cost_usd=0.0, error="timeout"),
        is_free_failure(envelope=envelope(cost=0.0), cost_usd=0.0, error=""),
    ]

    assert_that(verdicts).is_equal_to([True, True, False, False, False, False])


def test_backoff_doubles_per_failure() -> None:
    """The second retry waits twice as long as the first."""
    policy = RetryPolicy(max_attempts=5, base_seconds=100)
    history = [
        {
            "status": "failed",
            "finished_at": "2026-12-18T10:00:00+00:00",
            "retryable": 1,
        },
        {
            "status": "failed",
            "finished_at": "2026-12-18T10:02:00+00:00",
            "retryable": 1,
        },
    ]

    actions = [
        next_action(
            history,
            now=datetime(2026, 12, 18, 10, 5, 19, tzinfo=UTC),
            month="2026-12",
            policy=policy,
        ),
        next_action(
            history,
            now=datetime(2026, 12, 18, 10, 5, 20, tzinfo=UTC),
            month="2026-12",
            policy=policy,
        ),
    ]

    assert_that(actions).is_equal_to([HeadAction.WAIT, HeadAction.REVIEW])

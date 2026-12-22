"""The monthly spend cap across all repositories."""

from __future__ import annotations

from assertpy import assert_that

from lintro_service.budget import Budget
from lintro_service.config import DEFAULT_MONTHLY_CAP_USD, ServiceConfig
from lintro_service.store import RepoStore
from tests.unit.service.conftest import REPO_A, REPO_B, SHA_1, SHA_2, MakeService, pull


def test_default_cap_is_five_usd() -> None:
    """With nothing configured the monthly cap is 5 USD."""
    config = ServiceConfig.from_env({"LINTRO_SERVICE_REPOS": REPO_A})

    assert_that(config.monthly_cap_usd).is_equal_to(
        DEFAULT_MONTHLY_CAP_USD,
    ).is_equal_to(5.0)


def test_run_cap_never_exceeds_what_is_left() -> None:
    """The per-run ceiling shrinks to the remaining monthly budget."""
    decision = Budget(monthly_cap_usd=5.0, per_run_cap_usd=1.0).decide(spent_usd=4.7)

    assert_that(decision.allowed).is_true()
    assert_that(decision.run_cap_usd).is_close_to(0.3, 1e-9)


def test_cap_reached_records_skip_without_calling_model(
    make_service: MakeService,
) -> None:
    """Spend in repo A exhausts the shared cap, so repo B is skipped."""
    service, github, runner, _ = make_service(monthly_cap_usd=1.0, per_run_cap_usd=1.0)
    runner.cost = 1.0
    github.pulls[REPO_A] = [pull(1, SHA_1)]
    github.pulls[REPO_B] = [pull(2, SHA_2)]

    stats = service.poll_once()

    assert_that([r.repo for r in runner.requests]).is_equal_to([REPO_A])
    assert_that(stats.skipped).is_equal_to([(REPO_B, 2, SHA_2, "skipped_budget")])
    with RepoStore.open(data_dir=service.config.data_dir, repo=REPO_B) as store:
        row = store.runs()[0]
    assert_that(row["reason"]).starts_with("budget: spent 1.0000 of 1.00 USD")
    assert_that(row["cost_usd"]).is_equal_to(0)


def test_review_gets_remaining_budget_as_max_cost(make_service: MakeService) -> None:
    """The runner is handed the smaller of per-run cap and what is left."""
    service, github, runner, _ = make_service(monthly_cap_usd=1.0, per_run_cap_usd=0.75)
    runner.cost = 0.6
    github.pulls[REPO_A] = [pull(1, SHA_1), pull(2, SHA_2)]

    service.poll_once()

    assert_that([round(r.max_cost_usd, 4) for r in runner.requests]).is_equal_to(
        [0.75, 0.4],
    )


def test_budget_skip_is_retried_next_month(make_service: MakeService) -> None:
    """A skipped_budget head is reconsidered once the month rolls over."""
    service, github, runner, clock = make_service(
        monthly_cap_usd=0.5,
        per_run_cap_usd=0.5,
    )
    runner.cost = 0.5
    github.pulls[REPO_A] = [pull(1, SHA_1), pull(2, SHA_2)]
    service.poll_once()
    github.version += 1
    clock.now = "2027-01-02T00:00:00+00:00"

    stats = service.poll_once()

    assert_that(stats.reviewed).is_equal_to([(REPO_A, 2, SHA_2)])

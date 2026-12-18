"""The read-only status report built from the stores."""

from __future__ import annotations

from typing import Any

from assertpy import assert_that

from lintro_service.report import build_report, render_html, render_text
from lintro_service.runner import ReviewOutcome, ReviewRequest
from lintro_service.store import repo_store_path
from tests.unit.service.conftest import (
    REPO_A,
    REPO_B,
    SHA_1,
    SHA_2,
    MakeService,
    envelope,
    pull,
)


def _scripted(request: ReviewRequest) -> ReviewOutcome:
    """PR 1 completes with mixed findings; PR 2 fails on auth."""
    if request.pr_number == 2:
        error = {
            "error": {
                "kind": "auth_failed",
                "message": "no key",
                "completed_chunks": 0,
            },
        }
        return ReviewOutcome(2, error, None)
    body: dict[str, Any] = envelope(cost=0.42, verdict="changes_requested", findings=0)
    body["findings"] = [
        {
            "severity": "P1",
            "file": "a.py",
            "line": 3,
            "title": "<script>alert(1)</script>",
        },
        {"severity": "P2", "file": "b.py", "line": 9, "title": "second"},
        {"severity": "P2", "file": "b.py", "line": 12, "title": "third"},
    ]
    return ReviewOutcome(0, body, None)


def test_report_counts_severity_spend_and_failures(make_service: MakeService) -> None:
    """The report totals spend and shows each run with its counts or reason."""
    service, github, runner, clock = make_service()
    runner.outcome = _scripted
    github.pulls[REPO_A] = [pull(1, SHA_1), pull(2, SHA_2)]
    service.poll_once()

    report = build_report(
        data_dir=service.config.data_dir,
        repos=(REPO_A, REPO_B),
        cap_usd=5.0,
        month="2026-12",
    )

    runs = report.repos[REPO_A] or []
    assert_that(report.spent_usd).is_close_to(0.42, 1e-9)
    assert_that([(r.pr_number, r.status, r.retryable) for r in runs]).is_equal_to(
        [(2, "failed", True), (1, "completed", False)],
    )
    assert_that(runs[1].severities).is_equal_to({"P1": 1, "P2": 2, "P3": 0, "other": 0})
    assert_that(render_text(report)).contains("spent 0.4200 of 5.00 USD")
    assert_that(render_text(report)).contains("auth_failed: no key")


def test_html_escapes_untrusted_finding_text(make_service: MakeService) -> None:
    """A finding title cannot inject markup into the status page."""
    service, github, runner, _ = make_service()
    runner.outcome = _scripted
    github.pulls[REPO_A] = [pull(1, SHA_1)]
    service.poll_once()
    report = build_report(
        data_dir=service.config.data_dir,
        repos=(REPO_A,),
        cap_usd=5.0,
        month="2026-12",
    )

    page = render_html(report)

    assert_that(page).does_not_contain("<script>alert(1)</script>")
    assert_that(page).contains("&lt;script&gt;alert(1)&lt;/script&gt;")


def test_report_never_creates_a_store(make_service: MakeService) -> None:
    """Building a report for an unseen repo writes nothing."""
    service, _, _, _ = make_service()

    report = build_report(
        data_dir=service.config.data_dir,
        repos=(REPO_B,),
        cap_usd=5.0,
        month="2026-12",
    )

    assert_that(report.repos).is_equal_to({REPO_B: None})
    assert_that(repo_store_path(service.config.data_dir, REPO_B).exists()).is_false()

"""Fakes shared by the lintro_service tests: no network, no model calls."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from lintro_service.config import ServiceConfig
from lintro_service.github import PullListing, PullRequest
from lintro_service.runner import ReviewOutcome, ReviewRequest
from lintro_service.service import Service

REPO_A = "acme/alpha"
REPO_B = "acme/beta"
SHA_1 = "1" * 40
SHA_2 = "2" * 40
FAKE_TOKEN = "fake-gh-credential"  # nosec B105 - test placeholder, not a secret


@dataclass
class FakeGitHub:
    """Serves canned pull lists and honours ETags like GitHub does."""

    pulls: dict[str, list[PullRequest]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    version: int = 1

    def list_open_pulls(self, *, repo: str, etag: str) -> PullListing:
        """Return 304 when *etag* matches the current list version."""
        self.calls.append((repo, etag))
        current = f'"{repo}-v{self.version}"'
        if etag == current:
            return PullListing(True, (), etag, rate_remaining=4999, rate_limit=5000)
        return PullListing(
            False,
            tuple(self.pulls.get(repo, [])),
            current,
            rate_remaining=4998,
            rate_limit=5000,
        )


def envelope(
    *,
    cost: float,
    verdict: str = "ready",
    findings: int = 1,
) -> dict[str, Any]:
    """Build a minimal lintro review JSON envelope."""
    return {
        "metadata": {
            "provider": "anthropic",
            "model": "claude-test",
            "transport": "api",
            "cost_estimate_usd": cost,
            "cost_basis": "estimated",
            "token_usage": {"prompt": 1200, "completion": 300, "total": 1500},
        },
        "readiness_verdict": verdict,
        "findings": [
            {"title": f"finding {i}", "severity": "P2"} for i in range(findings)
        ],
    }


@dataclass
class FakeRunner:
    """Records requests and returns a scripted outcome."""

    cost: float = 0.25
    outcome: Callable[[ReviewRequest], ReviewOutcome] | None = None
    requests: list[ReviewRequest] = field(default_factory=list)

    def run(self, request: ReviewRequest) -> ReviewOutcome:
        """Return the scripted outcome, or a successful envelope."""
        self.requests.append(request)
        if self.outcome is not None:
            return self.outcome(request)
        state = {
            "repo": request.repo,
            "pr_number": request.pr_number,
            "pr_spend_usd": self.cost,
        }
        return ReviewOutcome(0, envelope(cost=self.cost), state)


def pull(number: int, sha: str, **kwargs: Any) -> PullRequest:
    """Build a pull request."""
    return PullRequest(
        number=number,
        head_sha=sha,
        draft=kwargs.get("draft", False),
        from_fork=kwargs.get("from_fork", False),
        updated_at="2026-12-18T00:00:00Z",
    )


@dataclass
class Clock:
    """A settable clock."""

    now: str = "2026-12-18T10:00:00+00:00"

    def __call__(self) -> str:
        """Return the current fake time."""
        return self.now


MakeService = Callable[..., tuple[Service, "FakeGitHub", "FakeRunner", "Clock"]]


@pytest.fixture
def make_service(
    tmp_path: Path,
) -> Callable[..., tuple[Service, FakeGitHub, FakeRunner, Clock]]:
    """Return a factory for a service wired to fakes under ``tmp_path``."""

    def factory(**overrides: Any) -> tuple[Service, FakeGitHub, FakeRunner, Clock]:
        settings: dict[str, Any] = {
            "repos": (REPO_A, REPO_B),
            "data_dir": tmp_path / "data",
        }
        settings.update(overrides)
        github, runner, clock = FakeGitHub(), FakeRunner(), Clock()
        service = Service(
            config=ServiceConfig(**settings),
            github=github,
            runner=runner,
            clock=clock,
        )
        return service, github, runner, clock

    return factory

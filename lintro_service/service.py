"""The polling loop: notice new PR heads, check the budget, review, record."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from lintro_service.budget import Budget, month_of
from lintro_service.config import ServiceConfig
from lintro_service.github import GitHubClient, GitHubError, PullRequest
from lintro_service.retry import HeadAction, RetryPolicy, is_free_failure, next_action
from lintro_service.runner import ReviewOutcome, ReviewRequest, ReviewRunner
from lintro_service.store import RepoStore, RunRecord, RunStatus

__all__ = ["PollStats", "Service", "record_from_outcome", "utc_now"]

log = logging.getLogger("lintro_service")
_PULLS_KEY = "pulls:open"


def utc_now() -> str:
    """Return the current UTC time as ISO-8601 with seconds."""
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(slots=True)
class PollStats:
    """What one polling pass did, for logs and tests.

    Attributes:
        requests: GitHub API requests made by the poller (not by lintro).
        not_modified: Repositories that answered ``304``.
        reviewed: ``(repo, pr, sha)`` reviews run.
        skipped: ``(repo, pr, sha, status)`` decisions not to review.
        errors: ``(repo, message)`` polling failures.
        rate_remaining: Last ``X-RateLimit-Remaining`` seen.
    """

    requests: int = 0
    not_modified: list[str] = field(default_factory=list)
    reviewed: list[tuple[str, int, str]] = field(default_factory=list)
    skipped: list[tuple[str, int, str, str]] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    rate_remaining: int = -1


def _num(value: Any) -> float:
    """Coerce a JSON number (or junk) to float."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _failure_reason(envelope: dict[str, Any], stderr_tail: str) -> str:
    """Prefer lintro's structured error over the stderr tail.

    Args:
        envelope: Parsed ``--output json`` envelope (may be empty).
        stderr_tail: Last part of stderr, ANSI-stripped.

    Returns:
        A short reason, at most 600 characters.
    """
    error = envelope.get("error")
    if isinstance(error, dict):
        reason = f"{error.get('kind', 'error')}: {error.get('message', '')}"
    else:
        reason = stderr_tail or "no envelope"
    return reason[:600]


def record_from_outcome(
    *,
    request: ReviewRequest,
    outcome: ReviewOutcome,
    started_at: str,
    finished_at: str,
    posted: bool,
) -> RunRecord:
    """Map lintro's JSON envelope onto a run row.

    Args:
        request: What was asked.
        outcome: What lintro produced.
        started_at: ISO-8601 UTC.
        finished_at: ISO-8601 UTC.
        posted: Whether posting was enabled.

    Returns:
        The row to store.
    """
    envelope = outcome.envelope or {}
    meta = envelope.get("metadata") or {}
    usage = meta.get("token_usage") or {}
    findings = envelope.get("findings") or []
    ok = outcome.exit_code == 0 and bool(envelope) and "error" not in envelope
    error = outcome.error
    cost = _num(meta.get("cost_estimate_usd"))
    if outcome.state and (not ok or "cost_estimate_usd" not in meta):
        # A failed run (with or without an error envelope) still counts
        # against the cap: take the larger of the envelope's figure and the
        # PR's cumulative spend delta from lintro's own state.
        prior = _num((request.prior_state or {}).get("pr_spend_usd"))
        cost = max(cost, _num(outcome.state.get("pr_spend_usd")) - prior)
    return RunRecord(
        repo=request.repo,
        pr_number=request.pr_number,
        head_sha=request.head_sha,
        status=RunStatus.COMPLETED if ok else RunStatus.FAILED,
        started_at=started_at,
        finished_at=finished_at,
        reason="" if ok else _failure_reason(envelope, outcome.error),
        provider=str(meta.get("provider", "")),
        model=str(meta.get("model", "")),
        transport=str(meta.get("transport", "")),
        cost_usd=cost,
        cost_basis=str(meta.get("cost_basis", "")),
        input_tokens=int(_num(usage.get("prompt"))),
        output_tokens=int(_num(usage.get("completion"))),
        verdict=str(envelope.get("readiness_verdict", "")),
        findings=list(findings) if isinstance(findings, list) else [],
        result=outcome.envelope,
        posted=posted,
        exit_code=outcome.exit_code,
        retryable=not ok
        and is_free_failure(envelope=envelope, cost_usd=cost, error=error),
    )


class Service:
    """Poll, decide, review, record."""

    def __init__(
        self,
        *,
        config: ServiceConfig,
        github: GitHubClient,
        runner: ReviewRunner,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        """Wire the collaborators.

        Args:
            config: Service configuration.
            github: GitHub client.
            runner: Review runner.
            clock: Returns the current ISO-8601 UTC time (injectable for tests).
        """
        self.config = config
        self.github = github
        self.runner = runner
        self.clock = clock
        self.budget = Budget(config.monthly_cap_usd, config.per_run_cap_usd)
        self.retry = RetryPolicy(config.retry_max_attempts, config.retry_base_seconds)

    def _action(self, store: RepoStore, pr_number: int, head_sha: str) -> HeadAction:
        """Return what to do with a head, from its stored history."""
        now = self.clock()
        return next_action(
            store.head_history(pr_number=pr_number, head_sha=head_sha),
            now=datetime.fromisoformat(now),
            month=month_of(now),
            policy=self.retry,
        )

    def _retry_pending(self, store: RepoStore) -> bool:
        """Return whether a free failure is still waiting for a retry.

        While one is, the listing is fetched unconditionally: a ``304`` would
        otherwise hide the unchanged head the retry is waiting on.
        """
        return any(
            self._action(store, pr, sha) is not HeadAction.DONE
            for pr, sha in store.retry_candidates()
        )

    def poll_once(self) -> PollStats:
        """Run one polling pass over every configured repository.

        Returns:
            What happened.
        """
        stats = PollStats()
        for repo in self.config.repos:
            try:
                self._poll_repo(repo, stats)
            except GitHubError as exc:
                stats.errors.append((repo, str(exc)))
                log.warning("poll %s failed: %s", repo, exc)
        return stats

    def _poll_repo(self, repo: str, stats: PollStats) -> None:
        """Poll one repository and act on new heads."""
        with RepoStore.open(data_dir=self.config.data_dir, repo=repo) as store:
            listing = self.github.list_open_pulls(
                repo=repo,
                etag="" if self._retry_pending(store) else store.etag(_PULLS_KEY),
            )
            stats.requests += listing.requests
            stats.rate_remaining = listing.rate_remaining
            if listing.not_modified:
                stats.not_modified.append(repo)
                return
            store.abandon_retries(
                open_heads={(p.number, p.head_sha) for p in listing.pulls},
            )
            for pull in sorted(listing.pulls, key=lambda p: p.number):
                self._consider(store, pull, stats)
            # Saved only after every head was handled, so a crash mid-pass
            # re-lists instead of silently skipping the rest.
            store.save_etag(key=_PULLS_KEY, etag=listing.etag, now=self.clock())

    def _skip(
        self,
        store: RepoStore,
        pull: PullRequest,
        status: str,
        reason: str,
        stats: PollStats,
    ) -> None:
        """Record a decision not to review."""
        now = self.clock()
        store.record_run(
            RunRecord(
                repo=store.repo,
                pr_number=pull.number,
                head_sha=pull.head_sha,
                status=status,
                started_at=now,
                finished_at=now,
                reason=reason,
                posted=self.config.post,
            ),
        )
        stats.skipped.append((store.repo, pull.number, pull.head_sha, status))
        log.info(
            "%s#%s %s skipped: %s",
            store.repo,
            pull.number,
            pull.head_sha[:8],
            reason,
        )

    def _consider(self, store: RepoStore, pull: PullRequest, stats: PollStats) -> None:
        """Review *pull* if its head is new and the budget allows."""
        if pull.draft and not self.config.include_drafts:
            return
        month = month_of(self.clock())
        if self._action(store, pull.number, pull.head_sha) is not HeadAction.REVIEW:
            return
        if pull.from_fork:
            self._skip(
                store,
                pull,
                RunStatus.SKIPPED_FORK,
                "fork PRs are not reviewed",
                stats,
            )
            return
        spent = self.budget.spent(
            data_dir=self.config.data_dir,
            repos=self.config.repos,
            month=month,
        )
        decision = self.budget.decide(spent_usd=spent)
        if not decision.allowed:
            reason = (
                f"budget: spent {spent:.4f} of {self.config.monthly_cap_usd:.2f} USD"
            )
            self._skip(store, pull, RunStatus.SKIPPED_BUDGET, reason, stats)
            return
        request = ReviewRequest(
            repo=store.repo,
            pr_number=pull.number,
            head_sha=pull.head_sha,
            max_cost_usd=decision.run_cap_usd,
            prior_state=store.load_review_state(pr_number=pull.number),
        )
        started = self.clock()
        # Reserve the run's ceiling before spending: if the process dies
        # mid-review, the placeholder keeps the cap honest and stops the
        # head from being billed again on restart.
        placeholder = store.record_run(
            RunRecord(
                repo=store.repo,
                pr_number=pull.number,
                head_sha=pull.head_sha,
                status=RunStatus.RUNNING,
                started_at=started,
                finished_at=started,
                reason="in progress (cost is the reserved ceiling)",
                cost_usd=decision.run_cap_usd,
                posted=self.config.post,
            ),
        )
        log.info(
            "%s#%s %s reviewing (cap %.4f USD)",
            store.repo,
            pull.number,
            pull.head_sha[:8],
            decision.run_cap_usd,
        )
        outcome = self.runner.run(request)
        record = record_from_outcome(
            request=request,
            outcome=outcome,
            started_at=started,
            finished_at=self.clock(),
            posted=self.config.post,
        )
        store.replace_run(placeholder, record)
        if outcome.state is not None:
            store.save_review_state(
                pr_number=pull.number,
                state=outcome.state,
                now=self.clock(),
            )
        stats.reviewed.append((store.repo, pull.number, pull.head_sha))
        log.info(
            "%s#%s %s %s%s verdict=%s findings=%d cost=%.4f",
            store.repo,
            pull.number,
            pull.head_sha[:8],
            record.status,
            " (will retry)" if record.retryable else "",
            record.verdict or "-",
            len(record.findings),
            record.cost_usd,
        )

    def run_forever(self, *, sleep: Callable[[float], None] = time.sleep) -> None:
        """Poll until interrupted.

        Args:
            sleep: Sleep function (injectable for tests).
        """
        while True:
            started = time.monotonic()
            stats = self.poll_once()
            log.info(
                "poll: %d request(s), %d unchanged, %d reviewed, %d skipped, "
                "rate remaining %d",
                stats.requests,
                len(stats.not_modified),
                len(stats.reviewed),
                len(stats.skipped),
                stats.rate_remaining,
            )
            sleep(max(self.config.poll_seconds - (time.monotonic() - started), 1.0))

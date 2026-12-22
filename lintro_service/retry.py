"""Retry policy for reviews that failed without spending anything.

A failure is *free* (``runs.retryable = 1``) when lintro stopped before any
model work was charged: a structured error with no completed chunk and zero
cost (``auth_failed``, ``context_unavailable``, a provider outage), or a
checkout that never got as far as starting lintro. Free failures are retried
with exponential backoff up to a limit. Anything that may have spent money (a
timeout, a crash with no envelope, a partial review) is never retried
automatically.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

__all__ = ["HeadAction", "RetryPolicy", "is_free_failure", "next_action"]


class HeadAction(StrEnum):
    """What the poller should do with a head it has seen before."""

    REVIEW = "review"
    WAIT = "wait"
    DONE = "done"


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Backoff settings.

    Attributes:
        max_attempts: Free failures after which the head is given up on.
        base_seconds: Delay after the first free failure; doubles each time.
    """

    max_attempts: int = 3
    base_seconds: int = 300

    def delay(self, failures: int) -> timedelta:
        """Return the wait after *failures* free failures.

        Args:
            failures: Free failures so far (>= 1).

        Returns:
            ``base * 2 ** (failures - 1)``.
        """
        return timedelta(seconds=self.base_seconds * 2 ** max(failures - 1, 0))


def is_free_failure(
    *,
    envelope: Mapping[str, Any],
    cost_usd: float,
    error: str,
) -> bool:
    """Return whether a failed run provably spent nothing.

    Args:
        envelope: Parsed lintro envelope (empty when none).
        cost_usd: Cost attributed to the run.
        error: The runner's error text.

    Returns:
        True for a retryable, non-billable failure.
    """
    if cost_usd > 0:
        return False
    detail = envelope.get("error")
    if isinstance(detail, Mapping):
        return int(detail.get("completed_chunks") or 0) == 0
    return error.startswith("checkout:")


def next_action(
    history: Iterable[Mapping[str, Any]],
    *,
    now: datetime,
    month: str,
    policy: RetryPolicy,
) -> HeadAction:
    """Decide what to do with a head from its earlier rows.

    Args:
        history: The head's ``runs`` rows.
        now: Current time (timezone-aware).
        month: Current ``YYYY-MM``; older ``skipped_budget`` rows are ignored.
        policy: Retry settings.

    Returns:
        REVIEW for a new head or a due retry, WAIT while backing off, DONE
        when a decision sticks or the retry limit is reached.
    """
    free: list[str] = []
    for row in history:
        status = str(row["status"])
        finished = str(row["finished_at"])
        if status == "skipped_budget" and finished[:7] != month:
            continue
        if status == "failed" and row.get("retryable"):
            free.append(finished)
            continue
        return HeadAction.DONE
    if not free:
        return HeadAction.REVIEW
    if len(free) >= policy.max_attempts:
        return HeadAction.DONE
    due = datetime.fromisoformat(max(free)) + policy.delay(len(free))
    return HeadAction.REVIEW if now >= due else HeadAction.WAIT

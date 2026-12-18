"""Hard monthly spend cap across all repositories.

The spend figure is summed from every repository's own store, so the cap
needs no shared ledger that could mix repository content: each store only
ever contributes one number for the month.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from lintro_service.store import RepoStore, repo_store_path

__all__ = ["Budget", "BudgetDecision", "month_of"]


def month_of(iso_timestamp: str) -> str:
    """Return ``YYYY-MM`` from an ISO-8601 timestamp.

    Args:
        iso_timestamp: ``YYYY-MM-DDTHH:MM:SS...``.

    Returns:
        The month prefix.
    """
    return iso_timestamp[:7]


@dataclass(frozen=True, slots=True)
class BudgetDecision:
    """Whether a review may run, and with what ceiling.

    Attributes:
        allowed: False once the month's spend reached the cap.
        spent_usd: Spend recorded so far this month, all repositories.
        remaining_usd: ``cap - spent`` (never negative).
        run_cap_usd: Ceiling to hand ``lintro review --max-cost-usd``.
    """

    allowed: bool
    spent_usd: float
    remaining_usd: float
    run_cap_usd: float


@dataclass(frozen=True, slots=True)
class Budget:
    """Monthly cap settings.

    Attributes:
        monthly_cap_usd: Hard cap for the calendar month (UTC).
        per_run_cap_usd: Most one review may spend.
    """

    monthly_cap_usd: float
    per_run_cap_usd: float

    def spent(self, *, data_dir: Path, repos: Iterable[str], month: str) -> float:
        """Sum this month's spend over every configured repository's store.

        Args:
            data_dir: Service data root.
            repos: Repositories to include.
            month: ``YYYY-MM``.

        Returns:
            Total USD.
        """
        total = 0.0
        for repo in repos:
            if not repo_store_path(data_dir, repo).is_file():
                continue
            with RepoStore.open(data_dir=data_dir, repo=repo) as store:
                total += store.spend_for_month(month)
        return total

    def decide(self, *, spent_usd: float) -> BudgetDecision:
        """Decide whether the next review may run.

        Args:
            spent_usd: Spend so far this month.

        Returns:
            The decision. A review is allowed only while some budget is left,
            and its own ceiling never exceeds what is left.
        """
        remaining = max(self.monthly_cap_usd - spent_usd, 0.0)
        run_cap = min(remaining, self.per_run_cap_usd)
        return BudgetDecision(
            allowed=remaining > 0 and run_cap > 0,
            spent_usd=spent_usd,
            remaining_usd=remaining,
            run_cap_usd=run_cap,
        )

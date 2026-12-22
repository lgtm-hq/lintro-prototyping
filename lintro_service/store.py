"""One SQLite file per repository.

Isolation is structural: a :class:`RepoStore` is bound to exactly one
``owner/name`` at open time, the file records that identity, and every write
checks it. Nothing from repository A can be written to repository B's file
because B's store refuses a record that names A.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "SCHEMA_VERSION",
    "RepoStore",
    "RepoStoreError",
    "RunRecord",
    "RunStatus",
    "repo_store_path",
]

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    transport TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0,
    cost_basis TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    verdict TEXT NOT NULL DEFAULT '',
    findings_count INTEGER NOT NULL DEFAULT 0,
    findings_json TEXT NOT NULL DEFAULT '[]',
    result_json TEXT NOT NULL DEFAULT '',
    posted INTEGER NOT NULL DEFAULT 0,
    exit_code INTEGER,
    retryable INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS runs_pr_head ON runs (pr_number, head_sha);
CREATE INDEX IF NOT EXISTS runs_finished ON runs (finished_at);
CREATE TABLE IF NOT EXISTS review_state (
    pr_number INTEGER PRIMARY KEY,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS poll_cursor (
    key TEXT PRIMARY KEY,
    etag TEXT NOT NULL DEFAULT '',
    polled_at TEXT NOT NULL DEFAULT ''
);
"""


class RepoStoreError(RuntimeError):
    """A store was opened for, or asked to hold, the wrong repository."""


class RunStatus:
    """Values of ``runs.status``."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED_BUDGET = "skipped_budget"
    SKIPPED_FORK = "skipped_fork"


@dataclass(frozen=True, slots=True)
class RunRecord:
    """One row of ``runs``: a review attempt, or a decision not to review.

    Attributes:
        repo: ``owner/name``.
        pr_number: Pull request number.
        head_sha: Head commit the decision was about.
        status: One of :class:`RunStatus`.
        started_at: ISO-8601 UTC.
        finished_at: ISO-8601 UTC.
        reason: Short human-readable reason.
        provider: Provider the review resolved to.
        model: Model the review resolved to.
        transport: ``api`` or ``cli``.
        cost_usd: Spend attributed to the run (lintro's estimate).
        cost_basis: Lintro's provenance label for ``cost_usd``.
        input_tokens: Prompt tokens.
        output_tokens: Completion tokens.
        verdict: Lintro's ``readiness_verdict``.
        findings: Serialized findings from lintro's JSON envelope.
        result: Lintro's full JSON envelope, when one was produced.
        posted: Whether the review was allowed to post to GitHub.
        exit_code: ``lintro review`` exit code, when it ran.
        retryable: A failure that provably spent nothing (see ``retry``).
    """

    repo: str
    pr_number: int
    head_sha: str
    status: str
    started_at: str
    finished_at: str
    reason: str = ""
    provider: str = ""
    model: str = ""
    transport: str = ""
    cost_usd: float = 0.0
    cost_basis: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    verdict: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    posted: bool = False
    exit_code: int | None = None
    retryable: bool = False


# Literal statements: no query text is ever built at runtime.
_INSERT_RUN = """
INSERT INTO runs (
    repo, pr_number, head_sha, status, reason, started_at, finished_at,
    provider, model, transport, cost_usd, cost_basis, input_tokens,
    output_tokens, verdict, findings_count, findings_json, result_json,
    posted, exit_code, retryable
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
_UPDATE_RUN = """
UPDATE runs SET
    repo = ?, pr_number = ?, head_sha = ?, status = ?, reason = ?,
    started_at = ?, finished_at = ?, provider = ?, model = ?, transport = ?,
    cost_usd = ?, cost_basis = ?, input_tokens = ?, output_tokens = ?,
    verdict = ?, findings_count = ?, findings_json = ?, result_json = ?,
    posted = ?, exit_code = ?, retryable = ?
WHERE id = ?
"""


def _run_values(run: RunRecord) -> tuple[Any, ...]:
    """Return *run* in the column order of :data:`_INSERT_RUN`."""
    return (
        run.repo,
        run.pr_number,
        run.head_sha,
        run.status,
        run.reason,
        run.started_at,
        run.finished_at,
        run.provider,
        run.model,
        run.transport,
        run.cost_usd,
        run.cost_basis,
        run.input_tokens,
        run.output_tokens,
        run.verdict,
        len(run.findings),
        json.dumps(run.findings),
        "" if run.result is None else json.dumps(run.result),
        int(run.posted),
        run.exit_code,
        int(run.retryable),
    )


def _slug(repo: str) -> str:
    """Return the filename stem for ``owner/name``."""
    owner, name = repo.split("/", 1)
    return f"{owner}__{name}"


def repo_store_path(data_dir: Path, repo: str) -> Path:
    """Return the SQLite path for *repo* under *data_dir*.

    Args:
        data_dir: Service data root.
        repo: ``owner/name``.

    Returns:
        ``<data_dir>/repos/<owner>__<name>.sqlite``.
    """
    return data_dir / "repos" / f"{_slug(repo)}.sqlite"


class RepoStore:
    """A per-repository SQLite store."""

    def __init__(self, *, path: Path, repo: str) -> None:
        """Open (creating if needed) and bind the store to *repo*.

        Args:
            path: SQLite file; created when absent.
            repo: The one repository this file may hold.

        Raises:
            RepoStoreError: When the file already belongs to another repository.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.repo = repo
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        stored = self.meta("repo")
        if stored is None:
            with self._db:
                self._set_meta("repo", repo)
                self._set_meta("schema_version", str(SCHEMA_VERSION))
        elif stored != repo:
            self._db.close()
            raise RepoStoreError(f"{path} holds {stored!r}, not {repo!r}")

    @classmethod
    def open(cls, *, data_dir: Path, repo: str) -> RepoStore:
        """Open the store for *repo* under *data_dir*.

        Args:
            data_dir: Service data root.
            repo: ``owner/name``.

        Returns:
            The store.
        """
        return cls(path=repo_store_path(data_dir, repo), repo=repo)

    def close(self) -> None:
        """Close the connection."""
        self._db.close()

    def __enter__(self) -> RepoStore:
        """Return self for ``with`` use."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close on leaving a ``with`` block."""
        self.close()

    def meta(self, key: str) -> str | None:
        """Return a ``meta`` value, or None.

        Args:
            key: Meta key.

        Returns:
            The stored value.
        """
        row = self._db.execute(
            "SELECT value FROM meta WHERE key = ?",
            (key,),
        ).fetchone()
        return None if row is None else str(row["value"])

    def _set_meta(self, key: str, value: str) -> None:
        """Upsert a ``meta`` row (caller commits)."""
        self._db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def record_run(self, run: RunRecord) -> int:
        """Insert one run row.

        Args:
            run: The record.

        Returns:
            The new row id.

        Raises:
            RepoStoreError: When the record names another repository.
        """
        if run.repo != self.repo:
            raise RepoStoreError(f"{self.repo} store refused a record for {run.repo}")
        with self._db:
            cursor = self._db.execute(
                _INSERT_RUN,
                _run_values(run),
            )
        return int(cursor.lastrowid or 0)

    def replace_run(self, row_id: int, run: RunRecord) -> None:
        """Overwrite one row in place (a ``running`` placeholder's outcome).

        Args:
            row_id: Row to overwrite.
            run: The final record.

        Raises:
            RepoStoreError: When the record names another repository.
        """
        if run.repo != self.repo:
            raise RepoStoreError(f"{self.repo} store refused a record for {run.repo}")
        with self._db:
            self._db.execute(
                _UPDATE_RUN,
                (*_run_values(run), row_id),
            )

    def abandon_retries(self, *, open_heads: set[tuple[int, str]]) -> int:
        """Stop retrying free failures whose head is no longer open.

        A closed or force-pushed PR never lists that head again, so its free
        failure would otherwise stay "pending" forever and keep every poll
        unconditional.

        Args:
            open_heads: ``(pr_number, head_sha)`` pairs in the current listing.

        Returns:
            Rows cleared.
        """
        stale = [pair for pair in self.retry_candidates() if pair not in open_heads]
        with self._db:
            for pr_number, head_sha in stale:
                self._db.execute(
                    "UPDATE runs SET retryable = 0, reason = reason || ' [head gone]' "
                    "WHERE retryable = 1 AND pr_number = ? AND head_sha = ?",
                    (pr_number, head_sha),
                )
        return len(stale)

    def runs(self) -> list[dict[str, Any]]:
        """Return every run row, oldest first.

        Returns:
            Rows as plain dicts (JSON columns left encoded).
        """
        rows = self._db.execute("SELECT * FROM runs ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def head_history(self, *, pr_number: int, head_sha: str) -> list[dict[str, Any]]:
        """Return the decision rows for one head, oldest first.

        Args:
            pr_number: Pull request number.
            head_sha: Head commit.

        Returns:
            ``status``, ``finished_at`` and ``retryable`` per row.
        """
        rows = self._db.execute(
            "SELECT status, finished_at, retryable FROM runs "
            "WHERE pr_number = ? AND head_sha = ? ORDER BY id",
            (pr_number, head_sha),
        ).fetchall()
        return [dict(row) for row in rows]

    def retry_candidates(self) -> list[tuple[int, str]]:
        """Return heads that have at least one free (retryable) failure.

        Returns:
            ``(pr_number, head_sha)`` pairs.
        """
        rows = self._db.execute(
            "SELECT DISTINCT pr_number, head_sha FROM runs WHERE retryable = 1",
        ).fetchall()
        return [(int(row["pr_number"]), str(row["head_sha"])) for row in rows]

    def spend_for_month(self, month: str) -> float:
        """Return this repository's recorded spend for ``YYYY-MM``.

        Args:
            month: ``YYYY-MM`` (UTC).

        Returns:
            Sum of ``cost_usd`` for runs that finished in that month.
        """
        row = self._db.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS total FROM runs "
            "WHERE substr(finished_at, 1, 7) = ?",
            (month,),
        ).fetchone()
        return float(row["total"])

    def save_review_state(
        self,
        *,
        pr_number: int,
        state: dict[str, Any],
        now: str,
    ) -> None:
        """Persist lintro's review-state artifact dict for a pull request.

        Args:
            pr_number: Pull request number.
            state: ``ReviewState.to_artifact_dict()`` output.
            now: ISO-8601 UTC timestamp.

        Raises:
            RepoStoreError: When the state names another repository.
        """
        named = str(state.get("repo", "") or "")
        if named and named != self.repo:
            raise RepoStoreError(f"{self.repo} store refused state for {named}")
        with self._db:
            self._db.execute(
                "INSERT INTO review_state (pr_number, state_json, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(pr_number) DO UPDATE SET "
                "state_json = excluded.state_json, updated_at = excluded.updated_at",
                (pr_number, json.dumps(state, sort_keys=True), now),
            )

    def load_review_state(self, *, pr_number: int) -> dict[str, Any] | None:
        """Return the stored review-state artifact dict, or None.

        Args:
            pr_number: Pull request number.

        Returns:
            The decoded dict.
        """
        row = self._db.execute(
            "SELECT state_json FROM review_state WHERE pr_number = ?",
            (pr_number,),
        ).fetchone()
        if row is None:
            return None
        loaded = json.loads(row["state_json"])
        return loaded if isinstance(loaded, dict) else None

    def etag(self, key: str) -> str:
        """Return the stored ETag for a polled resource.

        Args:
            key: Resource key.

        Returns:
            The ETag, or an empty string.
        """
        row = self._db.execute(
            "SELECT etag FROM poll_cursor WHERE key = ?",
            (key,),
        ).fetchone()
        return "" if row is None else str(row["etag"])

    def save_etag(self, *, key: str, etag: str, now: str) -> None:
        """Store the ETag of a polled resource.

        Args:
            key: Resource key.
            etag: ETag header value.
            now: ISO-8601 UTC timestamp.
        """
        with self._db:
            self._db.execute(
                "INSERT INTO poll_cursor (key, etag, polled_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET etag = excluded.etag, "
                "polled_at = excluded.polled_at",
                (key, etag, now),
            )

    def backup_to(self, target: Path) -> None:
        """Write a consistent single-file snapshot with SQLite's backup API.

        Args:
            target: Destination file; must not exist.

        Raises:
            FileExistsError: When *target* already exists.
        """
        if target.exists():
            raise FileExistsError(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        dest = sqlite3.connect(target)
        try:
            self._db.backup(dest)
        finally:
            dest.close()

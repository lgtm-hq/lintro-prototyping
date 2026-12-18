"""Run the existing ``lintro review`` for one pull request head.

The service never reimplements review: it shells out to the CLI exactly as
``scripts/ci/run-ai-review.sh`` does (``--pr``, ``--repo``, ``--depth``,
``--output json``), adds ``--expect-head-sha`` so a moved head ends the run
without posting, and hands lintro an enforced ``--max-cost-usd`` taken from
the monthly budget.

Review state between rounds reuses lintro's local ledger
(:mod:`lintro.ai.review.state_store`): before a run the service writes the
PR's stored ``ReviewState`` into the checkout's ledger, and after it reads
the ledger back and stores it in the repository's SQLite file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess  # nosec B404 - argv lists only, no shell
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from lintro.ai.review.models.review_state import ReviewState
from lintro.ai.review.state_store import (
    LOCAL_STATE_DIR,
    load_local_state,
    local_ledger_key,
    write_local_state,
)
from lintro_service.config import REPO_PATTERN, ServiceConfig

__all__ = [
    "LintroReviewRunner",
    "ReviewOutcome",
    "ReviewRequest",
    "ReviewRunner",
    "parse_envelope",
]

_SHA = re.compile(r"^[0-9a-f]{40}$")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_PASSTHROUGH_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "TZ")
# Lets ``git`` (clone/fetch, here and inside lintro) and ``gh`` authenticate
# from GH_TOKEN in the environment without writing the token to disk or into
# a remote URL.
_CREDENTIAL_HELPER = (
    '!f() { echo username=x-access-token; echo "password=${GH_TOKEN}"; }; f'
)


@dataclass(frozen=True, slots=True)
class ReviewRequest:
    """One review to run.

    Attributes:
        repo: ``owner/name``.
        pr_number: Pull request number.
        head_sha: Head the review must see.
        max_cost_usd: Enforced ceiling for this call.
        prior_state: Stored lintro ``ReviewState`` artifact dict, or None.
    """

    repo: str
    pr_number: int
    head_sha: str
    max_cost_usd: float
    prior_state: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ReviewOutcome:
    """What one ``lintro review`` call produced.

    Attributes:
        exit_code: Process exit code (-1 on timeout or launch failure).
        envelope: Parsed ``--output json`` envelope, when there was one.
        state: Lintro's review state after the run, as an artifact dict.
        error: Short error text when the run failed.
        duration_seconds: Wall-clock time.
    """

    exit_code: int
    envelope: dict[str, Any] | None
    state: dict[str, Any] | None
    error: str = ""
    duration_seconds: float = 0.0


class ReviewRunner(Protocol):
    """Runs one review; the real one shells out, tests use a fake."""

    def run(self, job: ReviewRequest) -> ReviewOutcome:
        """Run *job*.

        Args:
            job: The review to run.

        Returns:
            The outcome.
        """
        ...


def parse_envelope(stdout: str) -> dict[str, Any] | None:
    """Pull the JSON review envelope out of ``lintro review --output json``.

    Lintro prints the envelope on stdout, but progress lines can precede it,
    so the last line-leading ``{`` that decodes as a JSON object wins.

    Args:
        stdout: Captured standard output.

    Returns:
        The envelope, or None when no object decodes.
    """
    text = stdout.strip()
    if not text:
        return None
    try:
        whole = json.loads(text)
    except json.JSONDecodeError:
        whole = None
    if isinstance(whole, dict):
        return whole
    decoder = json.JSONDecoder()
    starts = [
        i for i, ch in enumerate(text) if ch == "{" and (i == 0 or text[i - 1] == "\n")
    ]
    for start in reversed(starts):
        try:
            obj, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _lintro_argv() -> list[str]:
    """Return the argv prefix that runs the lintro CLI."""
    override = os.environ.get("LINTRO_SERVICE_LINTRO_BIN", "").strip()
    if override:
        return [override]
    found = shutil.which("lintro")
    return [found] if found else [sys.executable, "-m", "lintro"]


def _slug(repo: str) -> str:
    """Return a filesystem-safe name for ``owner/name``."""
    return repo.replace("/", "__")


class LintroReviewRunner:
    """Shells out to ``lintro review`` inside a per-repo checkout."""

    def __init__(self, config: ServiceConfig) -> None:
        """Bind to *config*.

        Args:
            config: Service configuration.
        """
        self._config = config

    def _env(self, *, state_dir: Path) -> dict[str, str]:
        """Build the review subprocess environment from scratch.

        Only what the review needs is passed: no ambient secrets leak in.
        ``GITHUB_TOKEN`` (lintro's posting credential) is set only when
        posting is enabled; ``GH_TOKEN`` is always set for ``gh`` reads.

        Args:
            state_dir: Directory for this run's state parts.

        Returns:
            The environment.
        """
        env = {
            name: os.environ[name] for name in _PASSTHROUGH_ENV if name in os.environ
        }
        cfg = self._config
        env.update(cfg.provider_secrets)
        env["GH_TOKEN"] = cfg.github_token
        if cfg.post:
            env["GITHUB_TOKEN"] = cfg.github_token
        env.update(
            {
                "LINTRO_AI_ENABLED": "1",
                "LINTRO_REVIEW_STATE_DIR": str(state_dir),
                "NO_COLOR": "1",
                "PYTHONUNBUFFERED": "1",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "credential.helper",
                "GIT_CONFIG_VALUE_0": _CREDENTIAL_HELPER,
            },
        )
        return env

    def _git(
        self,
        args: list[str],
        *,
        cwd: Path | None,
        env: Mapping[str, str],
    ) -> None:
        """Run git, raising with a token-free message on failure."""
        proc = subprocess.run(  # nosec B603 B607 - fixed argv, no shell
            ["git", *args],
            cwd=cwd,
            env=dict(env),
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {proc.stderr.strip()[-400:]}")

    def ensure_checkout(self, repo: str, env: Mapping[str, str]) -> Path:
        """Clone or refresh the base checkout lintro runs in.

        The checkout sits at the default branch, so the ``.lintro-config.yaml``
        lintro reads is the base's, never the PR head's: the same trust
        boundary the Actions workflow keeps.

        Args:
            repo: ``owner/name``.
            env: Subprocess environment (carries the credential helper).

        Returns:
            The checkout path.
        """
        checkout = self._config.data_dir / "checkouts" / _slug(repo)
        if not (checkout / ".git").is_dir():
            checkout.parent.mkdir(parents=True, exist_ok=True)
            url = f"https://github.com/{repo}.git"
            self._git(
                ["clone", "--filter=blob:none", url, str(checkout)],
                cwd=None,
                env=env,
            )
        self._git(["fetch", "--prune", "origin"], cwd=checkout, env=env)
        self._git(["remote", "set-head", "origin", "--auto"], cwd=checkout, env=env)
        self._git(
            ["checkout", "--force", "--detach", "origin/HEAD"],
            cwd=checkout,
            env=env,
        )
        return checkout

    def _argv(self, job: ReviewRequest, result_file: Path) -> list[str]:
        """Build the ``lintro review`` command line.

        Every value is validated or typed before it reaches the argv list
        (no shell is involved): the repo comes from config and matches
        ``owner/name``, the PR number is an int, and the head must be a full
        commit SHA.

        Args:
            job: The review to run.
            result_file: Where lintro writes its attempt record.

        Returns:
            The argv list.

        Raises:
            ValueError: When the repo or head SHA is malformed.
        """
        if not REPO_PATTERN.match(job.repo) or not _SHA.match(job.head_sha):
            raise ValueError(f"Refusing malformed review job {job.repo}@{job.head_sha}")
        cfg = self._config
        argv = [
            *_lintro_argv(),
            "review",
            "--pr",
            str(job.pr_number),
            "--repo",
            job.repo,
            "--expect-head-sha",
            job.head_sha,
            "--depth",
            str(cfg.depth),
            "--output",
            "json",
            "--max-cost-usd",
            f"{job.max_cost_usd:.4f}",
            "--result-file",
            str(result_file),
        ]
        for flag, value in (
            ("--provider", cfg.provider),
            ("--transport", cfg.transport),
            ("--model", cfg.model),
        ):
            if value:
                argv += [flag, value]
        if cfg.post:
            argv.append("--post")
        return argv

    def run(self, job: ReviewRequest) -> ReviewOutcome:
        """Run one review and collect its envelope and state.

        Args:
            job: The review to run.

        Returns:
            The outcome; launch failures come back as ``exit_code=-1``.
        """
        started = time.monotonic()
        scratch = (
            self._config.data_dir / "scratch" / _slug(job.repo) / f"pr-{job.pr_number}"
        )
        shutil.rmtree(scratch, ignore_errors=True)
        scratch.mkdir(parents=True)
        env = self._env(state_dir=scratch / "state")
        try:
            checkout = self.ensure_checkout(job.repo, env)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            return ReviewOutcome(
                -1,
                None,
                None,
                f"checkout: {exc}",
                time.monotonic() - started,
            )
        ledger = checkout / LOCAL_STATE_DIR
        key = local_ledger_key(pr_number=job.pr_number, head_ref=job.head_sha)
        if job.prior_state:
            write_local_state(
                state=ReviewState.from_artifact_dict(job.prior_state),
                key=key,
                directory=ledger,
            )
        else:
            (ledger / f"{key}.json").unlink(missing_ok=True)
        try:
            proc = subprocess.run(  # nosec B603 - argv list, no shell
                self._argv(job, scratch / "result.json"),
                cwd=checkout,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=self._config.review_timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return ReviewOutcome(-1, None, None, "timeout", time.monotonic() - started)
        state = load_local_state(
            key=key,
            directory=ledger,
            repo=job.repo,
            pr_number=job.pr_number,
        )
        has_state = bool(state.runs or state.findings or state.coverage)
        stderr = _ANSI.sub("", proc.stderr).strip()
        error = "" if proc.returncode == 0 else stderr[-600:]
        return ReviewOutcome(
            exit_code=proc.returncode,
            envelope=parse_envelope(proc.stdout),
            state=state.to_artifact_dict() if has_state else None,
            error=error,
            duration_seconds=time.monotonic() - started,
        )

"""Service configuration, read from environment variables and mounted files.

Secrets are never read from a config file in the repository: every secret
comes from ``<NAME>`` or from the file named by ``<NAME>_FILE`` (the Docker
secrets convention), and nothing here logs a secret's value.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "DEFAULT_MONTHLY_CAP_USD",
    "PROVIDER_SECRET_NAMES",
    "REPO_PATTERN",
    "ServiceConfig",
    "read_secret",
]

DEFAULT_MONTHLY_CAP_USD = 5.0
DEFAULT_PER_RUN_CAP_USD = 1.0
DEFAULT_POLL_SECONDS = 60
PROVIDER_SECRET_NAMES = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
)
# owner/name with no path-traversal segment ("." or ".." as owner or name).
REPO_PATTERN = re.compile(r"^(?!\.{1,2}/)[A-Za-z0-9_.-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+$")
_TRUE = {"1", "true", "yes", "on"}


def read_secret(name: str, environ: Mapping[str, str] | None = None) -> str:
    """Return a secret from ``NAME`` or from the file named by ``NAME_FILE``.

    Args:
        name: Environment variable name.
        environ: Environment to read; defaults to ``os.environ``.

    Returns:
        The stripped secret, or an empty string when neither is set.
    """
    env = os.environ if environ is None else environ
    direct = env.get(name, "").strip()
    if direct:
        return direct
    path = env.get(f"{name}_FILE", "").strip()
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8").strip()
    return ""


def parse_repos(raw: str) -> tuple[str, ...]:
    """Parse a comma- or whitespace-separated ``owner/name`` list.

    Args:
        raw: The configured list.

    Returns:
        Unique repositories in the order given.

    Raises:
        ValueError: When an entry is not ``owner/name``.
    """
    repos: list[str] = []
    for item in re.split(r"[,\s]+", raw.strip()):
        if not item:
            continue
        if not REPO_PATTERN.match(item):
            raise ValueError(f"Not an owner/name repository: {item!r}")
        if item not in repos:
            repos.append(item)
    return tuple(repos)


@dataclass(frozen=True, slots=True)
class ServiceConfig:
    """Everything the service needs, resolved once at startup.

    Attributes:
        repos: Repositories to watch.
        data_dir: Root of the per-repo stores and checkouts.
        poll_seconds: Delay between polling passes.
        monthly_cap_usd: Hard monthly spend cap across all repositories.
        per_run_cap_usd: Ceiling handed to one ``lintro review`` call.
        post: When True, ``lintro review --post`` writes to GitHub.
        include_drafts: Review draft pull requests too.
        provider: Optional ``ai.provider`` overlay.
        transport: Optional ``ai.transport`` overlay.
        model: Optional ``ai.model`` overlay.
        depth: Review depth passed to ``lintro review``.
        review_timeout_seconds: Wall-clock bound on one review subprocess.
        retry_max_attempts: Free failures before a head is given up on.
        retry_base_seconds: First retry delay; doubles per failure.
        github_token: Token for the GitHub API, ``gh`` and ``git fetch``.
        provider_secrets: Provider credentials handed to the review only.
    """

    repos: tuple[str, ...]
    data_dir: Path
    poll_seconds: int = DEFAULT_POLL_SECONDS
    monthly_cap_usd: float = DEFAULT_MONTHLY_CAP_USD
    per_run_cap_usd: float = DEFAULT_PER_RUN_CAP_USD
    post: bool = False
    include_drafts: bool = False
    provider: str = ""
    transport: str = ""
    model: str = ""
    depth: int = 1
    review_timeout_seconds: int = 1800
    retry_max_attempts: int = 3
    retry_base_seconds: int = 300
    github_token: str = field(default="", repr=False)
    provider_secrets: Mapping[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ServiceConfig:
        """Build a config from ``LINTRO_SERVICE_*`` variables.

        Args:
            environ: Environment to read; defaults to ``os.environ``.

        Returns:
            The resolved configuration.
        """
        env = os.environ if environ is None else environ
        secrets = {
            name: value
            for name in PROVIDER_SECRET_NAMES
            if (value := read_secret(name, env))
        }
        return cls(
            repos=parse_repos(env.get("LINTRO_SERVICE_REPOS", "")),
            data_dir=Path(env.get("LINTRO_SERVICE_DATA_DIR", "./service-data")),
            poll_seconds=int(env.get("LINTRO_SERVICE_POLL_SECONDS", "60")),
            monthly_cap_usd=float(
                env.get("LINTRO_SERVICE_MONTHLY_CAP_USD", str(DEFAULT_MONTHLY_CAP_USD)),
            ),
            per_run_cap_usd=float(
                env.get("LINTRO_SERVICE_PER_RUN_CAP_USD", str(DEFAULT_PER_RUN_CAP_USD)),
            ),
            post=env.get("LINTRO_SERVICE_POST", "").strip().lower() in _TRUE,
            include_drafts=(
                env.get("LINTRO_SERVICE_INCLUDE_DRAFTS", "").strip().lower() in _TRUE
            ),
            provider=env.get("LINTRO_SERVICE_PROVIDER", "").strip(),
            transport=env.get("LINTRO_SERVICE_TRANSPORT", "").strip(),
            model=env.get("LINTRO_SERVICE_MODEL", "").strip(),
            depth=int(env.get("LINTRO_SERVICE_DEPTH", "1")),
            review_timeout_seconds=int(
                env.get("LINTRO_SERVICE_REVIEW_TIMEOUT_SECONDS", "1800"),
            ),
            retry_max_attempts=int(env.get("LINTRO_SERVICE_RETRY_MAX", "3")),
            retry_base_seconds=int(
                env.get("LINTRO_SERVICE_RETRY_BASE_SECONDS", "300"),
            ),
            github_token=read_secret("GITHUB_TOKEN", env),
            provider_secrets=secrets,
        )

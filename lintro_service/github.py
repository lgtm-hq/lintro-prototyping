"""Minimal GitHub REST client for polling open pull requests.

Outbound HTTPS only. Each poll is one ``GET /repos/{repo}/pulls`` per page
with ``If-None-Match``: an unchanged list answers ``304 Not Modified``, which
GitHub does not count against the primary rate limit for authenticated
requests. Rate-limit headers are surfaced so the service can log its budget.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

__all__ = [
    "GitHubClient",
    "GitHubError",
    "HttpGitHubClient",
    "PullListing",
    "PullRequest",
]

API_ROOT = "https://api.github.com"
_PAGE_SIZE = 100
_MAX_PAGES = 5
log = logging.getLogger("lintro_service")


class GitHubError(RuntimeError):
    """The GitHub API answered with an unusable status."""


@dataclass(frozen=True, slots=True)
class PullRequest:
    """The fields of an open pull request the poller acts on.

    Attributes:
        number: Pull request number.
        head_sha: Current head commit.
        draft: Whether the PR is a draft.
        from_fork: True when the head lives in another repository.
        updated_at: GitHub's ``updated_at``.
    """

    number: int
    head_sha: str
    draft: bool
    from_fork: bool
    updated_at: str


@dataclass(frozen=True, slots=True)
class PullListing:
    """One poll's answer.

    Attributes:
        not_modified: True on ``304``: nothing changed since ``etag``.
        pulls: Open pull requests (empty when ``not_modified``).
        etag: ETag to send next time.
        rate_remaining: ``X-RateLimit-Remaining``, or -1 when absent.
        rate_limit: ``X-RateLimit-Limit``, or -1 when absent.
        requests: HTTP requests this poll made.
    """

    not_modified: bool
    pulls: tuple[PullRequest, ...]
    etag: str
    rate_remaining: int = -1
    rate_limit: int = -1
    requests: int = 1


class GitHubClient(Protocol):
    """What the poller needs from GitHub."""

    def list_open_pulls(self, *, repo: str, etag: str) -> PullListing:
        """List open pull requests, conditionally on *etag*.

        Args:
            repo: ``owner/name``.
            etag: ETag from the previous poll, or empty.

        Returns:
            The listing.
        """
        ...


def parse_pull(raw: dict[str, Any], *, repo: str) -> PullRequest:
    """Convert one REST pull object.

    Args:
        raw: Item of ``GET /repos/{repo}/pulls``.
        repo: The base repository.

    Returns:
        The parsed pull request.
    """
    head = raw.get("head") or {}
    head_repo = (head.get("repo") or {}).get("full_name") or ""
    return PullRequest(
        number=int(raw["number"]),
        head_sha=str(head.get("sha", "")),
        draft=bool(raw.get("draft", False)),
        from_fork=head_repo.lower() != repo.lower(),
        updated_at=str(raw.get("updated_at", "")),
    )


def _int_header(headers: Any, name: str) -> int:
    """Return an integer header or -1."""
    try:
        return int(headers.get(name, "-1"))
    except (TypeError, ValueError):
        return -1


class HttpGitHubClient:
    """``urllib``-based client; no third-party HTTP dependency."""

    def __init__(
        self,
        *,
        token: str,
        api_root: str = API_ROOT,
        timeout: float = 30.0,
    ) -> None:
        """Store connection settings.

        Args:
            token: Token sent as a bearer credential. Never logged.
            api_root: API base URL.
            timeout: Socket timeout in seconds.
        """
        self._token = token
        self._root = api_root.rstrip("/")
        self._timeout = timeout

    def _get(self, url: str, etag: str) -> tuple[int, Any, Any]:
        """Issue one GET and return ``(status, headers, decoded body)``.

        Args:
            url: Absolute URL.
            etag: Conditional ETag, or empty.

        Returns:
            Status, headers and the decoded JSON body (None on 304).

        Raises:
            GitHubError: On any status other than 200 / 304.
        """
        request = urllib.request.Request(url)
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "lintro-service-prototype")
        if self._token:
            request.add_header("Authorization", f"Bearer {self._token}")
        if etag:
            request.add_header("If-None-Match", etag)
        if not url.startswith("https://"):
            raise GitHubError(f"Refusing non-https URL {url}")
        try:
            # The https scheme is checked above; the API root is fixed config.
            # nosemgrep: dynamic-urllib-use-detected
            with urllib.request.urlopen(
                request,
                timeout=self._timeout,
            ) as resp:  # nosec B310
                return resp.status, resp.headers, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return 304, exc.headers, None
            raise GitHubError(f"GET {url} -> {exc.code}") from None

    def list_open_pulls(self, *, repo: str, etag: str) -> PullListing:
        """List open pull requests, conditionally on *etag*.

        Only the first page is conditional; further pages are fetched only
        when the first page changed and was full.

        Args:
            repo: ``owner/name``.
            etag: ETag from the previous poll, or empty.

        Returns:
            The listing.
        """
        base = f"{self._root}/repos/{repo}/pulls?state=open&per_page={_PAGE_SIZE}"
        status, headers, body = self._get(f"{base}&page=1", etag)
        remaining = _int_header(headers, "X-RateLimit-Remaining")
        limit = _int_header(headers, "X-RateLimit-Limit")
        if status == 304:
            return PullListing(True, (), etag, remaining, limit)
        new_etag = str(headers.get("ETag", ""))
        items: list[dict[str, Any]] = list(body or [])
        requests = 1
        page = 1
        while len(body or []) == _PAGE_SIZE and page < _MAX_PAGES:
            page += 1
            _, headers, body = self._get(f"{base}&page={page}", "")
            requests += 1
            items.extend(body or [])
            remaining = _int_header(headers, "X-RateLimit-Remaining")
        if len(body or []) == _PAGE_SIZE:
            log.warning(
                "%s: more than %d open PRs; the rest are not seen",
                repo,
                len(items),
            )
        if requests > 1:
            # Page 1's ETag says nothing about later pages: never let a 304
            # on page 1 hide a push to an older PR. Poll unconditionally.
            new_etag = ""
        pulls = tuple(parse_pull(item, repo=repo) for item in items)
        return PullListing(False, pulls, new_etag, remaining, limit, requests)

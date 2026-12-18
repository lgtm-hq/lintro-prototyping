"""Workflows deliberately removed from the lintro-prototyping sandbox.

This repository is an unlinked snapshot of ``lgtm-hq/py-lintro`` used to
prototype a self-hosted review service. The snapshot drops every workflow that
publishes packages or images, cuts releases, or runs on a schedule, so the copy
cannot spend or ship with org-wide secrets. Tests that only guard one of these
workflows have nothing to check here; ``tests/conftest.py`` reports them as
skipped (not passed) when they fail solely because the workflow file is gone.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TypeVar

import pytest

_V = TypeVar("_V")

REMOVED_WORKFLOWS: frozenset[str] = frozenset(
    {
        "ai-provider-api-smoke.yml",
        "ci-metrics.yml",
        "deploy-pages.yml",
        "docker-ai-tools-publish.yml",
        "docker-build-publish.yml",
        "docker-tools-candidate.yml",
        "docker-tools-promote.yml",
        "docker-tools-publish.yml",
        "dogfood-nightly.yml",
        "ghcr-cleanup.yml",
        "lintro-report-scheduled.yml",
        "mirror-release.yml",
        "publish-binaries.yml",
        "publish-npm.yml",
        "publish-pypi-on-tag.yml",
        "release-auto-tag.yml",
        "release-recover.yml",
        "release-version-pr.yml",
        "release-version-skew-audit.yml",
        "scorecards.yml",
        "semgrep-lock-renovate.yml",
    },
)

SKIP_REASON = "guards a workflow removed from the lintro-prototyping sandbox: {name}"


def skip_removed(*names: str) -> pytest.MarkDecorator:
    """Skip a test whose whole subject is one or more removed workflows.

    Args:
        *names: Removed workflow file names the test guards.

    Returns:
        A ``pytest.mark.skip`` decorator naming the workflows.

    Raises:
        ValueError: If a name is not in ``REMOVED_WORKFLOWS``.
    """
    unknown = sorted(set(names) - REMOVED_WORKFLOWS)
    if not names or unknown:
        raise ValueError(f"not removed workflows: {unknown or 'none given'}")
    return pytest.mark.skip(reason=SKIP_REASON.format(name=", ".join(names)))


def without_removed(entries: dict[str, _V]) -> dict[str, _V]:
    """Drop entries keyed ``<workflow>``, ``<workflow>:<job>`` or ``<workflow>::<job>``.

    Args:
        entries: Mapping keyed by workflow file name, optionally job-qualified.

    Returns:
        The entries whose workflow still exists in this repository.
    """
    return {
        key: value
        for key, value in entries.items()
        if re.split(r"::?", key, maxsplit=1)[0] not in REMOVED_WORKFLOWS
    }


def removed_workflow_in(exc: BaseException) -> str | None:
    """Name the removed workflow an exception is about, if any.

    Only two shapes qualify: opening a missing ``.github/workflows/<name>``
    file, and a ``KeyError`` on a removed workflow's file name (tests that
    index a dict of parsed workflows). Everything else is a real failure.

    Args:
        exc: Exception raised by a test or its fixtures.

    Returns:
        The removed workflow's file name, or None.
    """
    if isinstance(exc, FileNotFoundError) and exc.filename:
        path = Path(str(exc.filename))
        if path.parent.name == "workflows" and path.name in REMOVED_WORKFLOWS:
            return path.name
        return None
    if isinstance(exc, KeyError) and len(exc.args) == 1:
        key = exc.args[0]
        if isinstance(key, str) and key in REMOVED_WORKFLOWS:
            return key
    return None

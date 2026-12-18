"""Runner pieces that need no subprocess: envelope parsing, argv, env, config."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from assertpy import assert_that

from lintro_service.config import ServiceConfig, parse_repos, read_secret
from lintro_service.github import parse_pull
from lintro_service.runner import (
    LintroReviewRunner,
    ReviewOutcome,
    ReviewRequest,
    parse_envelope,
)
from lintro_service.service import record_from_outcome
from tests.unit.service.conftest import FAKE_TOKEN, REPO_A, SHA_1, envelope


def test_parse_envelope_skips_leading_progress_lines() -> None:
    """The JSON object after progress output is found."""
    body = json.dumps(envelope(cost=0.1), indent=2)

    parsed = parse_envelope(f"Reviewing 3 files...\nchunk 1/1 done\n{body}\n")

    assert_that(parsed).is_equal_to(envelope(cost=0.1))
    assert_that(parse_envelope("no json here")).is_none()


def test_argv_is_dry_run_unless_post_enabled(tmp_path: Path) -> None:
    """``--post`` appears only when posting is opted into."""
    request = ReviewRequest(repo=REPO_A, pr_number=4, head_sha=SHA_1, max_cost_usd=0.5)
    dry = LintroReviewRunner(ServiceConfig(repos=(REPO_A,), data_dir=tmp_path))
    live = LintroReviewRunner(
        ServiceConfig(repos=(REPO_A,), data_dir=tmp_path, post=True),
    )

    dry_argv = dry._argv(request, tmp_path / "r.json")
    live_argv = live._argv(request, tmp_path / "r.json")

    assert_that(dry_argv).does_not_contain("--post")
    assert_that(dry_argv).contains_sequence("--max-cost-usd", "0.5000")
    assert_that(dry_argv).contains_sequence("--expect-head-sha", SHA_1)
    assert_that(live_argv[-1]).is_equal_to("--post")


def test_env_carries_posting_token_only_when_posting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient secrets never pass through; GITHUB_TOKEN only with --post."""
    monkeypatch.setenv("SOME_AMBIENT_SECRET", "x")
    dry_config = ServiceConfig(
        repos=(REPO_A,),
        data_dir=tmp_path,
        github_token=FAKE_TOKEN,
    )
    live_config = replace(dry_config, post=True)

    dry = LintroReviewRunner(dry_config)._env(state_dir=tmp_path)
    live = LintroReviewRunner(live_config)._env(state_dir=tmp_path)

    assert_that(dry).does_not_contain_key("GITHUB_TOKEN", "SOME_AMBIENT_SECRET")
    assert_that(dry).contains_entry(
        {"GH_TOKEN": FAKE_TOKEN},
        {"LINTRO_AI_ENABLED": "1"},
    )
    assert_that(live).contains_entry({"GITHUB_TOKEN": FAKE_TOKEN})


def test_secret_read_from_mounted_file(tmp_path: Path) -> None:
    """``NAME_FILE`` supplies a secret when ``NAME`` is unset."""
    secret = tmp_path / "token"
    secret.write_text("from-file\n", encoding="utf-8")

    assert_that(
        read_secret("GITHUB_TOKEN", {"GITHUB_TOKEN_FILE": str(secret)}),
    ).is_equal_to(
        "from-file",
    )
    assert_that(parse_repos("a/b, c/d a/b")).is_equal_to(("a/b", "c/d"))


def test_config_repr_hides_secrets(tmp_path: Path) -> None:
    """Logging the config never prints a token."""
    config = ServiceConfig(
        repos=(REPO_A,),
        data_dir=tmp_path,
        github_token=FAKE_TOKEN,
        provider_secrets={"ANTHROPIC_API_KEY": "fake-provider-key"},
    )

    assert_that(repr(config)).does_not_contain(FAKE_TOKEN)
    assert_that(repr(config)).does_not_contain("fake-provider-key")


def test_fork_detection_from_rest_payload() -> None:
    """A head in another repository is a fork."""
    raw = {"number": 3, "head": {"sha": SHA_1, "repo": {"full_name": "evil/alpha"}}}

    assert_that(parse_pull(raw, repo=REPO_A).from_fork).is_true()


def test_failed_run_cost_falls_back_to_state_spend_delta() -> None:
    """Without an envelope the PR spend delta from lintro state is charged."""
    request = ReviewRequest(
        repo=REPO_A,
        pr_number=1,
        head_sha=SHA_1,
        max_cost_usd=1.0,
        prior_state={"pr_spend_usd": 0.2},
    )
    outcome = ReviewOutcome(-1, None, {"pr_spend_usd": 0.5}, "timeout")

    record = record_from_outcome(
        request=request,
        outcome=outcome,
        started_at="t0",
        finished_at="t1",
        posted=False,
    )

    assert_that(record.status).is_equal_to("failed")
    assert_that(record.cost_usd).is_close_to(0.3, 1e-9)


def test_lintro_error_envelope_is_a_failed_run_with_its_reason() -> None:
    """An ``{"error": ...}`` envelope records the kind and message."""
    request = ReviewRequest(repo=REPO_A, pr_number=1, head_sha=SHA_1, max_cost_usd=1.0)
    error = {"error": {"kind": "auth_failed", "message": "Authentication required."}}

    record = record_from_outcome(
        request=request,
        outcome=ReviewOutcome(2, error, None, "stderr noise"),
        started_at="t0",
        finished_at="t1",
        posted=False,
    )

    assert_that(record.status).is_equal_to("failed")
    assert_that(record.reason).is_equal_to("auth_failed: Authentication required.")

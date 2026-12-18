"""Command line: ``python -m lintro_service <command>``."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import click

from lintro_service.archive import ArchiveError, export_repo, import_repo
from lintro_service.budget import Budget, month_of
from lintro_service.config import ServiceConfig
from lintro_service.github import HttpGitHubClient
from lintro_service.runner import LintroReviewRunner
from lintro_service.service import Service, utc_now
from lintro_service.store import RepoStore, repo_store_path

__all__ = ["main"]


def _service(config: ServiceConfig) -> Service:
    """Build a live service from *config*."""
    if not config.repos:
        raise click.UsageError("Set LINTRO_SERVICE_REPOS to at least one owner/name.")
    if not config.github_token:
        raise click.UsageError("Set GITHUB_TOKEN or GITHUB_TOKEN_FILE.")
    return Service(
        config=config,
        github=HttpGitHubClient(token=config.github_token),
        runner=LintroReviewRunner(config),
    )


@click.group()
def main() -> None:
    """Prototype always-on Lintro service (polling, per-repo SQLite)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


@main.command("run")
def run_command() -> None:
    """Poll forever."""
    config = ServiceConfig.from_env()
    mode = "POSTING to GitHub" if config.post else "dry-run (record only)"
    logging.getLogger("lintro_service").info(
        "watching %s every %ss, %s, monthly cap %.2f USD",
        ", ".join(config.repos),
        config.poll_seconds,
        mode,
        config.monthly_cap_usd,
    )
    _service(config).run_forever()


@main.command("poll-once")
def poll_once_command() -> None:
    """Run a single polling pass and print what it did."""
    stats = _service(ServiceConfig.from_env()).poll_once()
    click.echo(
        json.dumps(
            {
                "requests": stats.requests,
                "not_modified": stats.not_modified,
                "reviewed": stats.reviewed,
                "skipped": stats.skipped,
                "errors": stats.errors,
                "rate_remaining": stats.rate_remaining,
            },
            indent=2,
        ),
    )


@main.command("status")
def status_command() -> None:
    """Print this month's spend and the last runs per repository."""
    config = ServiceConfig.from_env()
    month = month_of(utc_now())
    budget = Budget(config.monthly_cap_usd, config.per_run_cap_usd)
    spent = budget.spent(data_dir=config.data_dir, repos=config.repos, month=month)
    click.echo(f"{month}: spent {spent:.4f} of {config.monthly_cap_usd:.2f} USD")
    for repo in config.repos:
        if not repo_store_path(config.data_dir, repo).is_file():
            click.echo(f"{repo}: no store yet")
            continue
        with RepoStore.open(data_dir=config.data_dir, repo=repo) as store:
            for row in store.runs()[-10:]:
                click.echo(
                    f"{repo}#{row['pr_number']} {row['head_sha'][:8]} {row['status']} "
                    f"verdict={row['verdict'] or '-'} findings={row['findings_count']} "
                    f"cost={row['cost_usd']:.4f} {row['finished_at']}",
                )


@main.command("export")
@click.option("--repo", required=True, help="owner/name to export.")
@click.option("--out", required=True, type=click.Path(path_type=Path, dir_okay=False))
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
)
def export_command(repo: str, out: Path, data_dir: Path | None) -> None:
    """Back up one repository's store to a single file."""
    root = data_dir or ServiceConfig.from_env().data_dir
    try:
        export_repo(data_dir=root, repo=repo, out=out)
    except ArchiveError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"exported {repo} -> {out}")


@main.command("import")
@click.option(
    "--file",
    "archive",
    required=True,
    type=click.Path(path_type=Path, dir_okay=False),
)
@click.option(
    "--data-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
)
@click.option(
    "--repo",
    "expect_repo",
    default="",
    help="Refuse an archive for another repo.",
)
def import_command(archive: Path, data_dir: Path | None, expect_repo: str) -> None:
    """Restore an exported store into a data directory without that repo."""
    root = data_dir or ServiceConfig.from_env().data_dir
    try:
        repo = import_repo(archive=archive, data_dir=root, expect_repo=expect_repo)
    except ArchiveError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"imported {repo} into {root}")


if __name__ == "__main__":
    main()

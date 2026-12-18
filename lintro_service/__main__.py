"""Command line: ``python -m lintro_service <command>``."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import click

from lintro_service.archive import ArchiveError, export_repo, import_repo
from lintro_service.budget import month_of
from lintro_service.config import ServiceConfig
from lintro_service.github import HttpGitHubClient
from lintro_service.report import (
    Report,
    build_report,
    render_html,
    render_text,
    report_json,
    serve,
)
from lintro_service.runner import LintroReviewRunner
from lintro_service.service import Service, utc_now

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


def _report() -> Report:
    """Build a fresh read-only report from the environment's config."""
    config = ServiceConfig.from_env()
    return build_report(
        data_dir=config.data_dir,
        repos=config.repos,
        cap_usd=config.monthly_cap_usd,
        month=month_of(utc_now()),
    )


@main.command("status")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["text", "json", "html"]),
    default="text",
    show_default=True,
)
def status_command(fmt: str) -> None:
    """Print month-to-date spend and every run per repository (read-only)."""
    report = _report()
    renderers = {"text": render_text, "json": report_json, "html": render_html}
    click.echo(renderers[fmt](report))


@main.command("serve")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8787, show_default=True, type=int)
def serve_command(host: str, port: int) -> None:
    """Serve the status page (read-only) at http://HOST:PORT/."""
    logging.getLogger("lintro_service").info("status page on http://%s:%s/", host, port)
    serve(host=host, port=port, build=_report)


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

"""A read-only window onto the stores: text, JSON, and one plain HTML page.

Stores are opened with SQLite's ``mode=ro`` so the report can never write,
and the HTML server binds to whatever host it is given (the compose file
publishes it on 127.0.0.1 only). Every value that came from a model or a
pull request is HTML-escaped: findings are untrusted text.
"""

from __future__ import annotations

import html
import json
import sqlite3
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from lintro_service.store import repo_store_path

__all__ = [
    "Report",
    "build_report",
    "render_html",
    "render_text",
    "report_json",
    "serve",
]

_SEVERITIES = ("P1", "P2", "P3")


@dataclass(frozen=True, slots=True)
class RunView:
    """One run row, shaped for display.

    Attributes:
        pr_number: Pull request number.
        head_sha: Head commit.
        status: Run status.
        verdict: Readiness verdict.
        severities: Finding counts keyed P1/P2/P3 (plus ``other``).
        cost_usd: Recorded cost.
        cost_basis: Lintro's cost provenance.
        tokens: ``prompt + completion``.
        model: Model used.
        finished_at: ISO-8601 UTC.
        reason: Why it failed or was skipped.
        retryable: Free failure the poller will retry.
        findings: ``(severity, location, title)`` triples.
    """

    pr_number: int
    head_sha: str
    status: str
    verdict: str
    severities: dict[str, int]
    cost_usd: float
    cost_basis: str
    tokens: int
    model: str
    finished_at: str
    reason: str
    retryable: bool
    findings: list[tuple[str, str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Report:
    """Everything the view shows.

    Attributes:
        month: ``YYYY-MM``.
        spent_usd: Month-to-date spend, all repositories.
        cap_usd: Monthly cap.
        repos: Runs per repository, newest first (None: no store yet).
    """

    month: str
    spent_usd: float
    cap_usd: float
    repos: dict[str, list[RunView] | None]


def _finding_triples(raw: str) -> list[tuple[str, str, str]]:
    """Decode ``findings_json`` into display triples."""
    try:
        items = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    out: list[tuple[str, str, str]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        where = str(item.get("file", ""))
        if item.get("line"):
            where = f"{where}:{item['line']}"
        out.append((str(item.get("severity", "")), where, str(item.get("title", ""))))
    return out


def _run_view(row: sqlite3.Row) -> RunView:
    """Shape one ``runs`` row."""
    findings = _finding_triples(row["findings_json"])
    counts = Counter(sev if sev in _SEVERITIES else "other" for sev, _, _ in findings)
    return RunView(
        pr_number=int(row["pr_number"]),
        head_sha=str(row["head_sha"]),
        status=str(row["status"]),
        verdict=str(row["verdict"]),
        severities={key: counts.get(key, 0) for key in (*_SEVERITIES, "other")},
        cost_usd=float(row["cost_usd"]),
        cost_basis=str(row["cost_basis"]),
        tokens=int(row["input_tokens"]) + int(row["output_tokens"]),
        model=str(row["model"]),
        finished_at=str(row["finished_at"]),
        reason=str(row["reason"]),
        retryable=bool(row["retryable"]),
        findings=findings,
    )


def _read_runs(path: Path) -> list[RunView]:
    """Read every run from one store, read-only, newest first."""
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT * FROM runs ORDER BY id DESC").fetchall()
    finally:
        db.close()
    return [_run_view(row) for row in rows]


def build_report(
    *,
    data_dir: Path,
    repos: Iterable[str],
    cap_usd: float,
    month: str,
) -> Report:
    """Collect the report from every configured repository's store.

    Args:
        data_dir: Service data root.
        repos: Repositories to show.
        cap_usd: Monthly cap.
        month: ``YYYY-MM`` to total.

    Returns:
        The report.
    """
    views: dict[str, list[RunView] | None] = {}
    spent = 0.0
    for repo in repos:
        path = repo_store_path(data_dir, repo)
        if not path.is_file():
            views[repo] = None
            continue
        runs = _read_runs(path)
        views[repo] = runs
        spent += sum(run.cost_usd for run in runs if run.finished_at[:7] == month)
    return Report(month=month, spent_usd=spent, cap_usd=cap_usd, repos=views)


def _severity_text(run: RunView) -> str:
    """Return ``P1:a P2:b P3:c``."""
    return " ".join(f"{key}:{run.severities[key]}" for key in _SEVERITIES)


def render_text(report: Report) -> str:
    """Render the report for a terminal.

    Args:
        report: The report.

    Returns:
        Plain text.
    """
    lines = [
        f"{report.month}: spent {report.spent_usd:.4f} of {report.cap_usd:.2f} USD",
    ]
    for repo, runs in report.repos.items():
        if runs is None:
            lines.append(f"{repo}: no store yet")
            continue
        lines.append(f"{repo}: {len(runs)} run(s)")
        for run in runs:
            note = f" ({run.reason[:120]})" if run.reason else ""
            retry = " [will retry]" if run.retryable else ""
            lines.append(
                f"  #{run.pr_number} {run.head_sha[:8]} {run.status}{retry} "
                f"verdict={run.verdict or '-'} {_severity_text(run)} "
                f"cost={run.cost_usd:.4f} {run.finished_at}{note}",
            )
    return "\n".join(lines)


_CSS = """
:root { color-scheme: light dark; --fg:#1b1b1b; --bg:#fff;
  --mute:#666; --line:#ddd; }
@media (prefers-color-scheme: dark) {
  :root { --fg:#e6e6e6; --bg:#151515; --mute:#9a9a9a; --line:#333; }
}
body { font: 14px/1.45 system-ui, sans-serif; color: var(--fg); background: var(--bg);
  margin: 0 auto; max-width: 1100px; padding: 16px; }
table { border-collapse: collapse; width: 100%; margin: 8px 0 24px; }
th, td { text-align: left; padding: 4px 8px; vertical-align: top;
  border-bottom: 1px solid var(--line); }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
code, .mute { color: var(--mute); }
details { margin: 2px 0; }
.wrap { overflow-x: auto; }
"""


def _row_html(run: RunView) -> str:
    """Render one run as a table row (all values escaped)."""
    esc = html.escape
    status = esc(run.status) + (" (will retry)" if run.retryable else "")
    detail = esc(run.reason)
    if run.findings:
        items = "".join(
            f"<li><b>{esc(sev)}</b> <code>{esc(where)}</code> {esc(title)}</li>"
            for sev, where, title in run.findings
        )
        summary = f"<summary>{len(run.findings)} finding(s)</summary>"
        detail += f"<details>{summary}<ul>{items}</ul></details>"
    cells = [
        f"#{run.pr_number}",
        f"<code>{esc(run.head_sha[:10])}</code>",
        status,
        esc(run.verdict or "-"),
        *(f'<span class="num">{run.severities[key]}</span>' for key in _SEVERITIES),
        f"{run.cost_usd:.4f} <span class=mute>{esc(run.cost_basis)}</span>",
        str(run.tokens),
        esc(run.model),
        esc(run.finished_at),
        detail,
    ]
    return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"


def render_html(report: Report) -> str:
    """Render the report as one self-contained HTML page.

    Args:
        report: The report.

    Returns:
        HTML text.
    """
    head = [
        "PR",
        "Head",
        "Status",
        "Verdict",
        "P1",
        "P2",
        "P3",
        "Cost USD",
        "Tokens",
        "Model",
        "Finished (UTC)",
        "Reason / findings",
    ]
    parts = [
        "<!doctype html><html lang=en><head><meta charset=utf-8>",
        '<meta name=viewport content="width=device-width,initial-scale=1">',
        "<title>Lintro service status</title>",
        f"<style>{_CSS}</style></head><body>",
        "<h1>Lintro service status</h1>",
        f"<p>{html.escape(report.month)} spend: <b>{report.spent_usd:.4f}</b> of "
        f"{report.cap_usd:.2f} USD (month to date, all repositories). "
        "Read-only view; reload to refresh.</p>",
    ]
    for repo, runs in report.repos.items():
        parts.append(f"<h2>{html.escape(repo)}</h2>")
        if not runs:
            parts.append("<p class=mute>No runs yet.</p>")
            continue
        header = "".join(f"<th>{h}</th>" for h in head)
        body = "".join(_row_html(run) for run in runs)
        parts.append(f"<div class=wrap><table><tr>{header}</tr>{body}</table></div>")
    parts.append("</body></html>")
    return "".join(parts)


def report_json(report: Report) -> str:
    """Serialize the report.

    Args:
        report: The report.

    Returns:
        JSON text.
    """
    return json.dumps(asdict(report), indent=2)


def serve(*, host: str, port: int, build: Any) -> None:
    """Serve ``/`` (HTML) and ``/report.json`` until interrupted.

    Args:
        host: Bind address.
        port: Bind port.
        build: Zero-argument callable returning a fresh :class:`Report`.
    """

    class Handler(BaseHTTPRequestHandler):
        """GET-only handler; every request rebuilds the report."""

        def do_GET(self) -> None:
            """Answer ``/`` and ``/report.json``; 404 otherwise."""
            if self.path in ("/", "/index.html"):
                body, kind = render_html(build()), "text/html; charset=utf-8"
            elif self.path == "/report.json":
                body, kind = report_json(build()), "application/json"
            else:
                self.send_error(404)
                return
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'",
            )
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            """Silence per-request logging."""

    ThreadingHTTPServer((host, port), Handler).serve_forever()

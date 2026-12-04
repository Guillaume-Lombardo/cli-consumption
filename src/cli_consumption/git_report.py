"""Correlate stored git commit counters with token usage per project and day.

The report joins two independent measurements on the project label and the local
day: content-free commit counters (ADR 0014) and the usage report. Ratios such as
tokens per commit are correlations. They do not attribute commits to agents and are
not a productivity measure. Token counters are local usage metadata, not billing
data, and costs are estimates at public list prices (ADR 0008).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, tzinfo
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Connection, Engine

from cli_consumption.storage import GitCommit, initialize_database
from cli_consumption.terminal_report import display_width, safe_label
from cli_consumption.timestamps import canonical_timestamp
from cli_consumption.usage_report import (
    BILLING_NOTICE,
    COST_QUANTUM,
    Breakdown,
    ReportView,
    UsageQuery,
    _read_snapshot,
    aggregate_usage_on,
    resolve_timezone,
)

GIT_REPORT_SCHEMA = "cli-consumption/git-activity-report"
GIT_REPORT_SCHEMA_VERSION = 1
CORRELATION_NOTICE = (
    "Correlation only: commits and token usage are matched by project label and "
    "day. They are not attributed to agents and are not a productivity measure."
)
NOT_AVAILABLE = "n/a"
_CENT = Decimal("0.01")


@dataclass(slots=True)
class GitMetrics:
    commits: int = 0
    additions: int = 0
    deletions: int = 0
    files_changed: int = 0
    conversations: int = 0
    tokens: int | None = None
    estimated_cost: Decimal | None = None

    @property
    def lines_changed(self) -> int:
        return self.additions + self.deletions

    @property
    def tokens_per_commit(self) -> float | None:
        if not self.commits or self.tokens is None:
            return None
        return round(self.tokens / self.commits, 2)

    @property
    def cost_per_commit(self) -> Decimal | None:
        if not self.commits or self.estimated_cost is None:
            return None
        return self.estimated_cost / self.commits

    @property
    def lines_per_conversation(self) -> float | None:
        if not self.conversations:
            return None
        return round(self.lines_changed / self.conversations, 2)

    def add_usage(
        self, conversations: int, tokens: int | None, cost: Decimal | None
    ) -> None:
        self.conversations += conversations
        if tokens is not None:
            self.tokens = (self.tokens or 0) + tokens
        if cost is not None:
            self.estimated_cost = (self.estimated_cost or Decimal(0)) + cost

    def add(self, other: GitMetrics) -> None:
        self.commits += other.commits
        self.additions += other.additions
        self.deletions += other.deletions
        self.files_changed += other.files_changed
        self.add_usage(other.conversations, other.tokens, other.estimated_cost)

    def to_dict(self) -> dict[str, Any]:
        return {
            "commits": self.commits,
            "additions": self.additions,
            "deletions": self.deletions,
            "lines_changed": self.lines_changed,
            "files_changed": self.files_changed,
            "conversations": self.conversations,
            "total_tokens": self.tokens,
            "estimated_cost": _cost_value(self.estimated_cost),
            "tokens_per_commit": self.tokens_per_commit,
            "estimated_cost_per_commit": _cost_value(self.cost_per_commit),
            "lines_per_conversation": self.lines_per_conversation,
        }


@dataclass(frozen=True, slots=True)
class GitActivityReport:
    query: UsageQuery
    rows: tuple[tuple[str, str, GitMetrics], ...]
    projects: tuple[tuple[str, GitMetrics], ...]
    totals: GitMetrics
    pricing_metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": GIT_REPORT_SCHEMA,
            "schema_version": GIT_REPORT_SCHEMA_VERSION,
            "timezone": (
                "UTC" if self.query.timezone.upper() == "UTC" else self.query.timezone
            ),
            "window": self.query.window.metadata(),
            "filters": {"projects": list(self.query.filters.projects)},
            "notice": CORRELATION_NOTICE,
            "billing_notice": BILLING_NOTICE,
            "pricing": self.pricing_metadata,
            "rows": [
                {"period": period, "project": project, **metrics.to_dict()}
                for period, project, metrics in self.rows
            ],
            "projects": [
                {"project": project, **metrics.to_dict()}
                for project, metrics in self.projects
            ],
            "totals": self.totals.to_dict(),
        }


def aggregate_git_activity(engine: Engine, query: UsageQuery) -> GitActivityReport:
    """Aggregate daily git counters and usage of projects that have commits."""
    initialize_database(engine)
    with _read_snapshot(engine) as connection:
        return _aggregate(connection, query)


def _aggregate(connection: Connection, query: UsageQuery) -> GitActivityReport:
    zone = resolve_timezone(query.timezone)
    cells: dict[tuple[str, str], GitMetrics] = {}
    for row in _commit_rows(connection, query):
        period = _day(row["committed_at"], zone)
        cell = cells.setdefault((period, str(row["project"])), GitMetrics())
        cell.commits += 1
        cell.additions += int(row["additions"])
        cell.deletions += int(row["deletions"])
        cell.files_changed += int(row["files_changed"])
    projects = {project for _, project in cells}
    usage = aggregate_usage_on(
        connection,
        replace(
            query,
            view=ReportView.DAILY,
            breakdown=Breakdown.PROJECT,
            share_safe=False,
        ),
    )
    for usage_row in usage.rows:
        if usage_row.period is None:
            continue  # undated usage cannot be matched to a commit day
        for item in usage_row.breakdown:
            if item.label not in projects:
                continue
            metrics = item.metrics
            cell = cells.setdefault((usage_row.period, item.label), GitMetrics())
            cell.add_usage(
                metrics.conversations,
                None if metrics.tokens is None else metrics.tokens.total,
                metrics.estimated_cost,
            )
    per_project: dict[str, GitMetrics] = {}
    totals = GitMetrics()
    for (_, project), metrics in cells.items():
        per_project.setdefault(project, GitMetrics()).add(metrics)
        totals.add(metrics)
    return GitActivityReport(
        query=query,
        rows=tuple(
            (period, project, cells[(period, project)])
            for period, project in sorted(cells)
        ),
        projects=tuple(sorted(per_project.items())),
        totals=totals,
        pricing_metadata=usage.pricing.metadata(),
    )


def _commit_rows(connection: Connection, query: UsageQuery) -> Any:
    table = GitCommit.__table__
    statement = select(
        table.c.project,
        table.c.committed_at,
        table.c.additions,
        table.c.deletions,
        table.c.files_changed,
    )
    window = query.window
    if window.since is not None:
        statement = statement.where(
            table.c.committed_at >= canonical_timestamp(window.since)
        )
    if window.until is not None:
        statement = statement.where(
            table.c.committed_at < canonical_timestamp(window.until)
        )
    if query.filters.projects:
        statement = statement.where(table.c.project.in_(query.filters.projects))
    result = connection.execution_options(stream_results=True, yield_per=1_000)
    return result.execute(statement).mappings()


def _day(value: str, zone: tzinfo) -> str:
    return datetime.fromisoformat(value).astimezone(zone).date().isoformat()


def _cost_value(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value.quantize(COST_QUANTUM, ROUND_HALF_EVEN))


def render_git_report(report: GitActivityReport) -> str:
    """Render the correlation report as a plain table with its notices."""
    pricing = report.pricing_metadata
    header = (
        "Day",
        "Project",
        "Commits",
        "+Lines",
        "-Lines",
        "Files",
        "Convs",
        "Tokens",
        f"Est. cost ({pricing['currency']})",
        "Tokens/commit",
        "Cost/commit",
        "Lines/conv",
    )
    table = [list(header)]
    for period, project, metrics in report.rows:
        table.append(_cells(period, safe_label(project), metrics))
    for project, metrics in report.projects:
        table.append(_cells("Total", safe_label(project), metrics))
    table.append(_cells("Total", "all projects", report.totals))
    widths = [
        max(display_width(row[index]) for row in table) for index in range(len(header))
    ]
    lines = [f"Git activity correlation ({report.to_dict()['timezone']})"]
    for row in table:
        lines.append(
            "  ".join(
                cell + " " * (widths[index] - display_width(cell))
                if index < 2
                else " " * (widths[index] - display_width(cell)) + cell
                for index, cell in enumerate(row)
            ).rstrip()
        )
    if not report.rows:
        lines.append("No git activity in this window.")
    lines.append(CORRELATION_NOTICE)
    lines.append(
        f"Est. cost: {pricing['currency']}, pricing {pricing['version']}. "
        "Estimated cost at public API list prices: an estimate, not an invoice."
    )
    lines.append(BILLING_NOTICE)
    return "\n".join(lines) + "\n"


def _cells(period: str, project: str, metrics: GitMetrics) -> list[str]:
    return [
        period,
        project,
        f"{metrics.commits:,}",
        f"{metrics.additions:,}",
        f"{metrics.deletions:,}",
        f"{metrics.files_changed:,}",
        f"{metrics.conversations:,}",
        NOT_AVAILABLE if metrics.tokens is None else f"{metrics.tokens:,}",
        _money(metrics.estimated_cost),
        (
            NOT_AVAILABLE
            if metrics.tokens_per_commit is None
            else f"{metrics.tokens_per_commit:,.1f}"
        ),
        _money(metrics.cost_per_commit),
        (
            NOT_AVAILABLE
            if metrics.lines_per_conversation is None
            else f"{metrics.lines_per_conversation:,.1f}"
        ),
    ]


def _money(value: Decimal | None) -> str:
    if value is None:
        return NOT_AVAILABLE
    if Decimal(0) < value < _CENT:
        return "<0.01"
    return f"{value.quantize(_CENT, ROUND_HALF_EVEN):,.2f}"

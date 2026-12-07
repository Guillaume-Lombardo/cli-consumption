# ADR 0019: Ownership of usage metric calculations

## Status

Accepted for [G1L-943](https://linear.app/g1lom/issue/G1L-943/reduire-la-duplication-des-calculs-dagregats-et-dinsights).

## Context

The terminal, persistent dashboard, exported HTML, and status line display
overlapping usage metrics. They work with different inputs and resource limits.
Three insights implementations meant that changes to call attribution and cache
coverage had to be applied and verified three times.

| Implementation | Consumers and reason for keeping it |
| --- | --- |
| `usage_report` | Terminal `report` and `quick`, local MCP, git reports, and the collector's file-token comparison need provider-neutral database aggregates without rendering. |
| `insights_sql` | Terminal `report insights` needs filtered, optionally share-safe indicators on both SQLite and PostgreSQL. SQL aggregation and streamed results keep memory bounded by the selection index and allow longer histories than a dashboard export. |
| `insights_report.compute_insights` | The Python calculation over a materialized dashboard dataset served fixture generation, SQL comparison tests, and an old benchmark baseline. SQL can generate current fixture expectations directly. |
| `packages/analytics` | The persistent and standalone dashboards filter and recalculate over an embedded dataset in the browser. The standalone file must do this without a server or network access. |
| `statusline` | The Claude Code launcher needs local SQLite totals and usage from the uncollected transcript tail within 100 ms. Its indexed replica lookup and grouped pricing keep the read path small and avoid SQLAlchemy and Pydantic. |

## Decision

- **Usage aggregates.** `usage_report` defines database usage totals, period and
  breakdown attribution, and measurement coverage. Browser analytics use the same
  definitions and verify common cases against generated report fixtures.
- **Insights.** `insights_sql` defines the current shared indicators.
  `insights_report` owns the report contract, routing simulation, and rendering.
  Generate terminal/dashboard parity expectations from the SQL-backed report.
  Test compatibility with older embedded datasets in the browser.
- **Pricing.** `pricing` and its bundled price table define model resolution,
  eligibility, tiers, and per-counter estimation ([ADR 0008](0008-estimated-cost.md)).
  Dashboards use prices computed at export time for usage totals and use embedded
  rates for interactive routing estimates. The status line uses the shared Python
  pricing functions and groups compatible SQLite rows before applying linear rates.
  The SQLite grouping expressions preserve the per-call tier, validity, and
  nonzero-counter distinctions needed to group those rows.
- **Replicated calls.** [ADR 0010](0010-replicated-model-call-deduplication.md)
  defines ownership. The reporting window query and the status line's indexed
  SQLite lookup share its tie-break columns. The status line compares the
  timestamp and conversation prefix when reconciling its uncollected tail.
  Dashboard datasets already carry deduplicated calls and counters.

Define each new metric once in the layer that owns its inputs. Expose that result
to other consumers where their selection and resource constraints allow it. For
each independent runtime that must recalculate, document the reason and verify
the shared behavior against the owning implementation with representative parity
cases covering time bounds, filters, measured zero, and unavailable values.

## Consequences

The database report and offline runtime keep their respective execution models.
The parity fixtures exercise the production SQL report directly. The compatibility
tests for older HTML datasets use the browser implementation that reads them.
[G1L-946](https://linear.app/g1lom/issue/G1L-946/deriver-les-metriques-du-dashboard-hors-ligne-dun-contrat-partage)
tracks deriving common browser and database rules from a shared definition.

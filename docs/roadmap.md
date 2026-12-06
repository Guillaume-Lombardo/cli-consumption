# Roadmap

This document records durable product direction. The
[CLI Consumption Linear project](https://linear.app/g1lom/project/cli-consumption-b84515055d16)
is the source of truth for actionable tasks, priorities, ownership, blockers, and
current progress. Every new task must be created there, moved to `In Progress` when
work starts, kept current throughout implementation, and moved to `Done` only after
its acceptance criteria and validation are complete.

## Current foundation

- Metadata-only adapters for all providers listed in
  [Provider support](provider-support.md), including local stores and offline copies of
  self-hosted Plandex data
- Offline multi-machine deduplication
- Signed, compressed offline snapshot files with authenticated ingestion
- SQLite and PostgreSQL storage
- Metadata-only central collection API
- Opt-in CSV exports, a self-contained dashboard, and a share-safe dashboard profile
- Context-pressure, work-item reliability, configuration-cohort, and delegation views
- Strict, versioned snapshot schema with bounded API ingestion and capability negotiation
- Versioned SQLite/PostgreSQL migrations, safe legacy adoption, and retention previews
- Central provider registry with privacy-minimized compatibility diagnostics
- Deterministic, streamed, time-bounded exports with spreadsheet-safe CSV cells
- Exact legacy-schema adoption, bounded provider inputs, authoritative subagent-scope
  replacement, and HTTPS-by-default synchronization
- Deterministic JSON results for collection, export, and retention automation
- Canonical fixed-width UTC timestamp storage with bounded legacy migration and
  indexable reporting and retention predicates
- Authenticated persistent Next.js dashboard backed only by bounded FastAPI reporting,
  with exact-selection offline downloads and a self-contained React/Tailwind export
- Estimated costs at public API list prices in terminal and JSON reports, dashboards
  (including share-safe views), and exports. Estimates use a bundled, versioned price
  table and are limited to additive token semantics
  ([ADR 0008](decisions/0008-estimated-cost.md))
- Terminal usage reports and quota windows, a Claude Code status line, and a
  read-only MCP server for local usage aggregates
- Opt-in OTLP metrics, Anthropic Claude Code Analytics imports, and aggregate git
  activity, with optional identity where supported
  ([ADR 0009](decisions/0009-optional-identity-and-integrations.md))

## Next provider increments

1. Stabilize and periodically qualify existing adapters before adding another
   provider.
2. Extend existing adapters only where local metadata has reliable, testable
   semantics.
3. Deepen provider-format diagnostics without exposing provider contents or paths.
4. Expand cross-provider comparisons without treating unavailable dimensions as zero.

## Further product direction

- Extend vendor usage imports to GitHub Copilot and Cursor where the admin APIs
  support the privacy boundary in [ADR 0009](decisions/0009-optional-identity-and-integrations.md).

## Later operational work

- High-availability reporting sessions and managed-secret deployment integrations

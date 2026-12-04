# ADR 0017: Usage budgets in collector reports

## Status

Proposed for [G1L-902](https://linear.app/g1lom/issue/G1L-902/etudier-les-budgets-dans-lapi-le-dashboard-et-les-fenetres-de-quota),
following the local budget check from G1L-667.

## Current behavior

- `budget check` reads a bounded, strict version-1 JSON file, defaulting to
  `budgets.json` in the working directory. Rules combine provider, project and
  model selectors. Day, ISO week and month use the configured IANA timezone.
  One read snapshot covers all rules. Call time sets period membership, and
  reporting-time replica ownership applies before selection. No matching
  observations, potentially relevant untimed or non-additive usage, missing
  counters and unpriceable calls yield unavailable for the applicable metric.
  Thresholds are inclusive. The local share-safe check publishes only the
  highest status and fixed report metadata.
  (`src/cli_consumption/cli.py:1839`, `src/cli_consumption/budget.py:103`,
  `:177`, `:202`, `:284`, `:298`.)
- The collector's dashboard and offline export routes use `read` and
  `read` + `export` respectively. The persistent dashboard calls through a
  server-side BFF. This is a single-tenant database-wide read scope. Report
  filters select data within that scope and carry no authority. The dashboard
  and export already distinguish detailed and share-safe profiles. Neither
  route evaluates budget rules.
  (`src/cli_consumption/api.py:484`, `:660`, `:781`,
  `src/cli_consumption/reporting_api.py:418`, `:648`, `:719`,
  `apps/web/src/server/reporting.ts:70` and [ADR 0004](0004-persistent-dashboard-contracts.md).)
- `report blocks` reads active Codex observations per provider, source-machine
  label and slot. It can separately estimate a local token rate and whether a
  trajectory observed within one rollout would reach 100% before reset.
  Claude Code observations are locally recorded by an opt-in statusline hook,
  have no machine/account/conversation attribution, and expire after 90 days.
  Activity-only blocks give a local token rate without a quota measurement.
  (`src/cli_consumption/block_report.py:84`, `:138`, `:193`,
  `src/cli_consumption/statusline_quota.py:29`,
  `src/cli_consumption/statusline.py:1178` and [the privacy policy](../privacy.md).)

## Provider feasibility

[G1L-905 / PR #132](https://github.com/Guillaume-Lombardo/cli-consumption/pull/132)
declares five independent capabilities in `AdapterSpec.usage_signals`. The
dashboard projects them into `meta.usageSignalCapabilities` for selected
providers. These declarations describe cache reads, compaction, interruption,
work-item outcomes and delegation. Budget eligibility needs the registry's
separate token semantics and quota needs separate source qualification.
(`src/cli_consumption/adapters/registry.py:71`, `:143`,
`src/cli_consumption/dashboard.py:575`, `:911`.)

| Provider/source | Calendar tokens and estimated USD | Quota thresholds |
| --- | --- | --- |
| Codex | Timed additive calls. USD requires usable counters and a priced model. | Default primary/secondary samples can reach the collector via existing schema-6+ snapshots. Older or richer legacy copies and sampled collection can leave gaps. |
| Claude Code (`claude`) | Timed additive calls with replica handling. USD requires pricing and usable counters. | The opt-in local database can evaluate observed 5-hour and 7-day windows. Existing transfers omit these observations. A collector can evaluate only the same opted-in SQLite database that the hook writes. PostgreSQL and import-only stores report unavailable. |
| Other registered providers | Timed additive calls qualify on the same rules. Conversation aggregates, context snapshots and unavailable counters provide no calendar measurement. | Unavailable. A local activity block provides no allowance evidence. |

The Codex adapter reads bounded, complete default windows even from a
token-count event without new token usage. The snapshots carry sample fields
and the conversation link but discard plan, account and credit data. Claude
Code's gateway spend-limit slot has no known window duration. Exclude it from
the first quota implementation. ([ADR 0013](0013-rate-limit-samples.md),
[provider support](../provider-support.md) and
`src/cli_consumption/adapters/codex.py:806`.)

## Options

| Option | Trade-off |
| --- | --- |
| Keep the local check and hook | Keeps rules and alerts on the operator's machine. Readers of a remote collector have no budget widget. |
| Collector-owned rules and a separate read-only summary | Preserves one evaluator and stable rules. Enables a small persistent widget with explicit publication and the reporting authorization model. |
| Editable rules or client-side evaluation from a dashboard selection | Requires a write authorization model or ships rule inputs into the browser. Slicing by UI filters or date range can change the meaning of an alert and allow probing of restricted inputs. |

## Recommendation

Use an explicit optional `serve --budgets-config PATH` on the collector host.
Load and validate a private operator-managed file at startup. Absence disables
the feature. A configured invalid file yields a fixed startup error. Reuse
the local version-1 calendar rule format and evaluator without altering local
CLI behavior. The collector file represents intentional publication to
authorized readers. Keep any local-only rules in the local CLI configuration.
Apply changes on restart and keep rule selectors, thresholds and file paths
within the process.

Add a bounded versioned read-only summary under the reporting API. Require a
configured credential with `read`, including for local deployments of this
feature, because `require_scopes` currently admits requests when no credential
is configured. Evaluate the operator's published rules entirely inside the
authorized dataset. If row authorization is introduced, omit any rule whose
full input scope cannot be authorized before evaluation. Evaluating a partial
scope changes the question and can disclose hidden usage through its status.

For the first detailed response, allow only a schema/version, a fixed usage
notice and one aggregate status per rule family (calendar or observed quota).
Represent disabled/absent families without configuration detail. Within each
enabled family use `exceeded > warning > unavailable > ok` over the authorized
rules. An incomplete rule has value `null` internally, displays as `n/d` and
never produces a threshold alert. An alert from an independently complete rule
remains valid. Calendar results describe recorded usage. Estimated USD is
computed from versioned public API list prices and can represent API-equivalent
value for subscription usage. Show a fixed notice that the data cannot establish
a bill, payment, balance or plan limit. See [ADR 0008](0008-estimated-cost.md).

Place the summary in a persistent widget through the BFF. Label it as the
collector's current budget state, independent of dashboard date and filter
controls. Discard any result from a previous session on sign-out. The widget
must work with disabled and unavailable states. Omit the summary from the
share-safe API and from standalone HTML (both profiles), CSV and MCP in the
first version. The persistent widget needs no autonomous export data.

Add a separately versioned quota rule family after the calendar API has
settled. Measure an explicitly configured stream. For Codex this is a single
source label, slot and exact duration. For Claude Code this is a single window
in the current local statusline database. Use the latest observation at or
before evaluation time, require an active window and an operator-set maximum
sample age bounded by the window duration, then apply inclusive percentage
thresholds. A newer visible normalized observation that is expired, stale,
incompatible or conflicting makes the rule unavailable without falling back to
an earlier sample. Malformed samples can be discarded before normalization
(`src/cli_consumption/adapters/codex.py:962`). The collector may still evaluate
an earlier fresh normalized observation when the discarded record leaves no
trace. The status describes the latest eligible observation the collector can
see. A rolling percentage is a point observation and may include activity
outside the collector's dataset. Keep windows independent.
Exclude project/model filters, projections, estimated costs, spend balances,
sums or averages of percentages, and inferred account identity. A Claude Code
quota rule in the private collector file explicitly authorizes publication of
a derived status from the same opted-in local SQLite database. Merely recording
observations grants no publishing permission. Update the privacy policy when
adding that surface. Leave Claude Code remote transfer for a separate opt-in
design.

## Privacy and share-safe review

| Surface | Proposed boundary |
| --- | --- |
| Input and memory | Bounded config selectors, timezone and thresholds for rule evaluation. Existing timed call counters and model for pricing. Quota uses canonical provider, local source label where available, slot, duration, percentage and observed/reset time for freshness and threshold checks. Ignore additional provider attributes and content. |
| SQL and transfers | Read only. Calendar rules and results need no persistence. Quota rules reuse the existing Codex snapshot and local Claude Code store. No new fields or retention policy. |
| API and BFF | Authorize before evaluating. Use private/no-store responses and fixed errors. Keep labels, rule IDs/counts, selectors, thresholds, values, exact observation/reset times, configuration paths and credentials out of responses and client state. |
| Share-safe API, HTML, CSV and MCP | Omit budget data at serialization. The alert bit alone can disclose a private threshold event. Hiding a rendered widget would leave embedded data available. |
| Logs, errors and fixtures | Use fixed codes without SQL values, input, paths or Bearer headers. Verify success, malformed configuration and failure paths with synthetic canaries, including HTML bytes and browser state. |

A private detailed status can still reveal that observed activity crossed an
operator policy threshold, including activity external to the collector for a
quota observation. Publication is a collector operator decision. A machine label
identifies an observed source only.

## Implementation backlog

1. **[Collector calendar budget summary (G1L-916)](https://linear.app/g1lom/issue/G1L-916/exposer-un-etat-agrege-des-budgets-calendaires-du-collecteur).** Accept an explicit bounded config
   path and keep the feature off by default. Require authenticated `read`,
   reject ingest/metrics/layout-only tokens, and preserve the existing export
   scope. Verify one coherent read on SQLite/PostgreSQL, local CLI parity
   across DST/calendar boundaries, replica ownership, incomplete data, and
   fixed budget/config errors. Test auth and canary absence in detailed and
   share-safe responses, logs and exports.
2. **[Persistent budget widget (G1L-918)](https://linear.app/g1lom/issue/G1L-918/afficher-le-resume-autorise-des-budgets-dans-le-dashboard-persistant).** Consume only the authorized summary through
   the BFF. Cover loading, disabled, unavailable, threshold and expired-session
   states. Show the recorded-usage and estimated-cost caveat. Verify with a
   browser test that selection changes cannot repurpose the budget scope and
   that no budget data enters share-safe state, standalone HTML or CSV.
3. **[Threshold rules for observed quota windows (G1L-919)](https://linear.app/g1lom/issue/G1L-919/evaluer-des-seuils-sur-les-fenetres-de-quota-observees).** Reuse existing Codex samples
   and opted-in local Claude Code 5-hour/7-day observations. Cover both
   databases, independent machine/window observations, duplicate, stale,
   expired, missing and conflicting samples, and no alert on partial normalized
   input. Test a malformed newer record that was dropped before ingestion and
   document the prior normalized sample's eligibility. For Claude Code, test
   explicit publication from the recording SQLite database and unavailable
   status on PostgreSQL or import-only stores. Update the privacy policy and
   test exact quota data absent from API output, logs and exports. Keep the
   existing snapshot contract.

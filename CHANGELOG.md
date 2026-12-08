# Changelog

Notable user-visible changes to CLI Consumption are documented in this file. The
format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and releases
use [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Draw calendar tooltips above the neighbouring days instead of under them.

## [0.6.4] - 2026-12-08

### Added

- Publish a dark-theme capture of the synthetic demo dashboard next to the
  light one.

### Changed

- Give both dashboard themes a cobalt primary, a jade secondary and a vermilion
  accent on cool neutrals, replacing the amber-on-cream palette.
- Shade calendar days on a sequential colour scale that fills each cell instead
  of partly filled squares.
- Spell out each calendar day's level in its label and tooltip, and draw focus
  rings in the text colour.
- Show budget warning and exceeded statuses in the error colour.

## [0.6.3] - 2026-12-07

### Added

- Import and read daily Anthropic Claude Code Analytics vendor data in the
  collector, with optional per-user statistics and separate retention.

### Changed

- Start the CLI faster by loading database and provider dependencies only when
  a command needs them.

### Fixed

- Show unavailable cache read rates as `n/a` and label partial rates with
  their share of reported input tokens in terminal and dashboard reports.
- Calculate dashboard turn rates over timed closed turns and show partial
  timing coverage when closed turns lack timings.
- Attribute model calls, tokens, and estimated costs to the call's period when a
  turn spans a reporting boundary, including in dashboards and usage insights.
- Report the collector as unready if either vendor analytics table is missing.
- Refresh the public dashboard demo with 12 weeks of synthetic activity and
  models from the bundled price catalog.

## [0.6.2] - 2026-12-05

### Fixed

- Align horizontal bars to a common left edge within each live and offline
  dashboard ranking, including bars at the minimum visible width.

## [0.6.1] - 2026-12-05

### Added

- Collect Antigravity ACP model calls, token counters, turn timings, and tool
  outcomes from local conversation databases.

## [0.6.0] - 2026-12-05

### Added

- Simulate routing a share of model calls in detailed dashboards and offline
  HTML. Show pricing coverage and compare the current and simulated estimates.
- Show active quota windows and heuristic five-hour activity blocks in the live
  and offline dashboards. Share-safe exports omit the quota snapshot.
- Show the collector's current calendar budget and observed quota statuses on the
  persistent dashboard, independently of the selected date range or filters.

- Report terminal OpenCode 2.x tool outcomes in detailed CLI insights and through
  the authorized reporting API. The failure rate uses calls with a known
  terminal outcome and includes coverage by SQLite projection format.
- Show the technical tool failure rate and source coverage in the detailed
  persistent dashboard.
- Add a local `retry-links` command for qualified Copilot CLI permission-recovery
  episodes, with aggregate counts and coverage.

- Collect OpenHands Agent Canvas conversations from the local agent server
  store (`~/.openhands/agent-canvas/conversations/` or `OH_CONVERSATIONS_PATH`).
  Usage copied into a fork counts once in reports, even after the source is
  deleted or collected in another batch. Fork usage without a per-call response
  ID, and all usage in ACP forks, is excluded.
- Publish an authenticated calendar budget status from an explicit
  `serve --budgets-config` file. The collector reports one aggregate status
  for recorded tokens and estimated USD and omits it from share-safe reports
  and exports.
- Publish an authenticated aggregate quota status for explicitly configured
  Codex source windows and opted-in local Claude Code statusline windows.

- Declare which usage insight signals each adapter can report. The dashboard and
  `report insights` can show zero measured events for a supported signal even
  when it has never appeared in storage. Unsupported signals remain unavailable.

- Receive authenticated OTLP/HTTP metrics from Claude Code, Codex, and Gemini CLI
  with the optional `otlp` extra. The collector stores bounded counters separately
  from conversations and reports an all-time token total that prefers collected
  files for matching sessions. OTLP activity counters stay separate from git
  history counters. Identity storage defaults to off. The receiver limits new
  rows per rolling minute and rejects stale intervals.

- Accept several OTLP metrics tokens, each with a non-secret label set by
  `--metrics-client LABEL=ENV_VAR` or `CLI_CONSUMPTION_METRICS_CLIENTS`. Each
  token has its own rolling write budget, so one client that reaches it gets 429
  without blocking the others. The global storage caps still apply to all
  clients. A token can be revoked by removing its label.
  `CLI_CONSUMPTION_METRICS_TOKEN` keeps working as the `default` client. Database
  revision `0016` adds the client label to the budget table.

- Collect content-free git commit counters (commits, added and deleted lines, files
  changed) from repositories selected with `--git-repo` or `--git-activity` on
  `collect`, `snapshot create`, and `sync`, and correlate them with token usage and
  estimated cost per project and day in `report git`. Commit identifiers, messages,
  file names, branches, and remote URLs are never stored; commits are filtered to the
  local `user.email` by default, deduplicated across clones by a truncated
  fingerprint, and authors are stored only with `--git-identity hmac|raw`. Snapshot
  schema 7 and database revision `0013` carry the counters; upgrade collectors first.

- `report insights` and a dashboard **Usage insights** widget derive cache read rates
  (by model and project, low-cache sessions), compactions per 100 turns with a weekly
  trend, high context pressure, aborted turns, failed work items, repeated tool runs,
  and subagent token share from stored metadata, with documented definitions. A
  provider that never records a signal shows `n/a`, never zero. `--route-from`,
  `--route-to`, and `--route-share` add a routing what-if at public list prices. The
  indicators are correlations, not a measure of quality, productivity, or billing.

- `statusline` prints one Claude Code status line in well under 100 ms: session and
  daily Claude Code tokens, cache rate, estimated cost, and the quota windows that
  Claude Code passes on stdin. It reads the database read-only plus a bounded tail of
  the current session transcript and never echoes text from stdin. Add
  `--record-quotas` to save local five-hour, seven-day, and gateway spend observations
  for `report blocks`. These expire after 90 days and stay out of snapshot and sync.

- Serve bounded usage and public list-price cost estimates over MCP stdio with
  `cli-consumption[mcp]`. The server opens an existing SQLite database read-only
  and supports `--share-safe` label pseudonyms.

- Check daily, weekly, or monthly token and estimated USD budgets with
  `budget check`. Local JSON rules can target providers, projects, and models.
  Stable exit codes support automation, and share-safe output shows the overall
  status without per-rule details.

- Record Codex quota window observations without account identifiers, and show active
  quota windows alongside clearly marked five-hour activity blocks in `report blocks`.
  Snapshot schema 6 transfers the new observations.

- Reuse unchanged eligible provider-file parses during local SQLite collection.
  `collect --full` forces a fresh parse.
- `report daily|weekly|monthly|session` prints token usage tables from the database
  without collecting. It supports `--since`, `--until`, `--timezone`, repeated
  `--provider`, `--project`, `--machine`, and `--model` filters, `--by
  model|provider|project|machine` breakdowns, `--share-safe` pseudonyms, and a
  versioned deterministic `--json` contract. Unavailable token counters display as
  `n/a`, and conversation-aggregate or context-snapshot counters are flagged.
- `quick` collects every detected provider into the default database, then prints the
  daily report, for a one-command first run.
- `report` and `report --json` show an estimated cost at public API list prices per
  row and total, with the pricing currency and version. Calls are priced from a
  versioned price table bundled with the package (uncached input, cache reads,
  five-minute and one-hour cache writes, output, reasoning, and long-context tiers);
  unknown models and non-additive token semantics display as `n/a`. Every output
  states that the value is an estimate, not an invoice. `--pricing PATH` merges a
  strictly validated local override file.
- The offline and online dashboards, the reporting API, and CSV exports show the same
  estimated cost: a headline metric, a daily calendar metric, breakdowns by provider,
  project, and model, and a per-conversation column, each labelled as an estimate at
  public API list prices with its pricing version. The dashboard dataset adds optional
  `meta.pricing`, per-call `estimatedCost`, and per-conversation `estimatedCost`,
  `pricedCalls`, and `unpricedCalls` fields within contract version 1;
  `model_calls.csv` adds `estimated_cost` and the pricing currency and versions.
  `export --pricing PATH` applies a local override. Unpriced values show as `n/a`,
  never zero, and partial sums are flagged.

### Changed

- Redesign both dashboards (persistent and offline) around one headline band: total
  tokens for the selected period beside a daily trend with its peak labelled, then
  estimated cost, closed turns, active days and conversations with a neutral change
  against the previous period of equal length, then a dense readout of secondary
  measurements. The period and its comparison window are always named. Sections are
  numbered, panel notes are shortened, charts gain exact-value tables, and the light
  and dark palettes are revalidated for contrast and colour-vision deficiency. The
  bundled font is now Martian Mono (SIL OFL 1.1, four subsets), which roughly halves
  the offline stylesheet; dashboards still make no network requests. Both follow the
  system light or dark preference until a theme is chosen, including the sign-in
  page. Both dashboards apply one comparison rule: a change is shown only against
  a previous period that has conversations and, in a bounded offline export, lies
  inside the exported window; a cost change also needs both periods fully priced.
  Long periods are drawn per UTC week or month, and the token series shares the
  headline trend's axis. Each chart takes the form that fits its data: the token
  mix is a ring with its total at the centre, turn outcomes a completion gauge,
  context pressure one 0–100% track with its median and p95, the overall token
  series and the weekly compaction trend dotted lines with their values written,
  and the activity calendar fills each level to its own height. A period with a
  single bound reads "from 3 Aug 2026" or "until 16 Aug 2026" rather than "All
  history"; offline, an open end stops at the export's end and shows no comparison,
  and a period that misses the export entirely keeps the dates entered and reads
  "outside the export" with the export's dates, never an invented day. The token
  mix adds a hatched "Unattributed" sector when a provider reports tokens it does
  not split, so the ring's total equals the headline total.
  Long row labels wrap instead of widening tables. The context pressure gauge keeps
  its track and p95 tick in forced colours, marks a value above 100% at the end of
  its track, and keeps its labels inside the track at any width; both gauges are
  drawn as inline SVG with their numbers in HTML. A token share is never written as
  0% or 100% while another counter is non-zero. Token counts outside the detail
  tables read compactly in three significant digits ("4.56M", "124k"), with the
  exact count in their title and accessible text. Activity and Cohorts span the full width by default, and
  narrow screens get conversation cards and sideways-scrolling tables. After a
  failed reload, the persistent dashboard no longer shows, explores or exports a
  selection that the filters no longer describe. `npm run check:contrast` measures
  every painted colour pair in both themes against WCAG AA and runs in
  `npm run verify` (G1L-911).

- `report insights` computes its indicators with SQL aggregates on SQLite and
  PostgreSQL instead of loading the dashboard dataset, so a year of history no longer
  hits the 250,000-record or 128 MiB selected-value limit and needs no `--since`.
  Values are unchanged, including `n/a` coverage, replica exclusion, share-safe
  aliases, and the routing what-if. Memory follows selected conversations and model
  and project names rather than records (about 100 MiB and 2 s for 310,000 records);
  only the 128 MiB index limit remains (G1L-908).
- Mistral Vibe collection honors `MISTRAL_VIBE_SESSION_ROOT`, links subagent
  conversations to their parents, and diagnoses unsupported Unified log layouts.
- Grok Build, Kimi, Mistral Vibe, and OpenHands switch to bounded batches when a
  store exceeds an aggregate limit or holds an oversized file, like the other
  session-file providers. Their duplicate copies are now selected with the storage
  rank, so a whole collection, batches, `sync`, and signed snapshots keep the same
  copy. Kimi Code relationships now follow their child conversation copy, and Kimi
  normalization version 2 refreshes stored copies whose project differs. Malformed
  records of losing duplicate copies are counted.

### Fixed

- Keep the dashboard's last budget statuses during a busy collector refresh, and
  clear them across dashboard tabs when one detects session loss (G1L-924).
- Reuse authenticated collector budget and quota statuses for 30 seconds, bound
  Codex quota history reads to the configured windows, and warn when the budget
  endpoint has no read credential (G1L-921).
- Dashboard exports handle replicated token totals above BIGINT on SQLite and
  PostgreSQL while preserving exact subtraction below the limit (G1L-912).
- `report insights` names the selection limit it exceeds (250,000 records, an
  estimated 128 MiB of selected values, or the 128 MiB identifier and label index) and
  suggests `--since` / `--until`, instead of blaming share-safe labels when share-safe
  mode is off. Other `report --share-safe` views name the alias index limit. With
  `--json`, `report_limit_exceeded` now also carries `limit` and `hint` (G1L-907).
- Git activity collection now parses the bounded prefix when a single pipe read exceeds
  the byte limit, instead of discarding it and reporting zero commits (G1L-906).
- Kimi Code sessions imported from kimi-cli, Claude Code, or Codex now count the
  usage, turns, and tools produced after the import. The imported history is still
  excluded, so the original session is never counted twice. Kimi normalization
  version 3 refreshes stored copies. Forks of imported sessions remain excluded.
- Kimi Code forks now count only the usage, turns, and tools recorded after their
  last `forked` marker, so history copied from the source session, or from an
  earlier fork, is no longer counted twice. Forks of imported sessions are counted
  the same way instead of being skipped. Kimi normalization version 4 refreshes
  stored copies (G1L-900).

- Exclude copied Kilo Code fork history from usage and turn counts while keeping
  the original session ID and any new activity in the fork.

- Ignore Grok Build interjection chunks when reconstructing user turns.

- Count visible Goose prompts consisting only of a document as user turns.

- Pair Cursor CLI chat metadata discovered under `XDG_CONFIG_HOME` with transcripts
  from the independent data directory, even when the chat store has a nested
  directory named `projects`.

- Discover Pi journals in Pi's workspace directories so Codex rollouts and
  unrelated session directories no longer generate Pi malformed-record warnings.

- Copilot CLI collection restores linked journal archives under one session ID
  and excludes replayed activity from usage totals.
- Count OpenCode title and generate usage recorded in SQLite events. Discover
  channel databases and honor `OPENCODE_DB` during local discovery.

- Discover relocated provider stores from documented directory environment
  variables. Report unavailable overrides without exposing paths or interrupting
  discovery of other providers.

- Align all-history terminal, dashboard, and model-call CSV totals, including tokens
  already recorded in open turns and calls with no timestamp.

- Skip non-regular provider files, including FIFOs and direct symlinks, so regular
  files can still be collected.

- `sync` and `snapshot create` read large provider stores in bounded, restart-safe
  batches like `collect`, instead of failing with `provider_limit_exceeded`. `sync`
  keeps each request within the collector's advertised size; `snapshot create` writes
  numbered signed files when one file cannot hold everything, and `snapshot ingest`
  accepts them and refuses incomplete, mixed, or renamed sets. Batched transfers never replace the collector's Codex subagent graph.
  Snapshot schema 5 adds the `partial` flag; upgrade collectors before clients.
- Batched collection skips and counts only a file over a per-file size limit instead
  of failing the whole provider; `--strict` still refuses it.
- `providers --json` (schema 3) inspects large stores in batches, so they are no longer
  reported as `degraded`. A new `oversized` status and an `issues` list distinguish
  skipped oversized files from malformed records and inspection failures.

- Recollect available transcripts to refresh stored usage when an adapter's
  normalization changes. This applies the Qwen reasoning and Claude replicated-call
  fixes to existing databases while keeping history for expired transcripts.
  Upgrade central collectors before schema-4 clients.

- Claude Code responses copied into resumed or forked sessions are counted once in
  reports, dashboards, and CSV exports, whatever the collection order or machine.
  Snapshot schema 3 and database revision `0009` add an internal per-call digest of
  the response identifiers; existing rows are counted as before until an unchanged
  session is collected again. Upgrade the collector before clients.
- Codex usage copied by a forked session, or re-emitted after a rate-limit update or a
  compaction, is counted once in reports, dashboards, and CSV exports. Compaction
  context estimates are no longer counted as tokens. The Codex normalization version
  becomes 2, so the next collection renormalizes stored Codex sessions whose rollout
  is still available with at least as many events; other rows are counted as before.
  No schema change is needed.
- Codex collection reads Zstandard-compressed session rollouts in both active and
  archived stores, with bounded decompression and deduplication across formats.
- Copies with the same event count can refresh stored usage when they contain newer
  activity or more complete counters, including settled OpenCode compactions.
- Qwen Code counts reasoning tokens once when completion usage already includes them.
- Claude Code subagent relationships survive transcript cleanup and are recorded as
  soon as their child conversations are collected, including in batches.
- Collection accepts transcripts with out-of-order turn timestamps and leaves
  inconsistent turn ends and durations unknown.
- Codex collection now also reads `archived_sessions/` in each Codex home, flat or
  nested, under the same limits and in batched collection. Archived conversations
  were previously missed after Codex moved them out of `sessions/`; they keep their
  conversation IDs and subagent relationships, and a copy present in both locations
  converges to the most complete one.

## [0.5.0] - 2026-12-03

### Added

- The `kimi` provider now collects Kimi Code 2.x model calls, tokens, turns, tools,
  compactions, and subagents from the local Wire 1.5 store alongside legacy sessions.
  Sessions imported from other CLIs are skipped.
- OpenCode 2.x stores (`session_v2`, `session_message`, `session_part`) are collected;
  on upgraded databases the 2.x copy of a session replaces its frozen 1.x copy, forked
  history is not counted twice, and compaction usage is counted once.
- Mistral Vibe 3.x unified sessions (`logs/session/unified/`) are collected alongside
  2.x sessions. Resumed imports contribute their post-migration usage, and the saved
  projection supplies totals when the listing cache is missing or behind. Sessions
  imported from other tools are skipped.
- Pi `usage` entries (cache keep-alive and extension-reported requests) count as model
  calls.

### Fixed

- Gemini CLI `$patch` history records are applied, so removed messages are no longer
  counted.
- Cline sessions imported from other CLIs and display-only error banners are no
  longer counted.
- Crush subagent reports and hidden continuations no longer open user turns.
- Copilot replayed `checkpoint` records are ignored; Cursor subagent stores no longer
  appear as separate conversations.
- Grok turns closed as interrupted on session reopen are marked aborted without an
  inflated duration.
- Claude Code collection now includes subagent transcripts under
  `<session>/subagents/` and legacy `agent-*.jsonl` files as separate conversations
  linked to their parent session. Their tokens were previously ignored, and a legacy
  agent file could replace its parent session during duplicate selection. Sidechain
  replays of parent responses are not counted twice.
- Claude Code collection now counts reasoning tokens from
  `output_tokens_details.thinking_tokens` as a bounded subset of output, records each
  advisor sub-inference from `usage.iterations` as its own model call under the
  advisor model, and keeps the provider-reported one-hour cache-write share. Advisor
  tokens were previously ignored. Already stored conversations are recounted only when
  a more complete copy of their transcript is collected.
- Claude Code and Codex collection now reads each provider file once instead of twice,
  so the aggregate 512 MiB read limit applies to the actual store size and the
  selected copy is no longer parsed a second time. Only the normalized records of the
  most complete copy of each conversation are retained between files.

### Changed

- All 21 provider qualifications were rechecked against current upstream releases
  on 2026-12-03 (see the qualification ledger).

- `collect` now switches automatically to bounded, restart-safe batches when an
  incremental-capable provider exceeds the aggregate candidate, provider-read, or
  normalized-record limit, instead of failing with `provider_limit_exceeded`. Pass
  `--no-incremental` to keep the previous all-or-nothing failure. Only the
  overflowing provider is batched; JSON output reports `"incremental": true`,
  `"incremental_trigger": "automatic"`, and a per-provider `"batched"` flag.
  `--incremental` still forces batches and now reports
  `"incremental_trigger": "requested"`.
- Bounded incremental collection now covers Claude Code, Amp, Continue CLI, Gemini
  CLI, Pi, and Qwen Code in addition to Codex. Claude Code batches keep every
  transcript that shares a session identity, across sources and project
  directories, in one batch, so batched results equal one collection, including
  replayed parent responses, and subagent relationships converge instead of being
  skipped. Per-file, per-line, symlink, and single-conversation limits are
  unchanged, and one command is still capped at 10,000 batches.
- Snapshot schema 2 and database revision `0008` add an optional per-model-call
  `cache_write_1h_input_tokens` counter: the one-hour share of cache-write input, null
  when a provider reports no duration breakdown. Collectors accept schemas 1 and 2;
  clients send schema 2, so upgrade the collector before its clients. The counter is
  stored for cost estimation and is not yet included in dashboards or CSV exports.

### Security

- Update the bundled dashboard to Next.js 16.5.0 and patch vulnerable web
  development dependencies.
- Patch msgpack, certifi, filelock, and virtualenv in the Python lockfile.
- Update the persistent dashboard to Next.js 16.3.8 and refresh vulnerable web
  dependencies; use Parcel watcher 2.6.0 to remove the unpatched braces dependency
  from the Tailwind build toolchain. Rebuild the bundled dashboard runtime.
- Refresh vulnerable urllib3 and virtualenv development dependencies in the Python
  lockfile.

## [0.4.5] - 2026-09-11

### Added

- `serve --front` now launches the FastAPI service and a bundled production Next.js
  dashboard from the Python distribution, without requiring a repository checkout or
  npm installation at runtime.

## [0.4.4] - 2026-09-08

### Fixed

- Mistral Vibe now counts each persisted assistant message as a model call while
  retaining cumulative session tokens as one unsplit aggregate.

## [0.4.3] - 2026-09-05

### Added

- Added opt-in `collect --incremental` automatic bounded batching for large Codex
  stores, with restart-safe ingestion, strict metadata-only preflight staging,
  deterministic duplicate convergence, privacy-safe partial results, and unchanged
  per-file and per-line safety limits; authoritative subagent graphs remain untouched.

## [0.4.2] - 2026-09-05

### Added

- Added reviewed autonomous web exports that freeze the visible dashboard layout,
  bounded selection, privacy profile, and theme into a CSP-locked standalone file while
  preserving query-only API and CLI export compatibility.
- Added the provider-neutral `DashboardLayout v1` contract, a bounded widget registry,
  deterministic defaults and retired-widget recovery, plus SQLite/PostgreSQL
  persistence for the single authenticated dashboard operator.
- Added an explicit, accessible dashboard edit mode with bounded undo/redo, deterministic
  placement, and ETag/`If-Match` conflict protection for concurrent save and reset.

## [0.4.1] - 2026-09-01

### Changed

- Refined the persistent and offline dashboards with a compact side-by-side title
  treatment, borderless page-colored cards, quieter spacing, and fewer decorative
  effects across desktop and mobile layouts.

## [0.4.0] - 2026-09-01

### Added

- Added a blocking browser CI gate that opens detailed and share-safe dashboards
  directly from `file://`, exercises their controls, and rejects network activity.
- Defined the versioned, scoped, and bounded contracts for database upload, persistent
  dashboard reporting, conversation pagination, and standalone web export.
- Added read-only, migration-free extraction of bounded snapshot-schema-v1 payloads
  from current local SQLite collection databases, including WAL-consistent reads,
  exact schema verification, provider grouping, and privacy-safe failures.
- Added `upload-db` with stable per-snapshot replay keys, required capability
  negotiation, bounded retries, deterministic partial results, resumable uploads, and
  strict fail-fast automation.
- Added scoped `read` and `export` bearer credentials plus strict, bounded reporting
  endpoints for dashboard datasets, filter options, opaque stable pagination,
  conversation detail, and self-contained HTML downloads.
- Added a locked TypeScript workspace with versioned dashboard contracts, pure shared
  analytics, presentation helpers, Vitest parity coverage, ESM output, and a
  reproducible network-free browser bundle included in Python wheels.
- Added an authenticated responsive Next.js dashboard with a server-only collector
  credential, bounded reporting BFF, URL-safe filters, conversation pagination and
  detail, shared analytics, accessibility checks, and desktop/mobile browser coverage.
- Replaced the classic offline renderer with the self-contained React/Tailwind runtime,
  shared web primitives, streamed bounded dataset injection, reproducible packaged
  assets, and detailed/share-safe `file://` browser coverage. The temporary
  `--renderer` migration option was removed.
- Added persistent-dashboard offline downloads for the exact visible selection, with
  detailed/share-safe profiles, a credential-isolating bounded BFF, private temporary
  cleanup, fixed failures, and self-contained browser coverage.

## [0.3.3] - 2026-08-31

### Added

- Added deterministic, compressed offline snapshot files authenticated with Ed25519,
  with bounded verification-before-parsing and idempotent SQLite/PostgreSQL ingestion.

### Fixed

- Continue now applies provider-specific cache semantics, preventing Anthropic cache
  reads and writes from being omitted from input totals, and reports persisted
  conversation-compaction markers.
- Codex now preserves valid token accounting when provider counters are inconsistent,
  keeps partial work and compaction records from referencing nonexistent turns, and
  safely handles malformed metadata and timestamps.
- OpenCode now rejects timezone-naive text timestamps consistently while retaining its
  OpenCode 1.18.23 message/part extraction for models, tokens, and tools.

## [0.3.2] - 2026-08-31

### Changed

- Version releases now attach the validated wheel and source distribution to an
  automatically generated GitHub Release after PyPI publication succeeds.

### Fixed

- OpenCode 1.18.23 SQLite stores now extract model calls and token usage from
  `message.data` and tool calls from `part.data`; incomplete current schemas are
  reported as incompatible instead of silently producing zero usage.

## [0.3.1] - 2026-08-31

### Changed

- Python 3.11 is now supported and tested alongside Python 3.12, 3.13, and 3.14.
- Collection errors now distinguish provider limits, incompatible formats, invalid
  snapshots, and unexpected adapter failures with privacy-safe human messages and
  deterministic JSON codes.
- A pinned, privacy-preserving single-host production deployment example now covers
  the central collector, PostgreSQL, and automatic TLS proxy operations.
- The README now leads with a reproducible synthetic dashboard preview and routes
  operational and provider-qualification detail to dedicated guides.
- CI now performs scheduled Python security, locked dependency, and offline workflow
  audits; third-party actions are pinned to immutable commits with least privileges.
- Provider adapters now carry auditable format qualification metadata backed by
  synthetic fixtures, with a weekly check that flags qualifications older than 90
  days and homogeneous privacy-minimized compatibility criteria.
- Linear is now the source of truth for new repository tasks and their progress, while
  the roadmap remains focused on durable product direction.
- Dashboard token totals now include conversation aggregates and latest-context
  snapshots for conversations overlapping the selected period, with explicit labels
  distinguishing them from additive usage.
- Dashboard selection, period, aggregation, percentile, and comparison calculations
  now use an independently tested JavaScript contract embedded in the offline report.
- Each detailed CSV export now uses a synchronized temporary file and atomic
  replacement, preserving that table's previous file when generation fails early.
- Multi-provider sync now reuses one HTTP client, negotiates capabilities once, and
  performs bounded idempotent retries when the collector advertises replay receipts.
- Sync automation now supports strict preflight refusal and deterministic JSON with
  malformed/duplicate diagnostics, explicit partial success, and generic remote
  errors that do not expose response or provider content.

### Fixed

- Reject timezone-naive provider timestamps instead of interpreting them in the host
  timezone.

## [0.3.0] - 2026-08-29

### Added

- Added privacy-safe database readiness checks and bounded request correlation for the
  collector service ([#35]).

### Changed

- Provider input processing now enforces cumulative discovery, byte, SQLite row, and
  structured-field limits across a complete collection ([#31]).
- Dashboard generation now preflights bounded selections, streams its output, and
  atomically replaces an existing report only after a successful write ([#32]).
- Concurrent schema initialization, upgrade, and downgrade are now serialized on
  SQLite and PostgreSQL, with SQLite lock waits capped at 15 seconds ([#34]).
- Published source distributions exclude repository-only tests and automation while
  retaining release metadata, the changelog and README, license notices, the runtime
  package, and Hatchling's rebuild `.gitignore` ([#33]).
- Identical adapter primitives are shared while provider-specific parsing semantics
  remain isolated ([#36]).

### Fixed

- Older, identical, graph-only, and partially stale snapshots can no longer erase a
  newer subagent relationship graph ([#30]).

## [0.2.1] - 2026-08-29

### Changed

- Hardened ingestion privacy and normalized persisted timestamps to canonical,
  fixed-width UTC values ([#29]).

## [0.2.0] - 2026-08-29

### Added

- Added versioned SQLite and PostgreSQL schema migrations, retention previews, and a
  metadata-only central collector and synchronization client ([#28]).
- Added streamed CSV exports, time-window selection, and a share-safe dashboard
  profile ([#28]).

### Changed

- Strengthened snapshot validation, transport defaults, storage deduplication, and
  privacy regression coverage ([#28]).

## [0.1.1] - 2026-08-27

### Added

- Added the Mistral Vibe CLI adapter ([#27]).

## [0.1.0] - 2026-08-27

### Changed

- Refreshed the provider guide for the first minor release ([#26]).

[Unreleased]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.6.4...HEAD
[0.6.4]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.6.3...v0.6.4
[0.6.3]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.6.2...v0.6.3
[0.6.2]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.4.5...v0.5.0
[0.4.5]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.4.4...v0.4.5
[0.4.4]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.3.3...v0.4.0
[0.3.3]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Guillaume-Lombardo/cli-consumption/compare/v0.0.18...v0.1.0
[#26]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/26
[#27]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/27
[#28]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/28
[#29]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/29
[#30]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/30
[#31]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/31
[#32]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/32
[#33]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/33
[#34]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/34
[#35]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/35
[#36]: https://github.com/Guillaume-Lombardo/cli-consumption/pull/36

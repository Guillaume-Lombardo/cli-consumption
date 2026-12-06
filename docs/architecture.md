# Architecture

## Goals

CLI Consumption separates provider-specific extraction from provider-neutral storage
and reporting. This lets users compare multiple AI coding CLIs without forcing their
local formats into one parser.

```text
provider files -> adapter -> metadata-only snapshot -> SQL storage -> dashboard/CSV
                                      |
                                      +-> signed gzip file -> SQL storage
                                      |
                                      +-> HTTPS collector -> central SQL storage
```

## Components

- `adapters`: parse a CLI's local data into conversations, turns, model calls, tool
  calls, context-pressure samples, bounded turn settings, compactions, and content-free
  work-item intervals. Codex exposes the complete analytics contract. Aider, Amazon Q
  Developer CLI, Amp, Antigravity, Cline CLI, Claude Code, Continue CLI, Crush, Cursor
  CLI, Gemini CLI, GitHub Copilot CLI, Goose, Grok Build, Kilo Code, Kimi Code CLI,
  Mistral Vibe, OpenCode, OpenHands CLI, Pi, Plandex, and Qwen Code expose the reliable
  subset available in each local store. The exact differences are maintained in
  [Provider support](provider-support.md).
- `models`: define the strict, versioned transport boundary shared by offline and API
  ingestion.
- `storage`, `schema`, and `migrations`: own the normalized schema, idempotent
  replacement rules, automatic Alembic upgrades, legacy adoption, SQLite, and
  PostgreSQL engine creation.
- `snapshot_files`: serializes the existing strict snapshot schema in a bounded,
  deterministic gzip envelope authenticated with an Ed25519 signature.
- `api`, `reporting_api`, and `sync`: offer optional scoped ingestion, reporting,
  standalone export, and recurring multi-machine synchronization.
- `dashboard`, `reporting`, and `exporting`: select complete conversation graphs,
  provide an offline HTML view by default, and stream deterministic portable CSV tables
  when explicitly requested.
- `usage_report` is the shared, rendering-free aggregation layer for period, session,
  and breakdown usage. It selects conversations through `reporting` and mirrors the
  dashboard's token-selection contract; a generated cross-check fixture keeps it
  equal to the TypeScript analytics. `terminal_report` renders its results for the
  `report` and `quick` commands. The optional `mcp_server` exposes bounded aggregates
  from the same layer through stdio and opens the local SQLite database read-only.
- `statusline` serves the Claude Code status line within a 100 ms budget. The
  `launcher` console entry point dispatches it before importing Typer, SQLAlchemy, or
  Pydantic. It reads SQLite through the standard library with the replica rule of
  `reporting.replicated_calls`, prices grouped calls with the linear part of
  `pricing.price_call`, and reads the session transcript tail with the Claude
  adapter's own normalization in `adapters._claude_usage`. Tests check its totals
  against the `usage_report` module.
- `insights_report` derives usage insight indicators from the dashboard dataset at
  read time (no stored column) and mirrors `usageInsights` in `packages/analytics`;
  its own generated cross-check fixture keeps both calculations equal.
  `insights_sql` computes the same indicators for `report insights` with SQL
  aggregates over the dashboard selection, without loading the dataset; equivalence
  tests compare both on random and adversarial stores, on SQLite and PostgreSQL.
- `apps/web` provides the persistent Next.js dashboard as a server-side BFF and UI;
  FastAPI remains the sole reporting/export boundary and the only service allowed to
  open PostgreSQL.
- `adapters.registry`: is the single source for canonical names, aliases, adapter
  classes, default homes, detection markers, support state, and token semantics.
- `cli`: registers the Typer application and its command groups. The modules in
  `commands` provide the command signatures and load storage, provider adapters,
  and server dependencies when commands run. Version and help output use the
  lightweight application without loading those dependencies.

When Codex exposes its local thread graph, the adapter also records metadata-only
subagent relationships. Agent filesystem paths and nicknames are intentionally
discarded. Roles and statuses are reduced to fixed provider-neutral vocabularies, and
the stored conversation `source` is a normalized format label rather than an arbitrary
provider value.

## Multi-machine alternatives

### Copied files

Copy provider metadata directories to a trusted machine and pass repeated `--source`
options. This has no listening service, works offline, and is easiest to audit. It is
recommended for personal use, occasional reports, and air-gapped environments.

The trade-off is operational: users must schedule copies and keep machine clocks
synchronized if they later analyze overlapping activity.

### Signed offline snapshot files

`snapshot create` collects provider data locally, validates the existing
provider-neutral snapshot schema, serializes a fixed version-1 envelope, compresses it
deterministically, and signs the magic header plus compressed bytes with Ed25519. The
envelope adds only its fixed format name and version; it does not extend the normalized
data model. `snapshot ingest` reads a regular bounded file, verifies it with a trusted
PEM public key before decompression, strictly parses the envelope, and sends each
snapshot through normal idempotent ingestion for SQLite or PostgreSQL.

This option works without a network service and avoids transferring raw provider
stores. Authentication detects tampering and identifies possession of a trusted
signing key; it does not encrypt metadata or establish when or where a file was
created. Trust distribution, private-key protection, revocation, snapshot-file
retention, and replay policy remain operator responsibilities. Replays are safe at the
storage boundary but still produce ingestion-run metadata.

When the file bounds cannot hold a batched collection, `SnapshotFileSetWriter` packs
snapshots into numbered `.part-NNNN` files, each one an independent signed envelope
within every bound. Part envelopes use `format_version` 2 and sign a `set` object
with a random set identifier, the part number, and a final flag; a file at a
`.part-NNNN` name must be the signed part of that number, and a standalone file is
never written at such a name. The writer stages the set in a private
directory beside the output, checks that every target is a regular file or absent,
then replaces the previous single file or set and removes stale higher parts.
Replacement is per file, so an interrupted install can leave a mixed set, which
`snapshot ingest` refuses: it expands a base name to its contiguous parts, requires
one set identifier per base name and one base name per set, and, per set, parts 1 to
n and a single final part n, and verifies every
file before opening the database. It then re-reads each file, ingests it only if its
SHA-256 digest is unchanged, and keeps only counters in memory. Unchanged partial
snapshots record no ingestion run.

### Central API

Run `serve` with PostgreSQL and send snapshots using `sync`. Parsing stays on the source
machine, so raw provider files do not cross the network. This works well for recurring
collection and several workstations.

The API is intentionally bounded. Separate bearer credentials protect `ingest`,
`read`, and combined `read`/`export` operations; the legacy API token grants ingestion
only. A production deployment still needs TLS, token rotation, backups, monitoring,
and a reverse proxy or platform ingress. The collector limits snapshot bodies to 32 MiB
including chunked requests, accepts snapshot schemas 1 to 8, and caps a snapshot at 250,000
normalized records. `/api/v1/capabilities` publishes these limits and the supported
schema range so clients can fail before uploading incompatible data. One sync command
reuses a single HTTP client and negotiates capabilities once for its endpoint. A
collector that advertises idempotent uploads receives an opaque UUIDv4 per logical
snapshot. The client reuses that UUID for at most three attempts, with 0.25 and 0.5
second backoffs after transport failures or HTTP 500/502/503/504. It does not retry an
ambiguous upload against a legacy collector that lacks the capability.
Strict sync validates the complete local batch before creating that client. During a
multi-provider execution, one failed upload does not prevent later independent
providers from being attempted. Machine-readable results preserve provider order,
carry local malformed and duplicate counters, and distinguish complete from partial
success. External exceptions, response bodies, paths, and payload values are reduced
to fixed error codes before they reach human or JSON output.
The sync client refuses plain HTTP beyond loopback unless the operator passes the
explicit `--allow-insecure` override for a trusted network.

The persistent dashboard and web-export consumers follow the database-upload,
reporting, pagination, and scoped-authorization boundaries defined in
[ADR 0004](decisions/0004-persistent-dashboard-contracts.md). It defines
`DashboardQuery v1`, the minimized dataset, complete-graph selection, SQLite and
PostgreSQL transaction behavior, concrete limits, server-first compatibility, and the
rule that Next.js never connects directly to SQL. Reporting bodies are strict and
limited to 64 KiB; selections fail rather than truncate above 250,000 normalized rows,
128 MiB of scalar data, or 32 MiB of JSON. Four report reads and one export may run per
process. Pagination membership is retained in bounded process memory behind random
opaque handles, so concurrent ingestion cannot alter an active page sequence. Handles
are deliberately process-local: a restart expires them, and multi-replica deployments
must use request affinity or a future shared session implementation. Clients always
recover by restarting from the first page.

The Next.js BFF authenticates an operator with a short-lived, signed, HTTP-only
session cookie and holds the collector read token only in its server environment. It
accepts a fixed allowlist of reporting operations, enforces same-origin mutations and
bounded JSON bodies, and converts upstream failures to generic error codes. Operational
labels are sent in POST bodies, while only the period and UTC date window may appear in
the dashboard URL. The browser starts with a bounded latest-30-days query, retains no
session credential in web storage, and stores only the visual theme locally.

`/health` is an unauthenticated liveness endpoint and deliberately performs no
database work, so a database outage does not cause the orchestrator to restart a
healthy process. `/ready` is the unauthenticated readiness endpoint. It performs a
single fixed query of the Alembic revision and expected tables and returns only
`{"status":"ready"}` or a generic `503` body within a two-second application
deadline. PostgreSQL readiness uses a dedicated `NullPool` engine rather than changing
the primary ingestion engine. Its handshake configures a two-second connection
timeout, 1.5-second statement timeout, and one-second lock timeout before the probe
query. SQLite applies a 1.5-second busy timeout only to its probe connection.

Only one daemon probe can be active. Concurrent calls return `503` without creating
more threads or database connections. If a driver, proxy, DNS resolver, or kernel
network path ignores the connection timeout, that one abandoned probe may outlive the
HTTP response and retains the only probe slot until it finishes. Shutdown marks the
runner closed and disposes the dedicated unpooled engine without waiting for the
daemon. Operators must still set an orchestrator timeout slightly above two seconds;
the application deadline is a response bound, not a promise that every underlying
network operation has stopped. Route traffic only while readiness is successful.

Every response has an `X-Request-ID`. An incoming identifier is retained only when it
matches the bounded identifier grammar; otherwise the application generates one.
Internal failures and failed readiness probes produce structured application events
containing only that identifier, a fixed event and code, a constrained method, a
static route template, and a coarse allowlisted exception type. Exception messages,
tracebacks, request bodies, headers, tokens, database URLs, paths, and query strings
are never included. Uvicorn access logging is disabled by `serve` because raw request
targets are untrusted. An ASGI boundary outside FastAPI consumes the framework's
re-raised application exception after emitting the generic response, so Uvicorn
cannot add an exception traceback to its own error log. Operators should configure
redacted access logs, TLS, connection limits, request rate limits, and
trusted-forwarded-header handling at the
reverse proxy or platform ingress. There is intentionally no application-level rate
limiter competing with that boundary.

## OTLP metrics

The optional receiver has a write-only `metrics` scope and a summary with the
existing `read` scope. It validates and projects each accepted counter before a SQL
transaction. The fixed retention row serializes quota checks and interval writes
across processes on SQLite and PostgreSQL. Each `metrics` token is a labelled
client with its own rolling write budget under shared storage caps
([ADR 0016](decisions/0016-otlp-client-budgets.md)). Replaying a delta interval is
a no-op.
A cumulative run updates the row for its start timestamp as newer observations
arrive. See [ADR 0015](decisions/0015-otlp-metrics.md) for the reset, overlap, and
file-priority rules, and the [deployment guide](deployment.md#receive-otlp-metrics)
for the receiver and its response contract.

## Claude Code Analytics

The collector's scheduled one-shot command fetches a UTC day with a dedicated
Admin API key. The Anthropic reader pins the endpoint and API version, validates
the documented dimensions and metric types, and walks the opaque cursor until
the end of the report. It caps the run at 100 pages of 100 records, 1 MiB per page,
16 MiB per report, 10 seconds per HTTP timeout phase and a 90-second fetch deadline.
Only bounded counters, four documented tool names, and bundled model identifiers
enter the normalized report. Unrecognized model labels share an `other` bucket.
The reader checks uniqueness across the documented dimensions of each user record
within a day's report and rejects empty pages once pagination has started. Separate
per-user totals are opt-in.

The importer upserts one row per UTC day in `vendor_claude_code_daily` after the final
valid page. The same transaction sets or checks the database's organization fingerprint
in `vendor_claude_code_organization`. Empty reports without an organization ID can
only fill a missing day. An interrupted or invalid fetch keeps the previous committed
row and can restart from page one without duplicate days. The local snapshot, OTLP and
dashboard contracts use their existing data sources. See
[deployment](deployment.md#import-claude-code-analytics) and
[privacy](privacy.md#claude-code-analytics).

## Storage

SQLite is the zero-configuration default. PostgreSQL is selected by passing a
`postgresql+psycopg://` URL. Every normal database open upgrades through packaged
Alembic migrations. An unversioned database is adopted only when its columns, SQL types,
nullability, primary and foreign keys, and indexes exactly match a published schema; an
unknown, newer, or locally modified schema is refused. Migration revisions support
SQLite and PostgreSQL and define a bounded downgrade, but application rollback can
still require restoring a pre-upgrade backup. Operators must upgrade the server first
and avoid mixed-version access during migration. The detailed policy is recorded in
[ADR 0001](decisions/0001-versioned-schema-migrations.md).

Snapshot extraction is the deliberate exception to migration-on-open. It accepts only
an existing regular local SQLite file, opens it with URI `mode=ro` and SQLite
`query_only`, starts an explicit read transaction, and requires both the current
Alembic revision and the exact current table, column, type, nullability, key,
constraint, and index layout. It never adopts, stamps, migrates, or repairs the source. A normal
read-only SQLite connection keeps committed WAL contents visible; every estimate and
row query therefore observes the same database snapshot while collection may continue.
An orphan `-wal` file without its `-shm` sidecar cannot be opened from a non-writable
directory because rebuilding shared memory would violate this boundary; extraction
fails with `database_unavailable` until the operator restores a consistent sidecar set
or copies the database and WAL into a private writable directory.

The extractor reuses reporting's half-open `since`/`until` selection. A selected
conversation always carries all its normalized child rows, and a subagent edge is
retained when either endpoint belongs to the selection. Unbounded graph-only provider
scopes remain representable. Rows are grouped into strict current-schema snapshot instances
by provider, with stable IDs, relationships, content hashes, and normalization versions.
`ingestion_runs`, `sync_receipts`, `subagent_scopes`, `dashboard_layouts`, and Alembic state are never
transferred. SQL preflight and serialized-output checks cap one extraction at 10,000
conversations, 250,000 normalized records, and 128 MiB. Incompatible data, invalid
windows, unavailable databases, and limit failures use fixed codes without paths,
database values, or driver messages. The same exact-layout verifier runs against both
SQLite and PostgreSQL even though local database-file extraction itself is SQLite-only.

Conversation records use a provider-qualified stable ID. Ingestion compares copies in
descending order by event count, normalization version, canonical conversation end
timestamp, model call count, tool call count, iteration count, compaction count, total tokens, input tokens,
cached input tokens, cache-write input tokens, output tokens, reasoning output tokens,
the number of terminal turns sharing the latest turn start, the number of those
turns with a known end, the number of known tool outcomes for Antigravity, and finally
the existing content hash. Turns without a known
start form the latest group only when all starts are unknown.
A missing end timestamp sorts before a known one.
A newer observed end can supersede larger counters, while an additional normalized
model call can break a tie when both copies end at the same time. The comparison uses
provider activity, usage metadata, and the adapter's normalization version. The machine
label, filesystem metadata, and collector clock do not establish freshness. When all rank fields match, the stored copy and its provenance are retained.
A version change lets a newly normalized copy replace an equal-event copy even
when the correction reduces usage totals or removes child records. Event count
remains the primary completeness signal: a shorter transcript cannot replace a
more complete copy, and a longer copy still wins across versions. A missing version
sorts below any known version at equal event count.

A winning copy atomically replaces the conversation and its child records. A local
collection that changes no conversations, keys, or graphs leaves no durable writes,
including to run history and existing scope bookkeeping. Recollection can fill
missing replicated-call keys when the stored and incoming calls match on every
normalized field other than the key. Remote and signed snapshot ingestion still
record attempts. A retransmission with the same idempotency key reuses its receipt.
SQLite begins an immediate transaction, and PostgreSQL acquires a transaction
advisory lock by provider before comparing conversations or checking graph freshness.
These locks serialize writers even for a graph-only snapshot or a first insert.

### Normalization versions

Snapshot schema 4 adds one optional positive integer `normalization_version` to
each conversation. The registry gives each adapter an independent version starting
at 1. Bump it when changing historical normalization and keep source event counts
comparable across versions. Local collection stamps the version on regular and
incremental snapshots, including those sent by `sync` or saved by `snapshot create`.
Database snapshots transfer the version stored with each conversation, so an
extracted legacy row cannot claim to have been reparsed.

The local file cache described below keys fragments by adapter normalization version
and file identity. Recollect available sources to rebuild history. If a transcript
has expired, its stored conversation and children
remain available with the last known counters. The normalized data cannot recover
Qwen's original token-counter composition or Claude's missing response keys reliably.

SQLite and PostgreSQL revision `0010` adds a nullable conversation column. Existing
rows retain their counters and have unknown versions. Downgrade drops only the version
column. Stop database writers during upgrade and upgrade writers together. Upgrade
the collector first for remote ingestion. Schemas 1 through 3 are still accepted
with an omitted version field, and their conversations compete as unknown versions.
Reporting, CSV, and dashboards exclude this operational field.

### Reported tool outcomes

SQLite and PostgreSQL revision `0017` adds nullable `outcome` and
`outcome_source` columns to each existing tool call. A known outcome is
`completed` or `failed`. Provenance is a fixed SQLite format
label. OpenCode stores conflicting observations as `unknown`, so replaying a
single copy at the same rank cannot turn a conflict into a known outcome.
Existing rows get null values. Conversation replacement and
retention include these columns through the existing tool-call children.
OpenCode normalization version 3 lets recollection replace older copies
with the same event count while preserving conversation IDs.

Snapshot schema 8 carries these fields across signed files, database transfers
and sync. Schemas 1 through 7 still require both fields to be absent. Upgrade
the collector before clients and stop local database writers during upgrade.
Downgrading to `0016` discards both columns and preserves existing invocations.
After upgrading again, recollection can restore observations from an equivalent
copy with matching normalized calls.
Detailed CLI and read-scoped API reporting share one SQL aggregate. CSV and
dashboard contracts retain their existing fields.

Remote idempotency receipts are internal, provider-neutral rows mapping a canonical
client UUIDv4 to one completed ingestion run. Receipt insertion shares the ingestion
transaction and its primary key serializes concurrent replays on SQLite and
PostgreSQL. A replay returns the stored run identifier and counters without creating a
second ingestion run. Receipt rows are not exported and are removed by the foreign-key
cascade when retention removes their ingestion run. New clients remain single-attempt
with older servers; older clients can write to the new optional-header endpoint but do
not receive retry guarantees.

Scope-owned subagent relationships have a provider-and-source-machine lifecycle. The first
snapshot representing a scope can create its graph. After that, the graph is replaced
atomically only when at least one represented conversation has more events
than its stored copy and none has fewer. This permits a genuinely newer empty
graph to remove deleted relationships, while identical, graph-only, mixed stale/richer,
and wholly older snapshots cannot regress the graph. An internal scope row records
whether a graph has already had an authoritative snapshot. A local collection that
changes no data creates no scope or run, including when switching collection modes.
Scope rows are excluded from exports.

Claude Code and Kimi Code relationships follow the stored copy of their child
conversation.
A newly written child replaces its own relationships atomically, and relationships
of absent children are preserved. An identical copy from the stored machine can
repair a missing relationship. See [ADR 0011](decisions/0011-child-owned-subagent-relationships.md).

Workflow analytics use additive child tables: `work_items`, `context_samples`,
`turn_settings`, and `compaction_events`. The snapshot schema validates every record,
rejects unknown fields, enforces normalized labels and relationships, and exposes only
generic validation errors. A newer client sent to an older strict API is rejected
before ingestion, so central deployments must upgrade the server first.

Snapshot schema 2 adds one optional model-call counter,
`cache_write_1h_input_tokens`: the part of `cache_write_input_tokens` written with a
one-hour cache lifetime, the remainder being the five-minute default. Null means the
provider reported no duration breakdown, so no split is implied; zero means a reported
breakdown with no one-hour writes. Validation rejects a value above the call's
cache-write total. Schema 1 remains accepted, must omit the field, and is upgraded in
memory with a null value, so stored data, offline snapshot files, and extraction
always use the current schema. Clients emit the current schema and refuse a collector whose
advertised range excludes it. Revision `0008` adds the nullable `model_calls` column
without backfilling earlier rows; downgrade to `0007` drops only the duration split and
keeps every cache-write total. The terminal report uses the column to price one-hour
cache writes. Detailed dashboard datasets in the API and HTML include positive
values for priced calls as `routingCacheWrite1h`. A bounded HTML export with local
pricing includes the counter only for calls timestamped inside the window.
Share-safe datasets, CSV and conversation detail omit this counter.

Snapshot schema 3 adds an optional model-call `dedup_key`: a lowercase SHA-256 digest
that identifies one provider response replicated in several conversations or calls,
such as a resumed or forked Claude Code session, or a forked or re-emitted Codex token
count. Earlier schemas must omit it and are upgraded with a null key. Ingestion stores
every copy unchanged. Reporting, the terminal report, dashboards, and CSV exports count
one call per key, kept by the earliest timestamp, then by conversation identifier, call
sequence, and call identifier, through a window function shared by SQLite and
PostgreSQL. Replica tokens are subtracted from the stored conversation and turn counters
that hold them, and a subagent counter loses the responses its child conversation
inherited from another conversation, so totals do not depend on collection order, source
machine, or whether the original transcript still exists. Null keys are always counted.
Snapshot extraction transfers all stored copies so the receiving collector makes the
same choice. The key is internal and is not exported.
Revision `0009` adds the nullable indexed column; see
[ADR 0010](decisions/0010-replicated-model-call-deduplication.md).

Dashboard composition is a separate provider-neutral `DashboardLayout v1` contract,
not part of the reporting query or dataset. A closed widget registry defines allowed
types and size bounds; both React runtimes share its TypeScript validator, default, and
retired-widget resolver, coordinate ordering, and twelve-column grid renderer. Every
registered widget participates, so visibility and relative geometry have identical
semantics online and offline. Widget identifiers are restricted to `type` or bounded
`type-N` structural values, preventing layout persistence or offline HTML from becoming
a free-form label channel. The collector persists one canonical layout for the current
mono-operator deployment in the internal `dashboard_layouts` table. Revision `0006`
creates that table and revision `0007` adds a bounded signed-bigint CAS revision;
downgrade to `0006` preserves JSON while removing concurrency metadata, and mixed-version
deployments upgrade the collector before the BFF. Read access never grants mutation:
save/reset require the distinct `layout` scope. Snapshot extraction, CSV, reporting
datasets, ingestion, and retention exclude the table. See
[ADR 0005](decisions/0005-versioned-dashboard-layouts.md).

Layout reads return a content-independent opaque ETag. Mutation requires `If-Match`
and uses one conditional SQL statement, with logical revision zero representing the
absent singleton. Successful reset persists the default and increments like a save;
stale creates, updates, and resets fail with a fixed precondition error. The web editor
keeps its bounded undoable draft only in memory and applies the registry's collision
and bounds validator before persistence.

Provider input is bounded before persistence. Monolithic JSON files are capped at
64 MiB, JSONL files at 256 MiB with an 8 MiB per-line limit, actual provider-file reads
at 512 MiB, and discovery at 10,000 candidate entries per provider collection before
sorting. Provider readers reject direct symlinks and non-regular files using
no-follow metadata, then open a nonblocking descriptor and verify its type and
identity before reading. Text and compressed readers count bytes as they stream, so
later path substitution or growth cannot redirect the read or bypass the cap.
Collection counts refused files as malformed and continues with the remaining
inputs. Provider SQLite readers share 512 MiB across every database and its active
WAL, SHM, or rollback-journal sidecars, 250,000 selected rows,
8 MiB per structured field, and 256 MiB of structured fields in total. SQLite length
preflights reject oversized structured text and blobs before Python materializes them.
The complete in-memory normalized snapshot remains capped at 250,000 records. These
limits use generic error codes and apply to local collection as well as snapshots later
sent to the API.

The reader validates and holds descriptors for the database and visible sidecars
before opening the original path with SQLite URI `mode=ro`. It rejects a short
header, an invalid signature or page size, or unsupported read or write versions
before connecting with `provider_sqlite_invalid_header`. A zero-byte file without
sidecars remains readable as an empty database using `immutable=1`. A WAL
database with a missing sidecar can use `immutable=1` if its WAL is absent or
empty and there is no rollback journal. With no SHM and no WAL data, an empty
rollback journal also permits `immutable=1`. The reader rejects any nonempty
WAL without SHM before connecting with `provider_sqlite_wal_missing_shm`,
regardless of the header's read version. With both sidecars present, SQLite can
attempt a locked read with `readonly_shm=1` even when SHM is empty. SQLite may
inspect a leftover WAL even on a rollback-mode database. If it cannot open a
snapshot with read-only SHM, the reader reports
`provider_sqlite_wal_read_unavailable`. The Unix VFS can copy the
database's permission bits to an empty WAL or SHM even on read-only opens. The
reader compares the permission bits before opening SQLite. For privileged reads,
it checks ownership and setuid/setgid bits on files SQLite can pass to `fchown`.
If the VFS would change them, a WAL-mode database with an empty WAL and no rollback
journal uses `immutable=1`. For a nonempty WAL or a rollback-mode database the
reader reports `provider_sqlite_wal_read_unavailable`. A rollback journal that
would change ownership or lose setuid/setgid bits is refused with
`provider_sqlite_journal_read_unavailable` so rollback reads keep their locks.
As root, the Unix VFS can still invoke `fchown` on a WAL, SHM, or rollback journal
with its existing owner and group, which can affect ctime.
These exceptions describe an unreadable source and do not count as input-budget errors.

The reader rechecks the header's read version after connecting and checks file
identity before and after the first schema read, which establishes the snapshot
before returning the connection. For a locked read with both sidecars, it checks
that they are still present just before that read. A writer can switch a
rollback database to WAL mode and close, or the last writer on a WAL database
can close and remove its sidecars. If either happens between the last check and
the schema read, the Unix read-only SHM path can leave an empty WAL without
recreating SHM. The reader reports `provider_sqlite_source_changed` and leaves
any empty WAL in place. If the store stays in that state, the next read uses
`immutable=1`. The Python standard library's SQLite interface cannot prevent
this VFS open from creating the WAL. Reading from a private copy is tracked in
[G1L-938](https://linear.app/g1lom/issue/G1L-938/lire-les-bases-sqlite-des-fournisseurs-depuis-une-copie-privee).
A crash in `locking_mode=EXCLUSIVE` can leave committed WAL data without SHM, so
the locked reader returns `provider_sqlite_wal_missing_shm` to avoid creating SHM
while [G1L-938](https://linear.app/g1lom/issue/G1L-938/lire-les-bases-sqlite-des-fournisseurs-depuis-une-copie-privee)
tracks exclusive and private-copy reads.

The reader checks file identity around extraction and charges observed growth.
Immutable reads also check for sidecar arrival and changes to file size or
timestamps. Transient path substitutions, or an overwrite or checkpoint that
leaves the same size within the filesystem's timestamp resolution, can escape
these checks.

Retention is an explicit two-step operation: `retention --keep-days N` reports what
would be deleted, while `--apply` deletes old conversations (with cascading children),
subagent relationships, and ingestion runs in one transaction. Internal subagent-scope
rows remain as replay guards; deleting them would let an unversioned graph-only copy
become first-seen and recreate stale relationships.

Time-bounded reporting selects conversations whose recorded activity overlaps the
half-open `[since, until)` window. Once selected, the complete conversation and all its
children are included; this is graph consistency, not timestamp-level redaction.
Related subagent edges are included when either endpoint belongs to a selected
conversation, while ingestion runs are filtered by their own timestamp. All tables are
ordered by primary key. CSV output consumes streamed batches rather than materializing
each table, and neutralizes text that spreadsheet software could execute as a formula.

Within the selected graph, reports, dashboards, and insights attribute each model call
to its own timestamp. A call without a timestamp uses the start of its turn when
available. Calls with neither timestamp remain undated in all-history totals.
Turn counts use the turn start, and conversation counts follow conversation selection.
Replica ownership is resolved before period selection. Conversation-aggregate and
context-snapshot counters still follow the conversation rather than a call timestamp.
Budgets and the statusline measure timed calls directly and retain their existing
handling of untimed records.

Before a dashboard streams those ten report tables, one compound SQL statement counts
the complete selected graph and measures its selected scalar byte size. Using one
statement keeps all table estimates on one database snapshot. The preflight, bounded
key/alias prepasses, and streamed row reads then share a transaction. SQLite executes
an explicit `BEGIN DEFERRED` before the preflight, and PostgreSQL uses repeatable-read
isolation. Generation is refused above 250,000 selected rows or 128 MiB of selected
scalar values. Conversation, turn, external-key, and share-safe alias indexes have a
separate conservative 128 MiB allocation budget. Entries are charged before insertion
for dictionary/set capacity, aligned string storage, tuples, integers, and alias
values. Project, machine, and role aliases stream from ordered SQL `DISTINCT` results,
so they never coexist as a Python set, sorted list, and dictionary. Model names found
inside `models_json` still require a set; its entries plus the peak sorted-reference
list, alias dictionary, and alias strings are all charged concurrently. This is a
portable upper-bound model for the supported 64-bit CPython versions, not a claim that
process RSS exactly equals the counter.

Rows are transformed and JSON-encoded one at a time directly into the temporary HTML;
the production path never materializes all SQL rows, the full dashboard payload, the
complete JSON string, or the complete HTML document in memory. Every encoded chunk is
charged before writing and the complete HTML has an exact 128 MiB limit. Limit errors
expose no labels, IDs, paths, or database values and direct the operator to `--since`
and `--until`.

Interactive selection, period, aggregation, percentile, and comparison calculations
are a pure JavaScript contract over that minimized payload. The packaged resource has
no DOM, storage, logging, or network access and returns only selected rows or derived
scalars. It is inlined into the generated document so the production dashboard stays
self-contained while the exact calculation code remains independently testable.

The HTML is written to a uniquely named temporary file in the destination directory,
flushed and synchronized, then installed with an atomic replacement. The destination
directory is synchronized after replacement on platforms and filesystems that support
directory `fsync`; unsupported directory synchronization falls back explicitly to the
atomic rename guarantee. A failure before replacement leaves an existing dashboard
intact and removes only the temporary file owned by that generation attempt; unrelated
stale temporary files are not deleted.
Each CSV independently streams through a uniquely named temporary file, flushes and
synchronizes it, then atomically replaces that table's final file and synchronizes the
directory. A failure before replacement preserves the existing CSV and removes only
the temporary owned by that table export. Replacement preserves an existing CSV's
file mode, while a new CSV retains private temporary-file permissions. Earlier tables
can already be replaced when
a later table or dashboard fails, so `export --csv` plus a dashboard is not an atomic
transaction for the entire output directory.
The temporary text stream disables newline translation, so the encoded-byte counter,
file position, and bytes written remain identical on Windows as well as POSIX systems.

### Incremental collection

Aggregate input limits bound one snapshot, not one store. An adapter can opt into the
`IncrementalAdapter` contract by yielding `CollectionBatch` values from
`collect_incrementally`. The shared helper in `adapters/_incremental.py` packs an
ordered stream of indivisible candidate groups into batches of at most 1,000
candidates, collects each batch with a fresh `ProviderInputBudget`, and bisects a
batch at a group boundary only when it exceeds the candidate, provider-read, or
normalized-record limit. Any other limit, and a single group that still overflows,
fails as before. Batches are formed per source; a directory listing is capped at
1,000,000 entries and one command at 10,000 batches. An adapter opts in only when
its in-memory duplicate selection uses the same rank as storage for independently
batched conversation copies. Duplicates split across batches therefore converge on the
same normalized usage as a single collection. `adapters/_copy_selection.py` gives
adapters that read multi-file units (Grok Build, Kimi, Mistral Vibe, OpenHands) that
selection: each copy is normalized into a one-conversation fragment and ranked with
`copy_rank`; a copy with fewer events is never normalized, an exact tie keeps the
earlier copy as storage keeps the stored one, and only selected fragments count
toward the normalized-record limit. Kimi Code reads a session directory as one unit,
then offers each agent conversation with the relationship naming it as child, so its
child-owned relationships (ADR 0011) follow the same selection in every mode.

`collect` first attempts the normal all-or-nothing collection. When an
incremental-capable provider fails only on an aggregate limit, the command discards
that attempt and ingests the provider through batches, while every other provider
keeps its already collected snapshot. `--no-incremental` disables the switch and
`--incremental` forces batches. Non-strict batches commit independently and rerun
safely; strict mode stages every validated batch before opening the database. Output
reports the trigger, a per-provider `batched` flag, and aggregate counters only.

The local SQLite `collect` cache memoizes normalized file fragments before duplicate
selection. A lookup uses a database-salted key over the provider, source-machine
label, path, ordered project mappings, database revision, snapshot schema, and
provider normalization version. Reuse requires the same device, inode, size,
nanosecond modification and change times, and a matching full digest of the bytes.
The safe shared reader checks the file type and descriptor identity. Operational
limits use the original parse's read cost, including decompression, and the original
malformed counters are replayed. Cache hits go through regular ranking, validation,
and SQL ingestion. An unsupported, missing, oversized, or invalid fragment is
parsed normally. Fragment writes are best effort and follow successful collection.

Copilot CLI rereads the linked journals with the shared bounded reader before
consulting the cache. It reuses normalized metadata only when the ordered digest
of all validated journals and the total read size match.

The cache is internal to local SQLite collection and limited to 50,000 entries
and 128 MiB of compressed fragments. A fragment can contain at most 64 MiB of
uncompressed metadata and 8 MiB compressed. Codex subagent SQLite state is read
normally. Claude Code subagent replay processing still reads all relevant
transcripts because it depends on message identifiers that are discarded.

In one collection, a Claude Code session transcript interacts with other transcripts
only through its selection key, its session ID. A subagent transcript interacts
only through its selection key, `<parent>:agent:<agent>`, and the parent session ID
whose winning copy filters its replays. Batched collection therefore starts with an
identity pass over every source. The pass reads each transcript only until it finds
the same first `sessionId` and `agentId` labels that normalization uses, and reads a
whole file only when a label is absent and the file-name or content-hash fallback
applies. It keeps only paths and labels, under the 1,000,000-path bound and the
per-file and per-line limits. The keys are joined into connected components, and
each component becomes one indivisible group whose members keep the
single-collection order of source, then sorted path. No selection key or parent
lookup crosses a group, so normalizing each group alone gives exactly the
single-collection records, and no duplicate is ever split between batches. This
holds whatever the file names or project directories of the copies. A randomized
property test compares batch sizes 1, 2, and 1,000 and a rerun with one collection.
The residual difference is a transcript rewritten, rather than appended to, between
the identity pass and its batch, because one collection reads each file only once.

Claude Code uses child ownership in both collection modes, so batches can
replace each child's relationships independently. Codex batches pass an empty
authoritative scope set and leave its stored graph untouched.

Batched collection also isolates per-file limits. When a batch hits a per-file,
per-line, or decompression bound, the helper bisects it until the indivisible group
holding the file is alone, skips that group, and reports it through
`CollectionBatch.oversized_groups`. Strict mode refuses such a skip.

`sync` and `snapshot create` use the same automatic switch and stream the same
batches. Each batch is transferred as a partial snapshot
([ADR 0012](decisions/0012-partial-transfer-snapshots.md)), which receivers ingest
with the same empty authoritative scope set. `sync` splits a partial batch into
conversation-complete parts within the collector's advertised `max_request_bytes`.
Parts are packed with a conservative estimate and then measured exactly with the
request encoder on the normalized payload, which is the body sent; a single
conversation above the bound stops that provider locally with
`provider_limit_exceeded`. Signed files pack within the signed-file bound minus a
1 MiB envelope margin, measured with the file encoder, and split an oversized partial
batch the same way; a single conversation above that margin is written alone and
bounded by the file's own compressed and decompressed limits. `providers` inspects a store through the same
path, so only records that collection loses mark a provider `degraded` or
`oversized`.

### Offline dashboard continuity gate

Every pull request in the persistent-dashboard migration must preserve the standalone
export before it can merge. CI generates both the detailed and share-safe dashboards
from the installed Python package, opens each generated file directly through a
`file://` URL in headless Chromium, exercises filters and theme changes, and fails on
any HTTP(S) request, WebSocket, browser error, external script, stylesheet, import, or
other network primitive. The gate needs no application server or remote database.

This browser gate runs the production React/Tailwind renderer for both profiles. It
complements the deterministic-generation, privacy-canary, bounded-memory,
complete-conversation, and atomic-replacement tests; it does not replace them. The
standalone offline capability remains supported independently of the Next.js service.

### Shared TypeScript calculation workspace

The repository pins Node and npm and contains four private workspaces: versioned
dashboard contracts, pure analytics, presentation helpers, and the offline browser
entry point. Python still owns SQL selection, bounds, privacy transforms, and HTML
generation. The analytics package accepts only `DashboardDataset v1`, validates the
version and required sections, and contains no DOM, storage, or network primitive.

Estimated cost ([ADR 0008](decisions/0008-estimated-cost.md)) extends dataset v1
compatibly; the `DashboardQuery v1` request is unchanged. Python prices each call
with the same function as `report`, from the raw model name before share-safe
aliasing, and ships per-call `estimatedCost`, per-conversation sums for the paginated
explorer, and `meta.pricing`. The analytics package sums those per-call values into
headline, daily, and provider, project, and model breakdowns; a cross-check test
compares them with `report --json` on shared fixtures, share-safe included. All new
fields are optional, so older datasets render without cost.

The analytics and contracts packages build provider-neutral ESM for the persistent
web application. Shared React cards, bars, and sections live in the UI package and are
consumed by both Next.js and the standalone entry point. The offline package produces
one production React bundle and compiled Tailwind stylesheet under
`src/cli_consumption/`. Python streams the same minimized dataset v1 between those
inline assets, so generated reports remain one bounded file and downstream wheel users
do not need Node. CI rebuilds both assets from the lockfile and fails on any diff. The
former Python-string renderer and its compatibility calculation bundle were removed
after detailed/share-safe parity, packaging, privacy, performance, and rollback gates
passed.

The web offline action freezes the last successfully rendered `DashboardQuery v1`,
currently visible validated layout, and selected theme in a strict versioned envelope
after an explicit review dialog. The same-origin Next.js route receives it. The BFF
authenticates the browser session, keeps its dedicated export
credential server-side, bounds both request and response, and buffers the complete
collector result before returning a fixed-name `no-store` attachment. FastAPI creates
the file from one coherent SQL snapshot with the React renderer and removes its private
temporary after successful streaming, failure, or cancellation.

### Cutover evidence and operating impact

The final cutover was measured with the deterministic public-demo fixture (eight
conversations) on `codex-dev`, Python 3.14, after a warm dependency sync. Five
sequential generations were compared on the revision immediately before and after the
renderer switch:

| Measure | Classic baseline | React/Tailwind | Impact |
| --- | ---: | ---: | ---: |
| Median generation wall time | 0.486 s | 0.489 s | +0.6% |
| Self-contained demo HTML | 67,522 bytes | 236,466 bytes | +168,944 bytes |
| Python dashboard source | 61,674 bytes | 26,144 bytes | -35,530 bytes |
| Packaged compatibility calculation asset | 18,563 bytes | removed | -18,563 bytes |

These figures are a reproducible comparison fixture, not a production latency promise.
The React bundle adds fixed output and browser-parse overhead; SQL selection and JSON
streaming still scale with the selected rows. Existing 250,000-row, 128 MiB scalar,
128 MiB HTML, 60-second API export, and single-concurrent-export ceilings are unchanged.
Operators should narrow large time windows before changing those safety bounds.

The cutover has no schema, snapshot, or API-contract migration. Rollback means running
the preceding application version against the same supported database schema; it does
not require a data downgrade. Node remains a build-time dependency only. Installed CLI
exports, FastAPI exports, and downloaded files remain autonomous and require no Node or
application server to open.
Each file starts with the reviewed theme, applies the shared registry and relative grid
composition, and declares a deny-by-default CSP with `connect-src 'none'`. Offline
selectors refine the already copied bounded dataset rather than issuing server queries.

## Adapter qualification

Adapters are introduced one at a time because local data formats are undocumented or
can evolve independently. Each adapter must have synthetic fixtures, format detection,
privacy tests, and a documented support level before it appears as supported.
The central registry also records its qualified provider or schema version, UTC date,
format, synthetic fixture, primary provenance, and known limits. A weekly scheduled
check fails when any qualification is older than 90 days. This is a maintenance
signal, not runtime telemetry: qualification metadata and fixture paths are never
included in provider diagnostics, snapshots, storage, APIs, exports, or logs.

Timestamp fields are canonical fixed-width UTC strings after strict snapshot
validation and schema revision `0003`. Reporting and retention bind values in the same
form and use direct indexed predicates with explicit null branches. The representation,
migration, and rollback boundary are documented in
[ADR 0002](decisions/0002-canonical-utc-timestamps.md).

The bounded chart calculations and identical online/offline rendering semantics are
defined by [ADR 0006](decisions/0006-bounded-dashboard-chart-catalog.md). Daily attribution
uses UTC and never guesses timestamps for aggregate provider counters.

### Rate limit sample ownership

Schema-6 snapshots may carry rate limit observations with the selected conversation
copy. The record budget, partial splitting, retries, and signed-file bounds include
these samples. The collector stores them in the conversation transaction and deletes
them with the conversation on retention. The terminal block report reads them from
the same database snapshot as local call activity. See
[ADR 0013](decisions/0013-rate-limit-samples.md).

### Local statusline quota observations

Revision `0014` adds a separate local statusline quota table to SQLite and PostgreSQL.
It has no foreign keys. A composite primary key keeps the first sample per window
and UTC minute, and an observation timestamp index supports the 90-day purge.
The statusline attempts the write only against an existing local SQLite database,
after flushing output and with SQLite lock waits disabled. An elapsed-time check
skips or rolls back an expired write before commit. The deadline cannot interrupt
filesystem calls already in progress. The block report reads these observations
independently of conversation activity. Snapshot transfer and sync
exclude the local table.

Upgrade the package and migrate an existing database before enabling recording.
Without the table, statusline still renders and skips recording. Older releases
that validate schema revisions require their known schema to use a migrated database.
Downgrading to `0013` permanently drops the local observations and preserves the
conversation-backed quota samples and Git activity counters.

### Git activity counters

`git_activity` reads selected work tree roots with an inert, bounded git invocation and
emits content-free commit records keyed by project label and a truncated commit
fingerprint. Schema-7 partial snapshots carry them under the first collected provider's
envelope; splitting, signed files, extraction, and the record budget include them.
Ingestion merges each record with an order-independent join, so clones, machines,
retries, and replay order converge on one row. `report git` joins them with the daily
usage report by project and local day. See
[ADR 0014](decisions/0014-git-activity-counters.md).

# Privacy and security boundary

CLI Consumption measures activity; it does not archive conversations.

The standalone renderer receives exactly the minimized dashboard dataset described
below. Its JavaScript and CSS are compiled locally, embedded in the HTML, and contain
no credential, environment value, provider file, request primitive, or external asset.
The React renderer adds no storage or API surface; filters and theme live only in the
open document. Detailed HTML still discloses approved project, machine, model, tool,
role, and timestamp metadata to anyone holding the file. `--share-safe` continues to
pseudonymize or coarsen those fields and is the appropriate controlled-sharing mode.

## Allowed data

- Provider, source-machine label, project category, and stable provider IDs
- Conversation and turn timestamps, status, and durations
- Model identifiers and token counters emitted by the provider, including the
  provider-reported one-hour subset of a model call's cache-write input tokens
- Tool names and aggregate call counts
- Reported terminal tool outcomes and fixed format coverage from qualified
  OpenCode and Antigravity SQLite input. Normalized databases and snapshot transfers
  carry only `completed`, `failed` or an unknown value, with bounded format
  labels. OpenCode uses raw tool call IDs transiently to correlate parts within
  a message and for the conversation deduplication hash. Antigravity uses the
  recorded step index and status, and decodes only the tool name from the tool
  metadata. Tool arguments, results and error text are discarded. Detailed
  CLI and authorized API output exposes aggregate counts and rates, which
  can reveal operational activity. Share-safe reports, dashboard datasets,
  standalone HTML and CSV omit these fields. Retention deletes the outcome
  with its call.
- Whitelisted work-item categories, normalized technical status, and timing
- Model input-to-context-window samples and bounded provider configuration labels
- Timestamped compaction counts without replacement content or window identifiers
- Provider-reported quota window slot, duration, percentage used, observation and
  reset timestamps, and coarse limit reason and spend-control state. These samples
  travel in signed snapshots and sync requests. The detailed terminal block report
  displays quota details with the provider and source-machine label. The detailed
  dashboard dataset and offline HTML can expose a bounded snapshot of active
  time-based windows and heuristic activity blocks. It includes the report time,
  provider and machine labels, window slot and duration, start/end timestamps,
  percentage used, local tokens per minute and projected exhaustion when available.
  Active windows can begin before the selected period. These figures can disclose
  usage outside the collector and precise work patterns. Raw samples, individual
  observation timestamps, limit reasons and spend-control states are excluded.
  HTTP dashboard and export requests require an authenticated read to include it,
  even on loopback. Share-safe dashboard datasets and HTML omit the entire snapshot,
  including heuristic blocks. CSV continues to omit quota data. The collection path
  discards account, plan, limit name and ID, model alias, credit balance, and
  individual spend details.
- Metadata-only subagent relationships, normalized roles and status, timing, and token
  counters; provider nicknames are not retained
- Git commit counters from explicitly selected repositories, described under
  [Git activity counters](#git-activity-counters)
- Content hashes and event counts used only for deduplication
- Disposable local SQLite file-cache fragments contain the existing minimized
  snapshot record fields and malformed counts, plus salted hashes of file
  identity, content, and collection parameters. They contain no raw provider
  paths or events and are excluded from CSV, dashboards, snapshot files,
  database-to-snapshot extraction, API responses, and network transfers.
- One SHA-256 digest per model call of the provider name and either the response and
  request identifiers and call position (Claude Code), the turn identifier and
  cumulative usage counters (Codex), or the response identifier, model, and token
  counters (OpenHands), used only to count a replicated response once;
  raw response identifiers are not stored and the digest is not exported
- Internal provider/source-machine scope rows and lock counters used only to serialize
  subagent graph freshness decisions; these rows are not exported
- One bounded, content-free dashboard composition and non-sensitive CAS revision for
  the mono-operator deployment; its internal owner key, canonical JSON, and revision
  are not reporting data or exports

`retry-links` inspects explicitly selected local Copilot journals. Its
transient correlation data includes the source version and `producer`,
event `id` and `parentId`, event and owner scope (including
`detachedFromSpawningParentSessionId`), episode, attempt, turn and call
identifiers, ordinals, relation, terminal state, `status`, `reason`,
`disposition`, and `reviewIncomplete`. The command publishes counts and
coverage and discards the correlation data after the scan. Normalized
snapshots, databases, reporting responses, share-safe datasets and exports
contain no retry data from this command.
[Retry qualification](retry-link-qualification.md#data-boundary).

## Prohibited data

- User prompts and assistant responses
- System or developer instructions
- Tool arguments, command lines, patches, and tool results
- Environment variables, credentials, access tokens, and authentication files
- Complete raw provider events or arbitrary metadata blobs
- Commands, exit output, file-change details, MCP arguments/results, and item content
- Raw rate-limit, credit, plan, or spend-control payloads
- Original working directories and rollout paths in shared exports
- Commit identifiers, commit messages, file names, branch and tag names, remote URLs,
  author names, and the local `user.email`
- Provider-supplied subagent nicknames and arbitrary role, status, or source labels

Adapters may inspect a working directory transiently to apply an explicit project
mapping, but persistence records only the resulting project label and mapping source.
Tool arguments may be inspected transiently to identify nested tool names, but the
arguments themselves are discarded.

Local provider discovery reads supported directory and database overrides only to locate stores.
It discards the values and the resolved paths at the collection boundary. Diagnostics
identify the provider and use a fixed code for an unavailable configured source.

Work-item records are reduced to a fixed category, optional constrained tool name,
normalized technical status, relationship keys, and timestamps or durations. Error
objects, exit output, commands, paths, patches, messages, and item-specific payloads are
discarded. Context samples persist only the latest model-call input-token count and the
reported context-window size; cumulative payloads and rate-limit metadata are ignored.
Turn configuration labels accept only bounded identifier-like values. Snapshot
validation rejects unknown fields, unknown work categories, arbitrary roles or
statuses, malformed timestamps, inconsistent token compositions, out-of-range
counters, unconstrained analytics labels, broken relationships, snapshots above
250,000 records, and snapshot API requests above 32 MiB before opening a transaction. Errors
use generic codes and do not echo rejected values. The supported snapshot schema range
(1 to 8) is advertised by the collector capabilities endpoint so an incompatible client
can stop before upload. Schema 2 adds the optional cache-write duration counter.
Schema 4 adds the adapter normalization version per conversation, a bounded integer
sent in snapshots and stored in SQL for replacement decisions. Reports, CSV, and
dashboards omit it.

Signed offline snapshot files contain exactly one or more instances of that existing
snapshot schema plus a fixed format name and version. Their Ed25519 signature protects
integrity and authenticity, not confidentiality: provider and machine labels, project
names, stable IDs, model and tool names, timestamps, token counters, statuses, and
activity aggregates remain visible to anyone who obtains the file. Private-key bytes
are read only to sign and are never written to the envelope, database, output, or log.
Verification occurs before bounded decompression and strict parsing. Signed files are
capped at 64 MiB, with 256 MiB decompressed, 64 snapshots, and 250,000 normalized
records in total; malformed inputs and key failures produce fixed error codes without
paths, payload values, or key contents. Newly created files use private permissions,
but operators remain responsible for trusted public-key distribution, key rotation,
access controls, retention, and secure deletion of transferred copies.

The collector transiently reads an optional `X-Request-ID` only when it matches a
bounded identifier grammar and otherwise replaces it with a generated identifier.
The identifier is returned as a response header and may appear in structured
application error events, but it is never persisted in the usage database or exports.
Those events contain only fixed event and error codes, constrained HTTP methods,
static route templates, and coarse allowlisted exception types. They exclude request
and response bodies, arbitrary headers, authentication tokens, URLs and query
strings, database URLs, paths, exception messages, and tracebacks. Uvicorn access logs
are disabled by the `serve` command; independently configured reverse-proxy logs stay
outside this application's retention boundary. A final ASGI exception boundary sits
outside FastAPI and consumes framework-re-raised request exceptions, preventing
Uvicorn's error logger from independently writing their messages or tracebacks.

Idempotent sync uses a separate client-generated canonical UUIDv4. It is unrelated to
provider content, machine paths, labels, and the request-correlation identifier. The
collector persists only that opaque UUID and its ingestion-run foreign key in an
internal `sync_receipts` table; it is absent from CSV, dashboards, API error bodies,
and logs, and retention deletes it with the associated ingestion run. Capabilities
are negotiated once per endpoint. Retries are limited to three attempts and are
enabled only when the collector advertises this receipt mechanism, so a legacy server
is never retried after an ambiguous transport failure.

`upload-db` uses a distinct content-bound UUIDv4 derived from a domain-separated digest
of each canonical minimized snapshot. This lets separate invocations resume safely and
lets richer snapshots replace older copies without duplicating identical uploads. The
key discloses equality of identical provider fragments to the collector, which already
receives those fragments, but reveals neither their content nor the local database path.
It is sent only in the idempotency header and is never printed or logged. Receipt
capability is required before the first upload.

Sync automation output contains only provider names, opaque ingestion-run IDs,
received/written/skipped counts, local malformed and duplicate counts, bounded status
labels, and fixed error codes. Partial multi-provider results preserve successful
entries without including remote response bodies or exception text. Strict mode
refuses every upload before creating the HTTP client when any local snapshot reports
malformed records. Paths, snapshot payloads, tokens, provider record values, and
collector error details are excluded from both human and JSON output.

Read-only database extraction reconstructs only the existing strict snapshot-schema
fields. It keeps the approved detailed operational labels, stable provider-qualified
IDs, content hashes, relationships, token counters, statuses, and timestamps because
the receiving ingestion path needs them for deterministic replacement. It excludes
the SQLite file and sidecars themselves, database paths, Alembic state,
`ingestion_runs`, replay receipts, subagent-scope locks, SQL metadata, and exception
text. A SQL byte/row preflight runs before values are materialized, the reconstructed
payload is validated again, and every failure exposes only a fixed code. Project and
machine labels plus activity timestamps remain private operational disclosure; this
transfer is minimized, not anonymous.

A budget check reads its bounded local configuration and normalized usage
metadata. Selectors and the configuration path stay local to the check. Detailed
output reports only numbered rules, fixed metrics and statuses, calendar dates,
thresholds, aggregate token counts or estimated cost, and bundled pricing metadata.
Unavailable and partial values are omitted from comparisons and appear as
`null` in JSON. Share-safe output removes the per-rule data and exposes only the
overall status and fixed report metadata. That status can still disclose a
threshold event. Errors use fixed messages and codes. Budget rules and results
are neither stored in the usage database nor sent to a collector. The documented
hook ignores its input and returns only fixed messages to the caller.

## Git activity counters

Git is read only when the operator passes `--git-repo PATH` or `--git-activity` to
`collect`, `snapshot create`, or `sync` ([ADR 0014](decisions/0014-git-activity-counters.md)).
Each stored commit has exactly these fields:

| Field | Source | Enabled by | Retention |
| --- | --- | --- | --- |
| `project` | the `--project` label covering the repository, otherwise the last segment of `remote.origin.url` without `.git` | `--git-repo` or `--git-activity` | until `retention` removes the commit |
| `fingerprint` | first 32 hex digits of a domain-separated SHA-256 of the commit identifier | same | same |
| `committed_at` | committer date, truncated to the UTC hour | same | `retention --keep-days` compares it with the cutoff |
| `additions`, `deletions`, `files_changed` | `git log --numstat` totals | same | same as the commit |
| `author_identity` | author email: `hmac-sha256:` and an HMAC keyed by `CLI_CONSUMPTION_IDENTITY_KEY`, or `raw:` and the email | `--git-identity hmac` or `--git-identity raw`; absent by default (`off`) | same as the commit |

The commit identifier, message, file names, branch, tag, and remote URL are never
stored, logged, printed, or transferred. File paths cross the collector process only
as opaque bytes inside the `--numstat` stream and are discarded while it is parsed.
Scheme, credentials, host, owner, query, and fragment of the origin URL are dropped
while deriving the label. The local `user.email` is read to keep the user's own commits
(`--git-authors mine`, the default) and is compared in memory only. Author names are
never read. A raw identity is kept only for an email with exactly one `@`. The HMAC key is read from the environment, must hold at least 32 bytes, and
is never stored, printed, or sent. An HMAC pseudonym is stable for one key, so anyone
holding the key and a candidate email can confirm it; a raw identity is a personal
email and should be enabled only with the consent of the people concerned.

The fingerprint lets a commit seen from two clones count once. It is not reversible
from the database, but a holder of the repository can match it to the commit. Hour
truncation keeps daily activity visible while hiding exact commit times.

The counters travel in signed snapshot files, sync requests, and `upload-db`
extraction as `git_commits` records. CSV exports, dashboards, and the reporting
API omit them. `report git` shows them per project and local day next to the usage
of the same projects. Collection output adds only the number of repositories read and
commits found, per-code skip counts (such as `git_repository_untrusted` or
`git_origin_unavailable`), and a bounded flag; it never echoes a path, label, or git
error message.

Repositories are untrusted input. The collector runs git with a minimal environment
and no system or global configuration, disables hooks, `core.fsmonitor`, pagers,
external diff and text conversion drivers, signature verification, the mailmap, lazy
fetching of a partial clone's missing objects, and every transport protocol, closes
standard input, discards standard error, bounds time and output, and skips repositories
whose directories, including the git directory a `.git` file points to, the current
user does not own. Git's `safe.directory` protection is never widened. The user's
email is read only from the global configuration and its includes, never from the
repository's own configuration.

## Threat model

Provider files and incoming API payloads are untrusted. Parsers must tolerate malformed
records, constrain accepted fields, and never evaluate embedded content. The API uses a
constant-time bearer-token comparison when authentication is configured and refuses an
unauthenticated non-local bind through the CLI.

Local parsing caps monolithic JSON files at 64 MiB, JSONL files at 256 MiB with an
8 MiB per-line limit, 512 MiB of actual provider-file reads, and candidate discovery at
10,000 entries per provider collection. Provider files must be regular files and
direct symlinks are refused. Readers verify the descriptor's type and identity
before reading. Untrusted provider SQLite inputs
share 512 MiB cumulatively across databases and active WAL, SHM, or rollback-journal
sidecars, 250,000 selected rows, 8 MiB per structured field, and 256 MiB for structured
fields. SQLite length preflights apply before values reach Python. Database and sidecar
identities and growth are checked around extraction while retaining live WAL support;
the residual transient-mutation race is documented in the architecture. The
normalized snapshot remains capped at 250,000 records during construction. Limit
failures expose only generic codes, never paths or record content. The sync client
requires HTTPS beyond loopback unless the operator uses the explicit
`--allow-insecure` override.

Incremental collection, forced with `--incremental` or switched on automatically when
an incremental-capable provider exceeds an aggregate limit, resets aggregate
candidate, actual-read, and normalized-snapshot counters only at deterministic batch
boundaries. It never resets the per-file, per-line, file-identity, file-type, symlink,
SQLite-field, or single-conversation protections, and a separate 10,000-batch ceiling
bounds one command. The overflowing first attempt is discarded in memory before any
write. Non-strict batches commit independently and fixed failure output reports only
aggregate completed-batch counts. Strict mode first serializes up to 4 GiB of validated
normalized metadata—not provider events, prompts, responses, or paths—into a private
temporary directory with private files, ingests only after every batch passes, and
removes the staging directory on every exit. Machine-readable output adds only a fixed
`incremental_trigger` label, a per-provider `batched` boolean, and aggregate counters,
including `oversized` for skipped files over a per-file limit. A skipped file is never
read past its limit, and its name, path, and identifiers are never reported.

Batched `sync` and `snapshot create` transfer the same normalized metadata as one
snapshot, split into partial snapshots that add only a boolean `partial` flag. Split
parts and numbered snapshot files never carry paths; part envelopes add only a random
set identifier, a part number, and a final flag. `snapshot ingest` reports only
counters per snapshot. Staged parts live in a private
directory beside the output with private file modes and are removed on every exit.
Batched `sync` output adds only request counts. `providers` diagnostics add only
fixed `issues` labels.

Before Claude Code batches are formed, an identity pass reads each transcript only
until it finds the provider session and agent identifiers used for duplicate
selection, under the per-file and per-line limits. It keeps in memory only paths and
those identifiers, which serve only to group transcripts and are never persisted,
logged, or emitted.

Incremental Codex collection does not read or replace SQLite subagent relationships.
Conversation batches explicitly suppress authoritative subagent-scope replacement, so
a partial run, a stale copied source, or an interleaved writer cannot erase a previously
validated graph. Both Claude Code collection modes store the same metadata-only
relationship fields. The stored child conversation determines when they are replaced.
When the provider removes a source transcript, its stored relationship remains
available alongside the child's usage metadata.

A normalized database selected for snapshot extraction is also untrusted. Extraction
requires the exact current revision and physical layout without running migrations,
uses an explicit read-only transaction that includes live committed WAL data, and caps
the selection at 10,000 conversations, 250,000 records, and 128 MiB before reading its
rows. Strict snapshot validation rejects invalid identifiers, relationships, token
composition, timestamps, models, and labels after reconstruction. Tests place a
synthetic secret in excluded ingestion, receipt, and scope rows and assert that it is
absent from snapshots, errors, and logs.

Database upload output contains only provider names, bounded status labels, fixed error
codes, opaque ingestion-run IDs, and aggregate counts. It excludes the database path,
time-bound values, endpoint URL, token and token environment value, idempotency key,
snapshot payload, remote response body, and exception text. Default mode preserves
successful provider results after another provider fails; strict mode stops before later
providers and reports only the fixed `strict_upload_stopped` code for them.

The unauthenticated liveness endpoint does not touch the database. The unauthenticated
readiness endpoint reads only a bounded schema revision and fixed table probes. It
uses one consolidated query and a two-second application response deadline, returning
generic ready/not-ready state without database values or errors. PostgreSQL uses a
dedicated unpooled engine with startup connection, statement, and lock timeouts. At
most one daemon probe can continue after a timed-out response; concurrent probes
return not-ready without opening another connection, and shutdown does not wait for
that residual operation.
These endpoints expose process and database availability to callers and should be
scoped by network policy even though they disclose no usage metadata.

An exported database still reveals work patterns, model choices, project names, and
activity times. Treat it as private operational data. Restrict filesystem and database
access, use TLS for remote collection, rotate tokens, and define a retention policy
appropriate to the environment.

The self-contained dashboard embeds only the normalized fields needed for its charts
and filters. It replaces conversation and turn identifiers with document-local numeric
keys and excludes provider IDs, content hashes, source values, project mapping sources,
subagent nicknames, and ingestion-run IDs. Derived rates, percentiles, tool categories,
and period comparisons are computed inside the document. The usage-signal capability
metadata contains five fixed keys and only canonical provider names already present in
the dataset. Adapter declarations describe which signals a provider can supply
independent of recorded activity. Project names, machine labels, model names, tool
names, roles, token counters, statuses, and activity timestamps remain private
operational metadata.

The normal `export` command writes only the HTML dashboard; detailed CSV tables require
the explicit `--csv` option. `export --share-safe` rejects that option. Within its HTML
document, machine, project, model, and subagent-role labels are replaced with local
aliases; tools are reduced to broad categories; timestamps are rounded to UTC days;
and the comparison table hides cohorts smaller than five closed turns. The underlying
pseudonymized per-turn rows remain embedded so local filtering works. Provider names,
daily activity, durations, counts, token counters, configuration labels, statuses, and
aggregate work patterns remain disclosed. Share-safe is a minimization profile, not
anonymization.

The reporting API uses the same minimized row contract behind scoped FastAPI bearer
credentials. The ingestion credential never gains read access implicitly, and export
requires a credential carrying both `read` and `export`. Next.js is a server-side BFF
and never receives a database URL or exposes FastAPI credentials to the browser. Reporting
requests place filters in bounded POST bodies rather than URLs; responses replace SQL
and provider identifiers with response-local keys or integrity-protected opaque
references. Stable IDs, content hashes, source values, mapping sources, receipt keys,
scope rows, prompts, responses, tool arguments, raw events, credentials, paths, and
arbitrary metadata remain excluded. The exact fields, scopes, limits, cursors, generic
errors, compatibility rules, and residual disclosures are recorded in
[ADR 0004](decisions/0004-persistent-dashboard-contracts.md).

Local `serve --front` extracts the bundled production Next.js runtime into a private
temporary directory and removes it at shutdown. It binds the dashboard only to
loopback, generates transient scoped API and session credentials when they were not
configured, and never prints those values. The child process receives only required
dashboard configuration plus a small allowlist of process-runtime variables; unrelated
environment values and the database URL are not forwarded. The visible startup output
discloses only the configured local dashboard origin. The dashboard password is read
from its dedicated environment variable or a hidden terminal prompt and remains an
independent credential.

The persistent dashboard renders project, machine, provider, model, tool, role, status,
timestamp, token, and workflow aggregates only after authentication; those values
remain private operational metadata. Its URL may contain the selected period and UTC
date bounds, which can consequently reach browser history or an explicitly enabled
access log, but never operational labels, opaque conversation references, or cursors.
The BFF uses an eight-hour signed HTTP-only, same-site session cookie and stores no
collector token or session value in browser storage. Only the theme preference is kept
in local storage. Login and reporting mutations require an exact configured origin;
responses are `no-store`, bodies are bounded, and upstream response bodies, exception
text, credentials, and request values are reduced to fixed generic errors. The server
still receives selected operational labels in POST bodies and returns them to the
authenticated browser, so TLS, log minimization, session-secret rotation, workstation
access control, and an appropriate collector retention policy remain operator duties.

`DashboardLayout v1` contains only registered widget types, identifiers derived from
the type (`type` or the bounded structural form `type-N`), bounded grid
coordinates/sizes, and closed configuration objects. Its identifiers cannot be used as
free-form labels. It cannot contain operational labels, filters, dataset rows, prompts,
responses, tool arguments, paths, credentials, or provider payloads. One canonical
preference is stored for the deployment's current
mono-operator authentication model; its fixed internal owner key is never exposed.
Malformed writes return a fixed error, while an unknown retired widget is discarded on
read. The internal table is excluded from snapshots, CSV, reporting datasets, and logs.
Only the validated content-free layout structure is embedded in detailed and share-safe
offline dashboards so both renderers preserve the same composition. Saving or resetting
uses a separate server-side `layout` credential. Persistence and HTML generation each
revalidate a detached dump at the sink, so mutation of an already constructed model
cannot bypass the closed contract or race the emitted document.

The layout revision is an internal bounded counter with no conversation-derived
meaning. The API exposes only a quoted opaque ETag derived from that counter, never the
counter, owner key, or layout JSON in an error or log. Browser drafts and their bounded
undo history stay only in React memory: they are absent from local/session storage,
URLs, reporting queries, HTML exports, logs, and datasets. Conflicts, malformed
preconditions, unavailable persistence, and invalid moves use fixed messages without
reflecting request values. The only changed surfaces are the internal SQL column,
layout response ETag, same-origin `If-Match` request header, authenticated edit UI, and
synthetic fixtures; CSV, normalized snapshots, offline HTML, and provider ingestion are
unchanged.

Offline downloads freeze the last successfully rendered bounded POST query, the
content-free visible layout, and a `light` or `dark` theme after a pre-export review.
The review exposes counts rather than selected operational labels. The strict envelope
contains no revision, ETag, owner key, cookie, endpoint, widget state, or credential.
A dedicated server-side token
carrying `read` and `export` never reaches browser state or the generated file. The BFF
buffers at most 128 MiB before sending any HTML, uses fixed generic errors and
`no-store` headers, and recommends narrowing an oversized selection. FastAPI writes a
mode-0600 temporary, renders from one coherent SQL snapshot, and removes the temporary
after success, error, or client cancellation. The resulting HTML remains a portable
copy: detailed exports disclose the selected operational metadata, while share-safe
exports retain the documented aggregate-disclosure boundary.

The completed file embeds its detached layout and theme, so it never reads the
database or preference again. Its CSP denies connections, objects, base URLs, and form
submissions; the runtime contains no fetch, socket, beacon, dynamic import, or remote
asset path. Retired widgets are dropped before strict validation, while an otherwise
incompatible stored layout resolves to the fixed safe default without reflecting
rejected values. Owned mode-0600 temporaries are allocated only after the single export
slot is acquired and are cleaned after success, failure, or cancellation.

Dashboard generation first evaluates only aggregate row counts and scalar byte
lengths for the selected report. These internal estimates are not exported or logged.
The command refuses selections above 250,000 rows or 128 MiB of selected scalar values,
bounds its required local-key and alias indexes, and charges every JSON/HTML chunk
before writing up to 128 MiB. It never materializes the full report or document in the
production path. The index budget charges persistent Python object allocations before
insertion and avoids set-and-sort duplication for project, machine, and role aliases;
it reveals no labels because only its private byte counter is retained. Its public
limit error is generic and recommends a bounded time
window without echoing project or machine labels, identifiers, paths, or other database
values. Reporting pagination keeps stable internal membership and database identifiers
only in bounded, expiring process memory; external cursors and conversation references
are random opaque handles. Responses use `Cache-Control: no-store`, and validation,
authorization, cursor, limit, timeout, busy, and database failures expose fixed codes
without request values or exception text. `--json` returns only a deterministic error code and generic hint. Atomic
replacement prevents a failed generation from truncating a previous dashboard. Each
CSV also replaces its own previous file atomically, but CSV files remain separate
detailed exports and earlier tables may have been replaced before a later table or
dashboard failure. Replacement preserves an existing CSV's file mode; new CSV files
retain private temporary-file permissions.

## Terminal reports

`report` and `quick` print aggregates computed from the normalized database by the
shared `usage_report` layer. Their text and versioned JSON outputs contain only view
and timezone names, the selected window, period keys, provider names, project,
machine, and model labels, session numbers and start times, token counters,
conversation, turn, and call counts, cache rates, token-semantics labels, and fixed
flags. They never include conversation, turn, or provider identifiers, content
hashes, source values, mapping sources, database or provider paths, environment
values, or exception text. Session numbers are local to one output. Errors use fixed
codes without echoing rejected values; database URL, filesystem, migration, and
ingestion failures are reduced to `database_unavailable` before any SQL statement,
bound parameter, or path can reach output. Before printing, the terminal renderer replaces
control and format characters in stored labels so database values cannot emit escape
sequences; JSON escapes them. Colors are only presentation and are disabled for pipes
and `NO_COLOR`.

`cache_coverage` is the fraction of reported input tokens attributed to calls from
providers that report cache reads. It is `null` when no positive input total is
available. The denominator for `cache_rate` is the covered input, given by
`tokens.input × cache_coverage`. The rate is `null` when that total is zero. The fixed
`partial-cache` flag marks a rate that excludes calls without cache measurements.
Terminal insights expose the same fraction as `indicators.cache.coverage` and the flag
as `indicators.cache.partial`. Each model and project cache row carries its own
`coverage` and `partial` values, including the aggregate row for the remaining labels.
The dashboard derives these values from the token counters and provider capabilities
already in its dataset. The coverage and flags contain aggregate values only.

`--share-safe` reuses the dashboard's share-safe aliases for project, machine, and
model labels (including filter values echoed in JSON), selects and groups activity on
UTC days like the share-safe dashboard, prints session dates without times, and
rounds the JSON window to UTC days. Provider names, daily activity, counts,
and token aggregates remain visible, so share-safe output is minimized, not anonymous.
Detailed output discloses the same operational labels and timestamps as a detailed
dashboard. `quick` writes the default normalized database in the current directory
and reports collection outcomes with the existing fixed provider messages and the
same aggregate batch counters as `collect`, never source paths. Its automatic switch
to bounded batches uses the collection path and limits described above. Token counters are usage metadata, not billing data.

`report` and `quick` add an estimated cost at public API list prices to each row and
total ([ADR 0008](decisions/0008-estimated-cost.md)). It is computed at read time from
the model name and the already reported token counters of each call, never stored,
and labelled in every human and JSON output as an estimate, not an invoice. The JSON
adds only the amount, the priced and unpriced call counts, and the pricing currency,
version, effective date, and override version; it adds no label, identifier, path, or
timestamp, so share-safe output keeps its pseudonymized labels. A `--pricing` override
file is read locally as untrusted input: bounded to 256 KiB, regular files only,
strictly validated, and reduced to fixed error codes that never echo its path or
content. Terminal reports and CSV expose the validated override version and
estimates computed with the override. Detailed HTML can also carry override
rates for routing, as described below. Pricing makes no network request.

Dashboards, the reporting API, and CSV exports carry the same read-time estimate. The
dashboard dataset adds `meta.pricing` with exactly `currency`, `version`,
`effectiveDate`, and `overrideVersion`; `estimatedCost` on each model call; and
`estimatedCost`, `pricedCalls`, and `unpricedCalls` on each conversation. The reporting
API's dashboard, conversation-list, and conversation-detail responses return those
fields unchanged, and the list and detail responses add the same top-level `pricing`
object. A dataset produced for a model filter adds `meta.selectedModels`, the
selected model names (their `model-N` aliases in share-safe output), so an exported
dashboard opens on the model it was exported for. `model_calls.csv` adds `estimated_cost`, `pricing_currency`,
`pricing_version`, and `pricing_override_version`. An unpriced call is `null` in JSON
and an empty CSV cell, never `0`. Each call is priced from its raw model name before
share-safe pseudonymization, so a share-safe dashboard shows the same amounts with the
same `model-N`, `project-N`, and `machine-N` aliases. Because an estimate is
a public price applied to visible token counters, a recipient can compare the ratio
with public price lists and may narrow down which vendor model family a pseudonymized
model belongs to; share-safe output remains minimized, not anonymous.

For routing simulation, the detailed dashboard API and HTML include
`meta.routingPrices` with rates and long-context thresholds keyed by public pricing
catalogue names and observed model labels, and `routingCacheWrite1h` with the
positive one-hour cache-write subset of priced calls. Public targets use bundled
rates by default. Detailed HTML embeds local override rates and tier thresholds
only for labels with calls in the export selection. When local prices are used in a
date-bounded export, both the local rates and the one-hour counter require a call
timestamp inside the window, even when a conversation overlaps it.
The reporting API uses bundled pricing. Rate entries contain pricing values and
tier thresholds. The pricing alias index, source metadata, and override paths
stay local. Share-safe dashboards
omit both fields to avoid adding a price fingerprint to model pseudonyms.
Simulation inputs and results stay in page memory. CSV, conversation detail,
normalized storage, snapshots, and logs receive no routing fields.

`report git` adds the same notices plus a correlation notice: commits and usage are
matched by project label and local day, are not attributed to agents, and are not a
productivity measure. Its JSON uses `cli-consumption/git-activity-report` schema
version 1 and contains only project labels, local days, commit, line, file, and
conversation counts, token totals, estimated costs, and their ratios.

`report insights` and the dashboard's Usage insights widget compute shared counts,
token sums, and ratios at read time from the dashboard dataset fields. The fields
include provider names, model and project labels (or share-safe aliases) in bounded
cache breakdowns, and UTC week start dates. The terminal's routing what-if also uses
the two model names supplied on the command line, call counts, and estimated amounts.
Detailed terminal insights and the read-scoped tool outcomes API derive aggregate
counts, projection coverage, and a failure rate from `tool_calls.outcome` and
`tool_calls.outcome_source`, added by migration 0017 as described in
[Allowed data](#allowed-data). The detailed persistent dashboard receives only the
rate, counts, and fixed projection categories from that route. These aggregates
can reveal patterns of tool activity in the selected window and filters.
Share-safe reports, dashboard datasets, standalone
HTML, and CSV omit these outcomes and coverage. Dashboard datasets carry
`meta.insightSignals`, that lists, per signal, which providers already present in the
selection record it anywhere in the database; it carries provider names only, never
counts, periods, projects, machines, or providers outside the selection, and, in
share-safe output, no tool-run evidence. Tool names are read only to compare consecutive
calls inside one turn; no tool name, identifier, path, timestamp finer than a UTC week,
or content reaches an insight output, and the indicator is disabled in share-safe
output, where names are already replaced by categories. Model names given to
`--route-from` and `--route-to` are validated against a strict pattern before use and
never echoed in errors. Every insight output states that the indicators are
correlations from metadata, not a measure of quality, productivity, or billing.

## Claude Code status line

`statusline` treats the JSON that Claude Code writes on stdin as untrusted input. It
reads at most 256 KiB, decodes it strictly as UTF-8 JSON without duplicate keys or
non-finite constants, and rejects documents nested deeper than 16 levels or holding
more than 20,000 values. Any violation is handled like an empty input. By default the
command uses only `session_id`, `transcript_path`, and the percentage and reset time of
the five-hour and seven-day `rate_limits` windows. Other paths, session names, model
names, repository, pull request, and Claude Code's cost figures are ignored.

By default `statusline` opens SQLite read-only (`mode=ro`, `query_only`) and discards
quota observations. The session identifier only selects stored rows through a bound
parameter. The display consists of fixed words, numbers, and times.

`--record-quotas` writes to an existing local SQLite database. It stores only the fixed
window label, validated percentage and reset, and locally generated observation time
and minute bucket. The supported windows are five hours, seven days, and the documented
gateway spend limit. No session identifier, path, workspace, account, gateway label,
period, raw monetary amount, or stdin payload is stored, logged, or echoed. The
observations expire after 90 days. Opted-in runs purge expired rows in batches, and
`retention --apply` can purge them when the statusline is idle or recording is off.

Statusline quota observations are local only. They are explicitly excluded from
snapshot extraction, signed snapshot files, `upload-db`, sync, dashboards, and
offline HTML. The snapshot schema is 8. The local `report blocks` view exposes
these observations without associating them with a conversation, machine, or
account. The separate collector
budget endpoint can publish a derived status with explicit operator authorization.

The transcript path is read only when it resolves inside a Claude Code `projects`
directory (`CLAUDE_CONFIG_DIR`, `~/.config/claude`, or `~/.claude`) at the depth Claude
Code uses, is named `<session_id>.jsonl`, and is a regular file rather than a symbolic
link or device. At most its last 2 MiB are read. From each response line the command
keeps only token counters, the model name used for pricing, the timestamp, and the
deduplication digest computed by the Claude adapter; content is parsed transiently
and discarded. Errors never reach the output: an unreadable source becomes `n/a`.

## Collector budget and quota status

The collector loads budget rule metrics, periods, selectors and thresholds, and
the evaluation timezone from an explicitly configured operator file at startup.
The evaluator uses existing call timestamps, normalized labels and counters, and
replica ownership to measure recorded usage and estimated USD. Rules and results
stay in memory. The collector adds no database or snapshot fields.

An optional quota rule reads existing normalized slot, duration, percentage,
observation and reset fields for one explicitly selected Codex source label, or
the recorded percentage and times for one local Claude Code 5-hour or 7-day
window. A Claude Code rule explicitly authorizes publishing a derived status
from the same SQLite database as the opted-in statusline. Recording alone grants
no publication permission. PostgreSQL and import-only databases provide no
Claude Code quota measurement. Windows are evaluated independently.

The dedicated endpoint requires a configured credential with database-wide
`read` access even on localhost. A detailed response contains two fixed schema
fields, a fixed usage notice, and one derived status per rule family.
The statuses can disclose that usage crossed an operator-defined threshold.
Quota percentages can reflect activity outside the collector's dataset.
The response carries no labels, selectors, thresholds, observed values, rule
identifiers or counts, timestamps, file paths or credentials.

The persistent dashboard requests this summary separately through its
authenticated, same-origin BFF. The BFF uses the read credential and returns
only the two validated statuses, with `Cache-Control: no-store`. The widget
keeps them in page memory and retains the last displayed statuses during a busy
collector refresh. Dates and filters have no effect on the summary's scope.
Sign-out or a detected session loss clears the widget and sends a fixed signal
to other open dashboard tabs on the same origin where the browser supports
cross-tab messaging. Each tab can also detect session loss on its next authenticated
request.

Share-safe requests omit the entire summary, including its status. Dashboard
datasets, standalone HTML, CSV and MCP also omit it. Configuration failures and
request errors use fixed diagnostics without file paths, configuration fields,
bearer headers or SQL parameters.

## MCP usage tools

`cli-consumption mcp` reads an existing local SQLite usage database in read-only
mode. It does not collect, migrate, inspect provider stores, or make network
requests. **The calling client sends MCP results to the model provider as part of
its context.** Use `--share-safe` to replace project, model, and tool labels with
selection-local pseudonyms. Provider names, support and token-semantics categories,
whether a provider has stored usage, UTC days, activity counts, aggregate tokens,
cache rates, and bundled list-price cost estimates remain visible.

Detailed mode returns bounded identifier-like project, model, and tool labels,
including recognized public model names with a vendor prefix. It assigns distinct
pseudonyms to unsupported labels, including paths, free-form text, and labels matching
stored usage identifiers or digests. Both modes omit
machine labels, original paths, raw identifiers, per-conversation and per-account
details, quota samples, and the inputs to rejected tool calls. The SDK's request
diagnostics are suppressed, and tool failures use fixed error codes. Results are
bounded by the date window, row limit, and serialized tool result size.

## Public synthetic demo

The repository preview is generated only by `docs/demo/generate.py`. Its provider,
machine, project, model, timestamp, token, tool, and relationship values are explicit
invented constants; it never invokes an adapter or reads provider directories. The
temporary SQLite database is created outside the repository and removed after the
self-contained HTML is written. A regression test rebuilds the HTML byte for byte,
checks privacy canaries and network primitives are absent, and validates the tracked
PNG preview. The packaging contract excludes `docs/`, tests, generated demo assets,
and every other repository-only file from wheels and source distributions.

The TypeScript workspace consumes only the already minimized, response-local
`DashboardDataset v1` contract. Its analytics package has no DOM, storage, or network
primitive and cannot open provider files or databases. Only the generated React
browser bundle and Tailwind stylesheet enter Python distributions; workspace sources,
tests, dependency caches, and ESM build directories remain repository-only. Synthetic
fixtures contain invented operational labels and assert contract rejection without
copying prompts, responses, tool arguments, credentials, paths, or stable identifiers.

Time filters select complete conversations that overlap the requested window. They do
not redact child records whose individual timestamps fall outside it; related subagent
edges can also reveal activity around the boundary. Ingestion-run rows are selected by
their own timestamp. CSV output neutralizes leading spreadsheet formula and control
prefixes with an apostrophe, but still contains detailed normalized operational data.

Provider diagnostics inspect local stores transiently and emit only provider name,
documented aliases, support state, documented token semantics, and one coarse
compatibility status. They do not persist snapshots or reveal paths, conversation
identifiers, record counts, malformed values, or exception text.

Every registered adapter has a synthetic canary regression at the extraction boundary.
Shared contract tests then check that prohibited content is absent from snapshots, SQL,
API requests and errors, CSV, HTML, logs, and malformed-input diagnostics. This layered
contract is required for every newly registered provider.

Retention removes normalized rows, not provider source files, existing exports,
database backups, database engine logs, reverse-proxy logs, or snapshots already sent
elsewhere. A dry run reports aggregate deletion counts; `--apply` is required to
delete. Operators remain responsible for retention and secure disposal of those
residual copies. Project names, machine labels, model/tool names, stable IDs,
timestamps, and activity aggregates remain sensitive wherever normalized databases or
detailed CSV files survive. Internal subagent-scope replay guards also survive
retention and retain provider and source-machine labels plus a lock counter; they are
not included in reports or exports.

Chart data is calculated in the browser from the same minimized dashboard contract; it
adds no API, SQL, log, or export fields. The calendar excludes token counters without an
attributable timestamp instead of fabricating a date. Detailed rankings may show the
already-documented operational project, provider, model, and tool labels, while
share-safe exports retain their existing pseudonymized or grouped forms. Charts never
contain prompt or response text, tool arguments, raw events, paths, environment values,
credentials, or provider payloads, and token counts are not billing data.

## OpenTelemetry metrics

`serve` accepts metric counters at `POST /v1/metrics` only with the optional
`otlp` extra and a configured `CLI_CONSUMPTION_METRICS_TOKEN` or
`--metrics-client`. JSON and protobuf
are decoded within a bounded request. Logs, events, and traces have no receiving
route. Unknown metrics or attributes are rejected with generic errors. The
[metric and attribute allowlist](../src/cli_consumption/adapters/otlp.py) admits
only the named CLI instruments and dimensions. Known exporter metadata such as
service names, OS, installation IDs, and process information is discarded. SDK
description, schema, bucket, and exemplar data is discarded as well. The
collector never logs payloads or rejected values.

| Field | Source | Enabled by | Retention |
| --- | --- | --- | --- |
| `metric_series.id` | SHA-256 over a domain tag, allowlisted instrument and counter kind, optional session fingerprint, and the derived stream key | metrics receiver | until its last interval expires |
| `metric_series.stream_key` | SHA-256 over an instrument, session fingerprint, bounded approved labels and optional normalized identities. Groups alternate token counters for one stream | metrics receiver | same as the series |
| `metric_series.provider`, `kind` | fixed normalized labels from the instrument and its finite discriminator | metrics receiver | same as the series |
| `metric_series.session_key` | provider-qualified SHA-256 of the session UUID from Claude Code or Gemini `session.id`, or Codex `conversation.id` when supplied. Raw session UUIDs are discarded after hashing. | metrics receiver, if present | same as the series |
| `metric_intervals.series_id` | series foreign key | metrics receiver | until its end precedes the retention cutoff |
| `metric_intervals.start_ns`, `end_ns`, `delta_end_ns` | OTLP epoch nanoseconds, with zero used in the delta key for cumulative runs | metrics receiver | same as the interval |
| `metric_intervals.baseline` | optional initial value from an unknown-start cumulative reset | metrics receiver | same as the interval |
| `metric_intervals.value` | nonnegative integer count, duration in milliseconds, or cost in microdollars derived from a sum or histogram sum | metrics receiver | same as the interval |
| `metric_identities.series_id`, `kind` | series foreign key and one of the three allowed identity keys | `--otlp-identity hmac` or `--otlp-identity raw` | same as the series |
| `metric_identities.value` for `user.email` | printable email, lowercased, keyed HMAC by default when opting in or plaintext in raw mode | same | same as the series |
| `metric_identities.value` for `user.account_uuid` | account UUID, keyed HMAC or plaintext | same | same as the series |
| `metric_identities.value` for `organization.id` | organization UUID, keyed HMAC or plaintext | same | same as the series |
| `metric_write_budget.client` | operator-chosen, non-secret label of the authenticated metrics client (`default` for `CLI_CONSUMPTION_METRICS_TOKEN`). Never the token or a digest of it | metrics writes | same as the bucket |
| `metric_write_budget.second`, `intervals`, `series` | server receipt time in epoch seconds and aggregate counts of newly inserted OTLP intervals and series for that client | metrics writes | expired buckets are removed on the next metrics write after their one-minute window, so a revoked or idle client's rows remain until then |
| `metric_retention.id`, `cutoff_ns` | fixed singleton and latest applied retention cutoff in epoch nanoseconds | metrics schema. The cutoff advances on `retention --apply` | until schema downgrade, to prevent late replay |

The default `--otlp-identity off` drops identity attributes before inspecting
their values. HMAC mode uses a domain and field-specific HMAC-SHA-256 of the
identity keyed by `CLI_CONSUMPTION_IDENTITY_KEY` (at least 32 bytes). This key
and the bearer tokens are supplied to the process and never stored or logged.
The authorization table keeps only a keyed digest of each token, under a random
key generated at startup. The tokens stay in the process environment while
`serve` runs. A client label links budget buckets to the operator's
naming for a client. Series and intervals carry no client label.
A pseudonym is linkable across observations under the same key. Raw mode stores
personal identifiers. Changing the setting affects new series. Existing data follows the same
retention schedule. Use operator-managed retention and backups
appropriate for precise timestamps, correlatable session IDs and opt-in
identities. Series digests can be matched against known session, metric and
dimension combinations.

The authenticated summary returns provider and counter labels, sums, and a
file-derived token total. It omits series keys, identities, timestamps and
session UUIDs. Snapshots, CSV, HTML, and existing reports, including share-safe
outputs, omit all OTLP fields. See [receiver configuration and overlap
rules](deployment.md#receive-otlp-metrics).

## Claude Code Analytics

The opt-in collector job reads daily Anthropic Console vendor aggregates. It keeps
the UTC day, sessions, added and removed lines, commits, pull requests, accepted and
rejected editing tool counts, and model-level token counters and USD cost estimates.
The estimated cost is stored as integer microdollars. These data are separate from
local usage and OTLP. Only built-in model identifiers appear in the report. Usage
from unknown model labels is grouped under `other`. The importer discards the raw
organization ID, terminal and subscription labels, remote flags, API key names,
pagination cursors and upstream payloads. The organization ID is used transiently
to check that pages belong to the same organization and to scope optional pseudonyms.
A SHA-256 fingerprint binds the database to that organization. It stays in the
database after report retention and can be matched against a known organization
ID. The admin key is sent only in the Anthropic request header and is never placed
in the database, report, or diagnostics.

The job drops actor identity by default. `import --identity` groups `user_actor`
rows by a pseudonym computed with HMAC-SHA-256 from the organization ID and
lowercased email, using `CLI_CONSUMPTION_IDENTITY_KEY`. Pseudonyms remain linkable
under the same key. `import --identity --raw-identity` stores the supplied email
as plain text in a separate identity field. API actors contribute to daily totals
in every mode and have no identity entry.

`claude-code-analytics show` reads only daily totals by default. The private
`--include-identity` option adds the identity breakdown. `--share-safe` always
omits that breakdown. Snapshots, CSV, HTML, the dashboard API, MCP, and other
reports exclude all vendor rows. A share-safe vendor report still reveals the day
and aggregate activity, which can be identifying in a small organization.

The normal `retention` command removes complete vendor days before the UTC date of
its cutoff and deletes the attached identities with them. A successful reimport
replaces the full day under the current identity mode. Disabling identity or
rotating its key affects subsequent imports. Reimport or expire previous days to
remove older identities from the database, and apply separate retention to backups
and previously shared reports.

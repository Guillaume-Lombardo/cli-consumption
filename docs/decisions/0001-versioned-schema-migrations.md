# ADR 0001: Versioned schema migrations

- Status: Accepted
- Scope: SQLite and PostgreSQL normalized storage

## Context

`create_all` can create missing tables but cannot safely evolve published columns,
constraints, indexes, or data. CLI Consumption must preserve repeatable ingestion on
both supported databases while rejecting unknown schemas rather than guessing how to
modify them.

## Decision

Package Alembic revisions with the application and upgrade the database to the known
head whenever storage is initialized. Every schema change must provide SQLite and
PostgreSQL coverage, deterministic data conversion, and an explicit downgrade boundary.

For databases created before revision tracking, inspect every recognized table before
adoption. Stamp and migrate only an exact published layout, including explicitly known
transitional layouts. Refuse databases with unknown columns, missing columns, unknown
revision heads, or revisions newer than the running application. Do not fall back to
`create_all` after a compatibility failure.

The initial baseline records the published normalized schema. The next migration
normalizes retained subagent roles and statuses and removes `agent_nickname`, which has
no required analytical purpose. Its downgrade can recreate the column only with a
content-free placeholder; it cannot recover discarded nicknames.

Revision `0004` adds internal subagent-scope coordination rows and seeds them from
existing conversation and relationship scopes. New and old application versions must
not write concurrently: older writers do not take the scope lock or apply the
conservative graph-freshness policy. Downgrade removes only this internal table and
does not alter normalized conversations or relationships. An unversioned database
whose complete `0004` layout passes the strict adoption preflight retains its validated
scope rows and is stamped directly at head. Older recognized layouts still replay the
required forward migrations.

Revision `0005` adds internal `sync_receipts` rows. Each row maps one opaque canonical
UUIDv4 to an ingestion run through a cascading foreign key, allowing an ambiguous remote
retry to return the original result without another ingestion. The table contains no
payload digest or exported analytics field. Downgrade removes only replay receipts;
normalized usage and ingestion runs remain intact. Mixed writers are still unsupported,
so deploy and initialize the server before enabling retry-capable clients.

Revision `0006` adds the internal `dashboard_layouts` singleton used for the current
mono-operator presentation preference. It contains only a fixed internal owner key and
strict canonical layout JSON. Downgrade removes this disposable preference without
altering normalized usage. As with earlier revisions, deploy the collector before the
BFF and do not run mixed-version writers during migration.

Revision `0007` adds a non-null bounded signed-bigint layout revision. Existing layout
rows start at one; downgrade removes the revision while preserving the content-free
layout JSON. The server must migrate before the BFF begins sending `If-Match`, and
mixed-version writers are not supported during this transition.

Revision `0008` adds the nullable `model_calls.cache_write_1h_input_tokens` counter.
Existing rows keep null, meaning no duration breakdown was recorded; no split is
inferred. Downgrade to `0007` drops only that column and keeps every cache-write total.
An unversioned database that matches the complete `0007` layout is stamped `0007` and
then upgraded; an unversioned partial layout that already carries the new column is
refused before mutation. The column arrives with snapshot schema 2, so the collector
must migrate and advertise that schema before clients upgrade. Older schema-1 clients
remain accepted and store null, while an older application refuses the migrated
database as newer than it supports.

Revision `0009` adds the nullable, indexed `model_calls.dedup_key` digest from
[ADR 0010](0010-replicated-model-call-deduplication.md). Existing rows keep null and
are reported exactly as before; an identical recollection of an unchanged session
fills the missing keys without replacing its conversation. Downgrade to `0008` drops
the index and the column and keeps every stored call. An unversioned database that
matches the complete `0008` layout is stamped `0008` and then upgraded; an unversioned
layout carrying only part of `0008` or `0009` is refused before mutation. The key
arrives with snapshot schema 3, so the collector must migrate and advertise that
schema before clients upgrade. Schema-1 and schema-2 clients remain accepted and store
null keys.

Revision `0011` adds `file_parse_cache`, a disposable internal table with no foreign
keys to normalized usage. The local SQLite collector stores only bounded normalized
fragments and salted fingerprints. PostgreSQL receives the same schema revision.
An exact unversioned `0010` layout is adopted before upgrading. Downgrading to
`0010` drops cache entries and preserves all normalized usage. Mixed-version writers
remain unsupported.

Revision `0012` adds conversation-owned quota observations in `rate_limit_samples`.
An exact unversioned `0011` layout can be adopted before upgrading. Downgrading to
`0011` removes the observations and preserves prior usage data. It clears sync
receipts for affected providers so the same upload can restore observations after an
upgrade. See [ADR 0013](0013-rate-limit-samples.md).

Revision `0013` adds content-free commit counters in `git_commits`, keyed by project
and commit fingerprint. An exact unversioned `0012` layout can be adopted before
upgrading. Downgrading to `0012` drops the counters and preserves all other data;
recollecting or replaying a transfer restores them. See
[ADR 0014](0014-git-activity-counters.md).

Revision `0018` adds `vendor_claude_code_daily` and
`vendor_claude_code_organization` on SQLite and PostgreSQL. The UTC date is the daily
report's primary key. Each report has required normalized totals and an optional
identity breakdown. The single-row organization table holds the Console organization
fingerprint independently of report retention. Unversioned `0017` layouts can be
adopted before upgrading. Downgrade to `0017` drops both vendor tables and preserves
other usage. Reimport retained dates to restore vendor reports after upgrading.

Schema inspection, adoption, and migration are serialized for concurrent processes of
the same application version in one outer transaction. SQLite waits at most 15 seconds
for `BEGIN IMMEDIATE`, then holds that transaction across the decision and migration.
PostgreSQL takes a database-scoped `pg_advisory_xact_lock` with a package-defined key
inside the same transaction; transaction pooling is therefore safe and commit or
rollback releases the lock automatically. Alembic joins the already active external
transaction and cannot expose an intermediate revision. Concurrent callers re-check
the revision only after acquiring the lock, so one migrates and the others observe the
result. Lock timeouts and migration failures retain the generic compatibility error.
This coordination does not make mixed application versions supported.

## Deployment and rollback

Back up a production database before upgrading. Stop or drain writers, deploy and
initialize the server first, then upgrade sync clients. Do not run mixed application
versions against a database during migration: an older writer may not understand the
new layout or replacement semantics.

Use the packaged downgrade only to a documented known revision and only after stopping
newer writers. A schema downgrade does not guarantee application-level recovery when a
migration deliberately discarded or transformed metadata. Restore the pre-upgrade
backup when exact rollback is required.

## Consequences

- Fresh, legacy SQLite, legacy PostgreSQL, and already-versioned databases follow one
  migration history.
- Unknown or locally modified schemas fail closed with a generic compatibility error.
- Releases that change storage must include migration, adoption, idempotency,
  upgrade/downgrade, concurrent initialization, and both-dialect tests.
- Operators gain automatic upgrades but remain responsible for backups, writer
  coordination, and retention of those backups.

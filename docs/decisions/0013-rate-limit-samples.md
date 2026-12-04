# ADR 0013: Rate limit observations in conversation snapshots

## Status

Accepted for G1L-659. Extends [partial transfer snapshots](0012-partial-transfer-snapshots.md)
and follows [optional identity](0009-optional-identity-and-integrations.md).

## Decision

Store up to two anonymous quota observations per Codex token-count event. The
conversation and a bounded numerical ordinal identify each observation. Each row
holds the slot (primary or secondary), duration in minutes, percentage used, observation
and reset timestamps, coarse limit reason (rate limit, credits, or usage limit), and an
optional spend-control boolean. Unknown reasons and spend-control states become null.
The duration is positive and capped at 366 days. The observation must fall within the
reported window. The adapter caps finite overages at 100% and drops invalid percentages.
At intake, normalized snapshots require a finite percentage between 0 and 100.

Only Codex's default quota is collected. The adapter discards model-specific quota
aliases and keeps no account, plan, limit name or ID, model slug, credit balance, or
individual spend limit. Stored samples have the same provider and machine attribution
as their conversation. The machine is a local collection label and does not identify a
subscription. Use cases requiring account attribution depend on a separate opt-in
identity design.

Revision `0012` adds the same indexed table to SQLite and PostgreSQL. Samples are
replaced atomically with the winning conversation copy and cascade on retention.
Ingestion checks the provider and external ID under the conversation row lock
before updating an existing copy. A first insert claims its row through the
primary key before writing child records.
A rerun of an equally complete rollout upgrades existing Codex conversations through
normalization version 3. Older clients still send usage to upgraded collectors. A
more complete legacy copy may take precedence over a less complete new copy, carrying
only the metadata it knows. Recollect the richer source with the new adapter to restore
its observations. An exact copy can restore a missing observation set even when
its normalization version is unknown. Downgrading to `0011` drops quota observations
and clears sync receipts for affected providers. The same signed file, rollout, or
sync request can restore observations after an upgrade.

Strict snapshot schema 6 adds optional `rate_limit_samples` and keeps the schema-5
`partial` semantics. Schemas 1 through 5 omit the new field. Samples stay with their
conversation through partial splitting, signed files, and SQLite database extraction.
The signed envelope formats are unchanged. Upgrade collectors and offline importers
before producing schema-6 transfers.

## Reporting

`report blocks` displays the latest active observation per provider, machine and slot.
The token rate counts deduplicated local additive calls since the window started.
The exhaustion time extrapolates from an earlier observation in the same rollout and
reported window, using the increase in quota percentage over elapsed time. It appears
only if the allowance was observed full or the extrapolation reaches 100% before reset.
There is no account-level inference across rollouts, machines, or separate windows.

For other providers with timed additive calls, the first call starts a five-hour
activity block. The next call at or after its end starts another. The active block
has a local token rate. It has no estimated allowance or exhaustion time. Providers
with untimed aggregate counters cannot support this estimate.

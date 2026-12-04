# ADR 0010: Reporting-time deduplication of replicated model calls

## Status

Accepted on 2026-10-09 by the maintainer. Implemented by G1L-642 with snapshot schema 3
and database revision `0009`. Extended to Codex by G1L-880 with Codex normalization
version 2 and no schema change.

## Context

Claude Code can copy one model response into several session transcripts, for example
when a session is resumed or forked. The copies keep the original message identifier,
request identifier, and timestamp. Counting each copy inflates token totals and, since
[ADR 0008](0008-estimated-cost.md), estimated cost.

Deduplicating during ingestion would make totals depend on collection order. Offline
copies from several machines can deliver a copy before its original. Claude Code also
deletes transcripts older than its `cleanupPeriodDays` setting, so a later collection
may only see the copy while the database still holds the original. Moving token
ownership between conversations after the fact would break idempotent replacement.

## Decision

- Each normalized model call may carry an optional `dedup_key`: a SHA-256 digest of the
  canonical provider name and the provider's response and request identifiers. Raw
  identifiers are never stored in this column. Providers that do not replicate
  responses leave it null.
- Ingestion stores every observed copy unchanged, so it stays idempotent and
  independent of order.
- Reporting, exports, and dashboards count one call per non-null `dedup_key`: the
  earliest by timestamp, then by stable conversation identifier and call sequence,
  using a window function that works on SQLite and PostgreSQL. Calls with a null key are always
  counted.
- Token totals shown for a conversation derive from its owned model calls rather
  than from stored conversation counters whenever the provider can replicate calls.
- Claude Code sidechain replays that repeat a parent message identifier are dropped by
  the adapter before storage, because they are never independent usage.
- A subagent's provider counter loses, for each key its child conversation holds but
  does not own, the tokens of the child's earliest copy of that key: the usage the
  child inherited from another conversation. Copies of a key the child owns are
  re-emissions, which a cumulative provider counter never includes.

## Consequences

Totals become order-independent and survive provider-side deletion of originals. The
schema gains one nullable, indexed column through a SQLite and PostgreSQL migration.
Reporting queries gain a deduplication step, and stored conversation token counters no
longer serve as the authoritative total for replicating providers.

## Implementation notes

- Claude Code keys each call from `message.id` and `requestId`, plus the call's position
  within the response (zero for the executor usage, then each advisor iteration). A
  missing `message.id` leaves the key null; a missing `requestId` is hashed as empty.
  Session identifiers, `parentUuid`, `isSidechain`, and `forkedFrom` are observed but
  not needed: replicated copies keep both response identifiers.
- Reporting subtracts replica copies from stored conversation, turn, and subagent
  counters instead of recomputing them, so conversations without replicas keep their
  stored totals unchanged. A conversation that holds only replicas reports zero calls
  and tokens but stays listed. SQLite sums replica token counters exactly and caps the
  removal at the maximum signed BIGINT. A larger removal already zeroes any stored
  counter. PostgreSQL compares its exact numeric sum before converting the remaining
  tokens to BIGINT.
- Rows ingested before revision `0009` keep a null key and are counted as before. An
  identical recollection of an unchanged session fills missing keys in place without
  replacing the conversation, and never changes an existing key.
- Snapshot extraction transfers every stored copy with its key, so a central collector
  applies the same choice.
- Codex keys each token count from the turn identifier active when the thread's
  cumulative usage (`total_token_usage`) first reached its value, plus the six
  cumulative counters. Legacy forks copy token counts with their turn identifiers and
  new line timestamps, and seed the child's cumulative usage; rate-limit updates and
  compactions re-emit the unchanged cumulative usage. A token count repeating the
  previous cumulative usage of its rollout takes the key of the call it repeats.
  Without a turn identifier the session identifier anchors the key; without it, or
  without a valid cumulative `total_tokens`, the key is null. Absent counters count
  as zero, Codex's serialization default. Within one rollout the original precedes its
  re-emissions, and a parent's response precedes its forked copies, so the earliest
  copy is the response itself.

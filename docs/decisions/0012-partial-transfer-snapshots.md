# ADR 0012: Partial transfer snapshots

- Status: Accepted
- Extends [ADR 0003](0003-subagent-scope-freshness.md) and
  [ADR 0011](0011-child-owned-subagent-relationships.md) to transferred batches

## Context

`collect` reads a large store in bounded batches and ingests each batch with an
empty authoritative subagent scope set. That set prevents a batch from replacing a
scope-owned graph, such as the Codex SQLite graph, which batches never read. `sync`
and `snapshot create` serialize snapshots, and the receiving collector or
`snapshot ingest` did not know a snapshot was a batch. A received Codex batch with a
richer conversation and no edges would satisfy ADR 0003 freshness and delete the
graph the collector already stores. One batch can also exceed the collector's 32 MiB
request limit, and many batches can exceed one signed file's bounds.

## Decision

Snapshot schema 5 adds an optional strict boolean `partial`, emitted only when
true. Earlier schemas must omit it.

1. A partial snapshot is ingested exactly like a batch of `collect`: with an empty
   authoritative scope set. It never replaces or deletes a scope-owned graph.
   Child-owned relationships (ADR 0011) still travel with their child.
2. A partial snapshot carrying scope-owned relationships, or ingested with a
   non-empty authoritative scope set, is rejected as `invalid_snapshot`.
3. Only a complete snapshot refreshes a scope-owned graph under ADR 0003. Batched
   transfers therefore leave the Codex graph as the last complete transfer left it.
4. A client may split one partial batch into several partial snapshots. Every copy of
   a conversation stays in one part with its child records and its child-owned
   relationships, so each part is ingested as the whole batch would be. Parts are
   bounded by the `max_request_bytes` capability, and signed files by the existing
   file bounds; a file set uses numbered `.part-NNNN` files. Each part is a
   `format_version` 2 envelope that signs its set identifier, part number, and final
   flag. A reader ingests a set only when each file stands at the name of its signed
   part, one base name holds one set and one set one base name, the parts are
   numbered 1 to n, and only part n is final, so an incomplete, mixed, reordered, or
   renamed set is refused before anything is ingested.

## Consequences

Transfers in batches are idempotent and safe to resume, and they converge with
`collect` on the same conversations and child records. A collector that only
receives batched Codex transfers keeps the graph from its last complete transfer;
complete transfers refresh it as before.

## Deployment

At this change, clients send schema 5 and refuse a collector that does not
advertise it. Upgrade collectors before clients. A collector older than this
version cannot receive any snapshot from a newer client, which prevents it from
ingesting a partial batch as a complete one. [ADR 0013](0013-rate-limit-samples.md)
extends the protocol while preserving these partial-batch rules, and
[ADR 0014](0014-git-activity-counters.md) carries git counters only in partial
snapshots.

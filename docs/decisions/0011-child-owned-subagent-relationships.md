# ADR 0011: Child-owned subagent relationships

- Status: Accepted
- Amends [ADR 0003](0003-subagent-scope-freshness.md) for Claude Code, and since
  G1L-674 for Kimi Code

## Context

Claude Code removes transcripts after `cleanupPeriodDays`. A later collection
can include a richer parent session while omitting its expired children.
Replacing the machine's graph in that case erases delegation history even
though those child conversations are still stored. Machine-level freshness also
prevents a new child from contributing a relationship when its parent is unchanged.

## Decision

Claude Code relationships belong to the stored copy of the child conversation.
Normal collection, incremental batches, and received snapshots use the same
ingestion rules:

1. A newly written child replaces all its previous relationships, including those
   from other source machines, with the relationships supplied for its new copy.
   A winning copy without a relationship removes the old one.
2. A copy with the [stored conversation rank](../architecture.md#storage)
   from the stored source machine may fill a missing relationship. It cannot change an existing
   one. This can repair relationships lost by earlier versions.
3. A stale copy or an edge without its child from the same machine cannot write
   a relationship. A child missing from the snapshot keeps its stored relationships.

The provider and external conversation ID identify the owner. Recollection keeps
the stored row ID, including IDs carried by older snapshots.

Conversation and relationship writes share a transaction. SQLite acquires its
writer lock with an immediate transaction. PostgreSQL takes a transaction advisory lock for
the provider and compares conversations under read committed isolation after that
lock is acquired. This also serializes first inserts
of the same conversation from different machines, when no row exists to lock.
Providers with scope-owned relationships continue to use ADR 0003.

## Deployment

The existing relationship rows and snapshot schemas support this policy directly.
Upgrade all writers to a database together because older releases can still
replace a complete Claude Code graph. Existing relationships are preserved at
upgrade. A missing relationship can be recovered only from a usable child copy
that carries it. Explicit database retention still uses its documented cutoff.

## Amendment: Kimi Code (G1L-674)

Kimi Code agent relationships also belong to their child conversation. Each child
agent has exactly one parent, recorded in the same session directory as its wire.
Under scope ownership, a bounded batch could neither replace the machine's Kimi
graph nor carry its edges in a partial transfer (ADR 0012), so batched and whole
collections would store different graphs. With child ownership, the adapter selects
each agent conversation copy with the storage rank and attaches the relationship
from that copy's session, so normal collection, batches, `sync`, and signed
snapshots apply identical rules. An equal copy fills a missing relationship only
from the machine of the selected copy, as rule 2 does. A whole collection does not
know which machine storage holds: when it selects an equal copy from another
machine than the stored one, only batches can fill a relationship missing from
the stored copy. Existing Kimi relationships are preserved at upgrade and follow
rules 1 to 3 from then on. Kimi normalization version 2 lets a recollected copy
replace a stored version 1 row with the same event count once; event count still
takes precedence over the normalization version. As for Claude Code, upgrade every
writer and collector of a database together: an older collector still treats Kimi
relationships as scope-owned and rejects a partial Kimi snapshot carrying one.

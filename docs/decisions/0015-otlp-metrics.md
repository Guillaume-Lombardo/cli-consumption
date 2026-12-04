# ADR 0015 — OTLP/HTTP metric counters

G1L-662 implements the OTLP portion of [ADR 0009](0009-optional-identity-and-integrations.md).

Each accepted instrument produces a nonnegative counter in a fixed unit. The
collector takes the sum from a supported histogram and discards its buckets and
exemplars. Monotonic sums and these histogram sums have two storage rules:

- Delta intervals contribute once for a given series and exact start and end.
  A replay with a different value is rejected.
- Cumulative intervals share one row for a given series and start. The newest
  end and its value supersede older observations. An equal end with a different
  value or a newer decrease is rejected. A reset begins a new run with a new start.
  For an unknown-start reset, the zero-duration baseline contributes no tokens.
  The baseline is subtracted even when it arrives after a later observation.
  A run whose start falls before the retention cutoff or collector age limit
  must restart before the collector accepts new observations.

An identified stream (session or service instance) rejects distinct overlapping
windows, including overlapping cumulative and delta exports. Native anonymous
streams can overlap because they may be concurrent exporters. Their exact
intervals still deduplicate retries. Keep their temporality stable and use a
stable per-exporter UUID in `service.instance.id` if an OTLP relay can supply it.
An export with a missing start cannot be replayed safely and is rejected.

When enabled, normalized identities partition series before interval deduplication
so two users reporting equivalent windows retain separate counters.
Collector credentials are independent of series identity. To change identity
modes or rotate the HMAC key, drain pending exports and restart senders with fresh
counter streams to avoid counting the same observations under different keys.
The summary omits identity fields.

For conflicting observations, the first writer establishes the stored delta
interval or cumulative run. A token holder who knows another client's exact
series dimensions can occupy its interval and cause later genuine observations
to fail the conflict or overlap checks. For cumulative runs, the holder can
extend the occupied window with updates to the same run. The collector has no
authenticated client identity to resolve which observations belong to that
client.

The shared credential also shares the write budget. A holder can exhaust it for
all clients. [G1L-910](https://linear.app/g1lom/issue/G1L-910/isoler-les-budgets-dingestion-otlp-par-jeton-metrics)
tracks support for multiple `metrics` tokens and a separate budget per token,
alongside the global storage caps.

Token and cost ceilings keep aggregates within signed 64-bit arithmetic. With
at most 1,000,000 intervals and the database ceiling of 10¹² per row, a sum over
all intervals is at most 10¹⁸.

Read-time matching by provider-qualified session fingerprint makes file-derived tokens
authoritative even when files arrive after telemetry. Unidentified metrics for a
provider with any file-derived conversations are shown separately with unknown
overlap. OTLP commit and changed-line counters measure agent activity.
`git_commits` measures committed history by project, with commit fingerprints
unavailable in OTLP. Reports keep the two sources separate and supply no combined
commit or line total.

Revision `0015` adds the metric tables after `0014`. Its downgrade removes only
OTLP aggregates, identity dimensions, and the OTLP retention cutoff. Upgrade the
collector first and stop older binaries before changing a shared database.
Snapshot schema 7 carries file-derived data and git counters. OTLP has a separate
receiver and stays in the database that received it.

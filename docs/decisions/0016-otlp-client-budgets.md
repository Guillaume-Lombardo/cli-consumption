# ADR 0016: Per-client OTLP write budgets

## Status

Accepted for G1L-910. Refines the write budget of
[OTLP/HTTP metric counters](0015-otlp-metrics.md).

## Context

Revision `0015` accepted one `metrics` token and charged every new series and
interval to one rolling budget. A holder of that token could exhaust the budget
and block every other exporter until the window expired. Operators could not
revoke one exporter without rotating the token for all of them.

## Decision

- The collector accepts several `metrics` credentials. Each one has an
  operator-chosen label of 1 to 32 characters from `[a-z0-9._-]`, starting with a
  letter or digit. The label is not secret and identifies the client in
  configuration and in the budget table only.
- The existing `CLI_CONSUMPTION_METRICS_TOKEN` remains the `default` client.
  Single-token deployments need no configuration change. Further clients use
  `--metrics-client LABEL=ENV_VAR` or `CLI_CONSUMPTION_METRICS_CLIENTS`, so each
  token stays in its own environment variable. A labelled client cannot name
  `CLI_CONSUMPTION_METRICS_TOKEN`, so removing it cannot re-enable its token as
  `default`. At most 32 clients are accepted.
- Configured tokens of every scope must be pairwise distinct. A shared token
  would make scopes or budgets ambiguous, so startup fails. A label equal to a
  configured token is refused first, because labels are stored in SQL. The
  application's configuration errors quote no label or token. The command line
  quotes a label only after that check.
- Authorization computes an HMAC-SHA-256 of the supplied token under a key
  generated at startup and compares it with the digest of every configured token
  using `hmac.compare_digest`, without an early exit. Fixed-length digests keep
  the comparison independent of token lengths. The credential table holds no
  token.
- Revision `0016` adds `client` to the primary key of `metric_write_budget`.
  Each client has the existing limits of 1,024 new intervals and 128 new series
  per rolling minute. Exhausting them returns 429 with `Retry-After: 61` for
  that client only. The single write lock still serializes the check across
  processes on SQLite and PostgreSQL.
- The global limits of 50,000 series and 1,000,000 intervals are unchanged and
  shared. Reaching them returns 503 `otlp_storage_full` without `Retry-After`
  for every client. They are checked before the client's budget.
- With several clients, each one may hold two of the four concurrent request
  slots. A client over that limit receives 429 `otlp_busy` with
  `Retry-After: 10` before the shared 503 applies. A single-client deployment
  keeps all four slots and the shared 503.
- A replay of an existing observation, from any client, succeeds without a
  charge. Deduplication, overlap checks and the first-writer rule are unchanged.
- Revocation removes the label from the configuration and restarts the
  collector. Budget rows of a revoked client expire with the rolling window.

## Consequences

- A compromised token can no longer exhaust the write rate or the request
  slots of the other clients. Two compromised tokens can still hold all four
  request slots. The combined rate grows with the number of clients. The global
  storage caps and retention still bound total storage.
- A token holder can still fill global storage, and can still occupy a series
  that another client would write, as described in ADR 0015. Series and intervals
  record no client, so provenance cannot resolve conflicts and data cannot be
  purged per client. Attributing series to clients changes the deduplication
  rules and needs a separate decision.
- The label stays in `metric_write_budget` until the next metrics write after
  its one-minute window. It is never reported, exported or written to snapshots.
- The upgrade copies the existing budget rows to the `default` client, so an
  upgrade grants no new budget. The downgrade to `0015` sums the clients' rows
  for each second. Upgrade the collector and stop older binaries before changing
  a shared database.

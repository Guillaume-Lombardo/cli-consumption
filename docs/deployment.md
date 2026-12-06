# Production collector deployment

The reference stack in [`deploy/production`](../deploy/production/) runs one collector
behind a TLS-terminating Caddy proxy with PostgreSQL. It is a reproducible starting
point for a single host, not a managed service or high-availability design.

## Prepare the host

Install a maintained Docker Engine with the Compose plugin, point public DNS at the
host, and allow inbound TCP 80/443 and UDP 443. Keep PostgreSQL and port 8765 private;
the Compose network publishes only Caddy.

Create the local configuration without committing it:

```bash
cd deploy/production
cp .env.example .env
chmod 600 .env
```

Generate the four secret values through the organization's secret manager. The
PostgreSQL password must use only URL-safe unreserved characters because Compose
places it in a SQLAlchemy URL. Use independent, high-entropy ingestion, read, and
export tokens, then fill the public domain and ACME contact address. Never pass the
secrets as command-line arguments or commit the resolved Compose configuration.

This minimal Compose example injects all four secrets into container environment variables;
Docker API and host-root access can inspect them. Restrict Docker daemon access as
equivalent to secret access. Use the platform's native secret-file integration for a
stronger boundary; the reference stack deliberately does not claim that integration.

Validate and start the pinned stack:

```bash
docker compose config --quiet
docker compose build --pull collector
docker compose up -d
docker compose ps
curl --fail --silent --show-error https://usage.example.test/ready
```

Replace the example URL with the configured domain. Caddy obtains and renews the
certificate automatically. The application upgrades the database before becoming
ready; deploy the collector before upgrading sync clients.

## Boundaries and capacity

The container build receives only the package source and lock files allowed by the
root `.dockerignore`; local databases, reports, environment files, Git history, and
provider files cannot enter the build context. Images are pinned by multi-platform
digest and Python dependencies are installed from `uv.lock` with `--frozen`.

One collector uses SQLAlchemy's default pool: at most 5 persistent connections plus 10
overflow connections. Readiness has one separately bounded, unpooled probe. Caddy
allows at most 16 upstream connections and PostgreSQL is capped at 30, leaving headroom
for maintenance. Do not scale the collector replicas without recalculating all three
limits and testing the database workload. The example also bounds snapshot bodies at
32 MiB, reporting bodies at 64 KiB in the application, report/export concurrency,
process counts, temporary export storage, header size, and proxy timeouts. Add an
infrastructure rate limiter and network policy appropriate to the trust boundary; the
application has no rate limiter by design.

Pagination sessions are process-local and expire on collector restart. Keep this
reference deployment at one collector replica; a multi-replica topology needs request
affinity until a shared session backend exists. Clients must restart at page one after
the fixed `pagination_expired` response.

The proxy discards access logs so tokens, request targets, headers, and query strings
cannot leak there. Application error logs contain only fixed event fields and bounded
request IDs. PostgreSQL disables connection logs and error parameter values. If the
platform requires access logs, configure an allowlist of method, static route template,
status, duration, and generated request ID—never log headers, bodies, full URLs, query
strings, database URLs, or exception messages.

## Health and monitoring

`GET /health` is liveness only and never opens the database. Route traffic only while
`GET /ready` returns `200`; it checks the expected schema and PostgreSQL within a
two-second application deadline. Configure the external probe timeout slightly above
two seconds and alert on repeated readiness failure, container restarts, PostgreSQL
capacity, disk space, certificate renewal, and backup age. The endpoints are
unauthenticated and reveal availability, so restrict them by network policy when the
deployment is not meant to be public.

## Rotate scoped API tokens

The service accepts separate ingestion, read, and export bearer tokens. The ingestion
token has only `ingest`, the read token only `read`, and the export token both `read`
and `export`. Overlapping values and zero-downtime rotation are not supported by this
single-replica example. Schedule a brief pause for the affected operation, replace the
corresponding protected `.env` value, recreate the collector, and then update clients
or the server-side BFF from the same secret manager:

```bash
docker compose up -d --force-recreate collector
curl --fail --silent --show-error https://usage.example.test/ready
```

Revoke the old value after clients use the new one. A lost or exposed database password
requires a coordinated PostgreSQL role-password change and collector recreation; do
not merely edit `.env`, because that would strand the application.

## Publish budget and quota status

Pass `serve --budgets-config PATH` to publish a budget summary. Use the
[version 1 budget format](usage.md#check-local-budgets) in a regular file of at
most 64 KiB. The collector refuses a symbolic link as the final path component but
does not check file permissions: keep the file readable only by the collector user,
and mount it read-only when running the collector in a container. Configure a
`read` or `export` token, or use `--front` to provision credentials for the
bundled dashboard. Otherwise startup emits `budget_summary_requires_read_token`.
The collector loads the file once at startup and reports `budget_config_invalid`
if it cannot read or validate the file. Restart the collector to apply changes.

To publish observed quota status, add a separately versioned `quota` section.
A file can contain calendar rules, quota rules, or both. For example, this
file enables only quota rules:

```json
{
  "version": 1,
  "quota": {
    "version": 1,
    "rules": [
      {
        "provider": "codex",
        "source_machine": "workstation",
        "window": "primary",
        "window_minutes": 300,
        "max_age_seconds": 900,
        "warning": 75,
        "limit": 90
      },
      {
        "provider": "claude",
        "window": "5h",
        "max_age_seconds": 900,
        "warning": 75,
        "limit": 90
      }
    ]
  }
}
```

Each family accepts up to 32 rules. Quota thresholds are inclusive percentages
with `0 < warning < limit <= 100`. The positive integer `max_age_seconds` cannot
exceed the duration of its window. For Codex, use the exact source-machine label,
the `primary` or `secondary` slot, and its duration in minutes. This label
selects an observed source. Each rule checks the latest stored observation at
or before evaluation. The observation must be complete, active and fresh, and
its duration must match. A newer visible invalid observation makes the rule
unavailable. A stored observation with an unparseable timestamp also makes the
rule unavailable because its order is unknown. When the adapter discards
malformed input before normalization, the previous stored observation can remain
eligible.

A Claude Code rule explicitly authorizes publication from the same SQLite database
that the opt-in statusline writes with `--record-quotas`. Use `5h` or `7d`
without a source label or custom duration. A remote source, PostgreSQL, or a
database populated only by snapshot imports yields `unavailable`. Percentages
describe independent point observations and can include activity outside the
collector. Observations carry no account attribution: when several accounts
write to the same source label or statusline database, the rule follows whichever
account reported last. An observation dated after the evaluation time is ignored,
so a source whose clock runs ahead is evaluated on its previous observation.

The local `budget check` command accepts calendar rules only. It rejects a file
with a `quota` section with `budget_file_invalid`, so keep a separate file for
local checks.

`GET /api/v1/reporting/budgets` requires a bearer token with database-wide `read`
access, including on localhost. An export token also has `read` access. The
optional `profile` query parameter defaults to `detailed`. The route accepts no
date range or data filters. A detailed response contains exactly these fields.

| Field | Value |
| --- | --- |
| `schema` | `cli-consumption/budget-summary` |
| `schema_version` | `2`, identifying the summary with both calendar and quota statuses. |
| `calendar` | `disabled` without calendar rules. Otherwise the highest calendar rule status. |
| `quota` | `disabled` without quota rules. Otherwise the highest quota rule status. |
| `notice` | Fixed explanation of recorded usage, estimated USD at public API list prices, and observed quotas. |

`exceeded`, `warning`, `unavailable`, and `ok` are ordered from highest to lowest
within each family. `unavailable` means the applicable measurement is incomplete or absent. A
complete rule can still raise a warning or exceed its limit. `profile=share-safe`
returns HTTP 204 with an empty body. The collector keeps detailed statuses in
process memory for 30 seconds after each successful evaluation and authorizes
every request before reading them. While it refreshes an expired or empty
cache, concurrent detailed requests can receive `reporting_busy` (HTTP 503).
Responses include `Cache-Control: no-store`.
The persistent dashboard uses version 2. Upgrade the collector first when
deploying the web service separately. The widget shows `n/a` if the collector
does not yet serve this version. The summary is separate from dashboard datasets,
HTML, CSV and MCP.

## Run the persistent dashboard

The persistent dashboard is an optional Node service in `apps/web/`. It must reach the
collector over a private or TLS-protected route, but it must never receive the database
URL or ingestion credentials. It receives the export token only for its server-side
offline-download route.

For local use, `uv tool run cli-consumption serve --front` starts the API and the
bundled production dashboard without a checkout or npm installation. It still requires
Node.js 20.9 or newer, keeps the dashboard listener on loopback, and prompts for a
password unless `CLI_CONSUMPTION_DASHBOARD_PASSWORD` is set. This convenience mode is
not a replacement for the independently supervised production topology below.

For production, install and build it from the locked workspace:

```bash
npm ci
NEXT_TELEMETRY_DISABLED=1 npm run build:web
```

Inject these server-only values through the deployment platform's secret manager:

- `CLI_CONSUMPTION_API_URL`: the collector origin, without credentials or a path;
- `CLI_CONSUMPTION_DASHBOARD_ORIGIN`: the exact public HTTPS dashboard origin;
- `CLI_CONSUMPTION_DASHBOARD_PASSWORD`: an independent operator password of at least
  12 characters;
- `CLI_CONSUMPTION_READ_TOKEN`: the collector's read-scoped token, never the ingestion
  or export token;
- `CLI_CONSUMPTION_EXPORT_TOKEN`: a distinct collector token carrying `read` and
  `export`, used only by the server-side offline-download route;
- `CLI_CONSUMPTION_LAYOUT_TOKEN`: an optional distinct collector token carrying only
  `layout`; without it the dashboard remains readable and save/reset are unavailable;
- `CLI_CONSUMPTION_SESSION_SECRET`: an independent random value of at least 32 bytes.

Start the built service without placing secrets on the command line:

```bash
HOSTNAME=127.0.0.1 PORT=3000 NEXT_TELEMETRY_DISABLED=1 \
  npm run start --workspace @cli-consumption/web
```

Terminate TLS at a reverse proxy and forward the original `Host` and scheme. Keep the
Node listener private, reject request bodies above 64 KiB, rate-limit login attempts,
and do not log headers, cookies, POST bodies, full URLs, or query strings. Set
`CLI_CONSUMPTION_DASHBOARD_ORIGIN` to exactly the browser-visible origin so the BFF can
reject cross-origin mutations. The session lasts eight hours and is held in a signed,
HTTP-only, same-site cookie; rotate the password, read token, and session secret through
normal secret-manager replacement and service restart procedures.

The browser initially requests only the latest 30 days. The current authentication
model has one deployment operator, so one layout preference is shared by all sessions
for that deployment; multi-user preferences require a future stable user identity.
Its offline action sends the
exact current selection through a bounded same-origin POST and downloads one
self-contained detailed or share-safe HTML file. Project, machine, provider,
model, and other operational labels travel in POST bodies rather than URL query
parameters. The dashboard intentionally exposes those private labels and usage metrics
to authenticated users; it is not a public or share-safe surface. Treat downloaded
detailed files as private; choose the share-safe profile for controlled sharing.

The production Compose example accepts an omitted or empty
`CLI_CONSUMPTION_LAYOUT_TOKEN`; the collector normalizes that empty optional value to
“not configured”. Other credentials remain mandatory and must be non-empty.
When layout mutation is enabled, each browser save carries the opaque revision returned
by the collector. Concurrent or stale sessions receive a fixed conflict and must reload
before retrying; reset persists the default as a new revision, so it cannot reintroduce
an older writer through an ABA cycle. Upgrade the collector schema through revision
`0007` before deploying this editor-enabled BFF.

## Back up and restore

Backups contain private operational metadata. Write them to encrypted, access-controlled
storage outside the repository and define retention plus restore testing. From the
deployment directory, a custom-format logical backup can be streamed without embedding
credentials in the command:

```bash
umask 077
mkdir -p /secure/backups/cli-consumption
docker compose exec -T postgres pg_dump \
  --username cli_consumption --dbname cli_consumption --format custom \
  > /secure/backups/cli-consumption/usage.dump
```

Test restoration on an isolated host. For a planned restore, stop writers, preserve the
current database, restore into a newly created empty database, then start the same
application version and require readiness before enabling clients:

```bash
docker compose stop collector
docker compose exec -T postgres dropdb --username cli_consumption cli_consumption
docker compose exec -T postgres createdb --username cli_consumption cli_consumption
docker compose exec -T postgres pg_restore --exit-on-error \
  --username cli_consumption --dbname cli_consumption \
  < /secure/backups/cli-consumption/usage.dump
docker compose up -d collector
```

The destructive restore commands are examples only: confirm the target and a tested
backup before running them. Application downgrade may require restoring the matching
pre-upgrade backup even when schema downgrade exists.

## Apply retention and upgrades

Choose a metadata retention window with privacy and operational owners. Preview first,
record the counts, and apply only after checking the target database:

```bash
docker compose run --rm collector retention --keep-days 90
docker compose run --rm collector retention --keep-days 90 --apply
```

This removes normalized metadata, not backups, proxy/database logs, provider files, or
previous exports. Those need independent lifecycle policies and secure disposal.

For upgrades, back up first, update the pinned application source and image digests,
review release notes, build, stop or drain writers, and recreate the collector. Never
run mixed application versions through a migration. Roll back the image only when its
schema is compatible; otherwise restore the pre-upgrade backup.

Upgrade the collector before the clients that send it snapshots. Clients send snapshot
schema 8, which adds optional reported tool outcomes
([ADR 0018](decisions/0018-content-free-retry-signals.md)) and retains git commit
counters, rate limit observations and the `partial` flag for batched transfers
([ADR 0013](decisions/0013-rate-limit-samples.md)). Older collectors that do not
advertise schema 8 are refused. Batched `sync` keeps every request within
the collector's advertised `max_request_bytes`; a reverse proxy in front of the
collector must accept at least that body size (32 MiB by default). A batched transfer
can send many requests in one run, so size rate limits for large first
synchronizations.

## Operator responsibilities and limits

The operator owns host patching, DNS, firewall and network policy, certificate alerts,
secret storage and rotation, rate limiting, monitoring, backup encryption and restore
tests, storage capacity, retention, upgrades, and incident response. The example does
not provide high availability, horizontal scaling, off-host backups, a web application
firewall, denial-of-service protection, or a secrets manager integration. Normalized
metadata and backups remain private even though prompts and responses are excluded.

## Import Claude Code Analytics

Schedule a one-shot job alongside the collector, using the existing deployment
scheduler. Install `cli-consumption[sync]` for the job (`[sync,postgres]` for
PostgreSQL) at the same version as the collector. Set `CLI_CONSUMPTION_DATABASE` to
the collector database and grant the job HTTPS egress to `api.anthropic.com:443`.
The reference Compose collector has an internal-only network. Run the job separately
with access to the database and HTTPS egress, and leave the HTTP collector on its
internal network.

Run this command daily after the provider's one-hour freshness delay. For example, a
systemd user timer can use `OnCalendar=*-*-* 04:15:00 Europe/Paris` and
`Persistent=true` with a oneshot service whose `ExecStart` uses the full installed
path to the command.

```bash
cli-consumption claude-code-analytics import
```

By default the job imports yesterday in UTC. Use `--day YYYY-MM-DD` on both commands
below to retry a particular date or backfill after an outage. Run one job for one
Claude Console organization per collector database. An unsuccessful import exits
nonzero and keeps the previous daily report. Retrying starts at the first page and
atomically replaces that day when all pages succeed. The first report with records
binds the database to its Console organization. An empty response can mark a missing
day as empty. It carries no organization ID, so it cannot replace a report with
records.

```bash
cli-consumption claude-code-analytics import --day 2026-11-12
cli-consumption claude-code-analytics show --day 2026-11-12 --share-safe
```

The JSON report labels its source as vendor data and gives estimated costs in
microdollars (USD). Treat these values as usage estimates separate from invoices,
local file usage, and OTLP. The integration covers activity authenticated against the
Claude Console organization. Anthropic reports claude.ai subscription activity through
other products. The request contract has been qualified against the
[Analytics guide](https://platform.claude.com/docs/en/manage-claude/claude-code-analytics-api)
and [API reference](https://platform.claude.com/docs/en/api/beta/organization/usage_report/retrieve_claude_code)
using synthetic responses. Requalify it on a real organization before relying on
production coverage.

Provision a dedicated, expiring Claude Console Admin API key for the target
organization. Console Admin keys have organization-wide permissions and Anthropic
does not offer an endpoint-only scope for this key type. The job uses only the
published analytics GET endpoint, with certificate validation and no redirects or
environment-provided proxies. Supply `ANTHROPIC_ADMIN_KEY` through the scheduler's
secret environment injection for that job alone. Keep it out of command arguments,
Compose manifests, shell traces and the collector server environment. Restrict
access to the job and its environment as for any organization admin credential.
Rotate before expiry by provisioning a new key, switching the job's secret, importing
a date known to contain activity so the organization binding is checked, and revoking
the old key after success. See
[Admin API keys and tokens](https://platform.claude.com/docs/en/manage-claude/admin-api-keys).

Use `import --identity` to opt into HMAC pseudonyms with a separate
`CLI_CONSUMPTION_IDENTITY_KEY` of at least 32 bytes. Add `--raw-identity` only for
deployments approved to retain plain email addresses. The read command requires
`--include-identity` to display either form. See
[retention and privacy](privacy.md#claude-code-analytics).

## Receive OTLP metrics

Install `cli-consumption[otlp]` (combine with `postgres` for PostgreSQL).
Supply separate `CLI_CONSUMPTION_METRICS_TOKEN` and
`CLI_CONSUMPTION_READ_TOKEN` values via your deployment environment and run
`cli-consumption serve`. A metrics token grants only
`POST /v1/metrics`. Publish it through your TLS ingress with the same body and
log protections as the snapshot API. Keep authorization headers and request
bodies out of proxy logs. The bound is 1 MiB both before and after gzip
decompression, 2,048 points, 512 series per request and 32 attributes per
attribute list. The database holds up to 50,000 series and 1,000,000 intervals.
The collector writes at most 256 points per transaction.

Every interval must start at or after the retention cutoff and within the
previous 30 days. Delta intervals may span at most 24 hours. An exporter with
an older cumulative run needs to start a new run. The token and cost ceilings
bound arithmetic. The collector applies the following limits before storage:

| Counter | Delta | Cumulative |
| --- | ---: | ---: |
| Tokens | 1,000,000,000 | 10,000,000,000 |
| Reported cost | USD 10,000 | USD 100,000 |
| Active time | 24 hours | 30 days |
| Lines added or removed | 100,000 | 10,000,000 |
| Sessions, commits, pull requests, or edit decisions | 1,000 | 100,000 |

Identity defaults to off. To opt in, use `--otlp-identity hmac` with
`CLI_CONSUMPTION_IDENTITY_KEY`. Use `--otlp-identity raw` only if you require
plaintext identifiers in SQL. See [field retention and identity](privacy.md#opentelemetry-metrics).

Send `application/x-protobuf` or `application/json` with standard OTLP
envelopes. The receiver uses a strict profile and rejects unknown envelope fields.
Unknown metric points in an otherwise valid batch produce a generic
`partialSuccess` response. A batch with zero recognized points is rejected.
Unsupported content types get 415, malformed envelopes get 400, and bodies
or batches exceeding limits get 413. A body that takes longer than ten seconds
to arrive gets 408. Errors on the metrics route use the request's OTLP encoding.
Logs and traces routes return 404.

### Metrics clients and write budgets

Each metrics token is a *client* with a short, non-secret label. The single
`CLI_CONSUMPTION_METRICS_TOKEN` is the `default` client, so an existing
deployment keeps working without configuration changes. Give each machine,
team, or relay its own token with a repeatable `--metrics-client LABEL=ENV_VAR`
option, or list the same pairs separated by spaces in
`CLI_CONSUMPTION_METRICS_CLIENTS`. `ENV_VAR` names the environment variable
that holds that client's token. The label is 1 to 32 lowercase letters,
digits, `.`, `_`, or `-` and starts with a letter or digit. `default` is
reserved for the single token, and a `--metrics-client` entry cannot name
`CLI_CONSUMPTION_METRICS_TOKEN`.

```bash
export CLI_CONSUMPTION_METRICS_LAPTOP="$(openssl rand -base64 32)"
export CLI_CONSUMPTION_METRICS_CI="$(openssl rand -base64 32)"
cli-consumption serve \
  --metrics-client laptop=CLI_CONSUMPTION_METRICS_LAPTOP \
  --metrics-client ci-runner=CLI_CONSUMPTION_METRICS_CI
```

The collector accepts up to 32 metrics clients. Every token must be distinct
from every other configured token, of any scope, and from every label. Startup
fails otherwise.
Startup errors never show a token or its variable. They name a label only
after checking that it differs from every token. The
collector compares a supplied token with every configured token in constant
time.

Each client has its own persisted budget of 1,024 new intervals and 128 new
series per rolling minute. A client that exhausts its budget receives 429
with `otlp_write_rate_exceeded` and `Retry-After: 61`. Other clients are not
affected. The global storage caps apply to all clients together and return
503 with `otlp_storage_full`, without `Retry-After`, until retention or an
operator frees capacity. The combined rate therefore grows with the number of
clients, while total storage stays bounded.
The collector processes four metrics requests at once. With several clients,
each one may use two of them. A client with two requests in progress receives
429 `otlp_busy` with `Retry-After: 10`, even if other slots are busy. Otherwise,
when all four are busy, the client receives 503 `otlp_busy`. A single-token
deployment has no per-client limit and receives 503 when all four are busy.
An admitted prefix may already be committed. Retrying the same payload preserves
deduplication and consumes budget only for new records. Replaying an
observation that another client already stored succeeds without a charge.
Schedule `retention --keep-days N --apply` before hitting the storage limits.

Series and intervals are not attributed to a client. Deduplication and the
first-writer rule in [ADR 0015](decisions/0015-otlp-metrics.md) apply across
all clients: a token holder can still fill global storage or occupy another
client's exact series. See [ADR 0016](decisions/0016-otlp-client-budgets.md).

To **rotate** a client token, add a new label with the new token, restart the
collector, move the exporter to the new token, then remove the old label and
restart again. To rotate the single token without interrupting exporters,
add a labelled client with a new token, move the exporters to it, then unset
`CLI_CONSUMPTION_METRICS_TOKEN`. To **revoke** a client, remove its `--metrics-client` entry
(or unset `CLI_CONSUMPTION_METRICS_TOKEN` for `default`) and restart. The
revoked token then receives 401. Its expired budget rows are removed on the next
metrics write.
Data cannot be purged per client because no client is recorded on series or
intervals. If a token is compromised, revoke it and then
[purge the affected period](#purge-an-affected-otlp-period).

### Purge an affected OTLP period

Block metrics traffic at the ingress and revoke or rotate the affected metrics
client if compromised. Take a database backup. Choose the half-open period
`[from_ns, until_ns)` in Unix nanoseconds. Bind both integers as SQL parameters
using your database client. The statements below select intervals whose
**end** falls in that period. A cumulative row represents its entire run
through that end.

On SQLite, run `PRAGMA foreign_keys = ON` on the same connection before
starting the transaction, so the identity cascade applies. Start a write
transaction with `BEGIN IMMEDIATE` on SQLite or `BEGIN` on PostgreSQL and
run the following inside it. Inspect the preview count before executing the
deletion, and commit only after confirming the affected rows.

```sql
UPDATE metric_retention SET cutoff_ns = cutoff_ns WHERE id = 1;

SELECT COUNT(*) FROM metric_intervals
WHERE end_ns >= :from_ns AND end_ns < :until_ns;

DELETE FROM metric_intervals
WHERE end_ns >= :from_ns AND end_ns < :until_ns;

DELETE FROM metric_series
WHERE NOT EXISTS (
    SELECT 1 FROM metric_intervals
    WHERE metric_intervals.series_id = metric_series.id
);
```

The series deletion cascades to its identity rows. Before restoring ingress,
discard buffered deliveries from the affected period and restart exporters with
fresh cumulative streams. To reject replays at the collector as well, advance
the cutoff in the same transaction:

```sql
UPDATE metric_retention
SET cutoff_ns = CASE WHEN cutoff_ns < :until_ns THEN :until_ns ELSE cutoff_ns END
WHERE id = 1;
```

Advancing the cutoff rejects future deliveries for **all** starts earlier than
`:until_ns`, including cumulative runs that cross it. This procedure operates
only on OTLP tables. Resume ingress after checking the resulting summary.

### Claude Code

Use a metrics-only exporter and keep the standard session attribute enabled.
Supply a secret via your client environment, represented below by
`CLI_CONSUMPTION_METRICS_TOKEN`.

```sh
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_METRICS_EXPORTER=otlp
export OTEL_LOGS_EXPORTER=none
export OTEL_TRACES_EXPORTER=none
export OTEL_LOG_USER_PROMPTS=0
export OTEL_METRICS_INCLUDE_SESSION_ID=true
export OTEL_EXPORTER_OTLP_METRICS_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=https://usage.example.test/v1/metrics
export OTEL_EXPORTER_OTLP_METRICS_HEADERS="Authorization=Bearer%20${CLI_CONSUMPTION_METRICS_TOKEN}"
```

[Claude Code monitoring](https://code.claude.com/docs/en/monitoring-usage)
documents these settings. Claude Code sends the transcript's `session.id`
with metric points. Leave beta tracing, extra resource attributes, and custom
tool-detail telemetry disabled for this receiver.

### Codex

Set the metrics exporter in the user configuration and supply the
`OTEL_EXPORTER_OTLP_METRICS_HEADERS` environment variable shown above.

```toml
[otel]
exporter = "none"
trace_exporter = "none"
log_user_prompt = false

[otel.metrics_exporter.otlp-http]
endpoint = "https://usage.example.test/v1/metrics"
protocol = "binary"
```

The [metrics exporter implementation](https://github.com/openai/codex/blob/main/codex-rs/otel/src/metrics/client.rs)
reads headers from the environment, and the [metric tags](https://github.com/openai/codex/blob/main/codex-rs/otel/src/metrics/tags.rs)
omit `conversation.id` on native token histograms. The current turn cost
counter does carry that attribute. A trusted relay can add it to token points
if it can match the actual thread ID from another source. Keep logs and traces
disabled. Delta is the native exporter default.

### Gemini CLI

Gemini's SDK configures all three signals for its OTLP endpoint. Send it to
a local OpenTelemetry Collector configured with only a metrics pipeline:

```sh
export GEMINI_TELEMETRY_ENABLED=true
export GEMINI_TELEMETRY_TARGET=local
export GEMINI_TELEMETRY_OTLP_PROTOCOL=http
export GEMINI_TELEMETRY_OTLP_ENDPOINT=http://127.0.0.1:4318
export GEMINI_TELEMETRY_TRACES_ENABLED=false
export GEMINI_TELEMETRY_LOG_PROMPTS=false
export OTEL_NODE_RESOURCE_DETECTORS=env
```

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 127.0.0.1:4318
exporters:
  otlphttp:
    metrics_endpoint: https://usage.example.test/v1/metrics
    headers:
      Authorization: "Bearer ${env:CLI_CONSUMPTION_METRICS_TOKEN}"
service:
  pipelines:
    metrics:
      receivers: [otlp]
      exporters: [otlphttp]
```

The [Gemini CLI SDK](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/telemetry/sdk.ts)
adds the same `session.id` to the resource that its transcripts call
`sessionId`. The receiver accepts it on the resource or point.

### Read the totals

Use the read token on `GET /api/v1/reporting/otlp`. The response contains:

- `file_tokens`, the existing file-derived total (or null when unavailable).
- `otlp_tokens`, eligible OTLP token counters by provider and kind.
- `otlp_token_total` and `total_tokens`, the eligible OTLP sum and the
  deduplicated combined total. The provider counters have different token
  semantics, so summing the raw fields can count tokens twice.
- `otlp_tokens_with_unknown_overlap`, token counters without a session link
  when that provider also has collected files. These are excluded from
  `total_tokens` because they may duplicate file-derived tokens.
- `otlp_activity`, other OTLP counters by provider, including tool-reported
  commits and changed lines. `report git` remains the report for observed
  committed history. The collector does not add one source to the other.
  Reported OTLP costs are vendor metrics, not invoice totals.

Matching always uses the provider and emitted session UUID. Token counters from
a matching session are excluded even when the file arrives later. A session
missing from the files contributes its OTLP tokens. OTLP-only deployments can
count anonymous streams. The summary covers all retained observations. The
existing dashboard, exports and terminal reports still use file data.

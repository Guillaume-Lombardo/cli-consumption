# Usage and operations

This guide expands the quick start with collection, reporting, storage, and central
sync details. Read the [privacy boundary](privacy.md) before copying provider data or
sharing any output.

## Collect from a relocated CLI store

Run collection in the environment you use for the CLI. For example, when
`CODEX_HOME` points to a different directory, `collect --provider codex` and `quick`
discover its sessions there. The [provider support ledger](provider-support.md#local-directory-overrides)
lists each supported variable, its precedence, and the expected store layout.

An explicit `--source` takes precedence. Without it, discovery uses the first
nonblank variable for each store, followed by its default when no override is set.
An invalid, missing, or inaccessible override skips the affected store. `providers`
reports `provider_home_unavailable`, and `collect` and `quick` warn on stderr while
other detected stores continue. With `--json`, `providers` puts the code in its
optional `warning` field. Collection and quick reports keep their JSON on stdout.
Environment values and the selected paths stay private.

## Collect trusted offline copies

`--source [LABEL=]PATH` points to a provider home directory and can be repeated.
With `--provider all` and explicit sources, only those directories are inspected.
Each path can match several providers' store layouts, and unmatched sources are
rejected. With no explicit sources, `--provider all` discovers local stores.
With one provider selected, every explicit path must contain that provider's store.

```bash
uv run cli-consumption collect --provider codex \
  --source desktop=/data/codex/desktop \
  --source laptop=/data/codex/laptop \
  --source server=/data/codex/server \
  --database usage.sqlite
```

Copy only the provider directory named in the [support ledger](provider-support.md),
never adjacent credentials. A Codex source is the Codex home itself: its required
`sessions/` tree and, when present, its `archived_sessions/` directory are both
collected, so copy both to keep archived conversations. Globally identical
conversation IDs are deduplicated and the most complete copy wins. Subagent graphs
are replaced only by a demonstrably more complete snapshot for the same provider and
source machine.

Map original working-directory prefixes to stable project labels. The longest matching
prefix wins:

```bash
uv run cli-consumption collect --provider codex \
  --source desktop=/data/codex/desktop \
  --project cli-consumption=/home/me/dev/cli-consumption
```

Plandex auto-detection checks `/plandex-server`. Pass any other trusted offline copy of
a self-hosted server directory explicitly:

```bash
uv run cli-consumption collect --provider plandex \
  --source server=/srv/plandex-server --database usage.sqlite
```

Provider inputs are untrusted. Monolithic JSON is capped at 64 MiB, JSONL at 256 MiB
with an 8 MiB line limit, actual provider reads at 512 MiB, and discovery at 10,000
candidates per collection. SQLite inputs share a cumulative 512 MiB file-and-sidecar
limit, 250,000 selected rows, 8 MiB per structured field, and 256 MiB across structured
fields. A snapshot may contain at most 250,000 normalized records. Direct provider-file
symlinks are refused. Add `--strict` to refuse ingestion when malformed records were
skipped.

When a provider store exceeds the aggregate candidate, provider-read, or
normalized-record limit, or contains one file over a per-file size limit, `collect`
switches that provider automatically to bounded, restart-safe batches written to the
same database. `snapshot create` and `sync` apply the same automatic switch, described
in the sections below. Other providers in the same command keep their normal single
snapshot. Forbid the switch to restore the all-or-nothing `provider_limit_exceeded`
failure, or force batches from the start:

```bash
uv run cli-consumption collect --provider claude --no-incremental \
  --source desktop=/data/claude/desktop --database usage.sqlite
uv run cli-consumption collect --provider codex --incremental \
  --source desktop=/data/codex/desktop --database usage.sqlite
```

Batching is available for Claude Code, Codex, Copilot CLI, Amp, Continue CLI, Gemini CLI,
Grok Build, Kimi, Mistral Vibe, OpenHands, Pi, and Qwen Code; the [support ledger](provider-support.md#incremental-collection) lists the
reason each other provider keeps one snapshot. The overflowing first attempt is
discarded before any write, so the switch reads part of the store twice. Each batch
is independently committed, so an interrupted non-strict run may leave a valid
partial import. The failure output reports the number of committed batches, and
rerunning the same command safely converges without duplicate conversations or child
records. `--strict` instead validates every metadata-only batch in a private
temporary staging directory before opening the destination database; any malformed
provider record leaves the database untouched. Staging is removed on success or
failure.

`--no-incremental` therefore fails with `provider_limit_exceeded` on a store that
only batches can read, for example a large Codex history; this is deliberate, and the
human message suggests omitting the option.

Batching resets only aggregate candidate, read, and normalized-record budgets. Per-file
limits never change: a JSONL file or line above its size limit, or a compressed
rollout above its decompression bound, is never read. In batched mode the batch is
split until the indivisible group holding that file is alone, and only that group is
skipped and counted in the `oversized` counter. For Claude Code, the group is one
session with its subagent transcripts; for other providers, one conversation file.
`--strict` refuses such a skip with `provider_limit_exceeded` before any write. An
unsafe symlink or file type, an oversized single conversation, or a Claude Code
session whose transcripts across all sources and project directories, including its
subagent transcripts, exceed one batch budget still fail with the generic
`provider_limit_exceeded` code. A separate 10,000-batch command ceiling bounds total
work, one directory listing is capped at 1,000,000 entries, and strict metadata
staging is capped at 4 GiB.

Claude Code subagent relationships converge across batches: each relationship
follows the stored copy of its child conversation, and batches never delete a
relationship. Normal collection remains responsible for removing relationships whose
transcripts were deleted. Batched Codex collection deliberately leaves the Codex
SQLite subagent graph unchanged because safely refreshing that authoritative scope
requires whole-collection freshness.

Batched JSON summaries contain `"incremental": true`, an `incremental_trigger` of
`requested` (`--incremental`) or `automatic` (aggregate limit exceeded), and one entry
per provider with a `batched` flag, the batch count, and aggregate counters,
including `oversized` for skipped groups. They omit
ingestion-run identifiers and paths, so identical inputs produce identical output.
The adapter-level counter is called `batch_duplicates` because duplicate copies
separated by a batch boundary are resolved deterministically by SQL replacement and
therefore appear in the actual `written` or `skipped` totals. The database result is
independent of the boundary even though physical ingestion-run counts necessarily
are not.

### Reuse unchanged local files

`collect` against a local SQLite file can reuse fragments for Amp, Codex (plain or
Zstandard), Continue, Pi, and standalone Claude Code sessions. Copilot CLI can
reuse normalized results after it rereads the journal chain and checks its combined
digest. Claude Code parent
and agent transcripts that participate in replay filtering still use the parser.
The cache works with normal and batched collection. PostgreSQL collection uses
the normal parser so cache state stays local.

Collect with `--full` to bypass cache reads and writes. Add `--cache-stats` to
print the reused file count to standard error alongside the human or JSON summary.
Removing a transcript never
deletes its saved usage. Applying retention discards all disposable cache entries.

## Transfer signed offline snapshots

Install the `snapshots` extra on both machines. Generate an Ed25519 PEM key pair with
your approved key-management tooling, keep the private key only on the source machine,
and copy the public key to the destination through a trusted channel. Then create a
compressed metadata-only file without copying the raw provider store:

```bash
uv run cli-consumption snapshot create --provider all --strict \
  --signing-key /secure/source-private.pem \
  --output /transfer/usage.snapshot
```

Verify the signature and ingest every included provider snapshot through the same
idempotent storage path as `collect`:

```bash
uv run cli-consumption snapshot ingest \
  --input /transfer/usage.snapshot \
  --verification-key /secure/source-public.pem \
  --database usage.sqlite
```

Signature verification happens before decompression and parsing. Signed files are
limited to 64 MiB, with 256 MiB decompressed, 64 snapshots, and 250,000 normalized
records in total. New outputs use mode `0600`; replacing an existing regular file
preserves its mode and leaves the previous file intact if installation fails. The
envelope is deterministic for identical snapshots and key, but it is signed rather
than encrypted: anyone holding the file can read its private operational metadata.
Protect snapshot files like detailed CSV or a normalized database, rotate signing
keys according to local policy, and remove transferred copies according to the
applicable retention policy. The application never prints or stores private-key
contents.

`snapshot create` follows the automatic mode of `collect` and accepts
`--incremental` and `--no-incremental`. Batched providers are written as partial
snapshots (see [central collector](#central-collector-and-synchronization)). When the
signed-file bounds above cannot hold everything, the command writes numbered files
`usage.snapshot.part-0001`, `usage.snapshot.part-0002`, and so on, each one signed and
within every bound, instead of `usage.snapshot`. Each part also signs a random set
identifier, its number, and whether it is the last part, so a set cannot be mixed
with another run, truncated, or reordered. `--output` cannot itself be a part name.
Each run first stages its files in a
private directory beside the output, then replaces the previous single file or set of
parts, so stale parts from an earlier, larger run never remain. The JSON result
reports `files`, `snapshots` (the signed snapshots written, as ingestion counts them),
`providers`, `malformed`, and `oversized`, with the same
`incremental` fields as `collect`. `--strict` validates every batch before writing
any file.

`snapshot ingest --input` accepts the base name of a numbered set, which expands to
its contiguous parts, and can be repeated. Every file, and every set's numbering and
final part, is verified before the database is opened: a file at a part name must be
the signed part of that number, one base name holds the parts of one set only, and
one invalid, missing, foreign, or renamed file refuses the whole command. Parts may
also be given one by one; they are ingested in the order given. Each file is then read again and ingested
only if its bytes match the verified digest; a file replaced in between stops the
command, and a rerun is safe. The JSON result lists only counters per snapshot.
Partial snapshots are idempotent: ingesting the same parts again writes nothing and
records no run, so their `run_id` is `null`.

## Explore and share reports

The dashboard filters by time, provider, machine, project, and model. It covers token
composition, cache efficiency, latency and duration percentiles, turn rate, context
pressure, work-item reliability, configuration cohorts, compactions, delegation, and
ingestion quality where the selected providers expose those dimensions.

Generate a more shareable dashboard by pseudonymizing labels, grouping tool names,
rounding timestamps to days, and hiding small cohorts:

```bash
uv run cli-consumption export --output shared-report --share-safe
```

Share-safe reports still disclose aggregate work patterns. CSV is never a share-safe
format. Limit an export to conversations overlapping a half-open UTC window:

```bash
uv run cli-consumption export --output reports \
  --since 2026-08-01 --until 2026-09-01
```

Dates denote UTC calendar boundaries and timestamps must include a timezone. A bounded
CSV export retains every row of each overlapping conversation, so its call and token
sums can include activity outside the window. Bounded terminal and dashboard totals
apply the activity window described below. CSV rows use stable primary-key order, and
spreadsheet formula prefixes in text cells receive a leading apostrophe.

Dashboard generation preflights at 250,000 rows and 128 MiB of selected scalar values;
the final HTML is capped at 128 MiB. Narrow large databases with `--since` and
`--until`. Every output uses a synchronized temporary file and atomic replacement. A
combined `--csv` export is atomic per file, not across the whole directory, so an early
CSV can be replaced before a later table or dashboard fails.

## Report usage in the terminal

`report` reads an existing database and prints one table. It never collects provider
data; run `collect` or `quick` first. A SQLite file, given as a path or a
`sqlite:///<path>` URL, is opened through SQLite's `mode=rw`, so a missing file is
never created and is refused with `database_not_found`. SQLite URI filenames (a `uri`
parameter or a `file:` name) are refused with `database_url_unsupported`. Like
`export`, `report` upgrades a database written by an older release to the current
schema before reading it; a current database in a read-only file is only read.

```bash
uv run cli-consumption report daily
uv run cli-consumption report weekly --timezone Europe/Paris
uv run cli-consumption report monthly --by model --since 2026-08-01 --until 2026-09-30
uv run cli-consumption report session --provider codex --project api --json
```

The view is `daily` (the default), `weekly` (ISO weeks starting on Monday), `monthly`,
or `session` (one row per conversation, numbered in start order; provider IDs and
paths are never shown). `blocks` and `insights` are described in their own sections
below. `--provider` accepts canonical names and documented aliases;
`--provider`, `--project`, `--machine`, and `--model` can be repeated.
`--by model|provider|project|machine` adds sub-rows under every period or session.

`--timezone` takes an IANA name and defaults to `UTC`. It sets period boundaries and
the meaning of plain `--since` and `--until` dates: `--since` is inclusive, and a plain
`--until` date is included in the report. Timestamps must carry an offset and at most
millisecond precision, the precision of dashboard calculations; finer fractional
digits are rejected as `invalid_window`, since the dashboard would truncate them.
Stored timestamps keep their microseconds, and with millisecond bounds both
selections are identical. The window selects conversations exactly like `export`,
then counts only the activity inside it.

The columns follow the normalized token model. Input includes cache-read and
cache-write tokens, output includes reasoning tokens, and the cache rate is cache
reads divided by input. Conversations are counted once, in the period where they
start, or in the first period of the window when they started earlier. Turns are
counted where they start and calls at their timestamp. A conversation or turn without
any timestamp appears in an `undated` row. With `--by model`, token and call sub-rows
add up to their period, while turns and conversations that used several models appear
under each of them.

For all history, `report`, `quick`, and the dashboard (offline or backed by the read
API) use the same call rows as `model_calls.csv` for their call and token totals.
Each stored call contributes its recorded usage once, including calls from open turns,
subagents, and calls without a timestamp or turn. Replica ownership is determined
across the entire database before applying filters, as specified by
[ADR 0010](decisions/0010-replicated-model-call-deduplication.md). Subagent relationship
counters and stored turn or conversation counters describe those rows themselves.

With an activity window, timed calls need a timestamp inside it. When a call belongs
to a turn, the turn must also match the window. Turn status does not affect call or
token totals. Conversation-aggregate and context-snapshot calls follow the selected
conversation. Period views attribute these counters to that conversation's period and
flag the row as `agg` or `snap`; undated calls without a period appear under `undated`.
Providers with unavailable token data contribute activity counts. Their terminal token
cells show `n/a`, and a row mixing unavailable and measured usage is flagged `partial`.
Token counters are local usage metadata, not billing data.

### Estimated cost

`Est. cost` is an **estimate at public API list prices, not an invoice**
([ADR 0008](decisions/0008-estimated-cost.md)). Usage under a subscription plan is
shown as its API-equivalent value. Each deduplicated call from a provider with
`additive` token semantics is priced at read time, counter by counter: uncached input,
cache reads, cache writes (five-minute and one-hour writes at their own prices when
the provider reports the split, otherwise at the default-lifetime write price),
visible output, and reasoning output, which every supported vendor bills as output.
When a model defines a long-context tier, a call whose input, cache reads and writes
included, exceeds the threshold uses the tier prices for all its counters. Estimates
are never stored.

A call stays unpriced, never priced at zero, when its model is unknown, its provider's
token semantics are not `additive`, it records no token at all, it has unattributed
tokens, or one of its non-zero counters has no list price (for example a long-context
call to a model whose long-context prices could not be verified). A row whose calls are all unpriced shows
`n/a`; a row mixing priced and unpriced calls shows the priced subtotal and the
`unpriced` note. Model names resolve case-insensitively through the bundled aliases;
a routing prefix such as `anthropic/` is ignored when the full name is unknown.

Prices come from `pricing.json` in the package. Its version, effective date, currency
(USD), upstream snapshot, and vendor pricing pages are recorded in the file, and the
derived-data license is in `PRICING_DATA_LICENSE.txt`. Estimation makes no network
request. The bundled table covers the Anthropic, OpenAI, and Gemini API models whose
official list prices matched the pinned upstream snapshot on the effective date.
Codex-specific variants that the OpenAI pricing page does not list, Gemini models
whose price changes on a scheduled date, and context-cache storage fees are not
estimated.

The dashboard, the reporting API, and `export` carry the same estimate. The offline
and online dashboards add an `Est. cost` headline metric, an estimated-cost calendar
metric, cost breakdowns by provider, project, and model in the Activity and Models
widgets, and an `Est. cost` column in the conversation explorer and detail. Each
labels the value as an estimate at public API list prices with the pricing version.
A day, row, or conversation whose calls are all unpriced shows `n/a`, never `$0.00`,
and a sum that leaves unpriced calls out is marked `(partial)`. `export --csv` appends
`estimated_cost` (an exact decimal, empty when unpriced), `pricing_currency`,
`pricing_version`, and `pricing_override_version` to `model_calls.csv`; the other CSV
tables are unchanged. Share-safe dashboards keep the estimates under their
pseudonymized labels.

`--pricing PATH` merges a local override file over the bundled prices for `report`,
`quick`, and `export`. The file is untrusted: it must be a regular file of at most 256 KiB, UTF-8 JSON without duplicate
keys or non-finite numbers, in this exact shape:

```json
{
  "schema": "cli-consumption/pricing-override",
  "schema_version": 1,
  "version": "team-2026-12",
  "currency": "USD",
  "models": {
    "my-model": {
      "aliases": ["my-model-2026-12-01"],
      "rates": {
        "input": 1.25, "cache_read": 0.125, "cache_write": 1.5,
        "cache_write_1h": 2.5, "output": 10, "reasoning": 10
      },
      "long_context": {"above_input_tokens": 200000, "rates": null}
    }
  }
}
```

Rates are per million tokens; `input` and `output` are required. `long_context.rates`
is either `null`, which leaves calls above the threshold unpriced, or a rate object
pricing exactly the same counters. Model IDs and aliases are lowercase. An override
entry replaces the bundled model with the same ID and its bundled aliases; an override
alias takes precedence over a bundled alias but may not reuse a model ID. The currency must match the bundled
currency. The JSON `pricing.override_version` and the terminal note show the override
`version`. Detailed HTML also embeds override rates and tier thresholds for model
labels with calls in the export selection. A bounded export requires a call timestamp
inside its window. Public catalogue targets without such calls use bundled rates.

The table fits the terminal width. When it is too narrow, numbers are abbreviated and
less essential columns are hidden and listed below the table. Colors are used only on
an interactive terminal and never when `NO_COLOR` is set, `TERM=dumb`, or the output
is piped. Control characters in stored labels are replaced before printing.

`--share-safe` replaces project, machine, and model labels with the aliases a
share-safe dashboard uses for the same selection. Like that dashboard, it evaluates
the window and every timestamp on UTC days: activity on the first and last day of a
window counts even outside its exact hours, periods and session dates use UTC
calendar days whatever `--timezone` says (which then only interprets plain dates),
and the JSON window and `timezone` show the rounded UTC values. Provider names and
aggregate activity remain visible.

`--json` prints one deterministic line with sorted keys. Its contract is versioned;
this example is formatted for reading:

```json
{
  "schema": "cli-consumption/usage-report",
  "schema_version": 1,
  "view": "daily",
  "timezone": "UTC",
  "window": {"since": null, "until": null},
  "filters": {"providers": [], "projects": [], "machines": [], "models": []},
  "breakdown": null,
  "share_safe": false,
  "notice": "Token counters are local usage metadata, not billing data.",
  "pricing": {
    "currency": "USD", "version": "2026.12.04", "effective_date": "2026-12-04",
    "override_version": null, "basis": "public API list prices, standard tier",
    "notice": "Estimated cost at public API list prices: an estimate, not an invoice. Subscription usage is shown as its API-equivalent value."
  },
  "rows": [
    {
      "period": "2026-08-03",
      "session": null,
      "conversations": 1,
      "turns": 1,
      "calls": 1,
      "tokens": {
        "input": 5500, "cache_read": 4000, "cache_write": 500,
        "uncached_input": 1000, "output": 500, "reasoning": 200,
        "visible_output": 300, "unattributed": 0, "total": 6000
      },
      "cache_rate": 0.727273,
      "token_semantics": ["additive"],
      "flags": [],
      "estimated_cost": 0.022625,
      "priced_calls": 1,
      "unpriced_calls": 0,
      "breakdown": []
    }
  ],
  "totals": {
    "conversations": 1, "turns": 1, "calls": 1, "tokens": {"total": 6000},
    "cache_rate": 0.727273, "token_semantics": ["additive"], "flags": [],
    "estimated_cost": 0.022625, "priced_calls": 1, "unpriced_calls": 0
  }
}
```

The `totals.tokens` object has the same nine counters as a row; it is shortened here.
The example estimate prices one `claude-opus-4-5` call without a cache-write split.
`period` is `YYYY-MM-DD` for days, the Monday date for weeks, `YYYY-MM` for months,
and `null` for the undated row and for sessions. Session rows carry `session` with
`number`, `started_at`, `provider`, `project`, `machine`, and `models`. `tokens` and
`cache_rate` are `null` when unavailable. `flags` contains `conversation-aggregate`,
`context-snapshot`, `tokens-unavailable`, or `partial-tokens`. `estimated_cost` is the
sum of the priced calls in `pricing.currency`, rounded to six decimals, or `null` when
no call could be priced; `priced_calls` and `unpriced_calls` count the calls behind
it. Breakdown items repeat
the metrics with a `label`. Additive changes keep version 1; any removal or change of
meaning increments `schema_version`.

Errors exit with status 2 and fixed codes, as `{"error":{"code":...}}` with `--json`:
`database_not_found`, `database_unavailable`, `database_driver_missing`,
`database_url_unsupported`, `invalid_timezone`, `invalid_window`, `unknown_provider`,
`report_limit_exceeded`, `pricing_file_invalid`, `pricing_file_too_large`,
`pricing_file_unreadable`, or `pricing_currency_mismatch`. `report_limit_exceeded`
also carries a fixed `limit` (`records`, `selected_bytes`, `index_bytes`, or `other`)
and a `hint`, and its text names that limit and mentions share-safe mode only when it
is active. Invalid database URLs or driver arguments, filesystem
errors, failed migrations, and failed ingestion during `quick` all become
`database_unavailable`. Errors never include paths, URLs, SQL statements, parameters,
rejected values, or pricing file content. Bounds that leave the supported calendar
after timezone conversion or day rounding are `invalid_window`.

### First run with `quick`

```bash
uv tool run cli-consumption quick
```

`quick` detects providers like `collect --provider all` without `--source`, collects
each of them into the default `cli-consumption.sqlite` in the current directory (or
`--database`), then prints `report daily` for all recorded activity. It is a dedicated
command so that running `cli-consumption` without arguments keeps printing help.

Collection follows the automatic mode of `collect`. An incremental-capable provider
that exceeds an aggregate candidate, read, or normalized-record limit switches to
bounded, restart-safe batches; only that provider is batched, and per-file, per-line,
symlink, and single-conversation limits still apply. One `quick` run is capped at
10,000 batches in total. Collection is idempotent, so rerunning `quick` refreshes the
same database and resumes after an interrupted batch run.

Unlike `collect`, a provider that fails does not stop the others. Its fixed collection
message goes to standard error, with the number of batches already committed when it
was batched; the remaining providers are still collected, the report is printed, and
the command exits with status 2. Collection messages go to standard error and the
report to standard output. `--json` prints
`{"collection":{"incremental":...,"ingestions":[...],"failures":[...]},"report":{...}}`.
Each ingestion carries the same counters as `collect --json` in batch mode:
`provider`, `batched`, `batches`, `received`, `written`, `skipped`, `malformed`, and
`batch_duplicates`. `incremental` is `true` when any provider was batched, and each
failure has only `provider` and a fixed `code`.

## Query local usage through MCP

Install the optional extra with `uv tool install 'cli-consumption[mcp]'`. From a
checkout, use `uv sync --extra mcp` and the executable in `.venv/bin/`. Run
`collect` or `quick` separately to populate the SQLite database. The MCP command
requires an existing database with the current schema. Run `collect` or `report`
with the current release to upgrade an older database before starting MCP.

Choose an absolute path for the installed executable and the database in the
examples. The database defaults to `cli-consumption.sqlite` in the client's working
directory and can also be set with `CLI_CONSUMPTION_DATABASE`. SQLite is opened
read-only and there is no provider discovery or collection. Once installed, the
server works offline. The client sends tool results to the model provider. These
examples enable `--share-safe` to pseudonymize project, model, and tool labels.
Omit it to see detailed labels. See the [MCP privacy boundary](privacy.md#mcp-usage-tools).

### Claude Code

```bash
claude mcp add --transport stdio --scope user cli-consumption -- \
  /absolute/path/to/cli-consumption mcp --database /absolute/path/to/usage.sqlite --share-safe
```

[Claude Code MCP configuration](https://code.claude.com/docs/en/mcp).

### Codex

Add this entry to your Codex `config.toml`.

```toml
[mcp_servers.cli-consumption]
command = "/absolute/path/to/cli-consumption"
args = ["mcp", "--database", "/absolute/path/to/usage.sqlite", "--share-safe"]
```

[Codex MCP configuration](https://developers.openai.com/codex/mcp).

### Gemini CLI

Add this entry under `mcpServers` in your Gemini CLI `settings.json`.

```json
{
  "mcpServers": {
    "cli-consumption": {
      "command": "/absolute/path/to/cli-consumption",
      "args": ["mcp", "--database", "/absolute/path/to/usage.sqlite", "--share-safe"]
    }
  }
}
```

[Gemini CLI MCP configuration](https://geminicli.com/docs/tools/mcp-server/).

### Tools and limits

| Tool | Purpose |
| --- | --- |
| `usage_summary` | Token, conversation, turn, and call totals with estimated cost. |
| `usage_by` | The same metrics grouped by `model`, `provider`, `project`, or UTC `day`. |
| `top_tools` | Rank tool names by count of timestamped calls inside the window. |
| `provider_status` | Adapter support, token semantics, and whether the database contains usage for each provider. |

Every tool accepts an optional `provider` name or documented alias. The first
three accept `days` from 1 to 90 (default 7) and an exclusive `end_date` in
`YYYY-MM-DD` format (default tomorrow in UTC). `usage_by` requires `by`. It
orders days chronologically and other groups by total tokens. Both `usage_by`
and `top_tools` accept a row `limit` from 1 to 50 (default 20) and return a
`truncated` flag. Usage totals cover the full selected window. Successful tool
results contain structured JSON and equivalent text for older clients. A response
exceeding 16 KiB as a serialized tool result
returns `result_limit_exceeded`; use a smaller limit or a shorter window.

Costs are estimates at public API list prices from the bundled table. Unpriced
calls remain unpriced and are counted separately.

## Check local budgets

Create a private `budgets.json` in the working directory or pass an explicit
`--config` path. The file is strict UTF-8 JSON with version `1`, up to 32 rules,
and a 64 KiB size limit. Direct symlinks are refused.

```json
{
  "version": 1,
  "timezone": "Europe/Paris",
  "budgets": [
    {
      "period": "day",
      "metric": "tokens",
      "provider": "claude",
      "warning": 100000,
      "limit": 150000
    },
    {
      "period": "month",
      "metric": "estimated_cost_usd",
      "project": "api",
      "model": "gpt-5",
      "warning": "5.00",
      "limit": "15.00"
    }
  ]
}
```

Omit a selector to include all values for that dimension. Selectors in the same
rule must all match. Provider aliases work as they do in `report`. Project and
model labels match the stored labels exactly. Token thresholds are integers.
Estimated USD thresholds are decimal strings with up to six fractional digits.
A warning threshold must be positive and below the limit, which is at most
1,000,000,000,000. Both thresholds take effect when reached.

The periods are the current calendar day, ISO week starting Monday, or calendar
month in the configured IANA timezone (UTC by default). Calls count from local
midnight at the start of the period through the instant the check began, including
both bounds. Daylight saving changes follow the local calendar. The call's own
timestamp determines its period even if its turn began earlier. Replica ownership
is resolved before applying windows and selectors, as in the other reports.

```bash
cli-consumption budget check --config budgets.json --database cli-consumption.sqlite
cli-consumption budget check --json --share-safe
```

A check reads the existing usage database at the current schema revision.
Run collection separately to keep the counters and database schema up to date.
The check measures recorded additive calls. A rule shows
`n/d` when there are no matching calls, a matching call has missing counters,
or an untimed or non-additive observation may belong to the period. Estimated
cost uses the bundled, versioned public API list prices from
[ADR 0008](decisions/0008-estimated-cost.md). One unpriceable call makes the
cost rule unavailable. Partial sums never trigger warnings or limits.

| Exit code | Meaning |
| --- | --- |
| `0` | All measured rules are below warning. One or more rules may be `n/d`. |
| `10` | At least one measured rule reached warning and none reached its limit. |
| `11` | At least one measured rule reached its limit. |
| `2` | Configuration, invocation, or database error. |

JSON uses schema `cli-consumption/budget-check` version `1`. The top-level
`status` has the first applicable value in the sequence `exceeded`, `warning`,
`unavailable`, `ok`. Detailed output identifies rules by their one-based order
in the file. JSON includes each rule's period, local calendar dates with an
exclusive end date, metric, value, thresholds, and status. Values are integers
for tokens, decimal strings for estimated USD, or `null` for `n/d`. Estimated
cost rules also include the bundled pricing currency and version at the report
level. Budget file and database failures use the fixed `{"error":{"code":"..."}}`
shape in JSON mode. Share-safe mode
reports only the overall status and fixed report metadata. It still discloses
whether the configured budget checks raised an alert.

### Use a Claude Code hook

Use a user-level [`UserPromptSubmit` command hook](https://code.claude.com/docs/en/hooks#userpromptsubmit)
to act before a new prompt is processed. Save this script as
`~/.local/bin/check-cli-budget` and make it executable. Put the budget file and
the separately collected database in the indicated user directories, or
adjust the paths. The executable must be on the hook's `PATH`.

```sh
#!/bin/sh
status=0
cli-consumption budget check \
  --config "$HOME/.config/cli-consumption/budgets.json" \
  --database "$HOME/.local/share/cli-consumption/usage.sqlite" \
  </dev/null >/dev/null 2>&1 || status=$?

case "$status" in
  10) printf '%s\n' '{"systemMessage":"Usage budget warning."}' ;;
  11) printf '%s\n' '{"decision":"block","reason":"Usage budget limit reached.","hookSpecificOutput":{"hookEventName":"UserPromptSubmit","suppressOriginalPrompt":true}}' ;;
  0) ;;
  *) printf '%s\n' '{"systemMessage":"Usage budget check failed."}' ;;
esac
```

In `~/.claude/settings.json`, add the hook to the existing settings.

```json
{
  "hooks": {
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "\"$HOME/.local/bin/check-cli-budget\"",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

Exit `10` displays a warning and lets the prompt proceed. Exit `11` returns a
blocking decision with a fixed message. An unavailable rule permits the prompt,
and a configuration or database failure displays a fixed diagnostic and also
permits it. The script discards the hook input and all budget command output.
It sends only the static messages shown above to Claude Code. The check applies
to usage already collected when the prompt is submitted.

## SQLite, PostgreSQL, migrations, and retention

A file path selects SQLite; a SQLAlchemy URL selects PostgreSQL:

```bash
uv run cli-consumption collect --provider all --database usage.sqlite
uv run cli-consumption collect --provider all \
  --database postgresql+psycopg://usage@localhost/cli_consumption
```

Pass credentials through environment variables or a secret manager rather than shell
history. `CLI_CONSUMPTION_DATABASE` can supply the database setting.

Commands upgrade schemas automatically. Exact published legacy schemas can be adopted;
unknown or modified schemas are refused. Back up production databases before upgrades,
stop or drain writers, and never run mixed application versions through one migration.
The [migration decision](decisions/0001-versioned-schema-migrations.md) documents
rollback and compatibility rules.

Preview retention before applying it:

```bash
uv run cli-consumption retention --keep-days 90 --database usage.sqlite
uv run cli-consumption retention --keep-days 90 --database usage.sqlite --apply
```

The dry run reports what would be removed, including git commit counters older than
the cutoff. `--apply` deletes old normalized metadata,
not provider sources or existing exports. Internal replay guards remain to prevent an
older graph-only copy from recreating retained relationships. The preview also counts
local statusline quota observations older than their fixed 90-day lifetime.

## Inspect active quota and activity blocks

```bash
uv run cli-consumption report blocks --provider codex --timezone Europe/Paris
uv run cli-consumption report blocks --machine laptop --json
```

Blocks are active as of now by default. Use `--until` to inspect the state at a
historical timestamp (a plain date uses the following local midnight). The view also
accepts `--database`, repeatable `--provider` and `--machine`, `--timezone` for terminal
timestamps, and `--json`. It reads full local machine/provider scope. Project, model,
breakdown, price, since, and share-safe options are unavailable for this view.

Observed Codex rows show the last reported percentages, resets, and a projected time
to 100% when the same rollout supplies enough evidence. The reported token rate
counts local calls, while the quota percentage can reflect usage outside this database.
A heuristic row starts with a timed additive call and groups the following five hours
of activity. It gives a local token rate with no quota percentage or exhaustion claim.
An empty report means no active window could be established from the stored data.

With [statusline quota recording](#claude-code-status-line) enabled, observed Claude
Code rows show the last percentage and reset per active window in the local database.
They have no machine, conversation, or account and supply no token rate or projected
exhaustion. A machine filter excludes these unscoped rows. For gateway spend limits,
the start and duration are unknown.

JSON uses `cli-consumption/block-report` schema version 1. Its `blocks` have `kind`
`observed` or `heuristic`, provider, machine, duration, UTC start/end, and local
tokens per minute (null at the start of the block). Observed rows also carry the slot,
observation timestamp, percentage, nullable limit reason and spend-control state, and
nullable projected exhaustion time. Quota timing and machine labels are private
operational metadata. Statusline observations use null for machine and token rate,
and gateway spend limits also use null for the start and duration.

The live and offline dashboards include **Quota windows** in the default layout.
For a saved custom layout, add it from the widget palette. The snapshot describes
windows active at generation time, or just before the selected end if it is in the
past. It applies the provider and machine filters. A project or model selection
has no quota view because the figures describe the whole scope. The local rate
uses the recorded activity in the active window, including activity before the
selected period when the window started earlier. Observed percentages may include
activity outside this database. The dashboard seeds heuristic blocks with calls
from the five hours before capture. All quota timestamps display in Europe/Paris.

Detailed offline HTML preserves the captured snapshot. The HTTP dashboard and
export routes include it only for authenticated requests. Statusline-recorded
quota observations remain local to the block report. Local date filters show the
snapshot when the capture instant is within the selection. Share-safe HTML and the
share-safe dataset omit it entirely. Very large scopes may exceed the scan limit
of 250,000 source rows per scan. The widget reports when this limit is reached.
The snapshot displays at most 100 active windows.

## Correlate git activity with usage

Collection can also read content-free commit counters from repositories you select.
Each `--git-repo PATH` must be a work tree root owned by you. `--git-activity` also
reads every `--project NAME=PREFIX` whose prefix is a work tree root:

```bash
uv run cli-consumption collect --provider codex --database usage.sqlite \
  --git-repo ~/src/service --git-days 30
uv run cli-consumption collect --provider all --database usage.sqlite \
  --project service=$HOME/src/service --git-activity
uv run cli-consumption report git --timezone Europe/Paris
uv run cli-consumption report git --project service --since 2026-09-01 --json
```

The same options work with `snapshot create` and `sync`. A repository takes the label
of the `--project` mapping that covers it, otherwise the last segment of its `origin`
URL without `.git`, which is how Codex labels conversations in a git repository. A
repository with neither is skipped. Commits come from local and remote-tracking
branches, without merges, within `--git-days` (1 to 366, default 30). By default only
commits whose author email matches the `user.email` of your global git configuration
count (a repository's own `user.email` is ignored; use `includeIf` in the global
configuration for per-directory emails); `--git-authors all` counts everyone. `--git-identity hmac` stores a keyed author pseudonym and needs
`CLI_CONSUMPTION_IDENTITY_KEY` (at least 32 bytes); `--git-identity raw` stores the
author email. Neither is needed for the report.

A commit present in several clones or machines counts once. Collection output reports
the number of repositories and commits, skip reasons such as
`git_repository_untrusted`, `git_not_repository_root`, or `git_origin_unavailable`,
and whether a bound (64 repositories, 10,000 commits per repository, 20,000 per run,
60 seconds, or 64 MiB of git output) stopped the read early.

`report git` prints commits, added and deleted lines, files changed, conversations,
tokens, and the estimated cost per project and local day, then per project and in
total, with tokens per commit, estimated cost per commit, and changed lines per
conversation. Only projects with commits appear. These ratios are correlations by
project label and day: they do not attribute commits to agents and are not a
productivity measure. The view accepts `--since`, `--until`, `--timezone`, repeated
`--project`, `--pricing`, and `--json` (schema `cli-consumption/git-activity-report`
version 1). See the [privacy boundary](privacy.md#git-activity-counters) and
[ADR 0014](decisions/0014-git-activity-counters.md).

## Usage insights

```bash
uv run cli-consumption report insights
uv run cli-consumption report insights --provider claude --since 2026-08-01 --json
uv run cli-consumption report insights --route-from claude-sonnet-4-5 \
  --route-to claude-haiku-4-5 --route-share 50
```

`report insights` derives optimization indicators from the stored, content-free usage
metadata, and the dashboard shows the shared indicators in its **Usage insights**
widget. They are correlations, not a measure of quality, productivity, or billing: a
high abort rate or a low cache rate can have many causes, and nothing here reads
prompts, responses, tool arguments, or results. The reports compute every indicator
at read time from stored metadata. The shared dashboard, terminal, and JSON
indicators use the same selection. The terminal computes the values
with SQL aggregates; tests check them against the dataset calculation on SQLite and
PostgreSQL, and a cross-test checks the Python and TypeScript dataset calculations
against one fixture.

The view accepts `--database`, `--since`, `--until`, `--timezone` (for plain dates),
repeatable `--provider`, `--project`, and `--machine`, `--share-safe`, `--pricing`, and
`--json`. `--by`, `--model`, and route options given without both `--route-from` and
`--route-to` are refused with `unsupported_insights_options`. Records
are selected like the dashboard's complete range: conversations that match the window
and filters, then only their activity inside the window. Weeks are UTC ISO weeks
starting on Monday.

**Unavailable is never zero.** Adapter capabilities determine coverage for cache
reads, compactions, interrupted turns, failed work items, and subagent relationships.
A provider that declares a signal contributes even when it has never produced an
event for that signal. A provider without the declaration is listed as unavailable
(`unavailable_providers` in JSON, `n/a for …` in text). Its records are excluded from
the numerator and denominator. Ratios without a denominator are `null` (`n/a`). When
no provider is covered, text and widget show the counts as `n/a`, and JSON retains
the aggregate count fields with an empty `providers` list.

Coverage for context pressure and repeated tool runs still depends on whether the
provider has stored context samples or turn-attached tool calls in any period,
project, or machine. Share-safe output disables repeated tool runs.

Detailed `report insights` shows reported terminal tool failures for the
qualified OpenCode 2.x and Antigravity ACP SQLite formats. It uses failed calls divided by
calls with a known terminal outcome, with separate completed, failed, and
unknown counts by projection format. `sqlite-v2-both` counts a call found
in both inline and separate parts within the same copy once. When equivalent
copies contribute evidence, coverage retains one of their observed sources.
`sqlite-step-status` identifies Antigravity's recorded step outcomes.
`sqlite-v1`, older stored calls
(`unknown`), and unsupported providers contribute only to the unknown count.
The terminal shows `n/a` and JSON returns `null` for an empty denominator.
When both known and unknown outcomes are present, the label marks the rate as a
**measured subset**.
The measurement describes observed tool execution and is unrelated to quality
or productivity. A terminal tool error can include an interruption or denial.

`POST /api/v1/reporting/tool-outcomes` requires a configured bearer token with
database-wide `read` access, including on localhost. An export token also has
`read` access. Requests without a recognized bearer token return HTTP 401.
The route accepts the same version, window, filters, and profile as the dashboard
query. Detailed responses carry the CLI JSON aggregate under `tool_outcomes`.
The authenticated web dashboard shows the rate and per-source coverage in
**Usage insights** for the selected window and filters. With a model filter
active, the dashboard shows `n/a` because terminal tool outcomes are aggregated
by conversation.
Share-safe responses, dashboard datasets, standalone HTML and CSV omit it.

`meta.usageSignalCapabilities` lists the selected canonical providers that declare
each of the five adapter signals. Version 1 datasets also carry combined coverage
in `meta.insightSignals`. Readers of older datasets use that coverage when present
or derive it from their rows. See [Provider support](provider-support.md) for the
qualified source formats and limits.

| Indicator | Definition | Signal that makes a provider covered |
|---|---|---|
| Cache read rate | Cache-read input tokens / input tokens, over measured calls (additive, conversation-aggregate, or context-snapshot semantics). Broken down by model and by project, at most 10 rows with an exact `Other models` / `Other projects` remainder. | Declared cache-read capability |
| Low-cache sessions | Conversations with at least 100,000 input tokens whose cache reads are below 50% of their input. | Same as cache read rate |
| Compactions per 100 turns | Compaction events × 100 / turns, plus conversations with at least one and with 3 or more compactions, and a trend over the 8 most recent UTC weeks with activity. | Declared compaction capability |
| High context pressure | Conversations with a context sample at or above 80% of the context window / conversations with a context sample. | Conversations with context samples |
| Aborted turns | Aborted turns / completed or aborted turns. A technical status, not task quality. | Declared interrupted-turn capability |
| Failed work items | Failed work items / completed or failed work items. | Declared failed-work-item capability |
| Repeated tool runs | Turns with at least one run of 3 or more identical consecutive tool names (ordered by sequence, each maximal run counted once; unnamed and unattached calls never form a run) / turns with tool calls. Unavailable in share-safe output, where tool names are replaced by categories. | Tool calls attached to turns |
| Subagent token share | Measured tokens of subagent child conversations / measured tokens, over covered providers. | Declared subagent relationship capability |

JSON uses `cli-consumption/usage-insights` schema version 1 with `window`, `filters`,
`share_safe`, `notice`, `pricing`, `indicators`, and `routing`. Ratios are fractions
between 0 and 1 rounded to six decimals (`per_100_turns` is per 100). Labels in
`by_model` and `by_project` have `kind` `label` or `remainder`.

`--route-from MODEL --route-to MODEL [--route-share PERCENT]` adds a routing what-if:
the selected calls of the source model are repriced at the target model's public list
prices, assuming unchanged token counts, and the difference is scaled by the share
(1 to 100, default 100). Calls are selected like the report totals: with a window, a
timed call needs a timestamp inside it and a turn, if any, started inside it. Only additive calls priced under both models enter the sums;
the others are counted in `unpriced_calls` and left out, and the amounts are `null`
when no call could be priced. It is an estimate under [ADR
0008](decisions/0008-estimated-cost.md), not an invoice, a recommendation, or a
guaranteed saving: another model would produce different token counts. Route options
are refused outside `insights` with `unsupported_route_options`; an invalid model name
or share is `invalid_route_model` or `invalid_route_share`.

Open **Routing simulation** in the detailed dashboard's **Usage insights** widget,
including offline HTML. Pick a source model from the visible calls, a priced target
from the public catalogue or the report, and a share from 1 to 100%. The result uses
the current dashboard selection and shows how many calls were priced under both
models and how many were left out. A detailed export with local prices uses bundled
rates for unobserved public targets, which can differ from a CLI simulation using the
same override file. Share-safe dashboards omit the simulation because rates tied to
pseudonyms could help identify models.

With `--share-safe`, labels become the dashboard's `project-N`, `machine-N`, and
`model-N` aliases (route models included, `model-unmapped` when a model has no alias),
the window is rounded to UTC days, and repeated tool runs are unavailable. Errors use
the fixed codes of `report`.

`report insights` computes its indicators with SQL aggregates and never loads the
selected records into memory, so the dashboard export's limits of 250,000 selected
records and an estimated 128 MiB of selected values do not apply: a year of history
needs no `--since`. Memory follows the number of selected conversations, model names,
projects, and ISO weeks, not the number of turns, calls, or events; on a synthetic
year of 2,200 conversations and 310,200 records, the report takes about 2 seconds and
100 MiB of resident memory on SQLite or PostgreSQL (`tests/benchmark_insights.py`).
One limit remains: the identifiers and provider keys of the selected conversations,
with the model and project names of their calls, are charged to the dashboard's 128
MiB index budget, and the `--share-safe` aliases to a budget of the same size. The
budget is an estimate of the indexes, not of every working structure: a store with
hundreds of thousands of distinct model names can use more memory than it before
reaching it. A selection beyond it fails with `report_limit_exceeded` and `limit`
`index_bytes` rather than reporting partial indicators, since a truncated selection
would bias every ratio; narrow the report with `--since` and `--until`, or with
`--provider`, `--project`, or `--machine`. The error never includes labels, paths, or
counts from the database. The dashboard widget computes the same indicators from the
exported dataset, so an export still needs a selection within the dashboard limits.

## Claude Code status line

`cli-consumption statusline` prints one short line for the
[Claude Code status line](https://code.claude.com/docs/en/statusline) (stdin schema
checked on 2026-12-04):

```text
session 1.2M · today 8.4M · cache 92% · est. session $3.41 today $21.08 · 5h 24% (17:30) · 7d 41% (Mon 09:00)
```

- `session` and `today` count the tokens of the current Claude Code session and of
  Claude Code calls since local midnight, each deduplicated model call once, as
  `report session` and `report daily` do.
- `cache` is the share of the session's input tokens read from the prompt cache.
- `est.` is the estimated cost at public API list prices
  ([ADR 0008](decisions/0008-estimated-cost.md)), not an invoice. `n/a` means that no
  call could be priced; it is never shown as zero. `>=` marks a lower bound: some
  calls with tokens have no price, or part of the session could not be read.
- `5h` and `7d` repeat the quota windows that Claude Code passes in `rate_limits` on
  stdin for Claude.ai subscriptions, with the local reset time in parentheses.
  Quota recording is off by default.

The command never collects. It reads totals from SQLite in read-only mode and adds the
responses of the current session that are not collected yet by reading at most the
last 2 MiB of the session transcript. Schedule `cli-consumption collect` (for example
hourly) to keep the daily total current for other sessions. Without a database, the
session total still comes from the transcript and `today` shows `n/a`. PostgreSQL URLs
are not supported by this command: its totals then show `n/a`.

Install the package as a tool so that the command starts quickly (`uv run` adds its
own startup time), then add it to `~/.claude/settings.json`:

```bash
uv tool install cli-consumption
cli-consumption collect --provider claude --database ~/.local/share/cli-consumption/usage.sqlite
```

```json
{
  "statusLine": {
    "type": "command",
    "command": "cli-consumption statusline --database ~/.local/share/cli-consumption/usage.sqlite --timezone Europe/Paris"
  }
}
```

Options:

- `--database`, `-d`: SQLite path or `sqlite:///` URL. Defaults to
  `$CLI_CONSUMPTION_DATABASE`, then `cli-consumption.sqlite` in the current directory,
  which is the session's working directory: set it explicitly.
- `--timezone`: IANA name for local midnight and reset times; `local` by default.
- `--format`: comma-separated segments in display order, from `session`, `today`,
  `cache`, `cost`, and `quota`. The default shows all of them; for example
  `--format today,quota`.
- `--record-quotas` records validated quota percentages and resets in the existing local
  SQLite database, after flushing the line. Run `collect` with the updated package
  first to migrate an existing database. Each UTC minute keeps the first valid observation per window. If SQLite is
  busy or unavailable, the sample is skipped. The statusline purges expired samples
  in small batches on subsequent opted-in runs. `retention --apply` purges all samples
  older than 90 days even when quota recording is off. Snapshot and sync omit them.
- `--no-color`: plain text. A non-empty `NO_COLOR` also disables colors.

With `--record-quotas`, the quota segment also displays the percentage and reset of
a gateway `spend_limit`. Spend resets after today include their local calendar date.
The [official statusline documentation](https://code.claude.com/docs/en/statusline#spend-limit-fields),
checked on 2026-12-04, defines the value as percent of the gateway limit used
(including overages above 100%) and the reset as Unix epoch seconds. This command
accepts spend percentages up to 10,000% and a reset within 31 days plus one hour. It
discards raw amounts and the optional period label.

Invalid options exit with status 2 and a fixed message. Any other problem (empty,
malformed, oversized, or deeply nested stdin, a missing or unreadable database or
transcript) still prints a line, with `n/a` where a value is unknown, and exits with
status 0 so that Claude Code keeps the line visible. A measured run on a database with
4,000 calls of the day and a 2 MiB transcript tail takes about 15 ms of work and about
70 ms including interpreter startup.

## Central collector and synchronization

Copied files are simplest for personal or air-gapped use. For recurring collection,
start the metadata-only API:

```bash
export CLI_CONSUMPTION_API_TOKEN="$(your-secret-provider)"
export CLI_CONSUMPTION_READ_TOKEN="$(your-secret-provider)"
export CLI_CONSUMPTION_EXPORT_TOKEN="$(your-secret-provider)"
export CLI_CONSUMPTION_LAYOUT_TOKEN="$(your-secret-provider)"
uv run cli-consumption serve \
  --database postgresql+psycopg://usage@localhost/cli_consumption \
  --host 0.0.0.0
```

For a local, single-command dashboard, install Node.js 20.9 or newer and run:

```bash
uv tool run cli-consumption serve --front
```

The wheel contains the production Next.js application, so this path needs neither a
repository checkout nor npm. The command binds both services to loopback, prompts for
an independent dashboard password of at least 12 characters, and creates transient
scoped API and session credentials when their normal environment variables are not
set. Set `CLI_CONSUMPTION_DASHBOARD_PASSWORD` for non-interactive startup. Use
`--front-port` to change the dashboard port; `--front-host` deliberately accepts only
a loopback address. Production deployments should continue to run the two services
separately as described in the deployment guide.

Send locally detected snapshots from another machine:

```bash
export CLI_CONSUMPTION_API_TOKEN="$(your-secret-provider)"
uv run cli-consumption sync --provider all \
  --endpoint https://usage.example.test
```

For automation, require clean parsing and emit one deterministic result:

```bash
uv run cli-consumption sync --provider all --strict --json \
  --endpoint https://usage.example.test
```

`sync` follows the automatic mode of `collect` and accepts `--incremental` and
`--no-incremental`. A batched provider sends each batch as soon as it is collected,
as one or more partial snapshots bounded by the `max_request_bytes` the collector
advertises (32 MiB by default). A partial snapshot is ingested exactly like a batch of
`collect`: it never replaces or deletes a Codex subagent graph already stored by the
collector, which only a complete, non-batched snapshot refreshes. A single
conversation larger than that bound cannot be split: that provider stops locally with
`provider_limit_exceeded` before any request for it, and other providers continue. Each request is
acknowledged before the next, so a rerun after any failure is safe and an unchanged
rerun writes nothing. A remote failure stops only that provider's remaining batches.
The JSON result adds `"incremental": true` and `incremental_trigger`; each batched
provider reports `batches`, `requests`, `received`, `written`, `skipped`,
`malformed`, `batch_duplicates`, and `oversized`. `--strict` validates every batch
locally before the first request.

Upload an existing normalized SQLite database without copying the database or its
sidecars:

```bash
uv run cli-consumption upload-db \
  --database ./cli-consumption.db \
  --endpoint https://usage.example.test \
  --since 2026-08-01T00:00:00Z \
  --until 2026-09-01T00:00:00Z \
  --json
```

The command validates and extracts the complete selection before opening the HTTP
client, then uploads providers in deterministic order. Identical fragments reuse a
stable idempotency key across invocations; a richer fragment receives a new key and
atomically replaces the retained copy. The collector must advertise replay receipts.
Default mode continues after an independent provider failure, while `--strict` stops
and marks remaining providers as skipped. Output never includes the database path,
time bounds, endpoint, token, idempotency key, payload, remote body, or exception text.

Independent providers continue after an upload failure, so JSON reports ordered
per-provider outcomes and an explicit `complete` flag. Remote failures use fixed codes
and omit bodies, paths, payloads, tokens, and exception text. Idempotent collectors
allow three bounded attempts for transient failures; legacy collectors receive one.

The application refuses non-loopback binding without a token. The client refuses plain
HTTP beyond loopback unless `--allow-insecure` is explicit. Production requires a
TLS-terminating reverse proxy or ingress, rate and connection limits, trusted proxy
configuration, token rotation, backups, monitoring, and access-log redaction. Uvicorn
access logs are disabled because URLs and query strings are untrusted.

The ingestion token grants only `ingest`. The read token grants only `read`; the export
token grants both `read` and `export`. Reporting filters are accepted only in strict,
bounded POST bodies. For example, a server-side client can request a dataset with:

```bash
curl --fail --silent --show-error \
  -H "Authorization: Bearer ${CLI_CONSUMPTION_READ_TOKEN}" \
  -H "Content-Type: application/json" \
  --data '{"version":1,"window":{"since":"2026-08-01T00:00:00Z","until":"2026-09-01T00:00:00Z"},"filters":{"providers":["codex"],"machines":[],"projects":[],"models":[]},"profile":"detailed"}' \
  https://usage.example.test/api/v1/reporting/dashboard
```

The related routes are `/api/v1/reporting/filters`,
`/api/v1/reporting/conversations`, `/api/v1/reporting/conversation`, and
`/api/v1/reporting/export`.
Conversation cursors and references are opaque and expire; restart pagination after a
fixed `pagination_expired` response. They are process-local and therefore also expire
when the service restarts. All reporting responses disable caching. Requests,
responses, and errors never include SQL/provider identifiers, hashes, source labels,
receipt keys, paths, tokens, or exception text.

The [production deployment guide](deployment.md) provides a pinned single-host example
with PostgreSQL, automatic TLS, explicit capacity bounds, secret rotation,
backup/restore, monitoring, and retention procedures.

Use `GET /health` for process liveness; it never opens the database. Use `GET /ready`
for traffic readiness; it returns `200` only when the database and expected schema are
available, otherwise a generic `503`, within a two-second application deadline. Both
routes are intentionally unauthenticated for infrastructure probes and every response
has a bounded `X-Request-ID`.

Clients send strict snapshot schema version 8. Collectors accept versions 1 to 8
and apply a 32 MiB request-body limit. Version 8 adds optional tool outcomes to
version 7's git commit counters and version 6's rate limit samples. The `partial` flag
marks batches produced by `sync` and `snapshot create`. A client requires its schema in
the collector's advertised range, so upgrade receivers first. The
[architecture guide](architecture.md) specifies retries, replay receipts, database
timeouts, readiness locking, and deployment order.

## Refresh stored usage after an upgrade

Run `collect` against the same database and source locations after upgrading. You
can use `--incremental` for large stores. A newer adapter can replace an equal-event
copy even when the corrected token totals are lower. This refreshes Qwen reasoning
counts and gives Claude model calls the keys needed to deduplicate replicated usage.
A replay with no changes skips the local ingestion run. The ordinary `collect --json`
result reports a null `run_id` for such a replay.

When a transcript is gone, for example after Claude Code's `cleanupPeriodDays`,
the report keeps the last stored counters for that conversation. A usable source
copy can refresh the history later. For central databases, upgrade the collector
before rerunning `sync` or `upload-db` with the updated client.

## Diagnostics and automation

`providers` reads the canonical adapter registry and can inspect local stores, including supported directory overrides:

```bash
uv run cli-consumption providers --json
```

Results are deterministic and contain only provider names, support metadata, fixed
compatibility states, fixed `issues` labels, and fixed warning codes. The store is
inspected the way `collect` reads it, including the automatic switch to bounded
batches, so a store that is only too large for one snapshot is still `compatible`.
The states are `no-data`, `detected`, `compatible`, `oversized` (collection works but
skips at least one file over a per-file size limit), `degraded` (inspection failed,
malformed records are skipped, or the only configured stores were unavailable), and
`unsupported-schema`. `issues` lists `inspection-failed`, `malformed-records`, and
`oversized-file` as applicable; a `degraded` store with an oversized file reports both
issues. The JSON `schema_version` is 3. Results never expose paths, identifiers,
record content, counts, or parser errors.

`collect`, `snapshot create`, `snapshot ingest`, `sync`, `upload-db`, `export`,
`retention`, `report`, and `quick` accept `--json`. Run
`uv run cli-consumption COMMAND --help` for complete options.

# ADR 0018: Content-free retry and first-attempt signals

## Status

Proposed for [G1L-903](https://linear.app/g1lom/issue/G1L-903/mesurer-les-reprises-et-la-reussite-au-premier-essai-sans-contenu),
following the usage indicators from G1L-668.

## Implementation note

[G1L-915 / PR #138](https://github.com/Guillaume-Lombardo/cli-consumption/pull/138)
qualified terminal tool outcomes for the OpenCode 2.x SQLite projection and
declared `toolOutcomes` in the adapter registry. Migration 0017 and snapshot
schema 8 carry the fixed outcome and projection provenance. Detailed CLI
insights and the authenticated API expose the aggregate, with a measured subset
label when coverage is partial. Share-safe and dashboard output omit the signal.

[G1L-920](../opencode-retry-qualification.md) qualified the limits of the
OpenCode v2.4.4 SQLite trace. A retained journal can show observed scheduling.
The default local CLI does not retain those event rows, and the retained
schedule cannot explicitly identify the successor attempt within one logical
request. Observed request retries and first-attempt technical completion
remain `n/d`. Silent transport recovery prevents inferring full attempt
coverage. The qualification adds no collection or reporting fields.

## Baseline before G1L-915

- A normalized turn has a lifecycle status (`completed`, `aborted` or
  `in-progress`) and no retry predecessor. A model call has token counters
  and an optional replica deduplication key. It has no attempt count, error
  class or terminal outcome. A tool call has a name, optional outer name,
  timestamp, sequence and optional turn. It has no outcome or retry link.
  Work items have their own lifecycle including `failed`.
  (`src/cli_consumption/models.py:164`, `:177`, `:203`, `:213`.)
- Codex maps explicit task end and abort events to turn status and separately
  stores work-item status with its own denominator. For example, a command
  work item can be marked failed after a nonzero exit. The tool projection records
  invocations. Claude Code projects assistant tool-use entries and treats a
  result-only user entry as a continuation of its current turn.
  (`src/cli_consumption/adapters/codex.py:757`, `:785`, `:883`, `:1142`,
  `src/cli_consumption/adapters/claude.py:426`, `:839`.)
- The existing repeated-tool indicator measures runs of at least three
  consecutive matching names in a turn. It cannot identify retries, recovery
  or tool failure. Share-safe mode suppresses it because names become tool
  categories. Replica deduplication removes copied responses from usage totals
  and cannot distinguish an edit-and-resend from a new request.
  (`src/cli_consumption/insights_report.py:416`,
  `src/cli_consumption/insights_sql.py:537`,
  [usage](../usage.md#usage-insights) and [ADR 0010](0010-replicated-model-call-deduplication.md).)

## Signals and coverage

| Signal | Evidence required | Result |
| --- | --- | --- |
| Reported tool-call outcome | A structured terminal state on that call, or a terminal record explicitly joined to that call within its message/session context. | Count reported terminal failures and completions. Failure rate = failures / calls with a qualified terminal outcome. Pending, missing and contradictory outcomes remain unknown. A terminal tool error can include an interruption or a denial. |
| Explicit tool retry | A source link from the new call to the earlier failed call, with qualified terminal states if reporting recovery. Same name, sequence or arguments are insufficient. | Count linked retries separately from tool failures. Report as unavailable until a source qualifies. |
| Explicit turn retry | A durable edge from a new turn to the exact turn it retries, with an explicit retry or edit-and-resend operation. A session resume, fork or shared parent by itself supplies no such edge. | Count linked retry turns when qualified. This signal describes a new user turn and excludes retries internal to model calls. |
| Observed model request retry | A qualified explicit attempt/start relationship within one logical CLI request. A scheduled retry without a subsequent linked attempt is evidence of scheduling only. Separate 429 and 5xx only if a structured numeric code is available with documented semantics. | Count observed retries independently of request outcome. A rate uses only logical requests with complete attempt coverage and a terminal outcome. Temporary transport retry scheduling can be reported separately if request/attempt matching fails qualification. |
| First-attempt technical completion | For a qualified instrumented logical request, evidence of the original attempt, a terminal outcome and complete visibility into retry attempts through that terminal outcome. | Completed on original attempt / terminal logical requests with complete coverage. Pending and ambiguous chains are excluded with coverage reported. A completed coding task or a successful user outcome at the first attempt is unmeasurable from these inputs. |

A zero numerator means zero in the **measured population** with a positive
denominator. A provider with an undeclared capability, a source version
without it, legacy rows with unknown coverage, or an empty denominator yields
`n/d`. In mixed selections, expose the measured denominator and incomplete
coverage and keep unsupported populations out of the denominator. Whole-scope
rates with incomplete required coverage display unavailable. Sparse
known-outcome samples may be labelled as a measured subset. Never interpret a
missing failure event or a final success as evidence of a complete retry
trace. Rates describe technical events observed by the CLI and cannot measure
quality, user satisfaction or productivity.

## Provider feasibility

[G1L-905 / PR #132](https://github.com/Guillaume-Lombardo/cli-consumption/pull/132)
declares `cache`, `compaction`, `aborts`, `workItems` and `delegation` in
`AdapterSpec`. Codex has all five; Claude Code has `cache` and `aborts`;
OpenCode had `cache`, `compaction` and `aborts` before G1L-915 added
`toolOutcomes`. Retry signals remain undeclared. Extend the capability contract
only when an adapter's source and version qualify, and track actual observation coverage
independently. (`src/cli_consumption/adapters/registry.py:71`, `:249`, `:266`,
`:567`, `src/cli_consumption/dashboard.py:575`, `:911`.)

| Provider | Existing evidence and next step |
| --- | --- |
| OpenCode | The qualified 2.x adapter deduplicates message/call pairs in the SQLite projection and maps structured `state.status` values `completed` and `error`. The projection clears its assistant retry marker at later steps. For v2.4.4, a retained retry event can establish scheduling and its optional structured HTTP status. The event leaves the successor attempt unidentified and misses silent transport recovery. See the [qualification note](../opencode-retry-qualification.md). |
| Claude Code | Transcript tool results are a candidate only if the supported format reliably provides a structured error flag and a unique tool-use link. Qualify before enabling outcomes. A tool-use link connects invocation to result, and copied assistant response IDs establish replica ownership. Neither identifies a new retry. Terminal turn or model-request retry coverage is unavailable. |
| Codex | Task completion, turn abort and work-item failure establish separate lifecycle facts. Consider explicit tool completion statuses in a specifically qualified rollout history mode. Invocation-only and unsupported modes stay unknown. Token counts, repeated quota samples, and aborted/next-turn sequences provide no retry edge or request attempt coverage. |
| Remaining adapters | Use the existing registry capabilities for existing insights. Tool outcomes and all retry signals stay unavailable until their source and version have a durable, structured signal with synthetic qualification. |

OpenCode sources for qualification are the pinned
[tool and retry event schema](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/schema/src/session-event.ts)
and [projection updates](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/message-updater.ts).
The adapter reads the allowlisted usage event from SQLite. Tool outcomes come
from the projected parts. See [provider support](../provider-support.md#opencode).

In v2.4.4, the transport recovery branch can return `RecoverFull` and start
another request without emitting `session.retry.scheduled`. Keep the technical
first-attempt rate unavailable until the qualified trace can see those
attempts or prove they cannot occur in its measured cohort.
([Transport recovery outcome](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/step.ts#L240-L246)
and [request loop](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/llm.ts#L379-L387).)

## Options and recommendation

| Option | Trade-off |
| --- | --- |
| Infer retries from nearby turns, tool names or content fingerprints | Produces false positives on normal iteration, polling, edits and parallel calls. Content fingerprints would cross the collection boundary and remain linkable. Reject. |
| Keep the existing indicators | Preserves current coverage and storage. Interruption and work-item failure answer different questions from retries. |
| Qualify explicit metadata in the sources already collected | Gives auditable, provider-specific coverage. Requires null-safe versioning, migration if persisted and clear denominator labels. |

Start with reported terminal tool outcomes in OpenCode 2.x. Evaluate explicit
model retry evidence next and publish only the granularity the trace proves.
A finished assistant message and a durable scheduled event can at most prove
scheduling if an additional attempt cannot be uniquely identified. Keep
explicit user-turn and tool-call retry lineage unavailable until a supported
source qualifies. No overall first-attempt success metric is recommended.

If persisted, prefer an optional fixed tool outcome enum and the smallest
nullable request-level retry/outcome marker that answers the qualified
question. Join source records with validated identifiers in bounded adapter
memory and discard new raw IDs after deriving normalized values. If an
explicit retry edge eventually needs persistence, reference existing normalized
owner IDs, reject self/cyclic or unresolved ambiguous edges, and preserve
ownership across imports and retention. Keep old rows unknown and support
deterministic recollection without duplicating observations or changing
unrelated conversation IDs. Version new snapshot fields and deploy readers
before producers. Use SQLite and PostgreSQL migrations with legacy and
downgrade coverage per [ADR 0001](0001-versioned-schema-migrations.md).

## Privacy and share-safe review

| Surface | Proposed boundary |
| --- | --- |
| Source and adapter memory | Allowlisted event kinds, terminal state enum, bounded attempt ordinal, optional structured status category and bounded correlation keys already present in the source. When needed, use event order and normalized timestamps to join within one session or logical request. Ignore prompts, responses, tool arguments/results, output, error prose, headers and arbitrary metadata even when present in the same record. Never derive fingerprints from content. |
| Snapshot and SQL | Nullable derived enum, retry/outcome flag or bounded count and coverage state where required. Keep per-attempt timestamps, raw request/tool IDs, error bodies, message text and raw events out of new fields. |
| CLI and authorized reporting | Start with aggregate counts/rates and capability/coverage only. No raw IDs, call history, retry edges or exact event timing in the new output. Use the same authorization as other reporting reads. Label the indicator as operational and independent of quality and productivity. |
| Share-safe API, HTML and CSV | Omit new retry/outcome data and coverage in the first version, including embedded datasets. Small counts can reveal a specific failure or make it linkable to daily activity. Detailed standalone/CSV output also omits new fields in the first version. |
| Logs, errors and fixtures | Enforce bounded, strict scalar allowlists and fixed diagnostic codes. Use synthetic canaries in sibling prompt, error, argument and result fields. Assert absence from snapshots, SQL including transfer exports, API, HTML/CSV, logs and errors even for malformed records. |

An authorized aggregate still reveals operational activity. Extend
[the privacy inventory](../privacy.md) with approved fields, purposes and
retention before enabling collection.

## Implementation backlog

1. **[OpenCode terminal tool outcomes (G1L-915)](https://linear.app/g1lom/issue/G1L-915/mesurer-les-etats-terminaux-des-appels-doutil-opencode).** Qualify the 2.x SQLite projection,
   including inline and separately stored parts. Map explicit terminal states
   and report qualified failure/completion counts and coverage. Test duplicate,
   malformed, incomplete, unrecognized and legacy records, retention and
   recollection. Add snapshot compatibility and SQLite/PostgreSQL migrations if
   persisted. Prove share-safe omission, canary absence and CLI/report parity
   for surfaces that expose the metric.
2. **[OpenCode observable model retries (G1L-920)](https://linear.app/g1lom/issue/G1L-920/qualifier-et-mesurer-les-retries-dappel-modele-observables-dans).** Qualify the pinned durable event
   stream with synthetic traces for scheduled, canceled and actually started
   retries, transport recovery without a scheduled event, duplicate events,
   multiple steps, terminal errors and missing links. Publish only scheduling
   where a started attempt cannot be uniquely linked. A linked started retry
   can be counted with an unknown terminal outcome. A technical first-attempt
   rate needs a fully covered terminal denominator. Separate structured 429/5xx
   where qualified and leave unknown
   reasons unclassified. Apply the same migration, idempotency, privacy and
   `n/d` gates before exposing any new metric.
3. **[Explicit tool and turn retry lineage (G1L-917)](https://linear.app/g1lom/issue/G1L-917/qualifier-les-liens-explicites-de-reprise-de-tour-et-dappel-doutil).** Qualify an explicit retry edge in
   at least one supported source before shipping its metric. Cover edit/resend,
   copied and forked history, resume, ordinary same-tool repetition, unresolved
   references and cycles. Prove retries are counted only with an explicit edge
   and remain `n/d` for unqualified providers. Record a negative result if no
   format qualifies. Keep prompts, results, commands and arguments outside the
   evidence contract.

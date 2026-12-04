# OpenCode 2.4.4 request retry qualification

[G1L-920](https://linear.app/g1lom/issue/G1L-920/qualifier-et-mesurer-les-retries-dappel-modele-observables-dans)
examines the [request retry signal in ADR 0018](decisions/0018-content-free-retry-signals.md)
for the OpenCode 2.x SQLite adapter. The qualification is pinned to
[OpenCode v2.4.4](https://github.com/anomalyco/opencode/tree/5b84793faccfc258d866080ae3d9bdc3586c6ae9).
**Observed request retries and first-attempt technical completion remain
unavailable (`n/d`).** The default local store lacks a durable scheduling
history. A retained event journal can show observed retry scheduling. Each
schedule belongs to an assistant message and leaves the successor attempt
unidentified. That observation describes an operational decision to wait and retry.
It supplies no measure of quality or productivity.

## Evidence at each boundary

| Boundary | Structured evidence | Qualification |
| --- | --- | --- |
| Scheduling | `session.retry.scheduled.1` carries a session, an assistant message, a positive attempt ordinal and a scheduled time. The writer emits it before the backoff. The assistant projection keeps a `retry` marker until the next start or session settlement. | One valid event in a retained journal establishes one observed schedule. The projected marker is a point-in-time observation and cannot reconstruct schedule history. |
| Attempt | `session.step.started.1` carries a session, assistant message and dispatch timestamp. The runner passes the retry ordinal to its tracing span. The durable start has no ordinal, scheduled-event reference or independent logical request key. | A repeated assistant ID can show multiple published starts for one message. A retry after partial output can change the assistant ID, and preparing a retry can also change it through compaction. The start and schedule do not explicitly identify the same attempt. |
| Settlement | `session.step.ended.1` and `session.step.failed.1` address the assistant message. A failed step can have a subsequent retry after partial output. The session execution can span multiple steps. | The reported step terminal state is valid at its own boundary. A completed assistant projection or execution cannot identify a first-attempt completion or a qualified logical-request outcome across retries. |
| HTTP cause | `error.status` is optional and declared as an integer from 100 through 599. The provider error converter obtains it from the structured HTTP response status. | At the error-observation boundary, 429 and 500–599 are distinct. A missing value, boolean, string, duplicate key or out-of-range value supplies no qualified code. Error type, message, body and headers cannot establish a numeric code. |

[Event schema](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/schema/src/session-event.ts),
[retry writer](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/retry.ts#L60-L75),
[attempt and tracing](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/step.ts#L80-L103),
[start publisher](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/publish-stream-event.ts#L123-L145),
[message projection](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/message-updater.ts),
[structured error schema](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/schema/src/session-error.ts)
and [HTTP status conversion](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/to-session-error.ts#L142-L151).

The event schema marks these kinds durable. Retaining event payloads in the
SQLite `event` table is a separate bus option that defaults to false. The
local CLI server leaves that option unset. The workerd server sets it to
true, and the upstream runner test fixture enables it. A table with no matching
rows therefore gives no coverage evidence. The event primary key and unique
aggregate/sequence pair identify journal records within a store. Neither a
database copy nor a repeated ordinal supplies a new observation. An ordinal
belongs to the runner's retry policy for one logical step and can recur in
separate steps. A missing owner or contradictory copy gives no additional
evidence. [SQLite event schema](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/event/sql.ts),
[bus retention](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/bus.ts#L197-L229),
[server option](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/server/src/routes.ts#L184-L189),
[local server options](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/cli/src/server-process.ts#L99-L140),
[workerd profile](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/server/src/workerd.ts#L155-L167)
and [logical step policy](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/llm.ts#L238-L260).

## Qualification cases

A standalone v2.4.4 binary used isolated data directories and a loopback
OpenAI-compatible fixture. The fixture counted requests and returned synthetic
stream output or an HTTP error. A separate loopback Responses WebSocket
fixture returned the structured `previous_response_not_found` error before any
output, then completed the rebuilt request. After each run, SQLite inspection
selected only event kinds and the relevant structured scalar fields. For
cancellation, the fixture held the retry in backoff with a 20-second
`Retry-After` and interrupted the CLI upon observing the projected retry ordinal.

| Local scenario | Loopback requests | Persisted evidence |
| --- | ---: | --- |
| Immediate completion | 1 | No retained event rows. The assistant finished with `stop`. |
| 429 or 503, then completion | 2 each | No retained event rows. Both assistant projections finished with `stop` and cleared the retry marker. The live retry reports carried numeric 429 and 503 respectively. |
| 429, then interruption during backoff | 1 | The in-flight projection showed ordinal 2 and numeric 429. After interruption the marker was gone and the journal contained no rows. |
| Terminal 401 | 1 | No retained event rows. The assistant recorded `error` and numeric status 401. |
| 503, then a completed tool call and another ordinary step | 3 | No retained event rows. Two assistant messages recorded `tool-calls` and `stop`. The existing adapter and authenticated reporting preserved the completed tool outcome. |
| WebSocket rejection, then `RecoverFull` and completion | 2 | One completed assistant, no retry marker and no retained event rows. Live output reported one step start and no scheduled retry. |

The retained-journal cases below come from inspection of OpenCode's pinned
runner fixtures and their assertions.

- **Cancellation and exhaustion.** An interrupted backoff leaves a scheduled
  event even though the fixture receives only one request. Exhaustion can
  produce several starts and schedules for one assistant followed by a
  single reported step failure. [Backoff
  fixture](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/test/session-runner.test.ts#L6686-L6700)
  and [exhaustion fixture](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/test/session-runner.test.ts#L7258-L7295).
- **Multiple steps and missing links.** The fixture retries an initial model
  request and then runs an ordinary next step, for three total requests.
  After partial output, settlement and the schedule can refer to the old
  assistant before the runner allocates a fresh ID. Session order and adjacency
  cannot replace an explicit request/attempt relation. [Step-limit
  fixture](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/test/session-runner.test.ts#L7298-L7329),
  [partial-output continuation](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/test/session-runner.test.ts#L7066-L7091)
  and [ID replacement](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/llm.ts#L348-L356).
- **Transport recovery without scheduling.** Before output, a continuation
  rejection can return `RecoverFull` before the retry policy or step
  settlement. The runner loops into another provider attempt without waiting
  for a scheduled retry. The fixture asserts two requests and no schedule
  for both a successful rebuild and a repeated rejection. The publisher
  can leave the rejected request without a durable start. A final step and
  zero schedules therefore cannot establish a first-attempt completion.
  [Recovery condition](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/step.ts#L251-L272),
  [request loop](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/runner/llm.ts#L339-L397)
  and [recovery fixtures](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/test/session-runner.test.ts#L6702-L6724).

For a boundary check on the existing adapter, a disposable copy of the
429-then-completion store received duplicate schedule payloads, a start
without its assistant link, an unresolved terminal event with a string
status, and a malformed row with duplicate keys. Synthetic canaries were
placed in source text and error siblings. The copy produced an identical
normalized snapshot and repeat ingestion wrote zero rows. The canary was
absent from collection diagnostics, normalized SQL, the transfer snapshot,
authenticated reporting, detailed and share-safe HTML, and CSV. The
collector's event reader selects only the already-qualified usage event.

This qualification adds documentation only. There are no retry fields in
normalized storage (SQLite or PostgreSQL), snapshot transfers, detailed or
share-safe reporting, or exports. A future request-level metric needs a
qualified retained request identity and per-attempt start linkage. First-attempt
completion also needs complete attempt coverage, including silent recovery,
through an attributable terminal outcome.

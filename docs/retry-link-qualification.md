# Explicit retry link qualification

[G1L-917](https://linear.app/g1lom/issue/G1L-917/qualifier-les-liens-explicites-de-reprise-de-tour-et-dappel-doutil)
examines the two lineage signals in [ADR 0018](decisions/0018-content-free-retry-signals.md).
Linked user-turn retries remain unavailable (`n/d`). Copilot CLI 1.0.119
qualifies a narrow subset of linked tool invocations from permission recovery.
The evidence covers an episode with a unique predecessor. It describes
attempted invocations, including denials.

The review used the [provider qualification ledger](provider-support.md#qualification-ledger),
its linked synthetic fixtures, and pinned upstream schemas and writers where
available. Closed formats are limited to the documented behavior and fixtures
for the supported stores. Provider versions below identify the scope of the
review. A rewind target, branch point, delivery identifier, result identifier,
or transient retry state can answer a different question from the lineage in
this ADR.

## Candidate signals

| Format examined | Fields and producer behavior | Qualification |
| --- | --- | --- |
| Gemini CLI history JSON and JSONL at `6b254d0` | `$rewindTo` identifies the first discarded message. `$patch` message and tool call IDs address records being updated. The recorder assigns each subsequent message its own ID. [Record types](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/services/chatRecordingTypes.ts), [recording and rewind](https://github.com/google-gemini/gemini-cli/blob/6b254d01e029c1e5bef86cd321f8abdd762e577f/packages/core/src/services/chatRecordingService.ts). | The same rewind record can be followed by a resubmission, a different prompt, or no submission. No new message carries the rewind target as its retry predecessor. A patch updates the original record. |
| Qwen Code 0.29.3 chat JSONL | A `subtype: rewind` record uses `parentUuid` for the surviving prefix and `systemPayload.truncatedCount` for the UI items removed. Ordinary turns receive their own `promptId`. OpenTUI reuses that ID when retrying a failed prompt. Ink uses `SendMessageType.Retry`, which the recorder treats as another attempt of the same logical turn. The workspace session-agent store also has `retryOf` on run records. [OpenTUI retry](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/cli/src/ui/opentui/live-turn.ts#L1268-L1301), [Ink retry](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/cli/src/ui/hooks/use-llm-stream.ts#L5919-L5926), [user record writer](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/core/client.ts#L4953-L5018), [chat recorder](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/services/chatRecordingService.ts), [session-agent run contract](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/agents/session-agents/contract.ts). | Chat ancestry has no operation linking the new prompt to the discarded one. Session-agent run lineage belongs to a different store and entity type. |
| Amp unversioned thread mirror | The CLI can edit a prior message and reset the thread, or restore the prefix. The mirror exposes `messages[].messageId` or `id`; association between a `tool_use` ID and its result is scoped to one invocation. [Edit and restore behavior](https://ampcode.com/guides/context-management), [mirror qualification](provider-support.md#amp). | The UI operation is documented. The supported mirror evidence gives no durable old-to-new turn reference or failed-call predecessor. |
| Pi 1.8.0, session schema v3 at `867444a` | Selecting a user entry in `/tree` repopulates the editor and submitting creates a branch. `id` and `parentId` identify entries and history ancestry; `parentSession` identifies the source of a fork. `context_edit.targetId` modifies the context contribution of an existing entry. [Sessions](https://github.com/earendil-works/pi/blob/867444aa64f64a5dd69efe74a620530fa5fd37ea/packages/coding-agent/docs/sessions.md), [session format](https://github.com/earendil-works/pi/blob/867444aa64f64a5dd69efe74a620530fa5fd37ea/packages/coding-agent/docs/session-format.md), [message writer](https://github.com/earendil-works/pi/blob/867444aa64f64a5dd69efe74a620530fa5fd37ea/packages/coding-agent/src/core/session-manager.ts#L1243-L1252). | A new user entry records its branch parent. Several abandoned entries may share it. A context edit retains the original entry's identity and creates no new user turn. |
| OpenCode 2.4.4 SQLite and durable events | `session.revert.committed.to` records the revert boundary. Prompt admission reconciles its own `id` and can commit a staged revert before admitting new work. `session.tool.called`, `session.tool.success` and `session.tool.failed` use `assistantMessageID` and `id` for the same invocation. `session.retry.scheduled` records an assistant message and attempt ordinal. [Event schema](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/schema/src/session-event.ts), [prompt admission](https://github.com/anomalyco/opencode/blob/v2.4.4/packages/core/src/session/session.ts#L167-L201). | A commit can occur independently of the next prompt. There is no predecessor on admission, and reusing an admission ID reconciles the original request. Tool terminal states belong to the same call. Scheduling concerns model attempts. |
| OpenCode 1.18.23 SQLite and Kilo Code 7.8.40 SQLite | Session revert state points to a `messageID` and optional `partID`. Message ancestry and the `callID` and `state.status` on a tool part describe the current history and invocation. [OpenCode revert](https://github.com/anomalyco/opencode/blob/v1.18.23/packages/opencode/src/session/revert.ts), [OpenCode part types](https://github.com/anomalyco/opencode/blob/v1.18.23/packages/opencode/src/session/message-v2.ts), [Kilo fork writer](https://github.com/Kilo-Org/kilocode/blob/v7.8.40/packages/opencode/src/session/session.ts#L842-L909), [Kilo retry processing](https://github.com/Kilo-Org/kilocode/blob/v7.8.40/packages/opencode/src/session/processor.ts#L994-L1070). | Reverts cut history, forks copy history, and processor retries concern model attempts. A terminal tool part has no successor pointer. |
| Mistral Vibe 3.2.1 Unified sessions and 2.25.0 legacy logs | In 3.2.1, the `turn/retry` RPC takes `expected_turn_id` and returns the new `turn`. The app server starts an injected request and writes the IDs of superseded turns in `meta.json` as `retried_turn_ids`. Session ancestry uses `parent_session_id` and Unified identity. [RPC types](https://github.com/mistralai/mistral-vibe/blob/v3.2.1/vibe/app_server/protocol.py#L4371-L4380), [retry and metadata writer](https://github.com/mistralai/mistral-vibe/blob/v3.2.1/vibe/app_server/_unified_harness_backend_adapter.py#L18706-L18821), [reopen fixture](https://github.com/mistralai/mistral-vibe/blob/v3.2.1/tests/app_server/backend_contract/test_turns.py#L851-L904). | The persisted list identifies the old turns. It has no new-turn ID or pair, and the RPC request and response are outside the collected files. Legacy history IDs describe messages and ownership. |
| Codex rollout JSONL at `2f761ae`, legacy and paginated history | Turn lifecycle uses `turn_id`; rollback records `num_turns`. `turn_attribution.parent_turn_id` and `root_turn_id` trace causal or delegated work. An interrupted-turn recovery reuses its turn ID. The daemon continuation sets `turn_trigger: daemon_recovery` on new internal work and carries the original root lineage. `forked_from_id` and `history_base` describe copied or referenced history. Function-call results can use `call_id` for the invocation. Guardian denial assessments are transient and approval injects context without starting a new turn. [Protocol](https://github.com/openai/codex/blob/2f761ae8210082c21cdd471131fa2118680a6059/codex-rs/protocol/src/protocol.rs), [rollout policy](https://github.com/openai/codex/blob/2f761ae8210082c21cdd471131fa2118680a6059/codex-rs/rollout/src/policy.rs), [turn attribution and recovery](https://github.com/openai/codex/blob/2f761ae8210082c21cdd471131fa2118680a6059/codex-rs/protocol/src/turn_input.rs#L73-L104), [daemon continuation](https://github.com/openai/codex/blob/2f761ae8210082c21cdd471131fa2118680a6059/codex-rs/app-server/src/request_processors/daemon_continuation.rs#L82-L111), [approval handler](https://github.com/openai/codex/blob/2f761ae8210082c21cdd471131fa2118680a6059/codex-rs/core/src/session/handlers.rs#L756-L778). | Attribution records origin and causal scope. The daemon continuation supplies neither a new user input nor an exact predecessor field. Approval supplies no edge between two invocations. |
| Claude Code unversioned transcript JSONL at ledger pin `82f1e00` | `uuid` and `parentUuid` represent transcript ancestry. Copied messages retain `message.id` and `requestId`; forked entries can carry `forkedFrom`. `tool_use_id` on a result (including `is_error` when supplied) refers to the invocation that produced it. Rewind restores a draft for editing or sending. [Checkpointing](https://code.claude.com/docs/en/checkpointing), [adapter qualification](provider-support.md#claude-code), [tool result schema](https://github.com/anthropics/anthropic-sdk-python/blob/b4b7916deaf4e5570cd627b1ae7ee4394a4de39f/src/anthropic/types/beta/beta_tool_result_block_param.py). | Copied identity and result correlation do not name a retry. A result-only user entry can also continue the original turn. |
| Kimi Code 2.9.0 Wire 1.5 and kimi-cli 1.52.0 Wire v1 | `turn.prompt` has `origin` (which permits `retry`), `promptId` and `turnId` for the current operation. The retry method forces the existing loop to continue. `forkedFrom` and `forked` mark copied history. Legacy `TurnBegin`, `ToolCall` and `ToolResult` describe current operations. [Wire manifest](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/docs/wire-manifest.d.ts), [retry method](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/agent/loop/loopService.ts#L1376-L1382), [adapter qualification](provider-support.md#kimi-code-cli). | Even the origin enum supplies no predecessor turn ID. Neither the fork boundary nor a tool result identifies a new retry. |
| OpenHands CLI 1.16.0 and Canvas 1.48.0 / agent server 1.66.0 | `forked_from_conversation_id` and `forked_from_event_id` identify the source branch. `MessageEditEvent.target_event_id` targets an earlier assistant message or finish action for display. Native observations reference `action_id` and `tool_call_id`; ACP stores updates of the same call. [Adapter qualification](provider-support.md#openhands-cli), [message edit event](https://github.com/OpenHands/software-agent-sdk/blob/8d806dc2013070807f9666785c4e3f463ea1708a/openhands-sdk/openhands/sdk/event/message_edit.py#L24-L49), [navigation](https://github.com/OpenHands/software-agent-sdk/blob/8d806dc2013070807f9666785c4e3f463ea1708a/openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py#L1180-L1202), [ACP call event](https://github.com/OpenHands/software-agent-sdk/blob/8d806dc2013070807f9666785c4e3f463ea1708a/openhands-sdk/openhands/sdk/event/acp_tool_call.py). | Navigation creates a sibling on the next append and can precede any later request. The edit changes the display of an existing message. An observation or ACP update belongs to its original invocation. |
| Grok Build unversioned sessions at `2bdd1d6` | ACP `retry_state` reports a retry state or attempt. The event journal's `McpAuthRetry` has a server name, trigger and success flag. [ACP retry state](https://github.com/xai-org/grok-build/blob/2bdd1d6a6369de0e8c68132ea4539e9abd9e14a8/crates/codegen/xai-grok-shell/src/extensions/notification.rs#L1294), [journal event](https://github.com/xai-org/grok-build/blob/2bdd1d6a6369de0e8c68132ea4539e9abd9e14a8/crates/codegen/xai-grok-session-events/src/types.rs#L298-L302). | Neither record supplies IDs for a new turn and its predecessor or for two distinct tool calls. |
| GitHub Copilot CLI 1.0.119, event schema v1 | Tool execution start and completion share `toolCallId`. Durable `session.permission_recovery` snapshots add the owner, episode and ordered attempts with optional `toolCallId` and an explicit `relation`. The shipped schema marks `session.snapshot_rewind` and `assistant.turn_retry` ephemeral. [Shipped schema package](https://registry.npmjs.org/@github/copilot-linux-x64/-/copilot-linux-x64-1.0.119.tgz), [release notes](https://github.com/github/copilot-cli/blob/v1.0.119/changelog.md#L139-L140), [rewind documentation](https://docs.github.com/en/copilot/how-tos/copilot-cli/use-copilot-cli/chronicle#rewinding-a-session). | Two original snapshots can identify a unique source attempt and a new invocation. Rewind and internal retry still supply no durable edge between user turns. |

## Other supported stores screened

These rows list the relevant metadata visible in the supported source contracts
and repository fixtures. The [ledger](provider-support.md#qualification-ledger)
pins the versions and primary provenance for each row.

| Store | Metadata examined and limitation |
| --- | --- |
| Aider unversioned analytics JSONL | `message_send` properties have usage counters and labels without turn or tool-call lineage. |
| Amazon Q Developer CLI 1.19.7 conversation state | `history[].request_metadata.message_id` identifies a single request; `tool_use_ids_and_names` lists invocations. |
| Cline SDK unversioned index and message JSON at `2a0f048` | Message `id`, `role`, and `tool_use` blocks identify the current operation. `importedFrom` and `sessionHistoryOrigin` describe imported history. |
| Continue unversioned CLI session JSON at `5522c6f` | `sessionId`, `history[].message`, and `toolCallStates[].toolCall.id` identify a session, messages and per-call state. |
| Crush 0.105.0 SQLite | Session/message IDs, `tool_call` and `tool_result` parts, and finish reason record identity and outcome or completion within the current history. |
| Cursor CLI 2026.12.02-8b70b6c transcript JSONL and SQLite | `agentId` locates chats; transcript roles and `tool_use` and `tool_result` blocks describe the current message. |
| Goose 1.61.1 / SQLite schema v16–v18 | Session identity, `messages` and `toolRequest` blocks identify the session and tool invocations. The usage ledger carries counters. Recipe retries increment `attempts` on the existing kickoff message and reset subsequent history within that turn. [Retry operation](https://github.com/aaif-goose/goose/blob/v1.61.1/crates/goose/src/agents/state_machine/ops_retry.rs). |
| Plandex unversioned self-hosted conversation JSON | `planId`, `id`, `num` and `stopped` describe ownership, identity, order and completion. The supported store has no tool-call records. |

## Copilot permission recovery

The Linux x64 distribution embeds `package/schemas/session-events.schema.json`.
A disposable 1.0.119 installation used a loopback provider that supplied two
synthetic calls and returned a denial to each assisted-approval assessment.
The native journal persisted this sequence:

1. First call starts.
2. The episode records one `initial` attempt for that call.
3. The first call completes with `success: false`.
4. A distinct call starts.
5. The same episode retains its first attempt and adds one `retry` attempt
   for the new call. The episode is `blocked` with `reason: repeated_attempt`.
6. The second call completes with `success: false`.

The authoritative snapshots identify the only earlier attempt by scope,
ordinal and explicit relation. Each attempt names a tool invocation. Start
and terminal records resolve those IDs in order on one chain of `parentId`
references rooted in the original journal header. An unrelated call with missing
metadata does not invalidate the episode. The collector ignores
`requestFingerprint` and never uses names, payloads, content
comparisons or hashes to establish lineage. An incomplete assessment does not
qualify, even when the episode contains a `retry` label.

Use `cli-consumption retry-links --source COPILOT_HOME` on a trusted local
source or copy. Repeat `--source` to scan copies and add `--json` for structured
output. The initial scope is the original pre-resume prefix of unrotated
1.0.119 journals. Each recovery record in that prefix must have an original
envelope rooted at the journal header, belong to the main session, have a
valid episode ID and carry one or two valid attempts with the matching status
and reason. The shipped event schema makes `ownerAgentId` optional. A
follow-up loopback run with 1.0.119 omitted it on both main-session recovery
records. The collector accepts omission or explicit `null` for the main session.
A single invalid recovery record leaves every recovery episode in that
journal unresolved.
Conflicting claims within a journal or the same episode ID in distinct
sessions also prevent a link. An identifiable claim in another session can
make an episode ambiguous even when that claim lacks a complete proof.

Inspection stops at the resume marker. A valid original marker preserves the
prefix, so a partially written later record cannot change its evidence.
Unsupported versions, split history, conflicting copies, malformed resume
markers, and incomplete final lines encountered before resume leave the
journal unavailable. The scan limits each prefix to 250,000 records, each
line to 8 MiB, each file to 256 MiB, and total reads to 512 MiB. A journal
that exceeds a read limit counts as unavailable. Episode claims observed
before the limit still inform conflict detection as scanning continues.

Output includes journal coverage, identifiable recovery episodes observed
within that coverage, and the number unresolved. For a supported prefix with
valid recovery records, `observed_recovery_episodes` counts distinct episode
IDs from validated snapshots. If a recovery record is invalid or outside the
header's ancestry, the count uses every distinct syntactically valid episode ID
claimed by recovery records in that prefix, including invalid records. All of
these episodes are unresolved. Unavailable journals contribute zero to this
count. The `unavailable_journals` count combines distinct session IDs for
unavailable journals with each selected path whose session ID could not be
established.
A journal can contribute coverage with no identifiable episodes.
`linked_permission_recovery_retries` counts only qualified permission
recovery links and displays `n/d` (`null` in JSON) if none qualify.

## Case checks

The synthetic fixtures exercise [rewind and patch handling](../tests/test_gemini_adapter.py),
[active branch selection and malformed records](../tests/test_qwen_adapter.py),
[copied transcript history](../tests/test_claude_replicated_calls.py),
[split journals and partial records](../tests/test_copilot_adapter.py), and
[distinct calls that reuse a tool ID across messages](../tests/test_opencode_adapter.py).
The [retry qualification fixtures](../tests/test_copilot_retry_links.py)
exercise the qualified episode and reject unsupported versions, edit or rewind
records, ordinary repetition, copied and resumed history, malformed or
ambiguous relations, and cycles.

| Scenario | Qualification behavior |
| --- | --- |
| Edit and resend versus rewind then an unrelated prompt | A durable operation must link the exact discarded turn to the exact new submission. Rewind plus adjacency, shared ancestry, and display-only edits leave it unavailable. |
| Copied history, fork, or resume | An explicit operation must belong to new work. Reused IDs and branch headers describe history sharing. |
| Ordinary tool repetition, including after a failure | A fresh invocation must explicitly name the earlier failed call. A repeated name and a result joined to its own call cannot establish that edge. |
| Adversarial input and malformed, missing, ambiguous or cyclic links | A qualified episode requires valid identifiers and chronological ordering. Duplicate or conflicting observations, missing targets, self-links and cycles leave the link unresolved. Unknown keys cannot declare a capability. |

## Data boundary

The local command retains bounded structural metadata while scanning and emits
only aggregate technical observations and coverage. Episode IDs, attempt IDs,
tool-call IDs, argument, result and error content, and request fingerprints
remain outside its output. Qualified observations describe the CLI's recorded
operations independently of quality and productivity.

Normal collection, database schemas, snapshots, transfer, reporting API,
share-safe datasets, standalone HTML and CSV have no retry fields. Synthetic
canaries cover the command and existing collection and export surfaces.

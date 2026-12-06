# Provider support

| Provider | Provider name | Aliases | Status | Default local source | Token semantics |
| --- | --- | --- | --- | --- | --- |
| Aider | `aider` | — | `supported` | `~/.aider/analytics.jsonl` | `additive` |
| Amazon Q Developer CLI | `amazon-q` | — | `supported` | `~/.local/share/amazon-q/data.sqlite3` | `unavailable` |
| Amp | `amp` | — | `supported` | `~/.local/share/amp/threads/` | `additive` |
| Antigravity | `antigravity` | — | `supported` | `~/.t3/userdata/providers/antigravity/*/antigravity-acp/ and ~/.gemini/antigravity-cli/` | `additive` |
| Claude Code | `claude` | `claude-code` | `supported` | `~/.config/claude/projects/ and ~/.claude/projects/` | `additive` |
| Cline CLI | `cline` | — | `supported` | `~/.cline/data/sessions/sessions.db` | `additive` |
| Codex | `codex` | — | `supported` | `~/.codex/sessions/` | `additive` |
| Continue CLI | `continue` | — | `supported` | `~/.continue/sessions/` | `additive` |
| Crush | `crush` | — | `supported` | `~/.local/share/crush/` | `context-snapshot` |
| Cursor CLI | `cursor` | — | `supported` | `~/.cursor/` | `unavailable` |
| Gemini CLI | `gemini` | — | `supported` | `~/.gemini/tmp/` | `additive` |
| GitHub Copilot CLI | `copilot` | — | `supported` | `~/.copilot/session-state/` | `conversation-aggregate` |
| Goose | `goose` | — | `supported` | `~/.local/share/goose/sessions/sessions.db` | `additive` |
| Grok Build | `grok` | — | `supported` | `~/.grok/sessions/` | `additive` |
| Kilo Code | `kilo` | — | `supported` | `~/.local/share/kilo/kilo.db` | `additive` |
| Kimi Code CLI | `kimi` | — | `supported` | `~/.kimi/sessions/ and ~/.kimi-code/sessions/` | `additive` |
| Mistral Vibe CLI | `mistral-vibe` | — | `supported` | `~/.vibe/logs/session/` | `conversation-aggregate` |
| OpenCode | `opencode` | — | `supported` | `~/.local/share/opencode/` (standard and channel databases) | `additive` |
| OpenHands CLI | `openhands` | — | `supported` | `~/.openhands/conversations/ and ~/.openhands/agent-canvas/conversations/` | `additive` |
| Pi | `pi` | — | `supported` | `~/.pi/agent/sessions/` | `additive` |
| Plandex | `plandex` | — | `supported` | `/plandex-server` | `additive` |
| Qwen Code | `qwen` | — | `supported` | `~/.qwen/projects/` | `additive` |

“Supported” means the adapter has synthetic fixtures, extracts conversations, turns,
models, token usage, and tool names when available, and passes privacy regression tests.
It does not mean that token counters are equivalent to invoices.

`--provider all` detects every supported provider from its expected data directory and
ingests each metadata-only snapshot independently. With no explicit source it checks
local stores using the directory precedence below. With repeated `--source` paths,
only those directories are checked against provider store layouts.

Provider metadata is maintained in one registry: canonical name, aliases, adapter,
default home, detection markers, support state, and token semantics. `providers --json`
uses that same registry to check default local stores and emits deterministic
JSON. Only implemented, supported adapters appear in command output; planned adapters
do not. Token semantics are one of `additive`, `conversation-aggregate`,
`context-snapshot`, or `unavailable`; a missing counter is never presented as a measured
zero in provider capability output. Its
compatibility status is one of:

- `no-data`: no registered detection marker was found;
- `detected`: a store was recognized but contained no supported conversation;
- `compatible`: supported conversations parsed without malformed records, in one
  snapshot or in the bounded batches that `collect` would use;
- `oversized`: collection works, but batched collection skips at least one file over
  a per-file size limit;
- `degraded`: inspection failed safely, some records were malformed, or the only
  configured stores were unavailable;
- `unsupported-schema`: the provider format was recognized but its schema is outside
  the adapter's supported range.

Each result also lists fixed `issues`: `inspection-failed`, `malformed-records`, and
`oversized-file`. A store with malformed records and an oversized file is `degraded`
with both issues. The JSON `schema_version` is 3.

The diagnostic is deliberately coarse: it does not persist collected records or emit
local paths, environment values, provider identifiers, record counts, malformed
values, or parser errors. The optional JSON field `warning` has the fixed value
`provider_home_unavailable` when a configured directory or database file cannot be
used. A provider with another usable store can still report `compatible`.

Collection failures expose only the canonical provider name and a fixed code:
`provider_limit_exceeded` for an input or snapshot safety bound,
`provider_format_incompatible` for a recognized but unsupported store schema, and
`invalid_snapshot` when normalized metadata violates the provider-neutral contract.
Unexpected adapter failures use `provider_collection_failed`. Exception messages,
paths, and record values are never included.

## Local directory overrides

Explicit `--source` values take priority over environment discovery. For each store
below, the first nonblank variable selects the source. When none is set, the default
in the matrix applies. A home can be an absolute directory or a directory symlink that
resolves to an accessible target. Tilde expansion must yield an absolute path unless
the provider row documents a relative-path rule.
Unavailable overrides are skipped with a fixed warning. Other configured stores
remain eligible, including the other entries in a Claude list or the other Kimi
generation. A shared root may exist before a CLI creates its store.

| Provider | Directory precedence and layout | Upstream source |
| --- | --- | --- |
| Aider | Use `--source` with a directory containing `analytics.jsonl`. `AIDER_ANALYTICS_LOG` selects a file, outside directory discovery. | [Options reference](https://aider.chat/docs/config/options#analytics) |
| Amazon Q | `Q_CLI_DATA_DIR`, then `XDG_DATA_HOME/amazon-q` on Linux. | [Data directory and database path](https://github.com/aws/amazon-q-developer-cli/blob/15cc8f3cd18c4272925ce1c7053268eedff1ea0a/crates/agent/src/agent/util/directories.rs#L26-L48) |
| Amp | `XDG_DATA_HOME/amp` on platforms other than macOS and Windows. | [Amp CLI 0.0.1796328042-g1050db distribution](https://www.npmjs.com/package/@ampcode/cli-linux-x64/v/0.0.1796328042-g1050db) |
| Antigravity | `ANTIGRAVITY_HOME` replaces default discovery. Use a store containing `conversations/` or the T3 directory containing ACP profiles. | [Antigravity CLI ACP](https://antigravity.google/docs/ide/extensions/acp/) |
| Claude Code | `CLAUDE_CONFIG_DIR` replaces both defaults and accepts a comma-separated list of config homes. Otherwise read `XDG_CONFIG_HOME/claude` (defaults to `~/.config/claude`) together with `~/.claude`. | [Settings directory](https://code.claude.com/docs/en/settings), [upstream changelog](https://github.com/anthropics/claude-code/blob/82f1e0093d89ad6ab5f999f42b2f9c4d682ccd50/CHANGELOG.md#L12336), [ccusage list and fallback conventions](https://github.com/ccusage/ccusage/blob/main/docs/guide/claude/index.md) |
| Cline | `CLINE_DATA_DIR`, then `CLINE_DIR/data`. | [SDK storage paths](https://github.com/cline/cline/blob/2a0f0485807a95c181bf8077da5689101f8b3cb1/sdk/packages/shared/src/storage/paths.ts#L158-L192) |
| Codex | `CODEX_HOME` selects the common root of `sessions/` and `archived_sessions/`. | [Home resolution](https://github.com/openai/codex/blob/2f761ae8210082c21cdd471131fa2118680a6059/codex-rs/core/src/config/mod.rs#L5040-L5050) |
| Continue | `CONTINUE_GLOBAL_DIR` selects the parent of `sessions/`. | [CLI session storage](https://github.com/continuedev/continue/blob/5522c6f44ca0ac3528b37244818fbfa39b5af470/extensions/cli/src/session.ts#L47-L54) |
| Crush | `CRUSH_GLOBAL_DATA`, then `XDG_DATA_HOME/crush`, selects the global registry. Per-project directories recorded by Crush, including ones configured via `CRUSH_DATA_DIR`, are read through that registry. | [Global data precedence](https://github.com/charmbracelet/crush/blob/v0.105.0/internal/config/load.go#L1649-L1660), [project registry](https://github.com/charmbracelet/crush/blob/v0.105.0/internal/projects/projects.go#L38-L41), [configuration reference](https://github.com/charmbracelet/crush/blob/v0.105.0/docs/configuration/01-index.md#L177-L194) |
| Cursor CLI | `CURSOR_CONFIG_DIR`, then `XDG_CONFIG_HOME/cursor`, for `chats/`. Independently, `CURSOR_DATA_DIR` for `projects/`. Both stores default to `~/.cursor` as their parent. | [Cursor CLI 2026.12.02-8b70b6c distribution](https://downloads.cursor.com/lab/2026.12.02-8b70b6c/linux/x64/agent-cli-package.tar.gz) |
| Gemini CLI | `GEMINI_CLI_HOME/.gemini`. | [Gemini configuration](https://geminicli.com/docs/reference/configuration/#environment-variables) |
| GitHub Copilot CLI | `COPILOT_HOME` selects the parent of `session-state/`. | [Configuration directory](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference) |
| Goose | `GOOSE_PATH_ROOT/data/sessions`, then `XDG_DATA_HOME/goose/sessions`. | [Path resolution](https://github.com/aaif-goose/goose/blob/v1.61.1/crates/goose/src/config/paths.rs), [session database location](https://github.com/aaif-goose/goose/blob/v1.61.1/documentation/docs/tutorials/clawmetry.md#L44) |
| Grok Build | `GROK_HOME` selects the parent of `sessions/`. | [Session documentation](https://github.com/xai-org/grok-build/blob/2bdd1d6a6369de0e8c68132ea4539e9abd9e14a8/crates/codegen/xai-grok-pager/docs/user-guide/17-sessions.md#L18) |
| Kilo Code | `XDG_DATA_HOME/kilo`. The adapter expects the standard `kilo.db` filename. | [Session history](https://github.com/Kilo-Org/kilocode/blob/v7.8.40/packages/kilo-docs/pages/code-with-ai/agents/session-history.md#L154) |
| Kimi | `KIMI_SHARE_DIR` selects the legacy home. Independently, `KIMI_CODE_HOME` selects the 2.x home. | [Legacy share directory](https://github.com/MoonshotAI/kimi-cli/blob/main/src/kimi_cli/share.py), [2.x bootstrap](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/app/bootstrap/bootstrap.ts#L208) |
| Mistral Vibe | `MISTRAL_VIBE_SESSION_ROOT` selects the session directory directly. Relative values resolve from the current working directory. Otherwise `VIBE_HOME` selects the base containing `logs/session/`. | [Harness root resolver](https://github.com/mistralai/mistral-vibe/blob/0634fdb8368ad71b1f52597c2ad82339f5163d87/harness/runtimes/python/python/mistralai_vibe_local_harness/vibe/_host.py#L7416-L7425), [session log path](https://github.com/mistralai/mistral-vibe/blob/0634fdb8368ad71b1f52597c2ad82339f5163d87/vibe/core/paths/_vibe_home.py#L18) |
| OpenCode | `OPENCODE_DB` selects one database. Relative values use `XDG_DATA_HOME/opencode` or `~/.local/share/opencode/`. | [Database path resolver](https://github.com/sst/opencode/blob/v2.4.4/packages/cli/src/database-path.ts) |
| OpenHands CLI | `OPENHANDS_CONVERSATIONS_DIR` points directly to conversations. Otherwise use `OPENHANDS_PERSISTENCE_DIR/conversations`. Independently, `OH_CONVERSATIONS_PATH` points directly to the Agent Canvas conversations, otherwise `~/.openhands/agent-canvas/conversations/`. | [CLI locations](https://github.com/OpenHands/OpenHands-CLI/blob/1.16.0/openhands_cli/locations.py#L4-L22), [Canvas paths](https://github.com/OpenHands/OpenHands/blob/53cd7143471ea41f4625e14caf6c52d7c30b6ad4/docker/entrypoint.sh#L186-L195) |
| Pi | `PI_CODING_AGENT_SESSION_DIR` points directly to session files. Otherwise use `PI_CODING_AGENT_DIR/sessions`. | [Environment variables](https://github.com/earendil-works/pi/blob/867444aa64f64a5dd69efe74a620530fa5fd37ea/packages/coding-agent/docs/environment-variables.md#L81-L82) |
| Plandex | `PLANDEX_BASE_DIR` selects the self-hosted store layout. Use a trusted offline copy. | [Self-hosted storage](https://github.com/plandex-ai/plandex/blob/e2d772072efadbe41d2946d97d79be55532dbab5/docs/docs/hosting/self-hosting/advanced-self-hosting.md#L63-L73) |
| Qwen Code | `QWEN_RUNTIME_DIR`, then `QWEN_HOME`, for the root of `projects/`. | [Runtime and global homes](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/config/storage.ts#L165-L203), [project directory](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/config/storage.ts#L615-L623) |

## Qualification ledger

The registry records the exact synthetic contract used to qualify every adapter. The
fixture links below contain generated test data rather than copied provider content;
the provenance link identifies the primary upstream project or documentation used to
verify the format. Qualification dates use UTC. A scheduled GitHub Actions check runs
weekly and fails once any entry is more than 90 days old, prompting maintainers to
recheck the upstream format and refresh its synthetic fixture before changing the
date. A passing age check does not prove that an undocumented local format has not
changed between releases.

| Provider name | Qualified version | Qualified on | Format | Synthetic fixture | Primary provenance | Qualification limits |
| --- | --- | --- | --- | --- | --- | --- |
| `aider` | analytics schema (unversioned) | `2026-12-03` | analytics JSONL | [fixture](../tests/test_aider_adapter.py) | [Aider](https://github.com/Aider-AI/aider/tree/5dc9490bb35f9729ef2c95d00a19ccd30c26339c) | Opt-in analytics; no projects, tools, cache, reasoning, or durations. |
| `amazon-q` | CLI 1.19.7 / conversation state (unversioned) | `2026-12-03` | SQLite conversations and serialized state | [fixture](../tests/test_amazon_q_adapter.py) | [Amazon Q Developer CLI](https://github.com/aws/amazon-q-developer-cli/tree/15cc8f3cd18c4272925ce1c7053268eedff1ea0a) | Persistent conversations only; token counters unavailable; successor Kiro CLI not read. |
| `amp` | thread mirror (unversioned) | `2026-12-03` | thread JSON | [fixture](../tests/test_amp_adapter.py) | [Amp manual](https://web.archive.org/web/20260825165815id_/https://ampcode.com/manual) | No subthreads, compactions, reasoning split, or latency. |
| `antigravity` | ACP 1.5.17 | `2026-12-05` | SQLite trajectories with protobuf metadata | [fixture](../tests/test_antigravity_adapter.py) | [Antigravity CLI ACP](https://antigravity.google/docs/ide/extensions/acp/) | Local cascade conversations only; standalone layout unverified; no fork lineage or retries. |
| `codex` | rollout schema (unversioned) | `2026-12-03` | active and archived session rollout JSONL, plain or Zstandard-compressed | [fixture](../tests/test_codex_adapter.py), [compressed fixtures](../tests/test_codex_zstd_rollouts.py) | [Codex](https://github.com/openai/codex/tree/2f761ae8210082c21cdd471131fa2118680a6059) | Local rollout metadata from plain JSONL or one dictionary-free Zstandard frame. |
| `copilot` | CLI 1.0.119 / event schema v1 | `2026-12-03` | session event JSONL | [fixture](../tests/test_copilot_adapter.py) | [GitHub Copilot CLI](https://github.com/github/copilot-cli/tree/v1.0.119) | Shutdown aggregates only; no per-turn token attribution; bounded split-journal history. |
| `continue` | session schema (unversioned) | `2026-12-03` | session JSON | [fixture](../tests/test_continue_adapter.py) | [Continue](https://github.com/continuedev/continue/tree/5522c6f44ca0ac3528b37244818fbfa39b5af470) | No reliable message timing, context windows, compaction timing, or latency. |
| `crush` | CLI 0.105.0 | `2026-12-03` | project registry and additive SQLite migrations | [fixture](../tests/test_crush_adapter.py) | [Crush](https://github.com/charmbracelet/crush/tree/v0.105.0) | Latest context snapshot only; no additive per-call usage. |
| `cursor` | CLI 2026.12.02-8b70b6c | `2026-12-03` | transcript JSONL and chat SQLite | [fixture](../tests/test_cursor_adapter.py) | [Cursor CLI](https://web.archive.org/web/20260815113223id_/https://cursor.com/docs/cli/overview) | No per-message timing or tokens; model attribution is incomplete; subagent stores excluded. |
| `gemini` | session history (unversioned) | `2026-12-03` | active history JSON and JSONL | [fixture](../tests/test_gemini_adapter.py) | [Gemini CLI](https://github.com/google-gemini/gemini-cli/tree/6b254d01e029c1e5bef86cd321f8abdd762e577f) | Nested agents excluded; hashed projects are not reversed. |
| `goose` | CLI 1.61.1 / schema v18 | `2026-12-03` | SQLite sessions and usage ledger | [fixture](../tests/test_goose_adapter.py) | [Goose](https://github.com/aaif-goose/goose/tree/v1.61.1) | Schemas v16-v18; no legacy JSONL, subagents, reasoning, or latency. |
| `grok` | session schema (unversioned) | `2026-12-03` | summary, updates, and events JSONL | [fixture](../tests/test_grok_adapter.py) | [Grok Build](https://github.com/xai-org/grok-build/tree/2bdd1d6a6369de0e8c68132ea4539e9abd9e14a8) | No costs, subagent relationships, rewinds, or manual compactions. |
| `claude` | transcript schema (unversioned), synthetic subagent and usage fixtures | `2026-12-03` | project session and subagent JSONL | [fixture](../tests/test_claude_adapter.py) | [Claude Code](https://github.com/anthropics/claude-code/tree/82f1e0093d89ad6ab5f999f42b2f9c4d682ccd50) | Sessions, subagents, thinking, advisor iterations, and cache-write durations; no context windows, effort, or latency. |
| `cline` | SDK session schema (unversioned) | `2026-12-03` | SQLite session index and message JSON | [fixture](../tests/test_cline_adapter.py) | [Cline](https://github.com/cline/cline/tree/2a0f0485807a95c181bf8077da5689101f8b3cb1) | No costs or arbitrary task metadata; imported sessions excluded; artifacts must remain present. |
| `kilo` | CLI 7.8.40 | `2026-12-03` | SQLite session, message, and part tables | [fixture](../tests/test_kilo_adapter.py) | [Kilo Code](https://github.com/Kilo-Org/kilocode/tree/v7.8.40) | CLI store only; no legacy IDE tasks, cloud sessions, or subagents. |
| `kimi` | Kimi Code 2.9.0 / Wire 1.5 and kimi-cli 1.52.0 / Wire v1 | `2026-12-03` | session state JSON and wire event JSONL | [fixture](../tests/test_kimi_adapter.py) | [Kimi Code CLI](https://github.com/MoonshotAI/kimi-code/tree/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58) | Legacy selected model unavailable; imported and forked history excluded; hashed work directories are not reversed. |
| `mistral-vibe` | CLI 3.2.1 and 2.25.0 layouts | `2026-12-03` | session meta JSON and messages JSONL | [fixture](../tests/test_mistral_vibe_adapter.py) | [Mistral Vibe](https://github.com/mistralai/mistral-vibe/tree/v3.2.1) | Assistant-message call counts with session-aggregate tokens; no timing or historical model attribution. |
| `opencode` | CLI 2.4.4 session_v2 and CLI 1.18.23 tables | `2026-12-03` | SQLite sessions with message/part, projection, and usage-event records | [fixture](../tests/test_opencode_adapter.py) | [OpenCode](https://github.com/anomalyco/opencode/tree/v2.4.4) | No pre-v2 JSON, context windows, or costs. Event-only usage has no model or turn. |
| `openhands` | CLI 1.16.0 and Agent Canvas 1.48.0 / agent server 1.66.0 | `2026-12-04` | SDK base state and event JSON, agent server metadata | [fixture](../tests/test_openhands_adapter.py) | [OpenHands SDK](https://github.com/OpenHands/software-agent-sdk/tree/8d806dc2013070807f9666785c4e3f463ea1708a) | Local persistence only; no cloud conversations or delegates; fork usage without a per-call response ID and all ACP fork usage excluded. |
| `pi` | Pi 1.8.0 / session schema v3 | `2026-12-03` | branched session JSONL | [fixture](../tests/test_pi_adapter.py) | [Pi](https://github.com/earendil-works/pi/tree/867444aa64f64a5dd69efe74a620530fa5fd37ea) | All branches counted; no branch graph, context windows, or durations. |
| `plandex` | conversation JSON (unversioned) | `2026-12-03` | self-hosted conversation JSON | [fixture](../tests/test_plandex_adapter.py) | [Plandex](https://github.com/plandex-ai/plandex/tree/e2d772072efadbe41d2946d97d79be55532dbab5) | Offline self-hosted copy only; models and tools unavailable. |
| `qwen` | CLI 0.29.3 | `2026-12-03` | active-branch chat JSONL | [fixture](../tests/test_qwen_adapter.py) | [Qwen Code](https://github.com/QwenLM/qwen-code/tree/v0.29.3) | Archived and sidechain sessions excluded; cache writes unavailable. |

Compatibility classification is provider-neutral and ordered: an explicit
`UnsupportedProviderFormat` is `unsupported-schema`; any other inspection failure or
any skipped malformed record is `degraded`; a skipped oversized file is `oversized`;
a clean result with conversations is `compatible`; and a recognized but empty store
is `detected`. An incremental-capable store that exceeds a limit batches avoid is
inspected in those batches rather than reported as a failure. Diagnostic output never
includes the qualification provenance, fixture path, exception, or inspected values.

All adapters share the provider-input limits documented in the privacy boundary:
10,000 discovered candidates and 512 MiB of actual provider-file reads per collection;
64 MiB per monolithic JSON file; 256 MiB per JSONL file and 8 MiB per line; and, for
SQLite stores, 512 MiB cumulatively across databases plus active sidecars, 250,000
selected rows, 8 MiB per structured field, and 256 MiB across structured fields.
Exceeding a limit aborts collection with a generic code rather than silently producing
a partial snapshot, except that an aggregate overrun or one oversized file switches an
incremental-capable provider to the bounded batches described below.

### Evaluated formats awaiting qualification

| Candidate | Upstream revision evaluated | Decision | Qualification gap |
| --- | --- | --- | --- |
| [Kiro CLI](#kiro-cli) | [CLI 3.8.1 release notes](https://kiro.dev/changelog/cli/3-8-1/) | Deferred ([G1L-897](https://linear.app/g1lom/issue/G1L-897/kiro-cli-qualifier-le-stockage-local-des-metriques-v3)) | CLI 3.8.2 writes no session without a login; durable token fields and provenance of copied usage are unverified. |
| [Amp imports](#amp-imports) | [Linux CLI 0.0.1796328042-g1050db](https://www.npmjs.com/package/@ampcode/cli-linux-x64/v/0.0.1796328042-g1050db) | Deferred ([G1L-898](https://linear.app/g1lom/issue/G1L-898/amp-verifier-que-les-imports-ne-dupliquent-pas-lusage-local)) | Local materialization, provenance fields, and copied usage are unverified. |

#### Kiro CLI

Kiro's [session documentation](https://kiro.dev/docs/cli/chat/session-management/)
describes per-directory SQLite autosaves with UUIDs, a separate cloud store, and
explicit exports as ZIP archives in V3 or JSON in 2.x. Its public docs snapshot
is pinned at [`23922db`](https://github.com/kirodotdev/KiroCrew/blob/23922dbf819aeabe41f144bde0d76e9efaa19e65/docs/reference/kiro-cli/chat/session-management.md).
The older Linux state database `~/.local/share/kiro-cli/data.sqlite3` is reported
for [CLI 1.24.0](https://github.com/kirodotdev/Kiro/issues/6170).
The [AWS observability sample at `7ac8f3a`](https://github.com/aws-samples/sample-kiro-cli-multiagent-development/blob/7ac8f3ace66964fa3988699e91e0f377b9d8df18/docs/observability.md#session-transcripts)
documents a V3 transcript at `~/.kiro/sessions/<hash>/sess_<uuid>/messages.jsonl`
and the pre-V3 `~/.kiro/sessions/cli/<uuid>.{json,jsonl}` format. It reports
that token accounting in the V3 transcript varies by release. The
[V3 ACP migration guide](https://kiro.dev/docs/cli/v3/acp-migration/#treat-storage-as-server-owned)
treats the local layout as internal.

The [3.1.0 release notes](https://kiro.dev/changelog/cli/3-1/) document session
credits in `/usage`. ACP documents the live `promptTurnSummaries` metering
field and a `model` configuration option. The durable per-call model and
input, output, or cache token fields remain unverified. `/chat load` restores
an export, while [`/rewind`](https://kiro.dev/docs/cli/chat/rewind/) starts a
fork. ACP can mark replayed local updates with `_meta.kiro.replay: true`, but
the docs provide no corresponding disk marker for imported or replayed usage.
The [Amazon Q upgrade guide](https://kiro.dev/docs/cli/migrating-from-q/)
describes configuration migration and supplies no usage record lineage.

A synthetic qualification of Linux CLI 3.8.2 (build `5a66405`, checksum
verified against the [stable index](https://prod.download.cli.kiro.dev/stable/index.json))
stopped before any session was written: `chat`,
`--no-interactive`, and `--list-sessions` all require `kiro-cli login` or
`KIRO_API_KEY`. Without a login the CLI only creates
`~/.local/share/kiro-cli/data.sqlite3` with empty `conversations`,
`conversations_v2` (`key`, `conversation_id`, `value`, `created_at`,
`updated_at`), and `auth_kv` tables, which proves no V3 layout or token
field. Qualification needs a dedicated test account.

#### Amp imports

The published Linux CLI (npm `gitHead` `1050db473fe76362799e3d4de94abb9623234305`)
documents via `amp threads import {codex,claude,cursor} --help` that imports
create read-only Amp threads, skip previously imported conversations, and
replace messages in the existing Amp thread on `--reimport`. The help
describes a local record of past imports and a server recheck. The
[`--dry-run` option in that build](https://www.npmjs.com/package/@ampcode/cli-linux-x64/v/0.0.1796328042-g1050db)
converts without creating an Amp thread.

The [native JSON mirror](#amp) lives in `~/.local/share/amp/threads/` and
provides `messages[].usage` (`model`, `inputTokens`, `outputTokens`,
`cacheReadInputTokens`, `cacheCreationInputTokens`, `totalTokens`) or
historical `usageLedger.events` with model and token fields. The command's
read-only designation and reimport behavior identify imports at the product
level. The local mirror location and format for imported records, whether the
mirror copies model or token fields, and the on-disk import marker and source
ID mapping remain unverified. Qualification needs to establish stable IDs
across reimport and deduplication against usage still present in the source CLI.

## Incremental collection

`collect`, `snapshot create`, and `sync` switch an incremental-capable provider to
bounded batches when it exceeds the aggregate candidate, provider-read, or
normalized-record limit, or contains a file over a per-file limit, unless
`--no-incremental` is passed; `--incremental` forces batches. Each batch is collected
with fresh aggregate budgets, keeps every conversation within one snapshot, and is
subdivided only at an indivisible group boundary when an aggregate limit is reached.
Per-file, per-line, file-type, file-identity, symlink, SQLite, and
single-conversation limits are unchanged: a group holding a file over a per-file
limit is skipped alone and counted as `oversized`, and `--strict` refuses that skip.
Batches are formed per source, so duplicate copies in different batches
converge through the storage rank of event count then content hash. An adapter opts
in only when its own duplicate ranking is exactly that storage rank; otherwise the
stored winner could depend on where a batch boundary falls.

| Provider name | Batched collection | Batch unit or reason |
| --- | --- | --- |
| `claude` | yes | Every transcript sharing a session or subagent identity across all sources and project directories, found by a bounded identity pass. |
| `codex` | yes | One rollout file from `sessions/` or `archived_sessions/`; the SQLite subagent graph is neither read nor replaced. |
| `amp` | yes | One thread file. |
| `continue` | yes | One session file. |
| `gemini` | yes | One session file. |
| `pi` | yes | One session file. |
| `qwen` | yes | One chat file. |
| `copilot` | yes | One session directory: the active journal and every archive its `session.journal_link` chain reaches. |
| `grok` | yes | One session directory: `summary.json`, `updates.jsonl`, and `events.jsonl`. |
| `kimi` | yes | One legacy `wire.jsonl` session directory, or one Kimi Code `session_*` or imported `ses_*` directory with `state.json` and every `agents/*/wire.jsonl`. |
| `mistral-vibe` | yes | One legacy session directory (`meta.json`, `messages.jsonl`) or one unified session directory (summary, metadata, `CURRENT`, projection, and journal prefix). |
| `openhands` | yes | One conversation directory: `base_state.json`, the Agent Canvas `meta.json` when present, and every `events/event-*.json`. |
| `aider`, `amazon-q`, `antigravity`, `cline`, `crush`, `cursor`, `goose`, `kilo`, `opencode`, `plandex` | no | One bounded snapshot across the selected stores. |

Copilot CLI, Grok Build, Kimi, Mistral Vibe, and OpenHands select duplicate copies
in memory with the storage rank itself: event count, then the other stored rank
fields, then the content hash, keeping the earlier copy on an exact tie. Their
earlier tie-breaks (file path, summary `updated_at`, file modification time,
session end time, or token-usage count) are gone, so the copy kept does not depend
on source order, file names, file times, or batch boundaries. Each unit in the
table above is read whole within one batch: a Copilot `journal_link` chain is
followed from its head, so an archive is never collected apart from its active
journal; a Kimi Code session needs `state.json` and all agent wires to derive its
relationships; and a Grok, Mistral Vibe, or OpenHands session directory holds one
conversation spread over several files. A file over a per-file limit skips its
whole unit, never part of it. Kimi Code then selects each agent conversation on
its own. Kimi Code and Mistral Vibe relationships follow the selected child copy
([ADR 0011](decisions/0011-child-owned-subagent-relationships.md)) across batches.

Claude Code first reads each transcript only until it finds the session and agent
identifiers used for duplicate selection, and the whole file only when one is absent.
It then groups every transcript sharing such an identity across all sources and
project directories, regardless of file names. Each group therefore contains every
copy of a parent session and every nested or legacy subagent transcript that
references it. Sidechain replays are excluded against the same winning parent copy as
in a single collection. Both modes apply the same child ownership rules to
subagent relationships. A single Claude Code session group, including all of its
copies and subagent transcripts, above the 512 MiB batch read budget still fails with
`provider_limit_exceeded`.

The usage insight signals listed for each adapter below are `cache` (cache-read
tokens), `compaction` (context compaction), `aborts` (interrupted turns),
`workItems` (failed work items), and `delegation` (subagent relationships).
A listed signal is available in the supported source formats, subject to the source
and version limitations in each section. Unlisted signals are unavailable.

## Mistral Vibe CLI

**Usage insight signals.** `cache`, `compaction`, `delegation`.

Mistral Vibe CLI reads legacy `meta.json` and `messages.jsonl` under
`~/.vibe/logs/session/<id>/` when interaction logging is enabled. It extracts
stable session and user-message identifiers, session timestamps, the active model
alias, cumulative token usage, tool names, and compaction markers. Working
directories are inspected only for explicit project mappings. Titles, prompts,
responses, reasoning, tool arguments/results, system instructions, usernames, Git
metadata, environment values other than the mapped working directory, prices,
arbitrary configuration, and raw messages are discarded.

Legacy sessions attach cumulative usage to the final assistant call and leave turn
token totals at zero. Legacy message records have no timestamps. Unified sessions
under `~/.vibe/logs/session/unified/<id>/` take cumulative usage from
`listing-summary.json` and report it on one synthetic model call when usage is
nonzero. If the summary is missing or names an older `CURRENT` pointer, the adapter
reads the current generation's projection. When the catalog is unavailable, the
runtime envelope supplies model and import metadata. The end time uses the later
of the sidecar and the selected session timestamp. The summary's pointer hash covers
the canonical `CURRENT` body without its final newline. Duplicate ranking counts only
newline-terminated records within the summary's journal prefix. An unreadable, missing,
symlinked, or oversized prefix contributes zero records while the summary's usage
stays available.
Usage in the recovery journal after the saved projection is outside fallback coverage.
Model labels prefer `config.model_name`, then `config.active_model`, then the stored
active model alias.

Set `MISTRAL_VIBE_SESSION_ROOT` to collect from a different session directory on the
local machine. It follows the root resolution of the upstream harness at
[`0634fdb`](https://github.com/mistralai/mistral-vibe/blob/0634fdb8368ad71b1f52597c2ad82339f5163d87/harness/runtimes/python/python/mistralai_vibe_local_harness/vibe/_host.py#L7416-L7425).
An unset or blank override falls back to `VIBE_HOME/logs/session/` or the default
home. Explicit `--source` paths still point at an offline copy of the Vibe home.
The [append-only log layout](https://github.com/mistralai/mistral-vibe/blob/0634fdb8368ad71b1f52597c2ad82339f5163d87/docs/adr/0022-session-store-as-an-append-only-log.md)
and other explicit `CURRENT.layout` values are skipped and counted as malformed,
with the fixed `mistral_vibe_unsupported_session_layout` warning. Vibe 3.2.1 reads
log sessions but does not write them yet. A later release will write them and
migrate existing sessions on their next write. Until the adapter supports that
release, a migrated session and its usage are skipped as malformed. Support is
tracked in [G1L-914](https://linear.app/g1lom/issue/G1L-914/mistral-vibe-lire-les-sessions-au-format-journal-layout-log-quand).

Vibe resets usage counters when importing legacy history. The legacy session
retains its original ID and historical usage. A resumed import contributes only
its new usage under the unified session ID. Imports with zero usage and imports
from other tools are skipped. Subagents keep their own conversations and usage.
The adapter records a child-owned link from `parent_session_id` when the parent
can be verified in the same source and layout. Missing parents, cross-source IDs,
cycles, and explicit Unified fork identities produce no subagent link. Legacy
parent directories must retain Vibe's shortened ID suffix. Legacy parent lookup
reads at most 512 MiB of sidecars per source, independently of the session collection
budget and batch size. A missing parent or an exhausted lookup leaves the child's
conversation and usage available without a link. The diagnostic reports only
missing-parent and limit-reached counts. The
relationship describes the existing child usage, which contributes once to the
conversation and model-call totals. Normalization version 2 refreshes eligible
stored copies on re-collection. Upgrade collectors and receivers together before
transferring partial snapshots with Mistral Vibe relationships.
The unified counters cover session
input, cached input, output, and total tokens. Turn, tool, compaction, and per-call
history require additional store files. Vibe's internal format can change without
notice. These local counters measure usage.

## Codex

**Usage insight signals.** `cache`, `compaction`, `aborts`, `workItems`, `delegation`.

A Codex source path is the Codex home (`~/.codex/` by default). The adapter reads
rollout JSONL from `<home>/sessions/`, which must exist, and from
`<home>/archived_sessions/` when that directory exists, plus the optional
`<home>/state_5.sqlite` subagent graph. Passing `sessions/` or `archived_sessions/`
itself as a source is rejected. At the qualified
Codex commit (`fcff6f6`), archiving moves the rollout files of a thread and of its
archived descendant threads from the dated `sessions/YYYY/MM/DD/` tree to a flat
`archived_sessions/` directory, and unarchiving moves them back; Codex's own rollout
lookups also walk nested archive directories.
Both trees are therefore walked identically and recursively: in sorted order, without
following directory symlinks, refusing symlinked rollout files, and charging every
listed `*.jsonl` or `*.jsonl.zst` entry to the same candidate budget.
An unreadable directory in either tree fails the Codex collection in both modes
instead of silently dropping its rollouts.
An `archived_sessions` symlink is skipped rather than followed outside the home,
while a symlinked `sessions/` root keeps being followed as before.

At commit `2f761ae`, Codex starts a compression worker for the local thread store
when the `local_thread_store_compression` feature is enabled. The feature is off
by default at that commit. The worker considers rollouts with a last modification
at least seven days old in both trees and writes a single Zstandard frame at level 3,
with content size and without a dictionary. The adapter streams that format and
hashes the decoded JSONL bytes, so compression preserves the content hash.
If a rollout disappears while opening it, the adapter can read the sibling
format after compression or session resumption. It opens rollouts without
blocking until it has verified a regular file and its identity.
The collection read budget includes both compressed and decoded bytes. Each file
is capped at 256 MiB in either representation, decoded lines at 8 MiB, and the
Zstandard window at 32 MiB. Decoded output is bounded to 200 times the compressed
file size, checked again against the actual bytes read at frame completion, with
a 1 MiB minimum allowance. A corrupt or incomplete frame counts as one
malformed record and its entire rollout is skipped. Strict collection refuses it.
Python 3.14 and later use `compression.zstd`. Python 3.11–3.13 install the
PSF-2.0-licensed `backports.zstd` as a base dependency.

A rollout keeps its conversation ID wherever it lives, so archiving or unarchiving a
collected thread changes nothing stored. A conversation present in both trees, or on
several machines, is one conversation whose most complete copy wins whatever its
location or the collection order. Archiving keeps the thread spawn edges in
`state_5.sqlite`, so relationships of archived parents and descendants are
unchanged, whether the whole family or only part of it was archived.

Codex and Claude Code hash and parse each JSONL file in one bounded read. Duplicate
copies are ranked by valid object count, then content hash; only the normalized
winning records remain between files. Candidate construction shares the remaining
snapshot record capacity, and replacing a duplicate releases its previous records.
Individual file, line, and aggregate actual-read limits still apply.

Codex reports each response in an `event_msg` `token_count` whose
`info.last_token_usage` is that response's usage and whose `info.total_token_usage`
accumulates every response of the thread. At commits `2f761ae` and `b5f14a1`, three
paths write a token count that is not new usage. A legacy `/fork`
(`ForkPersistence::Copied`) copies the parent's rollout items, token counts and turn
identifiers included, into the child rollout under new line timestamps, and seeds the
child's cumulative usage from the last copied token count. Rate-limit updates
(`update_rate_limits`) re-emit the current usage. Compactions
(`recompute_token_usage`) re-emit the unchanged cumulative usage with a context-size
estimate as `last_token_usage.total_tokens`. Paginated forks reference the parent
through `session_meta.history_base` instead of copying it, and paginated subagents copy
an inherited prefix that ends before `subagent_history_start_ordinal`.

The rollout policy persists `TokenCount` events with optional `rate_limits` in
both history modes. This was checked at [2f761ae](https://github.com/openai/codex/blob/2f761ae8210082c21cdd471131fa2118680a6059/codex-rs/rollout/src/policy.rs)
in the cited source, at [Codex 0.174.0](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/rollout/src/policy.rs),
and on [upstream main at 8e5955e](https://github.com/openai/codex/blob/8e5955ebab2f6a9d8a7d531cd2791d478d44b5ac/codex-rs/rollout/src/policy.rs).
The [protocol types](https://github.com/openai/codex/blob/8e5955ebab2f6a9d8a7d531cd2791d478d44b5ac/codex-rs/protocol/src/protocol.rs)
carry primary and secondary windows with `used_percent`, optional `window_minutes`,
and optional epoch-second `resets_at`. Each snapshot may also carry `limit_id`,
`limit_name`, `normal_model_slug`, `credits`, `individual_limit`, `plan_type`,
`spend_control_reached`, and `rate_limit_reached_type`. Only the complete default
quota windows and the two normalized limit states are retained, even when token
`info` is absent. Current upstream permits an overage above 100%, which is stored
as 100%. See [ADR 0013](decisions/0013-rate-limit-samples.md).

Every Codex model call therefore carries a `dedup_key`
([ADR 0010](decisions/0010-replicated-model-call-deduplication.md)): a SHA-256 digest
of `codex`, the turn identifier active when the cumulative usage first reached its
value, and the six cumulative counters (`input_tokens`, `cached_input_tokens`,
`cache_write_input_tokens`, `output_tokens`, `reasoning_output_tokens`,
`total_tokens`). A token count that repeats the previous cumulative usage of its
rollout takes the key of the call it repeats, even across a turn boundary. Without a
valid turn identifier the `session_meta.id` anchors the key, so such calls are
deduplicated within their rollout only; a rollout without that identifier leaves the
key null. An absent counter counts as Codex's serialization default, zero, because a
copy may write `cache_write_input_tokens` where its source omitted it. A missing or
invalid cumulative `total_tokens` leaves the key null and the call is always counted.
Within one conversation, copies at the same timestamp keep their rollout order, so a
re-emission never owns its response. Copies keep
turn identifiers and cumulative usage, so a fork, a fork of a fork, and a compressed
or plain copy share keys with the original. Content, line timestamps, `session_id`,
`forked_from_id`, `subagent_history_start_ordinal`, `history_base`, and line `ordinal`
are not used for the key. Stored calls are unchanged: reporting keeps the earliest
copy, and a subagent's `tokens_used` loses only the responses its child conversation
inherited from another conversation, because Codex's thread counter
(`threads.tokens_used`, the last cumulative `total_tokens`) never includes a
re-emission.

On the codex-dev store (Codex CLI 0.172.0, checked on 2026-12-03 by field names and
counters only), 1,905 rollouts (342 plain, 1,563 compressed) hold 200,746 token counts
with usage, and 4,456 of them repeat the previous cumulative usage: 3,849 with the
same last usage and 607 compaction estimates. All 249 forked rollouts are paginated
subagents with `subagent_history_start_ordinal`; 200 copy the parent's `session_meta`
on their second line, and none copies a token count. No rollout uses `history_base`.

Known limits: a paginated fork seeds its cumulative usage from the parent without
copying the token count that set it, so a rate-limit update before the fork's first
response would be counted as a new call; detecting it needs the parent's rollout,
which a single rollout does not reference by usage. No such fork exists on the
surveyed store. Ownership follows line timestamps, so clock skew between machines that
places a forked copy before its original still counts the response once, but exempts
the child's inherited copy from the subagent counter subtraction.

Codex additionally exposes provider-reported turn duration and TTFT, model context
window samples, bounded reasoning/collaboration/service-tier labels, timestamped
compactions, technical work-item categories and durations, and local thread-spawn
relationships. Work-item content and rate-limit payloads are deliberately excluded.
Provider-supplied nicknames are discarded, while subagent roles and statuses are
mapped to closed vocabularies and the source label is fixed to `local-jsonl`.
Subagent state can remain `open` after a child thread is technically closed; reporting
therefore derives closure from collected child turns when they are available.

## Cursor CLI

**Usage insight signals.** none.

Cursor CLI reads Composer 2 transcripts from
`~/.cursor/projects/*/agent-transcripts/<session-id>/<session-id>.jsonl` and optional
session metadata from `~/.cursor/chats/*/<session-id>/store.db`. It extracts visible
user turns, assistant-response counts, bounded tool names, session creation time, and
the latest selected model label while discarding prompts, responses, thinking, tool
arguments/results, titles, modes, credentials, working directories, raw message blobs,
and arbitrary metadata. Project paths are matched only against explicit mappings and
are never reconstructed or persisted from Cursor's encoded directory names. The
adapter was qualified against [Cursor CLI 2026.12.02-8b70b6c](https://downloads.cursor.com/lab/2026.12.02-8b70b6c/linux/x64/agent-cli-package.tar.gz)
in December 2026. The release identifies revision `8b70b6c`. When
`XDG_CONFIG_HOME` selects `cursor/chats`, transcripts still come from
`CURSOR_DATA_DIR/projects` or `~/.cursor/projects`. Both stores are paired by
session ID. An invalid relative override produces a path-free warning for that
store. An empty override leaves the normal precedence in effect.

Cursor transcripts do not include per-message timestamps, token usage, or model
identifiers. Assistant records are therefore represented as model calls with an
`unknown` model and zero tokens; the session's `lastUsedModel` is retained only in the
conversation model list and is not attributed historically to those calls. File
modification time is used only as the approximate conversation end. Database-only
sessions expose creation time and the latest model but no turns. Stores whose
metadata has a non-null `subagentInfo` are excluded from conversation counts. Legacy
text transcripts, Cursor IDE history, background/cloud agents, subagent transcripts,
compactions, context windows, costs, and provider-reported durations are not collected.
The internal formats can change without notice, and local events are not billing data.

## Continue CLI

**Usage insight signals.** `cache`, `compaction`.

Continue CLI reads session JSON files from `sessions/` under its selected home.
The adapter was qualified against
the current session format used by Continue CLI, rechecked in December 2026. It extracts visible
user turns, assistant model labels, per-response token usage when present, the
cumulative session token snapshot, and function-call names while discarding titles,
prompts, responses, reasoning, tool arguments/results, context items, editor state,
rules, arbitrary metadata, costs, and credentials. Working directories are inspected
only for explicit project mappings.

Continue reports prompt and completion totals with optional cache-read, cache-write,
and reasoning counters. Cache semantics depend on the backend: Anthropic-compatible
usage reports uncached prompt tokens plus separate cache counters, while OpenAI-style
usage reports cache reads as a subset of prompt tokens. The adapter normalizes those
forms by provider, prefers per-response usage, and adds only the unattributed remainder
of the cumulative session snapshot, preventing double counting. Persisted
`conversationSummary` markers are reported as compactions without retaining summaries.
Session files do not persist reliable per-message timestamps, so model calls and turns
have no timestamps or durations; the file modification time is retained only as the
conversation's approximate end time. The adapter does not collect IDE-extension-only
history stores, context-window sizes, provider-reported status, latency, or cost.
Continue's internal session format can change without notice, and local token events
are not billing data.

## Crush

**Usage insight signals.** `compaction`, `aborts`.

Crush reads its global project registry at
`~/.local/share/crush/projects.json` and each registered project's `crush.db`, or a
direct copied project/data directory. The adapter was qualified against Crush v0.105.0
and its current additive SQLite migrations. It extracts top-level sessions, user
turns, assistant model/provider labels, tool names, finish status, summary compactions,
and the session-level token snapshot while discarding titles, prompts, responses,
reasoning, tool inputs/results, shell commands/output, paths, todos, costs, and
arbitrary part data. Project paths are inspected only for explicit project mappings.
Subagent and background-job reports and hidden automatic continuations stay within
the current user turn.

Crush does not persist per-call token usage. Its session counters represent the latest
context footprint rather than additive conversation usage, so the adapter attributes
that single snapshot to the last assistant model call and does not claim it as billing
data. Cache and reasoning splits are unavailable. Child agent sessions, costs,
attachments, provider-reported latency, and context-window sizes are not collected.
The SQLite schema is internal and can change without notice.

## Antigravity

**Usage insight signals.** `cache`, `toolOutcomes`.

The qualified ACP 1.5.17 format stores one SQLite trajectory per
`conversations/<uuid>.db`. The reader requires integer primary keys that alias
the SQLite row IDs in `steps` and `gen_metadata` and scans the tables directly.
Copies share the UUID in
`trajectory_meta.cascade_id`, and collection prefers the most complete copy.
When usage and turn evidence are equal, the copy with more known tool outcomes
takes precedence.
T3's profile directory names are 64-character hexadecimal hashes.
Google documents `~/.gemini/antigravity-cli/` as CLI app data. Collection looks
for the same SQLite layout there, but qualification covered T3's ACP store only.
The desktop app and legacy conversation formats are unqualified.

Each `gen_metadata.data` protobuf is projected onto its chat metadata and step
indices. The response model comes from `response_model_full` or `response_model`.
The linked planner step supplies the call's timestamp and associates it with the
latest preceding user-input step. Rows without a matching planner step or with a
duplicate planner link are skipped. Usage adds uncached input, cache reads and
cache writes. The output count includes reasoning, which is subtracted to get
visible output. Omitted usage counters use the normalized zero default.

Turn starts use user-input timestamps. A turn ending in a done planner response
uses that step's completion time. Generic tool steps provide the tool name and
SQLite step status. Done and error map to completed and failed. Other statuses
leave the outcome unknown. The reader skips non-cascade trajectories and
trajectories with parent references to avoid counting copied history.
Projects, context windows, compactions, aborts, work items, delegation and retry
counts are unavailable.

The reader selects metadata from UUID-named conversation databases. It skips
conversation summaries, step payload columns, prompts, responses, tool
arguments and results, `brain/`, logs, and caches, including the credential
paths `antigravity-oauth-token`, `installation_id`, `settings.json`, and
`mcp_config.json`. It performs no requests to Antigravity services.

Collectors sending Antigravity snapshots need a server that accepts the
`sqlite-step-status` outcome source. Upgrade the server and persistent web
dashboard before syncing Antigravity usage.

## Claude Code

**Usage insight signals.** `cache`, `compaction`, `aborts`, `delegation`.

Claude Code reads sessions from `projects/<project>/<session-id>.jsonl` under each
selected home, and
subagent transcripts from `<session-id>/subagents/**/agent-<id>.jsonl` or legacy
`<project>/agent-<id>.jsonl` files. It extracts turns, models, token usage, tool names, and compaction
timestamps while discarding prompts, responses, tool inputs/results, paths, branches,
and arbitrary metadata. Streaming fragments are deduplicated by request or message
identifier. A resumed or forked session copies earlier responses into its new
transcript with the same `message.id`, `requestId`, and timestamp; fork copies also
carry `forkedFrom`. Each model call therefore stores a digest of `message.id`,
`requestId`, and its position in the response, and reports count each response once,
under the copy with the earliest timestamp. A response without `message.id` has no
digest and is counted in every transcript that contains it. When a turn's end precedes its start in a transcript with out-of-order
timestamps, the turn retains its start and leaves its end and duration unset.

Each subagent becomes its own conversation, `<session-id>:agent:<agent-id>`, linked to
its parent session by a subagent relationship. The adjacent `agent-<id>.meta.json` is
read only for `agentType`, reduced to `research` (Explore), `planning` (Plan), `worker`
(general-purpose), `other`, or `unspecified`; descriptions and every other field are
discarded. Sidechain responses that replay a parent response identifier, such as
`/btw` side questions, are not counted again. Each stored relationship follows
its child conversation. If Claude Code deletes a transcript under
`cleanupPeriodDays`, both the conversation and its relationship remain in the
database. Writing a more complete copy of the child replaces its relationships
with those supplied for that copy. See [ADR 0011](decisions/0011-child-owned-subagent-relationships.md).

Claude Code emits uncached, cache-read, and cache-creation input separately. Normalized
`input_tokens` is their sum, with each component retained in its corresponding field.
`output_tokens` stays the provider's inclusive output total. When
`usage.output_tokens_details.thinking_tokens` is present, it becomes
`reasoning_output_tokens` and the remainder becomes `visible_output_tokens`; a value
above the output total is bounded by it, and an absent or invalid value counts as no
reasoning. When `usage.cache_creation.ephemeral_1h_input_tokens` is present, it is stored
as `cache_write_1h_input_tokens`, bounded by `cache_creation_input_tokens`, which stays
the authoritative cache-write total; the five-minute share is the remainder. A missing,
non-numeric, or negative one-hour count is stored as null (not reported), never as a
measured zero.

Advisor sub-inferences appear only in `usage.iterations` entries of type
`advisor_message`, which carry their own `model` and flat token counters. The
top-level usage covers the executing model alone, so each advisor entry becomes its own
model call under its own model, immediately after the response that reported it and
with that response's turn and timestamp. An advisor entry without a usable model label
is kept under `unknown`. Other iteration types are never counted again: executor
`message` and `fallback_message` entries already make up the top-level usage. The API
documents server-side `compaction` entries as outside the top-level usage; they are not
counted either, so such usage, if a transcript ever records it, remains a known gap.
Advisor calls follow their
response through streaming-fragment selection and sidechain replay filtering, so a
replayed response contributes neither its own usage nor its advisors. Their identifiers
continue the conversation's deterministic model-call sequence, so repeated and batched
collections produce identical rows. Advisor models appear in the conversation's model
list but not in turn settings, which describe the executing model. These fields were
checked on 2026-10-10 against the Anthropic SDK usage types at
[`b4b7916`](https://github.com/anthropics/anthropic-sdk-python/tree/b4b7916deaf4e5570cd627b1ae7ee4394a4de39f/src/anthropic/types/beta),
the [advisor tool documentation](https://platform.claude.com/docs/en/agents-and-tools/tool-use/advisor-tool),
and ccusage at
[`c4fd2e8`](https://github.com/ryoppippi/ccusage/tree/c4fd2e8897713749b954d8c5b75c74f1c1afe69d/rust/adapters/claude/src),
and are qualified with synthetic fixtures. Conversations stored before this change are
re-normalized only when a more complete copy of their transcript is collected.
Transcript layout and cleanup behavior were checked against the official
[Claude Code subagent documentation](https://code.claude.com/docs/en/sub-agents) on
2026-10-10; nested workflow and legacy flat layouts are qualified with synthetic
fixtures, rather than a claimed release-specific schema. All transcripts share the
discovery, byte, and normalized-record budgets; retained parent-response identifiers
also have a separate bounded cache and come only from the selected parent copy.
Nested descendants are linked to the owning session because the transcripts do not
provide a qualified immediate-parent agent identifier. The internal transcript schema
can change between Claude Code releases and local usage is not billing data. The adapter does not collect context-window sizes,
effort/service-tier settings, TTFT, provider-reported duration, or technical work-item
intervals.

### Anthropic Console vendor aggregates

The optional collector-side [Claude Code Analytics import](
deployment.md#import-claude-code-analytics) uses the Console Admin API. It reads daily
productivity counts, edit decisions, token categories and estimated USD cost from
Anthropic. It has its own storage and CLI report. The local adapter capability matrix
describes provider files. This integration has synthetic coverage against the public
API contract and still requires qualification on a real Console organization.

## Gemini CLI

**Usage insight signals.** `cache`, `aborts`.

Gemini CLI reads automatic session history from
`~/.gemini/tmp/<project-hash>/chats/session-*.jsonl` and the legacy `.json` form.
For macOS Seatbelt sessions under `~/.cache/.gemini/tmp`, pass `--source ~/.cache/.gemini`.
The adapter replays append-only messages, legacy `$set` checkpoints, rewinds, and
`$patch` message removals and reordering before extracting user turns, model calls,
token usage, and tool names. Null removal and order lists are treated as empty.
Patch content and tool result updates leave these metrics unchanged. Prompts,
responses, thoughts,
summaries, memory scratchpads, tool arguments/results/status details, directories, and
project hashes are discarded.

Gemini reports prompt, cached prompt, visible candidate, thought, tool-prompt, and total
token counters. Normalized input is the prompt count, cached input is its bounded subset,
and normalized output combines candidate and thought tokens. Provider totals above the
attributed input/output sum remain unattributed; tool-prompt tokens are treated as a
prompt subset rather than added twice. This adapter does not derive a project name from
Gemini's one-way project hash, collect nested subagent sessions, compaction timestamps,
context-window sizes, configuration labels, tool outcomes, or provider-reported
durations. Gemini CLI's internal history schema can change without notice, and local
token events are not billing data.

## Goose

**Usage insight signals.** `cache`, `compaction`, `aborts`.

Goose reads `sessions.db` from its sessions directory (normally
`~/.local/share/goose/sessions/`). The adapter was qualified against Goose v1.61.1
and schemas v16 to v18. It extracts visible user turns, per-request model and token usage,
tool names, and compaction markers while discarding session names, prompts, responses,
thinking, tool arguments/results, paths, recipes, arbitrary metadata, errors, costs,
and cost-source labels. Working directories are inspected only for explicit project
mappings. A visible user message containing only a
[`document` block](https://github.com/aaif-goose/goose/blob/66a0e6ce7c1cbe7da735779adcbf2035144f2906/crates/oi-kit-provider-types/src/conversation/message.rs#L290-L323)
starts a turn. The adapter checks the envelope and discards the filename, media
type, and encoded payload without decoding or opening the document.

Goose reports input tokens with cache reads and writes as subsets. Normalized uncached
input subtracts both cache subsets, and model labels combine the session provider with
the usage-ledger model. Usage-ledger timestamps have one-second resolution, so model
calls are attributed to the latest visible user turn at or before the ledger event.
This adapter does not read legacy pre-1.10 JSONL sessions or pre-v16 SQLite schemas,
collect parent/subagent relationships, context-window sizes, reasoning tokens,
provider-reported latency, or cost. Goose's internal schema can change without notice,
and local token events are not billing data.

## Grok Build

**Usage insight signals.** `cache`, `compaction`, `aborts`.

Grok Build reads session directories under
`~/.grok/sessions/<encoded-cwd>/<session-id>/`. It extracts stable session and
prompt identifiers, timestamps, terminal turn status, model labels, per-turn
and per-model token aggregates, reasoning effort, time to first token, tool
names, and successful auto-compaction markers from `summary.json`,
`updates.jsonl`, and `events.jsonl`. Working directories are inspected only for
explicit project mappings. Titles, prompts, responses, agent results, tool
arguments/results, errors, Git metadata, costs, billing data, arbitrary update
metadata, summaries, compaction content, and raw events are discarded. User chunks
tagged [`_meta.interjection: true`](https://github.com/xai-org/grok-build/blob/2bdd1d6a6369de0e8c68132ea4539e9abd9e14a8/crates/codegen/xai-grok-shell/src/session/acp_session_impl/interjection.rs#L207-L238)
inside the update payload steer an existing turn. They contribute neither turn
boundaries nor activity timestamps.

Grok Build's `TurnCompleted.usage` is a per-prompt aggregate. A normalized
model-call row therefore represents one model aggregate within a prompt, while
the turn retains the provider-reported model-call count. Full input includes
cache-read and cache-creation subsets; normalized uncached input subtracts both,
and reasoning is retained as an output subset. Sessions written before durable
turn completions may expose turn timing, models, and tools but no token usage.
Rewinds, subagent relationships, costs, context-window samples, tool outcomes,
and manual compactions without a successful auto-compaction update are not
collected. The adapter was qualified against the open-source Grok Build session
schema, rechecked in December 2026. Local usage events are not billing records, and the
internal format can change without notice.

## OpenCode

**Usage insight signals.** `cache`, `compaction`, `aborts`, `toolOutcomes`.

The adapter discovers `opencode.db` and `opencode-<channel>.db` in OpenCode's XDG data
directory (normally `~/.local/share/opencode/`). An explicit `--source` selects
the directory to scan. During local discovery, `OPENCODE_DB` selects a single file.
Absolute values select that path directly and relative values resolve under the data
directory. A missing, inaccessible or invalid file, or `:memory:`, normally
produces `provider_home_unavailable` without exposing the value or falling back.
The override stays selected when the reader hits a collection safety limit or
reports a guarded SQLite source error. These source errors are
`provider_sqlite_source_changed`, `provider_sqlite_invalid_header`,
`provider_sqlite_wal_missing_shm`, `provider_sqlite_wal_read_unavailable`, and
`provider_sqlite_journal_read_unavailable`.
An invalid header on a file without WAL or SHM still produces
`provider_home_unavailable`.
If a source error reaches the collection command, it reports
`provider_collection_failed`. Safety limits report `provider_limit_exceeded`.
Provider diagnostics report a guarded SQLite source error as `degraded` with
`inspection-failed`. OpenCode v2.4.4 shares `opencode.db` across its standard
channels and gives other builds a channel-specific filename.
[OpenCode database path resolver](https://github.com/sst/opencode/blob/v2.4.4/packages/cli/src/database-path.ts)

For OpenCode 2.x, qualified against v2.4.4, the adapter
reads `session_v2` and `session_message` in message sequence order, with tool calls
from inline content and `session_part` when present. It deduplicates calls by message
ID and call ID and keeps stored tool names such as `shell`, `subagent`, and `patch`.
For qualified 2.x tool parts, `state.status` values `completed` and `error` map
to `completed` and `failed`. Missing or ambiguous identities, missing or
nonterminal states, and inconsistent copies in the same message leave the
outcome unknown. Equivalent conversation copies can supply a missing terminal
observation. Conflicting terminal observations across equivalent copies also
remain unknown. Inline, separated, and duplicated representations are
distinguished in the aggregate. OpenCode 1.x and previously collected rows
have unknown outcomes. Projection coverage identifies the SQLite format
generation, with 2.x qualified against v2.4.4.
It skips messages older than the creation time of a fork. Completed and failed compactions
contribute their message-reported usage once. The durable `session.usage.recorded.1`
events for `title` and `generate` add call timestamps and token counters to the session.
They have no projected message or explicit model or turn, so their calls use the
`unknown` model and no turn association. Compaction usage events are excluded
because compactions have a separate message and migration recovery path.
[Event schema](https://github.com/sst/opencode/blob/v2.4.4/packages/schema/src/session-event.ts),
[SQLite event table](https://github.com/sst/opencode/blob/v2.4.4/packages/core/src/event/sql.ts),
[title producer](https://github.com/sst/opencode/blob/v2.4.4/packages/core/src/session/title.ts),
[generate producer](https://github.com/sst/opencode/blob/v2.4.4/packages/core/src/session/generate.ts),
[message projection](https://github.com/sst/opencode/blob/v2.4.4/packages/core/src/session/message-updater.ts)

On upgraded stores, `session_v2` takes precedence for migrated session IDs. When a
migrated compaction has no counters, the adapter looks only in that session for a
completed, successful 1.x assistant summary linked to the preserved compaction ID
with at least one valid token counter, including an explicit zero.
It skips oversized legacy payloads during recovery and keeps the v2 model label
when the recovered summary has no usable model. For remaining 1.x
sessions, the adapter reads assistant model references and usage from
`message.data`, tool names and compaction markers from `part.data`, or the older
`session_message` projection when both legacy message tables are absent. Size checks for
`message.data` and `part.data` apply only to the 1.x sessions being read. An incomplete
schema reports as unsupported. Child sessions are counted as independent conversations.
Message text, reasoning, tool inputs and results, commands and output, paths, titles,
errors, costs, and arbitrary metadata are discarded. Model labels combine OpenCode's
provider and model identifiers. When a finished assistant message has no explicit
completion time, its provider-recorded update timestamp can supply it. Copies from
separate databases use the same event count and normalized usage order as ingestion.
Accepted title and generate events count toward that ranking. Conversation IDs depend
on the stored session ID across database filenames and channels.
An unreadable or incompatible channel degrades diagnostics while readable databases
still contribute usage. All databases share the collection safety limits.
Within an upgraded database, the 2.x session projection remains authoritative for
migrated sessions.

OpenCode reports uncached input, cache reads, cache writes, visible output, and
reasoning separately. Normalized input and output totals include their respective
components. The adapter does not currently read pre-v2 JSON storage, child-session
relationships, context-window sizes, or provider-reported cost. The SQLite schema is
internal and may change without notice; local token events are not billing data.

## OpenHands CLI

**Usage insight signals.** `cache`, `compaction`, `aborts`.

OpenHands CLI reads SDK conversation persistence from
`~/.openhands/conversations/<conversation-id>/`, including `base_state.json` and
individual event JSON files. The adapter was qualified against OpenHands CLI v1.16.0
(the `OpenHands/OpenHands-CLI` repository, now marked unmaintained upstream) and the
compatible SDK persistence format, rechecked in December 2026. It extracts user
turns, per-request model and token usage, tool names, context-window sizes, bounded
reasoning-effort labels, and condensation timestamps. Working directories are
inspected only for explicit project mappings. Prompts, responses, thoughts, tool
arguments/results, commands/output, errors, summaries, agent settings, hooks, tags,
credentials, costs, paths, arbitrary state, and raw events are discarded.

OpenHands normally reports cache reads and writes as subsets of prompt tokens; when
their sum exceeds the prompt counter, the adapter follows the SDK's compatibility
semantics and treats those cache counters as separate input buckets. All persisted
event branches are counted because they represent model consumption already incurred.
Older aggregate-only metrics are retained as unattributed model snapshots. The
adapter does not collect cloud-only conversations, delegate relationships, cost,
critic data, tool outcomes, or provider-reported response latency. OpenHands SDK
persistence can change without notice, and local token events are not billing data.

### Agent Canvas

Agent Canvas 1.48.0 pins agent server 1.66.0
([`53cd714`](https://github.com/OpenHands/OpenHands/blob/53cd7143471ea41f4625e14caf6c52d7c30b6ad4/config/defaults.json)).
Its [local stack](https://github.com/OpenHands/OpenHands/blob/53cd7143471ea41f4625e14caf6c52d7c30b6ad4/docker/entrypoint.sh#L186-L195)
stores conversations in `~/.openhands/agent-canvas/conversations/` of the
backend's home, or in `OH_CONVERSATIONS_PATH`. Remote and cloud backends keep
their conversations on [their own hosts](https://docs.openhands.dev/openhands/usage/agent-canvas/backends)
and are not read. The Canvas store is always read as a directory of
conversations, alongside any OpenHands CLI store. Each conversation directory
holds the SDK `base_state.json`
and `events/`, plus the server's `meta.json`. The adapter reads only
`forked_from_conversation_id` from `meta.json`. That sidecar also holds the
initial message, title, tags, and encrypted secrets, which are discarded. A
conversation with `meta.json` is stored with source `local-agent-server-json-v1`.
The server writes a fork's state and events before its `meta.json`, so in a store
where any conversation has `meta.json`, a conversation without one is skipped
until a later collection finds it complete. The server itself lists such a
directory as a broken conversation. A directory shared by the OpenHands CLI and
the agent server is not supported.

The contract was observed on disk, not inferred from the protocol: agent server
1.66.0 ran locally against a synthetic OpenAI-compatible stub, with no account or
API key, through a native session, a restart and resume, whole forks with and
without `reset_metrics`, a branch fork at an event, a child conversation, and
deletion of the source.

- Every model call appends one `stats.usage_to_metrics.<usage>.token_usages`
  record, including calls that produce no agent event. Agent events carry the
  same `llm_response_id`.
- A [fork](https://github.com/OpenHands/software-agent-sdk/blob/8d806dc2013070807f9666785c4e3f463ea1708a/openhands-agent-server/openhands/agent_server/conversation_service.py#L2252-L2343)
  copies events with their IDs, timestamps, and response IDs. With
  `reset_metrics=false`, its metrics are a [deep copy of all source usage](https://github.com/OpenHands/software-agent-sdk/blob/8d806dc2013070807f9666785c4e3f463ea1708a/openhands-sdk/openhands/sdk/conversation/impl/local_conversation.py#L1166-L1168),
  even for a branch fork that copies only part of the events. New calls follow
  with new response IDs. `meta.json` records `forked_from_conversation_id` and
  `forked_from_event_id` but not `reset_metrics`; its `metrics` field stays null.
- Resuming after a restart appends to the same metrics. A child conversation starts
  with empty metrics and records `parent_conversation_id`.

Each OpenHands model call with recorded usage and a response ID therefore stores
a digest of the response ID, model, and five token counters. Reports count each response once,
under the copy with the earliest timestamp, then the lowest conversation
identifier. This holds whether the source is present, deleted, in another
store, or in another batch. A forked copy keeps its source's timestamp, so the
copy kept at an equal timestamp may be the fork. A response ID alone is not
trusted because some providers reuse one; the counters keep unrelated calls apart.

In a fork, usage without a response ID and aggregate-only metrics are excluded,
because copied usage cannot be told apart from new usage. Event response IDs
missing from a fork's metrics belong to copied history whose usage was reset and
produce no call. A fork also repeats the copied prompts, tool calls, and
condensations as its own turns, tool calls, and compactions; only model calls and
tokens are deduplicated.

[ACP agents](https://github.com/OpenHands/software-agent-sdk/blob/8d806dc2013070807f9666785c4e3f463ea1708a/openhands-sdk/openhands/sdk/agent/acp_agent.py)
(`ACPAgent`) record each prompt's usage under the ACP session ID and give their
events random response IDs. Their usage is counted without a digest and without
a turn, and an ACP fork contributes no usage. ACP was qualified from the pinned
source only, because a real ACP agent needs an account.

## Kilo Code

**Usage insight signals.** `cache`, `compaction`, `aborts`.

Kilo Code reads `kilo.db` from its data directory (normally
`~/.local/share/kilo/`). The adapter was qualified against Kilo Code CLI v7.8.40 and
the matching current `session`, `message`, and `part` schema. It extracts user turns,
assistant model calls, model references, token usage, tool names, and compaction parts
while discarding titles, prompts, responses, reasoning, tool inputs/results, commands,
errors, paths, diffs, costs, snapshots, and arbitrary metadata.

[Kilo forks](https://github.com/Kilo-Org/kilocode/blob/c0b44ac0b63b4c8354db3b36ac0ed19a552ccc56/packages/opencode/src/session/session.ts#L842-L909)
preserve a message's original creation time while assigning a fresh
[timestamped ID](https://github.com/Kilo-Org/kilocode/blob/c0b44ac0b63b4c8354db3b36ac0ed19a552ccc56/packages/schema/src/identifier.ts#L14-L28).
The adapter excludes historical messages and their parts when the message predates
its session and the ID was minted at or after session creation. The original session
keeps its ID and history. Each fork contributes its own new activity, including
new model calls made in response to a copied prompt. Those calls have no local
turn if their prompt was copied. The adapter keeps messages with ambiguous
timestamps or unknown ID formats. Copied messages are excluded even when the
original is unavailable.

Kilo Code reports uncached input, cache reads, cache writes, visible output, and
reasoning separately. Normalized input and output totals include their respective
components. The adapter does not read the legacy IDE extension's task files, cloud-only
sessions, `session_message` queue records, child-session relationships, context-window
sizes, costs, snapshots, or provider-reported generation metrics. To collect an offline
copy of a database selected through `KILO_DB`, name the copy `kilo.db` and pass its
directory with `--source`. Kilo Code's
SQLite schema can change without notice, and its local token events are not billing
data.

## Pi

**Usage insight signals.** `cache`, `compaction`, `aborts`.

Pi discovers workspace journals at `sessions/--<encoded-cwd>--/*.jsonl` inside
`~/.pi/agent/`, `PI_CODING_AGENT_DIR`, or a copied agent directory. Keep that layout
when copying a store. For a custom session directory, `PI_CODING_AGENT_SESSION_DIR`
selects its top-level JSONL files. The workspace layout follows
[Pi's session manager](https://github.com/earendil-works/pi/blob/867444aa64f64a5dd69efe74a620530fa5fd37ea/packages/coding-agent/src/core/session-manager.ts#L549-L564).

Pi extracts user turns, assistant and compaction model calls, provider
and model identifiers, token usage, tool names, thinking-level changes, and compaction
timestamps while discarding prompts, responses, thinking, tool arguments/results,
commands/output, summaries, errors, costs, paths, extension data, and arbitrary
metadata. All persisted branches are counted because Pi retains branch history in the
same session file.

Pi reports uncached input, cache reads, cache writes, output, and optional reasoning
tokens. Normalized input includes all three input components; reasoning is retained as
a subset of output rather than added twice. This adapter does not collect context-window
sizes, costs, branch relationships,
or provider-reported durations. Pi's JSONL schema can change without notice, and its
local token events are not billing data.

## GitHub Copilot CLI

The local `retry-links` command qualifies a limited permission-recovery signal
in original Copilot CLI 1.0.119 journals. It reports aggregate observations and
coverage. See [retry link qualification](retry-link-qualification.md#copilot-permission-recovery)
for the exact evidence and version limits.

**Usage insight signals.** `cache`, `compaction`.

Interrupted-turn coverage is unavailable because the adapter does not normalize
journal abort events.

GitHub Copilot CLI reads session event logs from
`~/.copilot/session-state/<session-id>/events.jsonl`. The adapter was qualified
against GitHub Copilot CLI v1.0.119 and session event schema v1. It extracts root
user turns, assistant model labels, tool names, successful compaction timestamps,
and the latest per-model token aggregates written at session shutdown. Prompts,
responses, reasoning, tool arguments/results, errors, paths, repository metadata,
request identifiers, costs, quotas, code-change metrics, subagent events, and
arbitrary event data are discarded. Working directories are inspected only for
explicit project mappings.

For split journals, `session.journal_link.data.previousFile` names a numbered
predecessor in the same session directory. The adapter starts at `events.jsonl`
or, if it is absent, the highest numbered archive. It reads at most 32 files per
chain, follows only same-session links, and records an invalid or unavailable
predecessor as malformed. It processes history from oldest to newest, skipping
replayed checkpoints and repeated event IDs across files. The session ID comes
from the original start event or the journal link. The local SQLite cache uses
the digest of all files in the chain. The Linux x64 executable embeds
`package/schemas/session-events.schema.json` in its application payload.
[Copilot CLI 1.0.119 Linux x64 distribution](https://www.npmjs.com/package/@github/copilot-linux-x64/v/1.0.119)

Per-call `assistant.usage` events are ephemeral and are not written to the local
event log. Consequently, each latest shutdown aggregate is represented as one
unattributed model snapshot per model; token usage and model-call counts cannot be
assigned to individual turns. `inputTokens` includes cache reads and writes, which
are retained as subsets and subtracted to derive uncached input. In-progress sessions
without a shutdown event expose turns, models, and tools but no token totals. The
adapter does not read legacy `history-session-state`, workspace artifacts, synced
cloud sessions, subagent relationships, context-window samples, cost, or billing
data. The local session schema can change without notice, and local token aggregates
are not billing records.

## Qwen Code

**Usage insight signals.** `cache`, `compaction`.

Qwen Code reads active session transcripts from
`projects/<project-id>/chats/<session-id>.jsonl` under the selected home. It
follows the latest `uuid`/`parentUuid` branch so turns abandoned by rewind are not
counted, and extracts user turns, assistant model calls, token usage, context-window
sizes, function-call names, and chat-compression timestamps. Prompts, responses,
thoughts, tool arguments/results, working directories, branches, titles, errors,
hooks, checkpoints, arbitrary system payloads, archived sessions, and sidechain agent
records are discarded. Working directories are inspected only for explicit project
mappings.

The [Qwen Code v0.29.3 recorder](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/services/chatRecordingService.ts#L4302-L4335)
writes a shared `usageMetadata` shape without the API route on the assistant record.
The OpenAI-compatible [Chat Completions](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/core/openaiContentGenerator/converter.ts#L1570-L1610)
and [Responses](https://github.com/QwenLM/qwen-code/blob/v0.29.3/packages/core/src/core/openaiResponsesContentGenerator/responses-converter.ts#L852-L867)
converters put the full completion in `candidatesTokenCount` and its reasoning
subset in `thoughtsTokenCount`. The Chat Completions converter can estimate thoughts
when the endpoint omits that breakdown. Native [Gemini usage](https://ai.google.dev/api/generate-content#UsageMetadata)
reports candidates and thoughts separately, and includes tool-use prompts in its total.

The adapter treats the counters as separate when `totalTokenCount` equals prompt,
candidate, thought, and tool-prompt counters added together. For missing or ambiguous
totals, it treats a positive candidate count as inclusive and bounds the reasoning
subset to that count. When candidates are zero or unavailable, it retains the
reported reasoning alone. The normalized output combines visible output and reasoning once.
Input is `promptTokenCount`, with cached input as a bounded subset. Cache-creation
input is unavailable in serialized usage. Any remainder above normalized input and
output stays unattributed, including separately reported tool-use prompt tokens.
Managed server sessions (`managed_session_*`) are outside this adapter's scope.

Previously stored conversations can retain inflated counters because ingestion skips
an equal-ranked copy of the same transcript. Collect into a fresh database from the
available transcripts to rebuild the history, or track in-place renormalization in
[G1L-679](https://linear.app/g1lom/issue/G1L-679/renormaliser-les-conversations-stockees-quand-le-parseur-dun).
Local token events are not billing data.

## Aider

**Usage insight signals.** `aborts`.

Aider reads an explicitly configured local analytics log named `analytics.jsonl` (for
example, `AIDER_ANALYTICS_LOG=~/.aider/analytics.jsonl`). It groups events from
`launched` through `exit`, extracts message-send attempts, model identifiers, and
prompt/completion/total token counters, and discards the analytics user UUID, costs,
exception text, command events, edit formats, system properties, and arbitrary event
properties. Conversation identifiers are stable hashes of the transient UUID and
launch time; the UUID itself is never emitted.

Aider analytics do not expose prompts or responses, but logging is not enabled at a
fixed location by default. The adapter cannot attribute projects, tool calls, cached
or reasoning tokens, compactions, context windows, or provider-reported durations.
Turns represent Aider message-send attempts because the log has no durable user-turn
identifier. Unknown custom model names may already be represented as
`provider/REDACTED` by Aider. Its analytics event schema can change without notice,
and local token events are not billing data.

## Amp

**Usage insight signals.** `cache`, `aborts`.

Amp reads thread JSON files under `~/.local/share/amp/threads/`. It extracts visible
user turns, assistant model calls, per-inference token usage, tool names, and context
window samples while discarding titles, prompts, responses, thinking, tool
arguments/results, environment details, repository paths, traces, errors, credits,
costs, and arbitrary metadata. Working directories are inspected only for explicit
project mappings.

Amp splits input across uncached, cache-read, and cache-creation counters. For
`gpt-*` models, Amp uses the cache-creation counter for uncached prompt tokens, so the
adapter folds that bucket into uncached input; other model families retain Amp's
reported cache-creation split. Historical `usageLedger.events` take precedence over
duplicated message usage, while current files use `messages[].usage`. Context-window
samples are collected only when `maxInputTokens` is present. The adapter does not
collect thread content, subthread relationships, compaction markers, reasoning-token
splits, costs, credits, or provider-reported latency. Amp's local mirror format is
internal and can change without notice, and local token events are not billing data.

## Cline CLI

**Usage insight signals.** `cache`.

Cline CLI reads `~/.cline/data/sessions/sessions.db` and the referenced
`*.messages.json` artifacts. It extracts session timestamps/status, configured model,
visible user-turn boundaries, per-assistant token metrics, and tool names while
discarding prompts, responses, file contents, tool arguments/results, titles, Git
metadata, costs, credentials, and arbitrary metadata. Input totals include cache reads
and writes; normalized uncached input is the non-negative remainder. Model and event
timestamps come from each assistant artifact when present. The adapter was qualified
against Cline CLI's SDK session schema at cli-v3.0.76 in December 2026.
The adapter skips sessions imported from other CLIs to avoid double counting, and
excludes display-only assistant error messages from model and tool call counts.

## Kimi Code CLI

**Usage insight signals.** `cache`, `compaction`, `aborts`, `delegation`.

The `kimi` provider reads both local stores. Legacy Kimi CLI uses
`~/.kimi/sessions/*/*/wire.jsonl` (Wire v1) for turn boundaries, step token usage,
tool names, context-window samples, and compactions. Legacy model labels are
`unknown` and hashed work-directory keys are left as-is.

Kimi Code CLI 2.x uses `~/.kimi-code` or `KIMI_CODE_HOME`. The adapter reads
`sessions/*/session_*/state.json` (sessions Kimi Code creates),
`sessions/*/ses_*/state.json` (imported sessions), and `agents/*/wire.jsonl` within
each session. The adapter accepts Wire 1.0 through 1.5, checked against
[Kimi Code CLI 2.9.0](https://github.com/MoonshotAI/kimi-code/tree/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58).
Working directories are used only for explicit project mappings. Separate agent conversations retain their own usage, with subagent
relationships derived from session metadata. When copies overlap, each agent
conversation keeps the copy with the greatest storage rank, and its relationship
comes from that copy's session. Relationships are child-owned as for Claude Code
([ADR 0011](decisions/0011-child-owned-subagent-relationships.md)).

Each accepted `usage.record` contributes one model call with uncached input, cache
reads, cache writes, and output. `turn` contributes to the current turn. `session`,
`prediction`, and missing or null scopes contribute only to the agent conversation.
Unknown scopes are ignored. Kimi Code 2.9.0 assigns `turn` to requests of the agent
loop, `prediction` to the optional next-prompt prediction, and `session` to every
other request, such as full compaction
([scope](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/session/usage/usageAgentModel.ts#L35-L39),
[request kinds](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/agent/loop/requesterContract.ts#L13-L35)).
The last two are real model requests made outside a turn, and their records carry
no turn ID, so they stay conversation-level model calls: attributing them to the
preceding turn would be a guess. `step.end` supplies the first
measured token latency for a turn, and its duplicate usage is discarded. The adapter
also collects turn timing, tool names, and completed
compactions. Context-window samples and reasoning-token splits are unavailable in
this format. Titles, prompts, model output, tool arguments/results, paths, and raw
events are discarded.

Kimi Code imports a kimi-cli session, or a Claude Code or Codex session, into a new
`ses_*` session. The state's `custom` object marks it with
`imported_from_kimi_cli: true` ([legacy migration](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/migration-legacy/src/sessions/state-writer.ts#L83-L98))
or `imported_from: "claude-code" | "codex"` ([session import](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/apps/kimi-code/src/session-import/run-import.ts#L169-L174)).
Both writers create each agent wire in one write with
[`writeMainAgentWire`](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/migration-legacy/src/sessions/wire-writer.ts#L20-L58)
or [`writeSubagentWire`](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/migration-legacy/src/sessions/subagents.ts#L231-L273).
The copy holds only `turn.prompt` records without `turnId`
([`buildTurnRecords`](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/migration-legacy/src/sessions/turn-structure.ts#L45-L75)),
`context.append_message`, `turn.ended`, subagent `task.*`, `token_counting.measured`,
and `tools.update_store`. Neither writer emits a `usage.record`: kimi-cli usage rows
are [dropped](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/migration-legacy/src/sessions/translator.ts#L17).
When the session is resumed, Kimi Code migrates the Wire 1.0 copy in place without
reordering it or changing those records
([migrations](https://github.com/MoonshotAI/kimi-code/tree/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/wire/migration)).
It then appends its own records, whose prompts always carry a `turnId`
([journal](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/agent/loop/journal.ts#L646-L671)).

In an imported session, the adapter therefore skips each wire's leading records
shaped like the import copy and normalizes every record from the first other one
on. Turns, tool calls, compactions, timing, and event counts start after the import.
Every `usage.record` is post-import usage, so the original session, which its own
provider still collects, is never counted twice. A wire with no post-import record
yields no conversation, and a legacy subagent without post-import activity yields
no relationship. Runtime records of an import-copy type written before the first
resumed prompt are skipped with the copy. They carry no usage. Any other marker value
except `false` or `null`, such as `"yes"`, `0`, or an unknown source, is ambiguous:
the session is read as imported and counted once as malformed.

A fork (`forkedFrom` in `state.json`) copies its source's files and `custom` object,
import marker included, and every copied wire ends with a `forked` record
([fork](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/project/sessionLifecycle/sessionLifecycleService.ts#L1305-L1387),
[`copyAgentWire` and `forkedRecord`](https://github.com/MoonshotAI/kimi-code/blob/914549ff404ade6c8ff5d55ad23c8d9c4fbf3e58/packages/agent-core-v2/src/project/sessionLifecycle/sessionLifecycleService.ts#L1453-L1626)).
A whole fork appends the marker to each copied wire; a fork at a turn rewrites each
retained wire with its slice and the marker, and drops subagents without records
before that turn. A fork of a fork keeps the earlier markers in its copy. The
adapter therefore normalizes only the records after the last `forked` record of
each wire of a fork: usage, turns, tool calls, compactions, timing, and malformed
lines all start there, so the source, still collected on its own or already
deleted, is never counted twice. The event count still covers the whole wire, as
before forks were separated, so normalization version 4 replaces stored fork
copies at equal event count. A wire with no record after its marker keeps a
conversation without usage, timed at a valid marker and untimed otherwise. A fork's import marker describes
its source and is ignored. A fork wire without any marker is a subagent the fork
started and is read in full. A `forked` record without a valid time or with
another agent's ID still ends the copy and counts as malformed; outside a fork, it
is an ordinary record. A fork whose `forkedFrom` is not a valid session ID is still
read as a fork and counted once as malformed. Kimi Code writes the fork's
`state.json` last, so a fork still being copied is not discovered.
kimi-cli 1.52.0 has no session import. Its `/import` command adds context to the
current session and writes only a turn without usage
([source](https://github.com/MoonshotAI/kimi-cli/blob/9ab1286b8fe4e6bcd116949a27ce5e0ac3389c82/src/kimi_cli/ui/shell/export_import.py#L101-L106)).

## Amazon Q Developer CLI

**Usage insight signals.** none.

Amazon Q Developer CLI reads persistent conversations from
`~/.local/share/amazon-q/data.sqlite3`. It extracts user-turn timestamps, model labels,
tool names, and request timing while discarding prompts, responses, transcripts,
environment context, tool inputs/results, paths except for explicit project matching,
request identifiers, credentials, auth state, and arbitrary metadata. Persistent
conversation state contains no token counters, so all normalized token values are zero.
Non-persistent sessions are unavailable. The adapter targets the current conversations
table and serialized state format as qualified in December 2026 against v1.19.7.
The open-source CLI now receives security fixes only; its closed-source successor,
Kiro CLI, stores data elsewhere and is not read.

## Plandex

**Usage insight signals.** `aborts`.

Plandex reads an offline copy of a self-hosted server's `PLANDEX_BASE_DIR`, specifically
`orgs/*/plans/*/conversation/*.json`. It extracts stable plan/message identifiers,
timestamps, roles, stop status, and provider-reported per-message token totals while
discarding messages, user IDs, subtasks, paths, code changes, flags, summaries,
PostgreSQL data, credentials, and Git history. Plandex does not split stored message
tokens by input/output or persist model/tool attribution in these files, so totals are
unattributed and models are `unknown`. Hosted Plandex accounts are not accessed.

Provider formats can change without notice. Unknown fields are ignored; malformed
provider records are counted and skipped. Compatibility fixes should add a fixture for
both the old and new format whenever possible.

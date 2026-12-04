# ADR 0014: Content-free git activity counters

## Status

Accepted for G1L-661. Implements the git activity part of
[optional identity and external sources](0009-optional-identity-and-integrations.md)
and extends [partial transfer snapshots](0012-partial-transfer-snapshots.md).

## Context

Operators want to compare agent usage with the code that lands in their repositories:
commits, lines added and deleted, and files changed per day and project. Git history
holds commit identifiers, messages, file names, branch names, remote URLs, and author
emails, none of which may cross the privacy boundary. A repository is also untrusted
input: its configuration can name programs that git would run (hooks, pagers, external
diff and text conversion drivers, `core.fsmonitor`, signature verification), and its
file names and messages can contain arbitrary bytes.

## Decision

### Selection and labels

Git is read only when the operator selects a repository: each `--git-repo PATH`, and
with `--git-activity` each `--project NAME=PREFIX` whose prefix is a work tree root.
The path must be the top level of a work tree; an enclosing repository is never
searched. A selected path takes the longest matching `--project` label. Otherwise the
label is the last path segment of `remote.origin.url` without `.git`, which is the
rule Codex uses for its git project labels, so commits and conversations of the same
repository share a label. Scheme, credentials, host, owner, query, and fragment are
discarded during parsing. A repository without a usable label is skipped. Two
different repositories whose origin URLs end with the same name share a label: this
is a known limitation, resolved by giving one of them a `--project` mapping.

### Bounded, inert git execution

Git runs as a fixed argument vector with no shell and a minimal environment: the
absolute entries of `PATH` (git is resolved from them only), `LC_ALL=C`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL` set to the null device,
`GIT_ATTR_NOSYSTEM=1`, `GIT_TERMINAL_PROMPT=0`, `GIT_OPTIONAL_LOCKS=0`, no replace
objects, `cat` as pager, a ceiling directory above the root, `GIT_NO_LAZY_FETCH=1`, and
an empty `GIT_ALLOW_PROTOCOL`, so a partial clone can never fetch missing objects from a
remote its configuration names (and run that remote's helper). No other variable is
inherited, so `GIT_DIR`, `GIT_CONFIG_PARAMETERS`, `GIT_EXTERNAL_DIFF`, and trace
variables have no effect. Command-line overrides disable hooks, `core.fsmonitor`, the
pager, external diff, rename detection, signature display, the mailmap, every transport
protocol, and `core.sshCommand`. `log` adds
`--no-textconv --no-ext-diff --no-show-signature --no-renames --no-color`. Standard
input is closed, standard error is discarded, git runs in its own process group that
is killed as a whole, and each call has a deadline (60 seconds
for `log`, 10 seconds for configuration queries) and an output bound (64 MiB for
`log`, 4 KiB for queries). A deadline or bound stops the read and marks the result as
bounded. At most 64 repositories, 10,000 commits per repository, and 20,000 commits per
run are read; `git log` itself stops after 40,000 commits.

The current user must own the selected directory, its `.git` entry, and the git and
common directories that a `.git` file (a linked work tree) resolves to. Git's own
`safe.directory` check stays active and is never widened. The user's global
configuration is read once per run, with its includes, only for `git config --global
--includes --get user.email`, which executes nothing. A repository's own configuration
cannot set the user's email; `includeIf "gitdir:…"` in the global configuration still
selects a per-repository email.

### Records

`git log --branches --remotes --no-merges --numstat -z` is parsed as a byte stream.
File paths stay opaque bytes and are discarded token by token; they are never decoded,
stored, or logged. Each commit becomes one record:

| Field | Source | Normalization |
| --- | --- | --- |
| `project` | `--project` label or origin URL slug | safe label, at most 512 characters |
| `fingerprint` | commit identifier | first 32 hex digits of SHA-256 over a domain tag and the identifier |
| `committed_at` | committer date | truncated to the UTC hour |
| `additions`, `deletions` | `--numstat` | summed, capped at 10⁹ |
| `files_changed` | `--numstat` entries | counted, binary files included, capped at 10⁷ |
| `author_identity` | author email | absent unless enabled, see below |

Merges are excluded so a change is counted once. A submodule pointer update counts as
one changed file with one line added and one deleted, as `--numstat` reports it. A
commit dated more than one day after the collection is dropped as a forged clock. Remote-tracking branches are
included so pushed work from another clone is seen. A rewritten commit keeps counting
until retention removes it.

### Authors and identity

By default only commits whose author email equals the local `user.email` (compared
case-insensitively in memory) are kept, and no author is stored. `--git-authors all`
keeps every author. `--git-identity hmac` stores `hmac-sha256:` followed by an
HMAC-SHA-256 of a domain tag and the lowercased email, keyed by
`CLI_CONSUMPTION_IDENTITY_KEY` (at least 32 bytes, never stored or printed).
`--git-identity raw` stores `raw:` followed by the email. Author names are never read.
Emails outside printable ASCII, or without exactly one `@`, yield no identity, and the
collector API rejects such identities.

### Deduplication and merge

The key is `(project, fingerprint)`. A 128-bit fingerprint keeps accidental collisions
negligible while the full identifier never leaves the machine. Every write is an
order-independent join, in memory and in SQL (`ON CONFLICT DO UPDATE` on SQLite and
PostgreSQL): counters keep their maximum, `committed_at` its earliest value, and
`author_identity` the smallest non-null value under binary ordering. A commit seen
from several clones, machines, files, or retries converges on one row, and repeating
or reordering ingestion never changes the result.

### Storage and transfer

Revision `0013` adds the `git_commits` table with that key, range checks, and an index
on `committed_at`, identically on SQLite and PostgreSQL. An exact unversioned `0012`
layout is adopted before upgrading. Downgrading to `0012` drops the table and keeps
all other data; recollecting or replaying a transfer restores it. Retention deletes
commits older than the cutoff. CSV exports, dashboards, and the reporting API omit the
table.

Strict snapshot schema 7 adds an optional `git_commits` collection. Earlier schemas
must omit it, and only a partial snapshot may carry it, each commit once (the strict
model enforces both, so signed files are refused on reading), because git counters are
provider-neutral and a partial snapshot never replaces a provider's conversations or
subagent graph. The collector wraps commits in partial snapshots of at most 5,000
records under the envelope of the first collected provider. Splitting treats each
commit as its own group; signed files, the record budget, and database extraction
include the collection. `sync` and `upload-db` split git snapshots to the collector's
request bound. Clients send schema 7 and refuse a collector that does not
advertise it, so upgrade collectors and offline importers first.

### Report

`report git` joins daily commit counters with the daily usage report of the same
projects and window: tokens per commit, estimated cost per commit, and changed lines
per conversation. Every output states that these are correlations by project label
and day, not an attribution of commits to agents and not a productivity measure.
Token counters remain local usage metadata, not billing data.

## Consequences

- Git activity becomes comparable with usage without storing repository content.
- Coarsened times and truncated fingerprints keep commits countable but not
  identifiable from the database alone; a holder of the repository can still match a
  fingerprint to its commit.
- Counters depend on what the selected clone has fetched. A commit visible in no
  selected clone is not counted.

# Contributing

## Plan work in Linear

Create every new task in the
[CLI Consumption Linear project](https://linear.app/g1lom/project/cli-consumption-b84515055d16)
before starting implementation. Set the issue to `In Progress` when work begins and
keep its status, progress, decisions, and blockers current while the change is being
implemented and reviewed. Move it to `Done` only after its acceptance criteria and
required validation are complete.

Use the Linear issue identifier in the branch name, commits, and pull request when one
is available. Record follow-up work as a new linked Linear issue instead of leaving it
only in review comments, local notes, or the repository roadmap.

## Set up the project

```bash
git switch main
git pull --ff-only
git switch -c feat/G1L-123-short-description
uv sync --all-extras --all-groups
uv run pre-commit install
npm ci
```

Use `uv add`, `uv remove`, and `uv lock` for dependency changes. Do not edit the lock
file manually. The TypeScript workspace uses the exact Node and npm versions declared
in `.node-version` and `package.json`; use `npm install --save-exact` for dependency
changes and commit the generated `package-lock.json`.

Run `npm run build:offline` after changing contracts, analytics, shared UI primitives,
or either offline entry point. Commit the three rebuilt package assets in
`src/cli_consumption`; `npm run check:generated` reconstructs JavaScript and Tailwind
CSS independently and rejects stale output.

## Make a change

Keep provider parsing behind the adapter interface and normalized persistence behind
the storage module. Register providers once in the adapter registry rather than adding
parallel CLI or detection lists. A new field must have a documented meaning across
providers or be explicitly namespaced as provider-specific.

Do not add telemetry. Test fixtures must be synthetic and must not contain copied user
conversations or credentials.

Schema changes require a forward Alembic migration for both SQLite and PostgreSQL, an
explicit downgrade boundary, legacy-adoption tests, and mixed-version deployment notes.
Snapshot protocol changes must preserve strict validation, bounded payloads, generic
errors, and the documented server-first upgrade sequence. Export changes must preserve
deterministic ordering, bounded-memory CSV streaming, complete selected conversation
graphs, and spreadsheet-formula neutralization.

Provider readers must use the bounded file and JSONL helpers in `adapters/_shared.py`,
must not follow direct provider-file symlinks, and must stay within the shared snapshot
record budget. Every registered adapter test module must include a synthetic canary and
assert its absence from the normalized snapshot; shared privacy tests cover all later
output surfaces.

Reuse adapter primitives from `adapters/_shared.py` only when their malformed-input,
boundary, and normalization semantics are identical. Keep provider-specific timestamp
thresholds, token composition, ranking, project inference, and other compatibility
heuristics local even when their implementations look similar.

Keep the provider matrices in `README.md` and `docs/provider-support.md` synchronized
with the adapter registry. Each registered provider must have exactly one matrix row
and one qualified narrative section in `docs/provider-support.md`; document canonical
names, aliases, default sources, support state, and token semantics through the tested
columns rather than adding another provider list.

Add notable user-visible changes to the `[Unreleased]` section of `CHANGELOG.md` in the
same pull request. Use release tags and merged pull requests as the source for dated
history; do not reconstruct behavior that those references do not establish. Version
bump pull requests move the accumulated entries under the new dated version and update
the comparison links.

## Validate and review

Run the Python quality gates and the locked npm verification, audit, web build, and
Playwright gates documented in `AGENTS.md`, inspect the complete diff, then open a pull
request. The pull request must explain the behavior, privacy impact, storage
compatibility, tests, and any remaining limitation. Merge by squash after required
checks pass and review is complete.

## Refresh model prices

`src/cli_consumption/pricing.json` is generated; do not edit it by hand. The scheduled
provider qualification workflow fails once its effective date is more than 90 days
old (`uv run python -m cli_consumption.pricing`). To refresh it:

1. Re-read each vendor pricing page listed under `sources` in
   `tools/pricing_selection.json` and update the transcribed `expect` rates, the
   `verified_on` dates, `version`, and `effective_date`. Leave out a model whose
   official price is ambiguous, scheduled to change, or not listed: it then displays
   as `n/a`.
2. Pin a newer upstream LiteLLM commit and the SHA-256 of its
   `model_prices_and_context_window.json` in the selection file.
3. Run `uv run python tools/update_pricing.py`. It refuses to write when an upstream
   rate disagrees with a transcription or an alias has different prices. Commit the
   selection and the regenerated `pricing.json` together, and add a changelog entry.

`uv run python tools/update_pricing.py --upstream <file> --check` reproduces the
bundled file from a local copy of the pinned snapshot without network access.

## Release

The source distribution is deliberately limited to the project metadata, README,
changelog, license notices, and complete `src/cli_consumption` package. It excludes
tests and repository-only automation; Hatchling also carries `.gitignore` so
downstream builds continue to exclude local artifacts. `tests/test_packaging.py`
builds the sdist, reconstructs a wheel from it, and verifies both artifact manifests;
update that contract when adding new runtime package data.

Update the project version with `uv version <version>` and include the resulting
`pyproject.toml` and `uv.lock` changes in a pull request. When that version change is
squash-merged into `main`, the release workflow reruns the quality gates, builds the
distributions, tags the merge commit as `v<version>`, and publishes to PyPI through
Trusted Publishing. After PyPI succeeds, it creates a GitHub Release with generated
notes and attaches the exact wheel and source distribution from the validated build.
Do not create the release tag or GitHub Release manually.

If a release fails before publication, rerun it for the original version commit with
`gh workflow run release.yaml --ref main -f release_sha=<merge-commit>`. The workflow
rejects commits outside `main` and conflicting existing tags.

If only the GitHub Release job fails after PyPI publication, use
`gh run rerun <run-id> --failed`. The job safely resumes an existing draft, uploads
only missing distribution assets, verifies the complete asset set, and treats an
already published release with the expected assets as complete.

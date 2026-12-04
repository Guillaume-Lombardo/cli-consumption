"""Batched collection for Copilot, Grok, Kimi, Mistral Vibe, and OpenHands (G1L-674).

Every store below is built by cloning one synthetic provider unit under several
conversation IDs and machines. Copies of one conversation differ by event count
or, at equal count, by usage only, so a duplicate tie-break that storage does not
reproduce would make batched and whole collections disagree.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePath
from types import ModuleType
from typing import Any

import pytest
from storage_helpers import read_table
from test_batched_transfer import _sync_outcome, local_collector
from test_copilot_adapter import _link, _write_events
from test_copilot_adapter import session as copilot_session
from test_grok_adapter import session as grok_session
from test_incremental_collection import _ingest_batches, _tables
from test_kimi_adapter import FORKED_AT as KIMI_FORKED_AT
from test_kimi_adapter import _code_fixture as kimi_code_session
from test_kimi_adapter import _fixture as kimi_wire_session
from test_kimi_adapter import _fork as kimi_fork
from test_kimi_adapter import _fork_records as kimi_fork_records
from test_kimi_adapter import _imported_fixture as kimi_imported_session
from test_kimi_adapter import _usage as kimi_usage
from test_kimi_adapter import _write_code_wire
from test_mistral_vibe_adapter import publish_unified_projection
from test_mistral_vibe_adapter import session as vibe_session
from test_mistral_vibe_adapter import unified_session as vibe_unified_session
from test_openhands_adapter import conversation as openhands_conversation
from test_snapshot_files import _keys
from typer.testing import CliRunner

import cli_consumption.adapters._kimi_code as kimi_code_module
import cli_consumption.adapters.copilot as copilot_module
import cli_consumption.adapters.grok as grok_module
import cli_consumption.adapters.kimi as kimi_module
import cli_consumption.adapters.mistral_vibe as vibe_module
import cli_consumption.adapters.openhands as openhands_module
from cli_consumption.adapters._copy_selection import CopySelector
from cli_consumption.adapters._shared import ProviderDataLimitError
from cli_consumption.adapters.base import IncrementalAdapter
from cli_consumption.adapters.copilot import CopilotAdapter
from cli_consumption.adapters.grok import GrokAdapter
from cli_consumption.adapters.kimi import KimiAdapter
from cli_consumption.adapters.mistral_vibe import MistralVibeAdapter
from cli_consumption.adapters.openhands import OpenHandsAdapter
from cli_consumption.adapters.registry import diagnose_provider, resolve_adapter_spec
from cli_consumption.cli import app
from cli_consumption.copy_rank import COPY_EVIDENCE_FIELDS
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.storage import create_database_engine, ingest_snapshot

runner = CliRunner()
CANARIES = (
    "privacy canary",
    "copilot privacy canary secret",
    "grok privacy canary secret",
    "SECRET_CANARY_kimi_do_not_export",
    "mistral vibe privacy canary secret",
)


def _copilot_chain(home: Path, extra: bool) -> Path:
    """One session split into an archived journal and the active journal."""
    path = copilot_session(home, extra=extra)
    events = [json.loads(line) for line in path.read_text().splitlines()]
    cut = 5
    _write_events(path.with_name("events.1.jsonl"), events[:cut])
    _write_events(
        path,
        [
            _link("events.1.jsonl"),
            dict(events[1], checkpoint=True),
            events[cut - 1],
            *events[cut:],
        ],
    )
    return path.parent


def _grok(home: Path, extra: bool) -> Path:
    return grok_session(home, extra=extra, interjections=True)


def _kimi_wire(home: Path, extra: bool) -> Path:
    kimi_wire_session(home)
    session = home / "sessions" / "work-key" / "kimi-1"
    if extra:
        with (session / "wire.jsonl").open("a", encoding="utf-8") as handle:
            record: dict[str, Any] = {
                "timestamp": 1787824803.0,
                "message": {"type": "TurnEnd", "payload": {}},
            }
            handle.write(json.dumps(record) + "\n")
    return session


def _kimi_code(home: Path, extra: bool) -> Path:
    session = kimi_code_session(home)
    if extra:
        wire = session / "agents" / "worker" / "wire.jsonl"
        records = [json.loads(line) for line in wire.read_text().splitlines()]
        _write_code_wire(session, "worker", *records[1:], kimi_usage("session"))
    return session


def _kimi_code_imported(home: Path, extra: bool) -> Path:
    session = kimi_imported_session(home)
    if extra:
        wire = session / "agents" / "main" / "wire.jsonl"
        with wire.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(kimi_usage("session", 1795098859000)) + "\n")
    return session


def _kimi_code_fork(home: Path, extra: bool) -> Path:
    """A whole fork of a Kimi Code session whose source was deleted since."""
    source = kimi_code_session(home)
    own = kimi_fork_records("main", KIMI_FORKED_AT + 10)
    if extra:
        own.append({**kimi_usage("session", KIMI_FORKED_AT + 400), "agentId": "main"})
    origin = source.rename(source.with_name("session_origin"))
    fork = kimi_fork(origin, "session_kimi-1", {"main": own})
    shutil.rmtree(origin)
    return fork


def _vibe(home: Path, extra: bool) -> Path:
    return vibe_session(home, extra=extra)


def _vibe_unified(home: Path, extra: bool) -> Path:
    # Unified sessions have no richer synthetic variant; ``extra`` is unused.
    del extra
    return vibe_unified_session(
        home, "vibe-unified-1", config={"model_name": "devstral-2"}
    )


def _openhands(home: Path, extra: bool) -> Path:
    return openhands_conversation(home, extra=extra)


@dataclass(frozen=True)
class Unit:
    """One indivisible provider unit, cloned under other conversation IDs."""

    key: str
    provider: str
    adapter: type
    module: ModuleType
    build: Callable[[Path, bool], Path]
    ident: str
    # Equal event count, different usage: (file below the unit, old, new).
    tweak: tuple[str, str, str]
    # Reader patched to fail one file of the unit with a per-file limit.
    oversized: tuple[ModuleType, str, Callable[[Path], bool]]
    # Path change giving a second copy in the same source.
    sibling: Callable[[PurePath], PurePath]
    richer: bool = True


def _leaf_copy(relative: PurePath) -> PurePath:
    return relative.with_name(f"{relative.name}-copy")


def _parent_copy(relative: PurePath) -> PurePath:
    return relative.parent.with_name(f"{relative.parent.name}-copy") / relative.name


UNITS = [
    Unit(
        "copilot",
        "copilot",
        CopilotAdapter,
        copilot_module,
        _copilot_chain,
        "copilot-session-1",
        ("events.jsonl", '"inputTokens": 100', '"inputTokens": 90'),
        (copilot_module, "_read_journal", lambda path: path.name == "events.1.jsonl"),
        _leaf_copy,
    ),
    Unit(
        "grok",
        "grok",
        GrokAdapter,
        grok_module,
        _grok,
        "grok-session-1",
        (
            "summary.json",
            '"updated_at": "2026-08-27T10:00:09Z"',
            '"updated_at": "2027-08-27T10:00:09Z"',
        ),
        (
            grok_module,
            "iter_bounded_jsonl_bytes",
            lambda path: path.name == "events.jsonl",
        ),
        _parent_copy,
    ),
    Unit(
        "kimi",
        "kimi",
        KimiAdapter,
        kimi_module,
        _kimi_wire,
        "kimi-1",
        ("wire.jsonl", '"input_other": 10', '"input_other": 9'),
        (kimi_module, "iter_bounded_jsonl_bytes", lambda path: True),
        _parent_copy,
    ),
    Unit(
        "kimi-code",
        "kimi",
        KimiAdapter,
        kimi_module,
        _kimi_code,
        "kimi-1",
        ("agents/worker/wire.jsonl", '"inputOther": 10', '"inputOther": 9'),
        (
            kimi_code_module,
            "iter_bounded_jsonl_bytes",
            lambda path: path.parent.name == "worker",
        ),
        _parent_copy,
    ),
    Unit(
        "kimi-code-imported",
        "kimi",
        KimiAdapter,
        kimi_module,
        _kimi_code_imported,
        "kimi-1",
        ("agents/main/wire.jsonl", '"inputOther": 10', '"inputOther": 9'),
        (
            kimi_code_module,
            "iter_bounded_jsonl_bytes",
            lambda path: path.parent.name == "main",
        ),
        _parent_copy,
    ),
    Unit(
        "kimi-code-fork",
        "kimi",
        KimiAdapter,
        kimi_module,
        _kimi_code_fork,
        "kimi-1",
        # Only the fork's own usage reaches its conversation.
        ("agents/main/wire.jsonl", '"inputOther": 7', '"inputOther": 6'),
        (
            kimi_code_module,
            "iter_bounded_jsonl_bytes",
            lambda path: path.parent.name == "main",
        ),
        _parent_copy,
    ),
    Unit(
        "mistral-vibe",
        "mistral-vibe",
        MistralVibeAdapter,
        vibe_module,
        _vibe,
        "vibe-session-1",
        ("meta.json", '"session_prompt_tokens": 100', '"session_prompt_tokens": 90'),
        (
            vibe_module,
            "iter_bounded_jsonl_bytes",
            lambda path: path.name == "messages.jsonl",
        ),
        _leaf_copy,
    ),
    Unit(
        "mistral-vibe-unified",
        "mistral-vibe",
        MistralVibeAdapter,
        vibe_module,
        _vibe_unified,
        "vibe-unified-1",
        ("listing-summary.json", '"inputTokens": 100', '"inputTokens": 90'),
        (vibe_module, "read_bounded_bytes", lambda path: path.name == "meta.json"),
        _leaf_copy,
        richer=False,
    ),
    Unit(
        "openhands",
        "openhands",
        OpenHandsAdapter,
        openhands_module,
        _openhands,
        "11111111-2222-3333-4444-555555555555",
        ("base_state.json", '"prompt_tokens": 100', '"prompt_tokens": 90'),
        (
            openhands_module,
            "read_bounded_bytes",
            lambda path: path.name.startswith("event-"),
        ),
        _leaf_copy,
    ),
]
UNIT_IDS = [unit.key for unit in UNITS]


def _id_prefix(unit: Unit) -> str:
    """External ID prefix the provider adds to a unit's conversation ID."""
    return {
        "kimi-code": "code:",
        "kimi-code-imported": "code:ses_",
        "kimi-code-fork": "code:session_",
    }.get(unit.key, "")


class Store:
    """Clone a unit's base, richer, and equal-count templates into source homes."""

    def __init__(self, unit: Unit, root: Path) -> None:
        self.unit = unit
        self.root = root
        self.templates: dict[str, tuple[Path, Path]] = {}
        for variant in ("base", "richer", "tweaked"):
            home = root / "templates" / variant
            directory = unit.build(home, variant == "richer" and unit.richer)
            self.templates[variant] = (home, directory)
        file, old, new = unit.tweak
        tweaked = self.templates["tweaked"][1] / file
        content = tweaked.read_text(encoding="utf-8")
        assert old in content
        tweaked.write_text(content.replace(old, new, 1), encoding="utf-8")

    def add(
        self, home: Path, conversation: str, variant: str, *, sibling: bool = False
    ) -> Path:
        template_home, directory = self.templates[variant]
        relative = PurePath(
            *(
                part.replace(self.unit.ident, conversation)
                for part in directory.relative_to(template_home).parts
            )
        )
        if self.unit.ident not in directory.name:
            relative = relative.with_name(f"{relative.name}-{conversation}")
        if sibling:
            relative = self.unit.sibling(relative)
        target = home / relative
        for source in sorted(directory.rglob("*")):
            if not source.is_file():
                continue
            destination = target / PurePath(
                *(
                    part.replace(self.unit.ident, conversation)
                    for part in source.relative_to(directory).parts
                )
            )
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(
                source.read_text(encoding="utf-8").replace(
                    self.unit.ident, conversation
                ),
                encoding="utf-8",
            )
        return target

    def sources(self) -> list[tuple[str, Path]]:
        """Duplicates within and across sources, richer and equal-count copies."""
        desktop, laptop = self.root / "desktop", self.root / "laptop"
        for conversation, variant in (
            ("conv-a", "base"),
            ("conv-b", "richer"),
            ("conv-c", "tweaked"),
            ("conv-d", "base"),
        ):
            self.add(desktop, conversation, variant)
        self.add(desktop, "conv-a", "tweaked", sibling=True)
        for conversation, variant in (
            ("conv-a", "richer"),
            ("conv-b", "base"),
            ("conv-c", "base"),
            ("conv-e", "tweaked"),
        ):
            self.add(laptop, conversation, variant)
        self.add(laptop, "conv-e", "base", sibling=True)
        return [("desktop", desktop), ("laptop", laptop)]


def _limit_batches(monkeypatch: pytest.MonkeyPatch, unit: Unit, size: int) -> None:
    monkeypatch.setattr(unit.module, "INCREMENTAL_CANDIDATES_PER_BATCH", size)


def _no_canary(value: object) -> None:
    text = json.dumps(value, default=str)
    for canary in CANARIES:
        assert canary not in text


def test_registry_marks_all_five_providers_incremental() -> None:
    for name in ("copilot", "grok", "kimi", "mistral-vibe", "openhands"):
        spec = resolve_adapter_spec(name)
        assert spec is not None
        assert isinstance(spec.adapter_type(), IncrementalAdapter)
        for override in spec.home_overrides:
            if override.adapter_type is not None:
                assert isinstance(override.adapter_type(), IncrementalAdapter)
    kimi = resolve_adapter_spec("kimi")
    assert kimi is not None
    assert kimi.subagent_ownership == "child"


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("batch_size", [1, 2, 1_000])
@pytest.mark.parametrize("unit", UNITS, ids=UNIT_IDS)
def test_batches_converge_with_one_collection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unit: Unit,
    batch_size: int,
    reverse: bool,
) -> None:
    sources = Store(unit, tmp_path).sources()
    if reverse:
        sources.reverse()
    _limit_batches(monkeypatch, unit, batch_size)
    adapter = unit.adapter()
    whole = adapter.collect(sources)
    batches = list(adapter.collect_incrementally(sources))

    if batch_size == 1:
        # Every unit is its own batch: copies never share one.
        assert len(batches) == 10
        assert all(
            len({row["external_id"] for row in batch.snapshot.conversations})
            == len(batch.snapshot.conversations)
            for batch in batches
        )
    assert {batch.snapshot.provider for batch in batches} == {unit.provider}
    assert sum(batch.oversized_groups for batch in batches) == 0
    # Losing copies count their malformed records wherever they fall.
    assert whole.malformed_records == sum(
        batch.snapshot.malformed_records for batch in batches
    )
    single = create_database_engine(tmp_path / "single.sqlite")
    batched = create_database_engine(tmp_path / "batched.sqlite")
    try:
        ingest_snapshot(single, whole)
        _ingest_batches(batched, batches)
        expected = _tables(single)
        assert _tables(batched) == expected
        external_ids = {row["external_id"] for row in expected["conversations"]}
        assert {value.split(":agent:")[0] for value in external_ids} >= {
            _id_prefix(unit) + suffix
            for suffix in ("conv-a", "conv-b", "conv-c", "conv-d", "conv-e")
        }
        # A rerun of every batch writes nothing.
        for batch in batches:
            assert (
                ingest_snapshot(
                    batched, batch.snapshot, authoritative_subagent_scopes=frozenset()
                ).written
                == 0
            )
        assert _tables(batched) == expected
        _no_canary(expected)
    finally:
        single.dispose()
        batched.dispose()


@pytest.mark.parametrize("unit", UNITS, ids=UNIT_IDS)
def test_equal_count_copies_converge_whatever_the_source_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit: Unit
) -> None:
    store = Store(unit, tmp_path)
    first, second = tmp_path / "first", tmp_path / "second"
    store.add(first, "tie", "base")
    store.add(second, "tie", "tweaked")
    _limit_batches(monkeypatch, unit, 1)
    adapter = unit.adapter()
    stored = []
    for order in ([("a", first), ("b", second)], [("b", second), ("a", first)]):
        whole = adapter.collect(order)
        assert whole.duplicate_conversations >= 1
        batches = list(adapter.collect_incrementally(order))
        single = create_database_engine(tmp_path / f"single-{order[0][0]}.sqlite")
        batched = create_database_engine(tmp_path / f"batched-{order[0][0]}.sqlite")
        try:
            ingest_snapshot(single, whole)
            _ingest_batches(batched, batches)
            assert _tables(batched) == _tables(single)
            stored.append(_tables(single)["conversations"])
        finally:
            single.dispose()
            batched.dispose()
    # The copy with the greater storage rank wins regardless of the source order,
    # file paths, file times, or the provider's own update markers.
    assert [
        {key: value for key, value in row.items() if key != "source_machine"}
        for row in stored[0]
    ] == [
        {key: value for key, value in row.items() if key != "source_machine"}
        for row in stored[1]
    ]


@pytest.mark.parametrize("unit", UNITS, ids=UNIT_IDS)
def test_one_oversized_file_skips_only_its_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit: Unit
) -> None:
    store = Store(unit, tmp_path)
    home = tmp_path / "home"
    store.add(home, "small", "base")
    huge = store.add(home, "huge", "richer")
    store.add(home, "tail", "base")
    module, function, selects = unit.oversized
    original = getattr(module, function)

    def bounded(path: Path, *args: Any, **kwargs: Any) -> Any:
        if huge in Path(path).parents and selects(Path(path)):
            raise ProviderDataLimitError("provider_file_too_large")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(module, function, bounded)
    adapter = unit.adapter()
    with pytest.raises(ProviderDataLimitError, match="provider_file_too_large"):
        adapter.collect([("desktop", home)])
    batches = list(adapter.collect_incrementally([("desktop", home)]))
    assert sum(batch.oversized_groups for batch in batches) == 1
    collected = {
        row["external_id"].removeprefix(_id_prefix(unit)).split(":agent:")[0]
        for batch in batches
        for row in batch.snapshot.conversations
    }
    # Nothing from the oversized unit is kept, even from its other files.
    assert collected == {"small", "tail"}

    spec = resolve_adapter_spec(unit.provider)
    assert spec is not None
    diagnostic = diagnose_provider(spec, home)
    # Some synthetic fixtures also carry a malformed record, which ranks first.
    expected_status = (
        "degraded" if "malformed-records" in diagnostic.issues else "oversized"
    )
    assert diagnostic.status == expected_status
    assert "oversized-file" in diagnostic.issues

    database = tmp_path / "usage.sqlite"
    common = ["--provider", unit.provider, "--source", f"desktop={home}"]
    result = runner.invoke(
        app, ["collect", *common, "--database", str(database), "--json"]
    )
    assert result.exit_code == 0, result.output
    [ingestion] = json.loads(result.stdout)["ingestions"]
    assert ingestion["oversized"] == 1
    assert ingestion["batched"] is True
    strict = runner.invoke(
        app,
        [
            "collect",
            *common,
            "--database",
            str(tmp_path / "strict.sqlite"),
            "--strict",
            "--json",
        ],
    )
    assert strict.exit_code == 2
    assert not (tmp_path / "strict.sqlite").exists()
    for output in (result.output, strict.output):
        assert str(tmp_path) not in output
        _no_canary(output)


def _collect(unit: Unit, sources: list[tuple[str, Path]], database: Path, *extra: str):
    arguments = ["collect", "--provider", unit.provider, "--database", str(database)]
    for machine, home in sources:
        arguments += ["--source", f"{machine}={home}"]
    return runner.invoke(app, [*arguments, "--json", *extra])


@pytest.mark.parametrize("unit", UNITS, ids=UNIT_IDS)
def test_aggregate_overrun_switches_to_batches_and_replays_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit: Unit
) -> None:
    sources = Store(unit, tmp_path).sources()
    reference = tmp_path / "reference.sqlite"
    assert _collect(unit, sources, reference).exit_code == 0
    largest = max(
        sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())
        for _, home in sources
        for directory in _units(home)
    )
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES", largest
    )
    database = tmp_path / "batched.sqlite"

    first = _collect(unit, sources, database)
    engine = create_database_engine(database)
    try:
        runs = len(read_table(engine, "ingestion_runs"))
    finally:
        engine.dispose()
    replay = _collect(unit, sources, database)
    refused = _collect(unit, sources, tmp_path / "refused.sqlite", "--no-incremental")

    assert first.exit_code == replay.exit_code == 0, first.output
    payload = json.loads(first.stdout)
    assert payload["incremental_trigger"] == "automatic"
    [ingestion] = payload["ingestions"]
    assert ingestion["batched"] is True
    assert ingestion["batches"] > 1
    [repeated] = json.loads(replay.stdout)["ingestions"]
    assert repeated["written"] == 0
    assert repeated["skipped"] == repeated["received"]
    assert refused.exit_code == 2
    engine = create_database_engine(database)
    expected = create_database_engine(reference)
    try:
        assert _tables(engine) == _tables(expected)
        # A rerun that changes nothing leaves no durable writes, not even a run.
        assert len(read_table(engine, "ingestion_runs")) == runs
    finally:
        engine.dispose()
        expected.dispose()
    for output in (first.output, replay.output, refused.output):
        assert str(tmp_path) not in output
        _no_canary(output)


def _units(home: Path) -> Iterator[Path]:
    """Every unit directory below a source home built by :class:`Store`."""
    for marker in (
        "summary.json",
        "wire.jsonl",
        "state.json",
        "meta.json",
        "listing-summary.json",
        "base_state.json",
        "events.jsonl",
    ):
        for path in home.rglob(marker):
            if "agents" in path.parts:
                continue
            yield path.parent


@pytest.mark.parametrize("unit", UNITS, ids=UNIT_IDS)
def test_sync_and_snapshot_batches_converge_with_collect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unit: Unit
) -> None:
    sources = Store(unit, tmp_path).sources()
    reference = tmp_path / "reference.sqlite"
    assert _collect(unit, sources, reference).exit_code == 0
    _limit_batches(monkeypatch, unit, 1)
    source_arguments = [
        argument
        for machine, home in sources
        for argument in ("--source", f"{machine}={home}")
    ]
    private_key, public_key, _ = _keys(tmp_path)
    output = tmp_path / "out" / "provider.snapshot"
    output.parent.mkdir()
    created = runner.invoke(
        app,
        [
            "snapshot",
            "create",
            "--provider",
            unit.provider,
            *source_arguments,
            "--signing-key",
            str(private_key),
            "--output",
            str(output),
            "--incremental",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output
    assert json.loads(created.stdout)["incremental"] is True
    copy = tmp_path / "copy.sqlite"
    for _ in range(2):
        ingested = runner.invoke(
            app,
            [
                "snapshot",
                "ingest",
                "--input",
                str(output),
                "--verification-key",
                str(public_key),
                "--database",
                str(copy),
                "--json",
            ],
        )
        assert ingested.exit_code == 0, ingested.output

    central = create_database_engine(tmp_path / "central.sqlite")
    try:
        with local_collector(monkeypatch, central):
            synced = runner.invoke(
                app,
                [
                    "sync",
                    "--endpoint",
                    "http://testserver",
                    "--provider",
                    unit.provider,
                    *source_arguments,
                    "--incremental",
                    "--json",
                ],
            )
        assert synced.exit_code == 0, synced.output
        assert _sync_outcome(synced)["batched"] is True
        expected = create_database_engine(reference)
        transferred = create_database_engine(copy)
        try:
            assert _tables(central) == _tables(expected)
            assert _tables(transferred) == _tables(expected)
        finally:
            expected.dispose()
            transferred.dispose()
    finally:
        central.dispose()
    for result in (created, synced):
        assert str(tmp_path) not in result.output
        _no_canary(result.output)


def test_kimi_code_session_and_relationships_stay_in_one_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = next(unit for unit in UNITS if unit.key == "kimi-code")
    store = Store(unit, tmp_path)
    home = tmp_path / "home"
    for conversation in ("one", "two", "three"):
        store.add(home, conversation, "base")
    _limit_batches(monkeypatch, unit, 1)
    batches = list(KimiAdapter().collect_incrementally([("desktop", home)]))

    assert len(batches) == 3
    for batch in batches:
        snapshot = batch.snapshot
        [session] = {
            row["external_id"].split(":agent:")[0] for row in snapshot.conversations
        }
        assert {row["external_id"] for row in snapshot.conversations} == {
            session,
            f"{session}:agent:worker",
        }
        assert [edge["child_thread_id"] for edge in snapshot.subagents] == [
            f"{session}:agent:worker"
        ]
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        _ingest_batches(engine, batches)
        assert len(read_table(engine, "subagents")) == 3
    finally:
        engine.dispose()


def test_kimi_code_child_relationship_follows_the_winning_child_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = next(unit for unit in UNITS if unit.key == "kimi-code")
    store = Store(unit, tmp_path)
    poorer, richer = tmp_path / "poorer", tmp_path / "richer"
    store.add(poorer, "s", "base")
    store.add(richer, "s", "richer")
    sources = [("poorer", poorer), ("richer", richer)]
    _limit_batches(monkeypatch, unit, 1)
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        _ingest_batches(engine, list(KimiAdapter().collect_incrementally(sources)))
        [edge] = read_table(engine, "subagents")
        assert edge["source_machine"] == "richer"
        conversations = {
            row["external_id"]: row["source_machine"]
            for row in read_table(engine, "conversations")
        }
        # The equal main copy stays with the first machine, as storage keeps it.
        assert conversations == {"code:s": "poorer", "code:s:agent:worker": "richer"}
    finally:
        engine.dispose()


def _kimi_code_copies(root: Path, states: list[dict[str, Any]]) -> Path:
    """Copies of one Kimi Code session with identical wires and edited states."""
    template = kimi_code_session(root / "template")
    home = root / "home"
    for index, state in enumerate(states):
        target = home / "sessions" / "work-key" / f"session_kimi-1{'-copy' * index}"
        shutil.copytree(template, target)
        path = target / "state.json"
        path.write_text(
            json.dumps({**json.loads(path.read_text()), **state}), encoding="utf-8"
        )
    return home


@pytest.mark.parametrize("batch_size", [1, 2])
def test_kimi_code_equal_copy_fills_a_missing_relationship(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch_size: int
) -> None:
    orphan = {"agents": {"main": {"type": "main"}}}
    sources = [("desktop", _kimi_code_copies(tmp_path, [orphan, {}]))]
    adapter = KimiAdapter()
    whole = adapter.collect(sources)
    monkeypatch.setattr(kimi_module, "INCREMENTAL_CANDIDATES_PER_BATCH", batch_size)
    batches = list(adapter.collect_incrementally(sources))

    assert [edge["child_thread_id"] for edge in whole.subagents] == [
        "code:kimi-1:agent:worker"
    ]
    single = create_database_engine(tmp_path / "single.sqlite")
    batched = create_database_engine(tmp_path / "batched.sqlite")
    try:
        ingest_snapshot(single, whole)
        _ingest_batches(batched, batches)
        assert _tables(batched) == _tables(single)
        runs = len(read_table(single, "ingestion_runs"))
        for batch in batches:
            replay = ingest_snapshot(single, batch.snapshot, record_unchanged=False)
            assert replay.written == 0
        # The equal copy adds no relationship either, so no run is recorded.
        assert len(read_table(single, "ingestion_runs")) == runs
    finally:
        single.dispose()
        batched.dispose()


@pytest.mark.parametrize("batch_size", [1, 2])
def test_kimi_code_relationship_fills_only_from_the_selected_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch_size: int
) -> None:
    orphan = {"agents": {"main": {"type": "main"}}}
    sources = []
    for index, (machine, state) in enumerate(
        (("desktop", orphan), ("laptop", {}), ("desktop", {}))
    ):
        home = _kimi_code_copies(tmp_path / str(index), [state])
        sources.append((machine, home))
    adapter = KimiAdapter()
    whole = adapter.collect(sources)
    monkeypatch.setattr(kimi_module, "INCREMENTAL_CANDIDATES_PER_BATCH", batch_size)
    batches = list(adapter.collect_incrementally(sources))

    assert [edge["source_machine"] for edge in whole.subagents] == ["desktop"]
    single = create_database_engine(tmp_path / "single.sqlite")
    batched = create_database_engine(tmp_path / "batched.sqlite")
    try:
        ingest_snapshot(single, whole)
        _ingest_batches(batched, batches)
        assert _tables(batched) == _tables(single)
        assert len(read_table(single, "subagents")) == 1
    finally:
        single.dispose()
        batched.dispose()


def test_kimi_code_new_version_replaces_rows_with_a_greater_legacy_hash(
    tmp_path: Path,
) -> None:
    orphan = {"agents": {"main": {"type": "main"}}}
    legacy = KimiAdapter().collect(
        [("desktop", _kimi_code_copies(tmp_path / "legacy", [orphan]))]
    )
    for row in legacy.conversations:
        row.update(normalization_version=1, content_hash="f" * 64)
    database = tmp_path / "usage.sqlite"
    engine = create_database_engine(database)
    try:
        ingest_snapshot(engine, legacy)
    finally:
        engine.dispose()
    home = _kimi_code_copies(tmp_path / "current", [{}])
    result = runner.invoke(
        app,
        [
            "collect",
            "--provider",
            "kimi",
            "--database",
            str(database),
            "--source",
            f"desktop={home}",
        ],
    )
    assert result.exit_code == 0, result.output
    engine = create_database_engine(database)
    try:
        rows = read_table(engine, "conversations")
        assert {row["normalization_version"] for row in rows} == {4}
        assert "f" * 64 not in {row["content_hash"] for row in rows}
        # The refreshed child copy also brings its relationship.
        assert len(read_table(engine, "subagents")) == 1
    finally:
        engine.dispose()


def test_kimi_code_copies_differing_by_project_converge_in_any_order(
    tmp_path: Path,
) -> None:
    home = _kimi_code_copies(tmp_path, [{"cwd": "/work/alpha"}, {"cwd": "/work/beta"}])
    mappings = [("alpha", "/work/alpha"), ("beta", "/work/beta")]
    first = home / "sessions" / "work-key" / "session_kimi-1"
    second = tmp_path / "second" / "sessions" / "work-key" / "session_kimi-1"
    second.parent.mkdir(parents=True)
    first.with_name("session_kimi-1-copy").rename(second)
    projects = []
    for sources in (
        [("desktop", home), ("desktop", tmp_path / "second")],
        [("desktop", tmp_path / "second"), ("desktop", home)],
    ):
        snapshot = KimiAdapter().collect(sources, project_mappings=mappings)
        projects.append({row["project"] for row in snapshot.conversations})
    assert projects[0] == projects[1]
    assert len(projects[0]) == 1


def _vibe_journal_session(home: Path, session_id: str, records: int) -> None:
    directory = vibe_unified_session(home, session_id)
    summary_path = directory / "listing-summary.json"
    summary = json.loads(summary_path.read_text())
    entry = summary["entry"]
    pointer = publish_unified_projection(
        directory, 7, 125, entry["session"], entry["metadata"]
    )
    journal = directory / "journal" / "0000000000000008.jsonl"
    journal.parent.mkdir()
    journal.write_text("".join(f'{{"sequence": {n}}}\n' for n in range(records)))
    entry["key"] = {
        "current_sha256": pointer,
        "journal_path": "journal/0000000000000008.jsonl",
        "journal_size": journal.stat().st_size,
    }
    summary_path.write_text(json.dumps(summary))


def test_vibe_journal_prefix_over_the_aggregate_budget_splits_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    for session_id in ("journal-a", "journal-b"):
        _vibe_journal_session(home, session_id, 20)
    sources = [("desktop", home)]
    reference = MistralVibeAdapter().collect(sources)
    counts = [row["event_count"] for row in reference.conversations]
    assert counts == [counts[0]] * 2
    assert counts[0] > 20
    journal = home / "logs/session/unified/journal-a/journal/0000000000000008.jsonl"
    # Enough for one session, not for both: the journal prefix of the second
    # exhausts the aggregate budget instead of reading as an empty journal.
    largest = sum(
        path.stat().st_size for path in journal.parents[1].rglob("*") if path.is_file()
    )
    monkeypatch.setattr(
        "cli_consumption.adapters._shared.MAX_PROVIDER_READ_BYTES", largest
    )
    with pytest.raises(ProviderDataLimitError, match="provider_read_limit_exceeded"):
        MistralVibeAdapter().collect(sources)
    batches = list(MistralVibeAdapter().collect_incrementally(sources))
    assert len(batches) == 2
    assert [
        row["event_count"] for batch in batches for row in batch.snapshot.conversations
    ] == counts


def test_copilot_chain_is_never_split_between_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unit = next(unit for unit in UNITS if unit.key == "copilot")
    store = Store(unit, tmp_path)
    home = tmp_path / "home"
    for conversation in ("one", "two"):
        store.add(home, conversation, "base")
    _limit_batches(monkeypatch, unit, 1)
    whole = CopilotAdapter().collect([("desktop", home)])
    batches = list(CopilotAdapter().collect_incrementally([("desktop", home)]))

    assert len(batches) == 2
    assert [row["event_count"] for row in whole.conversations] == [
        row["event_count"] for batch in batches for row in batch.snapshot.conversations
    ]


def test_copied_store_stays_private(tmp_path: Path) -> None:
    for unit in UNITS:
        sources = Store(unit, tmp_path / unit.key).sources()
        for batch in unit.adapter().collect_incrementally(sources):
            _no_canary(batch.snapshot.to_dict())
            assert str(tmp_path) not in json.dumps(batch.snapshot.to_dict())


def _fragment(external_id: str, event_count: int, tokens: int = 0) -> Snapshot:
    fragment = Snapshot(provider="grok")
    fragment.conversations.append(
        {
            "id": f"grok:{external_id}",
            "external_id": external_id,
            "ended_at": None,
            "event_count": event_count,
            "content_hash": f"{external_id}-{event_count}-{tokens}",
            **dict.fromkeys(COPY_EVIDENCE_FIELDS[3:], 0),
            "total_tokens": tokens,
        }
    )
    return fragment


def _too_large() -> Snapshot:
    raise SnapshotValidationError("snapshot_too_large")


def _invalid() -> Snapshot:
    raise SnapshotValidationError()


def test_copy_selector_defers_too_large_copies_and_bounds_selected_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selector = CopySelector()
    selector.offer("a", 2, lambda: _fragment("a", 2))
    # Fewer events: discarded even though it is too large.
    selector.offer("a", 1, _too_large)
    # Equal count, too large: kept so the merge enforces the limit.
    selector.offer("a", 2, _too_large)
    with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
        selector.merge_into(Snapshot(provider="grok"))
    # A later copy with more events replaces the too-large one.
    selector.offer("a", 3, lambda: _fragment("a", 3))
    merged = Snapshot(provider="grok")
    selector.merge_into(merged)
    assert [row["event_count"] for row in merged.conversations] == [3]
    assert merged.duplicate_conversations == 3

    with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
        selector.offer("b", 1, _invalid)
    with pytest.raises(ValueError, match="one ranked conversation"):
        selector.offer("c", 5, lambda: _fragment("c", 4))

    monkeypatch.setattr("cli_consumption.models.MAX_SNAPSHOT_RECORDS", 2)
    bounded = CopySelector()
    bounded.offer("a", 1, lambda: _fragment("a", 1))
    # A losing equal-count copy spends nothing; a replacement only its difference.
    bounded.offer("a", 1, lambda: _fragment("a", 1, tokens=-1))
    bounded.offer("a", 1, lambda: _fragment("a", 1, tokens=5))
    bounded.offer("b", 1, lambda: _fragment("b", 1))
    with pytest.raises(SnapshotValidationError, match="snapshot_too_large"):
        bounded.offer("c", 1, lambda: _fragment("c", 1))


def test_copy_selector_counts_every_copy_and_fills_equal_relationships() -> None:
    selector = CopySelector()
    poorer = _fragment("a", 1)
    poorer.malformed_records = 2
    selector.offer("a", 1, lambda: poorer)
    richer = _fragment("a", 2)
    richer.malformed_records = 1
    selector.offer("a", 2, lambda: richer)
    # Fewer events still count their malformed records, as a separate batch would.
    selector.offer("a", 1, lambda: poorer)
    # An equal copy from another machine cannot fill it, as in storage.
    elsewhere = _fragment("a", 2)
    elsewhere.conversations[0]["source_machine"] = "laptop"
    elsewhere.subagents.append({"child_thread_id": "laptop"})
    selector.offer("a", 2, lambda: elsewhere)
    equal = _fragment("a", 2)
    equal.subagents.append({"child_thread_id": "a"})
    selector.offer("a", 2, lambda: equal)
    other = _fragment("a", 2)
    other.subagents.append({"child_thread_id": "other"})
    selector.offer("a", 2, lambda: other)
    merged = Snapshot(provider="grok")
    selector.merge_into(merged)
    assert merged.malformed_records == 5
    assert merged.duplicate_conversations == 5
    assert merged.conversations == richer.conversations
    # Only a missing relationship is filled; the first one is never replaced.
    assert merged.subagents == [{"child_thread_id": "a"}]

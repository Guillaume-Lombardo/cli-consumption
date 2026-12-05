from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, current_thread

import pytest
from sqlalchemy import event, insert, inspect, select, text
from starlette.testclient import TestClient
from storage_helpers import postgresql_engine
from test_snapshot_files import _keys
from typer.testing import CliRunner

from cli_consumption.adapters.codex import CodexAdapter
from cli_consumption.api import create_app
from cli_consumption.block_report import aggregate_blocks
from cli_consumption.cli import app
from cli_consumption.dashboard import build_dashboard_dataset, generate_dashboard
from cli_consumption.exporting import export_csv
from cli_consumption.models import Snapshot, SnapshotValidationError
from cli_consumption.reporting import ExportWindow, ReportFilters
from cli_consumption.schema import downgrade_database, verify_current_database_schema
from cli_consumption.snapshot_extraction import extract_snapshots
from cli_consumption.snapshot_files import read_snapshot_file, write_snapshot_file
from cli_consumption.snapshot_split import encoded_size, split_partial_snapshot
from cli_consumption.storage import (
    Conversation,
    ModelCall,
    RateLimitSample,
    StatuslineQuotaObservation,
    create_database_engine,
    ingest_snapshot,
    initialize_database,
)
from cli_consumption.sync import snapshot_idempotency_key
from cli_consumption.timestamps import canonical_timestamp

CANARY = "ACCOUNT_PRIVATE_CANARY_G1L659"
START = "2026-08-25T10:00:00Z"
RESET = "2026-08-25T15:00:00Z"
AS_OF = "2026-08-25T12:00:00Z"


def _event(
    stamp: str, percent: object, *, window_minutes: object = 300, **overrides: object
) -> dict:
    window = {
        "used_percent": percent,
        "window_minutes": window_minutes,
        "resets_at": int(datetime.fromisoformat(RESET).timestamp()),
    }
    return {
        "timestamp": stamp,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": None,
            "rate_limits": {
                "limit_id": "codex",
                "limit_name": CANARY,
                "plan_type": CANARY,
                "normal_model_slug": CANARY,
                "credits": {"has_credits": True, "unlimited": False, "balance": CANARY},
                "individual_limit": {"limit": CANARY},
                "primary": window,
                "secondary": None,
                "rate_limit_reached_type": None,
                "spend_control_reached": None,
                **overrides,
            },
        },
    }


def _append(path: Path, *events: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event) + "\n")


def _rows(engine) -> list[dict]:
    with engine.connect() as connection:
        query = select(RateLimitSample.__table__).order_by(
            RateLimitSample.conversation_id, RateLimitSample.sequence
        )
        return [dict(row) for row in connection.execute(query).mappings()]


@pytest.fixture
def quota_rollout(tmp_path: Path, rollout_factory) -> Path:
    home = tmp_path / "codex"
    rollout = rollout_factory(home)
    early = _event(START, 20, rate_limit_reached_type=CANARY, unfamiliar_field=CANARY)
    late = _event(
        "2026-08-25T11:00:00Z",
        60,
        rate_limit_reached_type="workspace_member_usage_limit_reached",
        spend_control_reached=False,
        secondary={
            "used_percent": 13.5,
            "window_minutes": 10080,
            "resets_at": int(datetime.fromisoformat(RESET).timestamp()),
        },
    )
    _append(rollout, early, late)
    return home


def test_codex_allowlist_and_adversarial_windows(quota_rollout: Path) -> None:
    rollout = next((quota_rollout / "sessions").glob("*.jsonl"))
    _append(
        rollout,
        _event(START, -1),
        _event(START, float("nan")),
        _event(START, float("inf")),
        _event(START, True),
        _event(START, 25, window_minutes=None),
        _event(START, 25, window_minutes=0),
        _event(START, 25, window_minutes=-1),
        _event(START, 25, window_minutes=2**63),
        _event(START, 25, window_minutes=299),
        _event(START, 25, limit_id=CANARY),
        _event("2026-08-25T16:00:00Z", 25),
        _event("invalid " + CANARY, 25),
        _event("0001-01-01T00:00:00+01:00", 25),
        _event(
            START,
            25,
            primary={"used_percent": 2, "window_minutes": 300, "resets_at": 2**63},
        ),
        _event(START, 103.5, spend_control_reached=CANARY),
        _event(START, 25, primary=None, secondary={"used_percent": 5}),
    )
    snapshot = CodexAdapter().collect([("dev", quota_rollout)])
    samples = snapshot.rate_limit_samples
    assert [sample["used_percent"] for sample in samples] == [20, 60, 13.5, 100]
    assert samples[0]["rate_limit_reached_type"] is None
    assert samples[1]["rate_limit_reached_type"] == "usage-limit"
    assert samples[1]["spend_control_reached"] is False
    assert samples[2]["window"] == "secondary"
    assert samples[3]["spend_control_reached"] is None
    assert CANARY not in json.dumps(snapshot.to_dict())
    assert len(snapshot.model_calls) == 1


@pytest.mark.parametrize("backend", ["sqlite", "unversioned-sqlite", "postgresql"])
@pytest.mark.parametrize("normalization_version", [None, 3])
def test_quota_migration_and_batch_convergence(
    tmp_path: Path,
    quota_rollout: Path,
    rollout_factory,
    backend: str,
    normalization_version: int | None,
) -> None:
    rollout_factory(quota_rollout, "conversation-2")
    full = CodexAdapter().collect([("dev", quota_rollout)])
    local = create_database_engine(tmp_path / "whole.sqlite")
    path = tmp_path / "upgrade.sqlite"
    sqlite = create_database_engine(path)
    target = postgresql_engine() if backend == "postgresql" else nullcontext(sqlite)
    try:
        with target as upgraded:
            initialize_database(upgraded)
            legacy = deepcopy(full)
            legacy.rate_limit_samples.clear()
            for row in legacy.conversations:
                row["normalization_version"] = 2 if normalization_version else None
            ingest_snapshot(upgraded, legacy)
            downgrade_database(upgraded, "0011")
            assert "rate_limit_samples" not in inspect(upgraded).get_table_names()
            if backend == "unversioned-sqlite":
                with upgraded.begin() as connection:
                    connection.execute(text("DROP TABLE alembic_version"))
            initialize_database(upgraded)
            with upgraded.connect() as connection:
                verify_current_database_schema(connection)
            assert not _rows(upgraded)
            fragments = []
            for batch in CodexAdapter().collect_incrementally([("dev", quota_rollout)]):
                fragment = batch.snapshot
                fragment.partial = True
                for row in fragment.conversations:
                    row["normalization_version"] = normalization_version
                fragments.append(fragment)
                for _ in range(2):
                    ingest_snapshot(
                        upgraded,
                        fragment,
                        idempotency_key=snapshot_idempotency_key(fragment),
                    )
            ingest_snapshot(local, full)
            assert _rows(upgraded) == _rows(local)
            assert len(_rows(upgraded)) == 3
            # Replaying an older normalization does not erase the selected copy.
            assert ingest_snapshot(upgraded, legacy).written == 0
            filters = ReportFilters(providers=("codex",))
            report = aggregate_blocks(
                upgraded, filters, as_of=datetime.fromisoformat(AS_OF)
            )
            assert len(report["blocks"]) == 2
            assert report["blocks"][0]["used_percent"] == 60
            assert report["blocks"][0]["tokens_per_minute"] == 2
            assert report["blocks"][0]["projected_exhaustion_at"] == (
                "2026-08-25T12:00:00.000000+00:00"
            )
            downgrade_database(upgraded, "0011")
            initialize_database(upgraded)
            assert not _rows(upgraded)
            for fragment in fragments:
                ingest_snapshot(
                    upgraded,
                    fragment,
                    idempotency_key=snapshot_idempotency_key(fragment),
                )
            assert _rows(upgraded) == _rows(local)
        if backend != "postgresql":
            exported = extract_snapshots(path)[0]
            normalized = Snapshot.from_dict(full.to_dict())
            assert exported.rate_limit_samples == normalized.rate_limit_samples
            assert CANARY.encode() not in path.read_bytes()
    finally:
        sqlite.dispose()
        local.dispose()


def test_v6_partial_split_keeps_samples_with_their_conversation(
    quota_rollout: Path, rollout_factory
) -> None:
    rollout_factory(quota_rollout, "conversation-2")
    full = CodexAdapter().collect([("dev", quota_rollout)])
    full.partial = True
    payload = full.to_dict()
    limit = encoded_size(payload) - 1
    pieces = split_partial_snapshot(full, limit)
    assert len(pieces) == 2
    assert [len(part.rate_limit_samples) for part in pieces] == [3, 0]
    for part in pieces:
        owners = {row["id"] for row in part.conversations}
        assert all(
            sample["conversation_id"] in owners for sample in part.rate_limit_samples
        )
        assert part.partial
    with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
        Snapshot.from_dict({**payload, "schema_version": 5})


def test_quota_signed_partial_file_round_trip(
    tmp_path: Path, quota_rollout: Path
) -> None:
    snapshot = CodexAdapter().collect([("dev", quota_rollout)])
    snapshot.partial = True
    private, public, _ = _keys(tmp_path)
    output = tmp_path / "quota.snapshot"
    write_snapshot_file([snapshot], output, private)
    restored = read_snapshot_file(output, public)
    assert restored[0].partial
    normalized = Snapshot.from_dict(snapshot.to_dict())
    assert restored[0].rate_limit_samples == normalized.rate_limit_samples
    assert CANARY not in json.dumps(restored[0].to_dict())


def test_quota_api_validation_and_privacy(tmp_path: Path, quota_rollout: Path) -> None:
    snapshot = CodexAdapter().collect([("dev", quota_rollout)])
    engine = create_database_engine(tmp_path / "usage.sqlite")
    endpoint = "/api/v1/snapshots"
    try:
        with TestClient(create_app(engine, "test-token")) as client:
            payload = snapshot.to_dict()
            assert client.post(endpoint, json=payload).status_code == 401
            headers = {"Authorization": "Bearer test-token"}
            for invalid in (
                {"id": CANARY},
                {"sequence": CANARY},
                {"sequence": 0},
                {"sequence": 250_001},
                {"sequence": 2},
                {"limit_name": CANARY},
                {"plan_type": CANARY},
                {"used_percent": 101},
                {"window_minutes": 0},
                {"rate_limit_reached_type": CANARY},
                {"spend_control_reached": CANARY},
                {"timestamp": "2026-08-25T16:00:00Z"},
                {"timestamp": "0001-01-01T00:00:00+01:00"},
                {"conversation_id": "missing"},
            ):
                candidate = deepcopy(payload)
                candidate["rate_limit_samples"][0].update(invalid)
                response = client.post(endpoint, json=candidate, headers=headers)
                assert response.status_code == 422
                assert response.json() == {"detail": "invalid_snapshot"}
            response = client.post(endpoint, json=payload, headers=headers)
            assert response.status_code == 200
            assert CANARY not in response.text
        assert CANARY not in json.dumps(_rows(engine))
        csv_dir = tmp_path / "csv"
        csv_dir.mkdir()
        export_csv(engine, csv_dir)
        assert "rate_limit_samples.csv" not in {file.name for file in csv_dir.iterdir()}
        assert all(CANARY not in file.read_text() for file in csv_dir.glob("*.csv"))
        dataset = build_dashboard_dataset(engine)
        assert "rate_limit_samples" not in json.dumps(dataset)
        assert CANARY not in json.dumps(dataset)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("other_provider", "other_external_id"),
    [("gemini", "conversation-1"), ("codex", "other-conversation")],
)
def test_equal_rank_quota_ingest_cannot_cross_conversation_owners(
    tmp_path: Path, quota_rollout: Path, other_provider: str, other_external_id: str
) -> None:
    snapshot = CodexAdapter().collect([("dev", quota_rollout)])
    existing = deepcopy(snapshot)
    existing.provider = other_provider
    existing.conversations[0]["provider"] = other_provider
    existing.conversations[0]["external_id"] = other_external_id
    existing.rate_limit_samples.clear()
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, existing)
        with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
            ingest_snapshot(engine, snapshot)
        assert not _rows(engine)
        with engine.connect() as connection:
            owners = connection.execute(
                select(Conversation.provider, Conversation.external_id)
            ).all()
        assert owners == [(other_provider, other_external_id)]
    finally:
        engine.dispose()


def test_concurrent_postgresql_first_insert_cannot_replace_another_owner(
    quota_rollout: Path,
) -> None:
    candidate = CodexAdapter().collect([("dev", quota_rollout)])
    winner = deepcopy(candidate)
    winner.provider = "gemini"
    winner.conversations[0]["provider"] = winner.provider
    winner.rate_limit_samples[0]["used_percent"] = 42

    initial_read = Event()
    resume = Event()

    def pause_after_read(_connection, _cursor, statement, *_args) -> None:
        if (
            current_thread().name.startswith("quota-candidate")
            and statement.startswith("SELECT conversations.id ")
            and "WHERE conversations.id =" in statement
        ):
            initial_read.set()
            assert resume.wait(timeout=10)

    with postgresql_engine() as engine:
        initialize_database(engine)
        event.listen(engine, "after_cursor_execute", pause_after_read)
        try:
            with ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="quota-candidate"
            ) as executor:
                paused = executor.submit(ingest_snapshot, engine, candidate)
                try:
                    assert initial_read.wait(timeout=10)
                    assert ingest_snapshot(engine, winner).written == 1
                    measurements = _rows(engine)
                finally:
                    resume.set()
                with pytest.raises(SnapshotValidationError, match="invalid_snapshot"):
                    paused.result(timeout=10)
            assert _rows(engine) == measurements
            with engine.connect() as connection:
                assert (
                    connection.scalar(select(Conversation.provider)) == winner.provider
                )
                assert connection.scalars(select(ModelCall.id)).all() == [
                    winner.model_calls[0]["id"]
                ]
        finally:
            event.remove(engine, "after_cursor_execute", pause_after_read)


def test_newer_expired_sample_supersedes_an_old_reset(
    tmp_path: Path, quota_rollout: Path
) -> None:
    rollout = next((quota_rollout / "sessions").glob("*.jsonl"))
    _append(
        rollout,
        _event(
            "2026-08-25T11:30:00Z",
            60,
            primary={
                "used_percent": 60,
                "window_minutes": 60,
                "resets_at": int(datetime.fromisoformat(AS_OF).timestamp()),
            },
        ),
    )
    snapshot = CodexAdapter().collect([("dev", quota_rollout)])
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, snapshot)
        report = aggregate_blocks(
            engine, ReportFilters(), as_of=datetime.fromisoformat(AS_OF)
        )
        assert [row["window"] for row in report["blocks"]] == ["secondary"]
    finally:
        engine.dispose()


def test_quota_observations_at_the_same_time_follow_numeric_sequence(
    tmp_path: Path, quota_rollout: Path
) -> None:
    rollout = next((quota_rollout / "sessions").glob("*.jsonl"))
    _append(
        rollout,
        *(_event("2026-08-25T11:30:00Z", percent) for percent in range(61, 71)),
    )
    engine = create_database_engine(tmp_path / "usage.sqlite")
    try:
        ingest_snapshot(engine, CodexAdapter().collect([("dev", quota_rollout)]))
        report = aggregate_blocks(
            engine, ReportFilters(), as_of=datetime.fromisoformat(AS_OF)
        )
        assert report["blocks"][0]["used_percent"] == 70
    finally:
        engine.dispose()


def test_blocks_cli_distinguishes_heuristic_from_measurement(
    tmp_path: Path, quota_rollout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex = CodexAdapter().collect([("dev", quota_rollout)])
    conversation = {**codex.conversations[0], "provider": "claude", "id": "claude:demo"}
    call = {
        **codex.model_calls[0],
        "id": "claude:demo:call",
        "conversation_id": conversation["id"],
        "turn_id": None,
    }
    claude = Snapshot(
        provider="claude", conversations=[conversation], model_calls=[call]
    )
    path = tmp_path / "usage.sqlite"
    engine = create_database_engine(path)
    try:
        ingest_snapshot(engine, codex)
        ingest_snapshot(engine, claude)
        with engine.begin() as connection:
            table = ModelCall.__table__
            current = (
                connection.execute(
                    select(table)
                    .join(Conversation, Conversation.id == table.c.conversation_id)
                    .where(Conversation.provider == "claude")
                )
                .mappings()
                .one()
            )
            connection.execute(
                insert(ModelCall),
                {
                    **current,
                    "id": "claude:demo:old-call",
                    "sequence": current["sequence"] + 1,
                    "timestamp": canonical_timestamp("2026-07-10T10:00:00Z"),
                    "dedup_key": None,
                },
            )
        # The old call would exhaust this one-row scan before the active call.
        monkeypatch.setattr(
            "cli_consumption.dashboard.MAX_DASHBOARD_QUOTA_SCAN_ROWS", 1
        )
        dataset = build_dashboard_dataset(
            engine,
            window=ExportWindow(until=datetime.fromisoformat(AS_OF)),
            filters=ReportFilters(providers=("claude",), machines=("dev",)),
        )
        [block] = dataset["meta"]["quotaSnapshot"]["rows"]
        assert block["kind"] == "heuristic"
        assert block["windowMinutes"] == 300
        assert block["usedPercent"] is block["projectedExhaustionAt"] is None
        assert block["tokensPerMinute"] == 1
        monkeypatch.setattr(
            "cli_consumption.dashboard.MAX_DASHBOARD_QUOTA_SCAN_ROWS", 0
        )
        limited = build_dashboard_dataset(
            engine,
            window=ExportWindow(until=datetime.fromisoformat(AS_OF)),
            filters=ReportFilters(providers=("claude",)),
        )
        assert limited["meta"]["quotaSnapshot"]["scanLimited"] is True
        assert limited["meta"]["quotaSnapshot"]["rows"] == []
    finally:
        engine.dispose()

    runner = CliRunner()
    command = ["report", "blocks", "--database", str(path), "--until", AS_OF]
    result = runner.invoke(app, [*command, "--json"])
    assert result.exit_code == 0, result.output
    blocks = json.loads(result.output)["blocks"]
    assert [row["kind"] for row in blocks] == ["observed", "observed", "heuristic"]
    assert blocks[-1]["provider"] == "claude"
    assert blocks[-1]["tokens_per_minute"] == 1
    assert "used_percent" not in blocks[-1]
    assert "projected_exhaustion_at" not in blocks[-1]
    result = runner.invoke(app, [*command, "--timezone", "Europe/Paris"])
    assert result.exit_code == 0
    assert "observed primary quota" in result.output
    assert "heuristic 5-hour activity block" in result.output
    assert "+02:00" in result.output
    assert CANARY not in result.output


def test_dashboard_quota_snapshot_contract_and_privacy(
    tmp_path: Path, quota_rollout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollout = next((quota_rollout / "sessions").glob("*.jsonl"))
    saturated_at = "2026-08-25T12:00:00.123456"
    _append(rollout, _event(AS_OF, 99), _event(saturated_at + "Z", 100))
    snapshot = CodexAdapter().collect([("dev", quota_rollout)])
    window = ExportWindow(until=datetime.fromisoformat(AS_OF))
    engine = create_database_engine(tmp_path / "dashboard.sqlite")
    try:
        ingest_snapshot(engine, snapshot)
        credential = "synthetic-reporting-value"
        application = create_app(engine, read_token=credential)
        query = {
            "version": 1,
            "window": window.metadata(),
            "filters": {},
            "profile": "detailed",
        }
        endpoint = "/api/v1/reporting/dashboard"
        headers = {"Authorization": f"Bearer {credential}"}
        with TestClient(application) as client:
            assert client.post(endpoint, json=query).status_code == 401
            export_endpoint = "/api/v1/reporting/export"
            unauthorized_export = client.post(export_endpoint, json=query)
            assert unauthorized_export.status_code == 401
            assert unauthorized_export.json() == {"detail": "authentication_required"}
            forbidden_export = client.post(export_endpoint, json=query, headers=headers)
            assert forbidden_export.status_code == 403
            assert forbidden_export.json() == {"detail": "authorization_denied"}
            response = client.post(endpoint, json=query, headers=headers)
            assert response.status_code == 200
            assert CANARY not in response.text
            meta = response.json()["meta"]
            private = client.post(
                endpoint, json={**query, "profile": "share-safe"}, headers=headers
            )
            assert private.status_code == 200
            assert "quotaSnapshot" not in private.json()["meta"]
            assert RESET.removesuffix("Z") not in private.text
            assert CANARY not in private.text
            late_query = {
                **query,
                "window": {
                    "since": "2026-08-25T13:00:00Z",
                    "until": "2026-08-25T14:00:00Z",
                },
            }
            late_response = client.post(endpoint, json=late_query, headers=headers)
            assert late_response.status_code == 200
            late = late_response.json()
            assert late["conversations"] == []
            assert late["filters"]["providers"] == ["codex"]
            assert late["filters"]["machines"] == ["dev"]
            reached = late["meta"]["quotaSnapshot"]["rows"][0]
            assert reached["usedPercent"] == 100
            assert reached["projectedExhaustionAt"] is None
            assert saturated_at not in late_response.text

        assert meta["quotaSnapshot"] == {
            "asOf": "2026-08-25T11:59:59.999999+00:00",
            "truncated": False,
            "rows": [
                {
                    "provider": "codex",
                    "machine": "dev",
                    "kind": "observed",
                    "window": "primary",
                    "windowMinutes": 300,
                    "startedAt": "2026-08-25T10:00:00.000000+00:00",
                    "endsAt": "2026-08-25T15:00:00.000000+00:00",
                    "usedPercent": 60,
                    "tokensPerMinute": 1.0,
                    "projectedExhaustionAt": "2026-08-25T12:00:00.000000+00:00",
                },
                {
                    "provider": "codex",
                    "machine": "dev",
                    "kind": "observed",
                    "window": "secondary",
                    "windowMinutes": 10080,
                    "startedAt": "2026-08-18T15:00:00.000000+00:00",
                    "endsAt": "2026-08-25T15:00:00.000000+00:00",
                    "usedPercent": 13.5,
                    "tokensPerMinute": 0.01,
                    "projectedExhaustionAt": None,
                },
            ],
        }
        for filters in (
            ReportFilters(machines=("another-machine",)),
            ReportFilters(models=("model-a",)),
            ReportFilters(projects=("project-a",)),
        ):
            payload = build_dashboard_dataset(engine, window=window, filters=filters)
            assert "quotaSnapshot" not in payload["meta"]

        with TestClient(create_app(engine)) as anonymous:
            response = anonymous.post(endpoint, json=query)
            assert response.status_code == 200
            assert "quotaSnapshot" not in response.json()["meta"]
            exported = anonymous.post("/api/v1/reporting/export", json=query)
            assert exported.status_code == 200
            embedded = exported.text.split(
                "globalThis.__CLI_CONSUMPTION_DATASET__=", 1
            )[1]
            assert "quotaSnapshot" not in json.loads(embedded.split(";", 1)[0])["meta"]

        output = tmp_path / "dashboard.html"
        marker = "globalThis.__CLI_CONSUMPTION_DATASET__="
        for share_safe in (False, True):
            generate_dashboard(engine, output, window=window, share_safe=share_safe)
            html = output.read_text(encoding="utf-8")
            embedded = json.loads(html.split(marker, 1)[1].split(";", 1)[0])
            assert CANARY not in html
            if share_safe:
                assert "quotaSnapshot" not in embedded["meta"]
                assert RESET.removesuffix("Z") not in html
            else:
                assert embedded["meta"]["quotaSnapshot"] == meta["quotaSnapshot"]

        # A measurement scan cut short reports the same explicit limit state.
        monkeypatch.setattr(
            "cli_consumption.dashboard.MAX_DASHBOARD_QUOTA_SCAN_ROWS", 1
        )
        with TestClient(application) as client:
            limited = client.post(endpoint, json=query, headers=headers)
            assert limited.status_code == 200
            assert limited.json()["meta"]["quotaSnapshot"] == {
                "asOf": "2026-08-25T11:59:59.999999+00:00",
                "truncated": False,
                "rows": [],
                "scanLimited": True,
            }
    finally:
        engine.dispose()


def test_statusline_quota_rows_stay_out_of_detailed_dashboards(tmp_path: Path) -> None:
    engine = create_database_engine(tmp_path / "statusline.sqlite")
    try:
        initialize_database(engine)
        now = datetime.now(UTC)
        reset = canonical_timestamp(now + timedelta(hours=1))
        with engine.begin() as connection:
            connection.execute(
                insert(StatuslineQuotaObservation),
                [
                    {
                        "minute": canonical_timestamp(
                            now.replace(second=0, microsecond=0)
                        ),
                        "window": slot,
                        "observed_at": canonical_timestamp(now),
                        "used_percent": percent,
                        "resets_at": reset,
                    }
                    for slot, percent in (("5h", 42.875), ("7d", 62.125))
                ],
            )
        blocks = aggregate_blocks(engine, ReportFilters())["blocks"]
        assert {row["window"]: row["used_percent"] for row in blocks} == {
            "5h": 42.875,
            "7d": 62.125,
        }

        value = "synthetic-export-value"
        request = {
            "version": 1,
            "window": ExportWindow().metadata(),
            "filters": {},
            "profile": "detailed",
        }
        with TestClient(create_app(engine, export_token=value)) as client:
            headers = {"Authorization": f"Bearer {value}"}
            live = client.post(
                "/api/v1/reporting/dashboard", json=request, headers=headers
            )
            exported = client.post(
                "/api/v1/reporting/export", json=request, headers=headers
            )
            assert live.status_code == exported.status_code == 200
            assert "quotaSnapshot" not in live.json()["meta"]
            assert reset not in live.text
        output = tmp_path / "statusline.html"
        generate_dashboard(engine, output)
        for html in (output.read_text(encoding="utf-8"), exported.text):
            marker = "globalThis.__CLI_CONSUMPTION_DATASET__="
            embedded = json.loads(html.split(marker, 1)[1].split(";", 1)[0])
            assert "quotaSnapshot" not in embedded["meta"]
            assert reset not in html
    finally:
        engine.dispose()


@pytest.mark.parametrize("used_percent", [60, 75], ids=["reset", "observation"])
def test_dashboard_projection_rounded_to_an_endpoint_is_unavailable(
    tmp_path: Path, quota_rollout: Path, used_percent: int
) -> None:
    rollout = next((quota_rollout / "sessions").glob("*.jsonl"))
    _append(
        rollout,
        _event("2026-08-25T14:59:59.999998Z", 0, window_minutes=60),
        _event("2026-08-25T14:59:59.999999Z", used_percent, window_minutes=60),
    )
    engine = create_database_engine(tmp_path / "rounding.sqlite")
    try:
        ingest_snapshot(engine, CodexAdapter().collect([("dev", quota_rollout)]))
        window = ExportWindow(until=datetime.fromisoformat(RESET))
        dataset = build_dashboard_dataset(engine, window=window)
        row = dataset["meta"]["quotaSnapshot"]["rows"][0]
        assert row["windowMinutes"] == 60
        assert row["usedPercent"] == used_percent
        assert row["projectedExhaustionAt"] is None
    finally:
        engine.dispose()

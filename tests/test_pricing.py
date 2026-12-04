"""Versioned pricing, per-call estimates, override validation, and freshness."""

from __future__ import annotations

import json
import os
import socket
from datetime import date, timedelta
from decimal import Decimal
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from cli_consumption import pricing as pricing_module
from cli_consumption.pricing import (
    COST_NOTICE,
    MAX_OVERRIDE_BYTES,
    PRICING_OVERRIDE_SCHEMA,
    CallTokens,
    PricingError,
    bundled_pricing,
    load_pricing,
    pricing_problems,
)

CANARY = "pricing-canary-5d1e"


def call(
    uncached: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    visible: int = 0,
    reasoning: int = 0,
    *,
    one_hour: int | None = None,
    unattributed: int = 0,
) -> CallTokens:
    return CallTokens(
        input=uncached + cache_read + cache_write,
        cache_read=cache_read,
        cache_write=cache_write,
        uncached_input=uncached,
        output=visible + reasoning,
        reasoning=reasoning,
        visible_output=visible,
        unattributed=unattributed,
        cache_write_1h=one_hour,
    )


def override(models: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {
        "schema": PRICING_OVERRIDE_SCHEMA,
        "schema_version": 1,
        "version": "local-1",
        "currency": "USD",
        "models": models,
        **fields,
    }


def write(path: Path, document: object) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


# Bundled table and provenance ----------------------------------------------------


def test_bundled_table_carries_date_provenance_and_license() -> None:
    raw = json.loads(
        resources.files("cli_consumption").joinpath("pricing.json").read_text("utf-8")
    )
    table = bundled_pricing()

    assert table.currency == raw["currency"] == "USD"
    assert table.version == raw["version"]
    assert table.effective_date.isoformat() == raw["effective_date"]
    assert table.override_version is None
    assert raw["license"] == {"data": "MIT", "notice": "PRICING_DATA_LICENSE.txt"}
    notice = (
        resources.files("cli_consumption")
        .joinpath("PRICING_DATA_LICENSE.txt")
        .read_text("utf-8")
    )
    assert "MIT License" in notice
    assert "Copyright (c) 2023 Berri AI" in notice
    assert len(raw["upstream"]["commit"]) == 40
    assert len(raw["upstream"]["sha256"]) == 64
    assert set(raw["sources"]) == {"anthropic", "google", "openai"}
    for source in raw["sources"].values():
        assert source["pricing_url"].startswith("https://")
        assert date.fromisoformat(source["verified_on"]) <= date.today()
    assert {entry["source"] for entry in raw["models"].values()} <= set(raw["sources"])
    assert table.metadata() == {
        "currency": "USD",
        "version": raw["version"],
        "effective_date": raw["effective_date"],
        "override_version": None,
        "basis": "public API list prices, standard tier",
        "notice": COST_NOTICE,
    }
    assert "an estimate, not an invoice" in COST_NOTICE


def test_bundled_table_matches_the_update_selection() -> None:
    selection = json.loads(
        (Path(__file__).parents[1] / "tools" / "pricing_selection.json").read_text(
            "utf-8"
        )
    )
    raw = json.loads(
        resources.files("cli_consumption").joinpath("pricing.json").read_text("utf-8")
    )

    assert raw["version"] == selection["version"]
    assert raw["upstream"] == selection["upstream"]
    assert raw["sources"] == selection["sources"]
    assert set(raw["models"]) == {item["id"] for item in selection["models"]}
    for item in selection["models"]:
        rates = raw["models"][item["id"]]["rates"]
        assert {name: Decimal(str(value)) for name, value in rates.items()} == {
            name: Decimal(str(value)) for name, value in item["expect"].items()
        }


def test_pricing_never_opens_a_network_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("pricing must not use the network")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    bundled_pricing.cache_clear()
    try:
        table = load_pricing(write(tmp_path / "p.json", override({})))
        assert table.call_cost("claude-opus-4-5", call(1_000)) is not None
    finally:
        bundled_pricing.cache_clear()


# Known calculations --------------------------------------------------------------


def test_claude_call_prices_each_counter_and_both_cache_write_durations() -> None:
    table = bundled_pricing()
    tokens = call(1_000, 2_000, 3_000, 400, 100, one_hour=1_000)

    # Opus 4.5: input 5, cache read 0.5, 5m write 6.25, 1h write 10, output 25.
    expected = (
        1_000 * Decimal(5)
        + 2_000 * Decimal("0.5")
        + 2_000 * Decimal("6.25")
        + 1_000 * Decimal(10)
        + 400 * Decimal(25)
        + 100 * Decimal(25)
    ) / 1_000_000
    assert table.call_cost("claude-opus-4-5", tokens) == expected == Decimal("0.041")


def test_cache_writes_without_a_duration_split_use_the_default_lifetime() -> None:
    table = bundled_pricing()

    unsplit = table.call_cost("claude-opus-4-5", call(cache_write=1_000_000))
    five_minutes = table.call_cost(
        "claude-opus-4-5", call(cache_write=1_000_000, one_hour=0)
    )
    one_hour = table.call_cost(
        "claude-opus-4-5", call(cache_write=1_000_000, one_hour=1_000_000)
    )

    assert unsplit == five_minutes == Decimal("6.25")
    assert one_hour == Decimal(10)


def test_reasoning_tokens_are_priced_as_output() -> None:
    table = bundled_pricing()

    # gpt-6.2-sol: input 2, cached input 0.1, output 10.
    cost = table.call_cost("gpt-6.2-sol", call(10_000, 90_000, 0, 1_000, 4_000))

    assert cost == Decimal("0.079")
    assert table.call_cost("gpt-6.2-sol", call(reasoning=1_000)) == table.call_cost(
        "gpt-6.2-sol", call(visible=1_000)
    )


@pytest.mark.parametrize(
    ("model", "threshold", "short", "long"),
    [
        # Long input at gpt-6.2-sol: 4 per million instead of 2.
        ("gpt-6.2-sol", 272_000, Decimal(2), Decimal(4)),
        ("gemini-3.1-pro-preview", 200_000, Decimal(2), Decimal(4)),
        ("claude-haiku-5-5", 100_000, Decimal("0.1"), Decimal("0.5")),
    ],
)
def test_long_context_tier_applies_above_the_threshold(
    model: str, threshold: int, short: Decimal, long: Decimal
) -> None:
    table = bundled_pricing()

    at_threshold = table.call_cost(model, call(threshold))
    above = table.call_cost(model, call(threshold + 1))

    assert at_threshold == threshold * short / 1_000_000
    assert above == (threshold + 1) * long / 1_000_000


def test_cache_reads_count_toward_the_long_context_threshold() -> None:
    table = bundled_pricing()

    # Haiku 5.5 above 100,000 prompt tokens: input 0.5, cache read 0.05.
    cost = table.call_cost("claude-haiku-5-5", call(1_000, 100_000))

    assert cost == (1_000 * Decimal("0.5") + 100_000 * Decimal("0.05")) / 1_000_000


def test_unverified_long_context_calls_are_left_unpriced() -> None:
    table = bundled_pricing()

    assert table.call_cost("claude-sonnet-4-5", call(200_000)) == Decimal("0.6")
    assert table.call_cost("claude-sonnet-4-5", call(200_001)) is None


@pytest.mark.parametrize(
    "name",
    [
        "claude-opus-4-5-20251101",
        "CLAUDE-OPUS-4-5",
        " claude-opus-4-5 ",
        "anthropic/claude-opus-4-5",
        "openrouter/anthropic/claude-opus-4-5-20251101",
    ],
)
def test_aliases_and_routing_prefixes_resolve(name: str) -> None:
    table = bundled_pricing()

    resolved = table.resolve(name)

    assert resolved is not None
    assert resolved.id == "claude-opus-4-5"


@pytest.mark.parametrize(
    "name",
    ["unknown", "", "claude-opus", "claude-opus-4-5-extra", "anthropic/", None, 42],
)
def test_unknown_models_are_unpriced(name: object) -> None:
    table = bundled_pricing()

    assert table.resolve(name) is None
    assert table.call_cost(name, call(1_000, visible=1_000)) is None


@pytest.mark.parametrize(
    ("model", "tokens"),
    [
        # Tokens outside the input/output split have no price.
        ("claude-opus-4-5", call(1_000, unattributed=1)),
        # OpenAI publishes no one-hour cache-write price.
        ("gpt-6.2-sol", call(cache_write=100, one_hour=100)),
        # Gemini publishes no cache-write price at all.
        ("gemini-4-carbon", call(cache_write=100)),
        # Pro models publish no cached-input price.
        ("gpt-5-pro", call(cache_read=100)),
        # Inconsistent compositions never produce a number.
        ("claude-opus-4-5", call(cache_write=10, one_hour=11)),
        (
            "claude-opus-4-5",
            CallTokens(5, 0, 0, 4, 0, 0, 0, 0),
        ),
        (
            "claude-opus-4-5",
            CallTokens(0, 0, 0, 0, 5, 1, 1, 0),
        ),
        (
            "claude-opus-4-5",
            CallTokens(-1, 0, 0, -1, 0, 0, 0, 0),
        ),
    ],
)
def test_counters_without_a_list_price_void_the_call(
    model: str, tokens: CallTokens
) -> None:
    assert bundled_pricing().call_cost(model, tokens) is None


def test_call_without_counted_tokens_is_unpriced() -> None:
    # Adapters store absent usage as zero counters: never show it as a zero cost.
    assert bundled_pricing().call_cost("gpt-5", call()) is None
    assert bundled_pricing().call_cost("gpt-5", call(1)) == Decimal("0.00000125")


# Overrides -------------------------------------------------------------------------


def test_override_adds_and_replaces_models(tmp_path: Path) -> None:
    path = write(
        tmp_path / "prices.json",
        override(
            {
                "local-model": {
                    "aliases": ["local-model-v2"],
                    "rates": {"input": 1, "output": 2.5},
                },
                "claude-opus-4-5": {"rates": {"input": 1, "output": 1}},
            },
            version="team-2026.12",
        ),
    )

    table = load_pricing(path)

    assert table.override_version == "team-2026.12"
    assert table.metadata()["override_version"] == "team-2026.12"
    assert table.version == bundled_pricing().version
    assert table.call_cost("local-model-v2", call(1_000_000, visible=1_000_000)) == (
        Decimal("3.5")
    )
    assert table.call_cost("claude-opus-4-5", call(1_000_000)) == Decimal(1)
    # The replaced model's bundled aliases no longer point at its old prices.
    assert table.resolve("claude-opus-4-5-20251101") is None
    # A replacement without cache prices leaves cache reads unpriced.
    assert table.call_cost("claude-opus-4-5", call(cache_read=1)) is None
    # Bundled prices are not modified by an override.
    assert bundled_pricing().call_cost("claude-opus-4-5", call(1_000_000)) == 5


def test_override_alias_takes_precedence_over_a_bundled_alias(tmp_path: Path) -> None:
    path = write(
        tmp_path / "prices.json",
        override(
            {
                "my-opus": {
                    "aliases": ["claude-opus-4-5-20251101"],
                    "rates": {"input": 7, "output": 7},
                }
            }
        ),
    )

    table = load_pricing(path)

    assert table.call_cost("claude-opus-4-5-20251101", call(1_000_000)) == 7
    assert table.call_cost("claude-opus-4-5", call(1_000_000)) == 5


@pytest.mark.parametrize("alias", ["gpt-5", "claude-opus-4-5"])
def test_override_alias_cannot_shadow_a_canonical_model(
    tmp_path: Path, alias: str
) -> None:
    path = write(
        tmp_path / "prices.json",
        override(
            {"my-model": {"aliases": [alias], "rates": {"input": 1, "output": 1}}}
        ),
    )

    with pytest.raises(PricingError) as error:
        load_pricing(path)

    assert error.value.code == "pricing_file_invalid"


def test_long_context_override_without_rates_leaves_long_calls_unpriced(
    tmp_path: Path,
) -> None:
    path = write(
        tmp_path / "prices.json",
        override(
            {
                "local-model": {
                    "rates": {"input": 1, "output": 1},
                    "long_context": {"above_input_tokens": 10, "rates": None},
                }
            }
        ),
    )

    table = load_pricing(path)

    assert table.call_cost("local-model", call(10)) == Decimal("0.00001")
    assert table.call_cost("local-model", call(11)) is None


def _model(**changes: Any) -> dict[str, Any]:
    return {"rates": {"input": 1, "output": 2}, **changes}


MALFORMED: list[tuple[str, object]] = [
    ("top-level array", []),
    ("wrong schema", override({}, schema="cli-consumption/pricing")),
    ("bool schema version", override({}, schema_version=True)),
    ("future schema version", override({}, schema_version=2)),
    ("missing version", {k: v for k, v in override({}).items() if k != "version"}),
    ("extra top-level key", override({}, extra=CANARY)),
    ("version with spaces", override({}, version=f"v 1 {CANARY}")),
    ("version too long", override({}, version="v" * 65)),
    ("currency lowercase", override({}, currency="usd")),
    ("models not an object", {**override({}), "models": []}),
    ("uppercase model id", override({"Model": _model()})),
    ("model id with slash", override({"vendor/model": _model()})),
    ("model id with control", override({"model\u0007": _model()})),
    ("model id too long", override({"m" * 129: _model()})),
    ("missing output rate", override({"m": {"rates": {"input": 1}}})),
    ("unknown rate", override({"m": {"rates": {"input": 1, "output": 1, "x": 1}}})),
    ("extra model key", override({"m": _model(note=CANARY)})),
    ("source in override", override({"m": _model(source="openai")})),
    ("negative rate", override({"m": {"rates": {"input": -1, "output": 1}}})),
    ("excessive rate", override({"m": {"rates": {"input": 100_001, "output": 1}}})),
    ("string rate", override({"m": {"rates": {"input": "1", "output": 1}}})),
    ("bool rate", override({"m": {"rates": {"input": True, "output": 1}}})),
    ("null rate", override({"m": {"rates": {"input": None, "output": 1}}})),
    ("aliases not a list", override({"m": _model(aliases="m2")})),
    ("alias equals id", override({"m": _model(aliases=["m"])})),
    ("duplicate alias", override({"m": _model(aliases=["a", "a"])})),
    ("too many aliases", override({"m": _model(aliases=[f"a{i}" for i in range(65)])})),
    (
        "alias shared by two models",
        override({"m": _model(aliases=["a"]), "n": _model(aliases=["a"])}),
    ),
    ("alias equals another id", override({"m": _model(aliases=["n"]), "n": _model()})),
    (
        "tier threshold zero",
        override({"m": _model(long_context={"above_input_tokens": 0, "rates": None})}),
    ),
    (
        "tier threshold float",
        override(
            {"m": _model(long_context={"above_input_tokens": 1.5, "rates": None})}
        ),
    ),
    (
        "tier threshold bool",
        override(
            {"m": _model(long_context={"above_input_tokens": True, "rates": None})}
        ),
    ),
    (
        "tier prices other counters",
        override(
            {
                "m": _model(
                    long_context={
                        "above_input_tokens": 10,
                        "rates": {"input": 1, "output": 1, "cache_read": 1},
                    }
                )
            }
        ),
    ),
    (
        "tier missing rates key",
        override({"m": _model(long_context={"above_input_tokens": 10})}),
    ),
    (
        "too many models",
        override({f"m{i}": _model() for i in range(1_025)}),
    ),
]


@pytest.mark.parametrize(
    ("case", "document"), MALFORMED, ids=[case for case, _ in MALFORMED]
)
def test_malformed_overrides_fail_with_a_fixed_code(
    tmp_path: Path, case: str, document: object
) -> None:
    path = write(tmp_path / f"{CANARY}.json", document)

    with pytest.raises(PricingError) as error:
        load_pricing(path)

    assert error.value.code == "pricing_file_invalid", case
    assert str(error.value) == "pricing_file_invalid"
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"\xff\xfe{}",
        b"\xef\xbb\xbf{}",
        b'{"schema": "a", "schema": "b"}',
        b'{"models": {"m": {"rates": {"input": NaN, "output": 1}}}}',
        b'{"models": {"m": {"rates": {"input": Infinity, "output": 1}}}}',
        b'{"models": {"m": {"rates": {"input": 1e999999, "output": 1}}}}',
        b'{"models": {"m": {"rates": {"input": ' + b"9" * 4_000 + b', "output": 1}}}}',
        b"[" * 100_000 + b"]" * 100_000,
        CANARY.encode(),
    ],
    ids=[
        "empty",
        "truncated",
        "utf16",
        "bom",
        "duplicate key",
        "nan",
        "infinity",
        "huge exponent",
        "huge integer",
        "deep nesting",
        "not json",
    ],
)
def test_adversarial_override_bytes_fail_closed(tmp_path: Path, raw: bytes) -> None:
    path = tmp_path / "prices.json"
    path.write_bytes(raw)

    with pytest.raises(PricingError) as error:
        load_pricing(path)

    assert error.value.code == "pricing_file_invalid"
    assert CANARY not in str(error.value)


def test_override_with_another_currency_is_refused(tmp_path: Path) -> None:
    path = write(tmp_path / "prices.json", override({}, currency="EUR"))

    with pytest.raises(PricingError) as error:
        load_pricing(path)

    assert error.value.code == "pricing_currency_mismatch"


def test_oversized_override_is_refused_before_parsing(tmp_path: Path) -> None:
    path = tmp_path / "prices.json"
    with path.open("wb") as handle:
        handle.truncate(MAX_OVERRIDE_BYTES + 1)

    with pytest.raises(PricingError) as error:
        load_pricing(path)

    assert error.value.code == "pricing_file_too_large"


def test_override_at_the_size_limit_is_parsed(tmp_path: Path) -> None:
    document = json.dumps(override({})).encode()
    path = tmp_path / "prices.json"
    path.write_bytes(document + b" " * (MAX_OVERRIDE_BYTES - len(document)))

    assert load_pricing(path).override_version == "local-1"


def test_growing_override_is_bounded_by_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "prices.json"
    path.write_bytes(b" " * (MAX_OVERRIDE_BYTES + 10))
    real_fstat = os.fstat

    def shrunken(descriptor: int) -> os.stat_result:
        metadata = real_fstat(descriptor)
        values = list(metadata)
        values[6] = 10  # st_size: the file appears small when checked
        return os.stat_result(values)

    monkeypatch.setattr(pricing_module.os, "fstat", shrunken)

    with pytest.raises(PricingError) as error:
        load_pricing(path)

    assert error.value.code == "pricing_file_too_large"


@pytest.mark.parametrize("kind", ["missing", "directory", "fifo", "device"])
def test_unreadable_overrides_use_a_fixed_code(tmp_path: Path, kind: str) -> None:
    path = tmp_path / f"{CANARY}-{kind}"
    if kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs are unavailable")
        os.mkfifo(path)
    elif kind == "device":
        path = Path(os.devnull)

    with pytest.raises(PricingError) as error:
        load_pricing(path)

    assert error.value.code == "pricing_file_unreadable"
    assert CANARY not in str(error.value)


def test_symlinked_override_is_followed(tmp_path: Path) -> None:
    target = write(tmp_path / "real.json", override({}))
    link = tmp_path / "link.json"
    link.symlink_to(target)

    assert load_pricing(link).override_version == "local-1"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda raw: raw.update(schema="cli-consumption/pricing-override"),
        lambda raw: raw.update(unit="per-token"),
        lambda raw: raw["license"].update(data="GPL"),
        lambda raw: raw["upstream"].update(commit="main"),
        lambda raw: raw["upstream"].update(sha256="0" * 63),
        lambda raw: raw["sources"]["openai"].update(pricing_url="http://insecure"),
        lambda raw: raw["sources"]["openai"].update(verified_on="yesterday"),
        lambda raw: raw.update(models={}),
        lambda raw: raw["models"]["gpt-5"].update(source="unknown-vendor"),
        lambda raw: raw["models"]["gpt-5"].pop("source"),
        lambda raw: raw.update(effective_date="2026-13-01"),
    ],
)
def test_bundled_schema_is_strict(mutation: Any) -> None:
    raw = json.loads(
        resources.files("cli_consumption").joinpath("pricing.json").read_text("utf-8")
    )
    mutation(raw)

    with pytest.raises(PricingError) as error:
        pricing_module.parse_pricing(json.dumps(raw).encode(), bundled=True)

    assert error.value.code == "pricing_file_invalid"


# Freshness -------------------------------------------------------------------------


def test_fresh_pricing_has_no_problems() -> None:
    effective = bundled_pricing().effective_date

    assert pricing_problems(as_of=effective) == ()
    assert pricing_problems(as_of=effective + timedelta(days=90)) == ()


def test_stale_and_future_pricing_are_reported() -> None:
    effective = bundled_pricing().effective_date

    stale = pricing_problems(as_of=effective + timedelta(days=91))
    future = pricing_problems(as_of=effective - timedelta(days=1))

    assert len(stale) == 1
    assert "91 days old (maximum 90)" in stale[0].reason
    assert [problem.reason for problem in future] == ["effective date is in the future"]
    with pytest.raises(ValueError, match="non-negative"):
        pricing_problems(as_of=effective, max_age_days=-1)


def test_invalid_bundled_pricing_is_a_freshness_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> None:
        raise PricingError("pricing_file_invalid")

    monkeypatch.setattr(pricing_module, "bundled_pricing", broken)

    assert [problem.reason for problem in pricing_problems(as_of=date.today())] == [
        "bundled pricing file is invalid"
    ]


def test_freshness_command_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    effective = bundled_pricing().effective_date

    assert pricing_module.main(["--as-of", effective.isoformat()]) == 0
    assert "is current as of" in capsys.readouterr().out
    late = (effective + timedelta(days=200)).isoformat()
    assert pricing_module.main(["--as-of", late]) == 1
    assert "Pricing freshness check failed" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        pricing_module.main(["--max-age-days", "-1"])

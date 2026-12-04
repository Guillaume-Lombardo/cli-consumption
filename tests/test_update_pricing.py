"""The development script that regenerates the bundled price table."""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from cli_consumption.pricing import parse_pricing

ROOT = Path(__file__).parents[1]


def _load_update_module() -> ModuleType:
    path = ROOT / "tools" / "update_pricing.py"
    specification = importlib.util.spec_from_file_location("update_pricing", path)
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


update_pricing = _load_update_module()


def _upstream() -> bytes:
    return json.dumps(
        {
            "sample_spec": {"input_cost_per_token": 0},
            "claude-x": {
                "input_cost_per_token": 3e-06,
                "output_cost_per_token": 1.5e-05,
                "cache_read_input_token_cost": 3e-07,
                "cache_creation_input_token_cost": 3.75e-06,
                "cache_creation_input_token_cost_above_1hr": 6e-06,
                "input_cost_per_token_batches": 1.5e-06,
            },
            "claude-x-20260101": {
                "input_cost_per_token": 3e-06,
                "output_cost_per_token": 1.5e-05,
                "cache_read_input_token_cost": 3e-07,
                "cache_creation_input_token_cost": 3.75e-06,
                "cache_creation_input_token_cost_above_1hr": 6e-06,
            },
            "gemini/gemini-x": {
                "input_cost_per_token": 2e-06,
                "output_cost_per_token": 1.2e-05,
                "output_cost_per_reasoning_token": 1.2e-05,
                "cache_read_input_token_cost": 2e-07,
                "input_cost_per_token_above_200k_tokens": 4e-06,
                "output_cost_per_token_above_200k_tokens": 1.8e-05,
                "cache_read_input_token_cost_above_200k_tokens": 4e-07,
            },
        }
    ).encode()


def _selection(upstream: bytes, **changes: Any) -> dict[str, Any]:
    selection: dict[str, Any] = {
        "version": "2026.12.04",
        "effective_date": "2026-12-04",
        "currency": "USD",
        "upstream": {
            "name": "LiteLLM model price map",
            "repository": "https://github.com/BerriAI/litellm",
            "path": "model_prices_and_context_window.json",
            "commit": "a" * 40,
            "sha256": hashlib.sha256(upstream).hexdigest(),
            "retrieved_on": "2026-12-04",
        },
        "sources": {
            "anthropic": {
                "name": "Anthropic",
                "pricing_url": "https://example.invalid/anthropic",
                "verified_on": "2026-12-04",
            },
            "google": {
                "name": "Google",
                "pricing_url": "https://example.invalid/google",
                "verified_on": "2026-12-04",
            },
        },
        "models": [
            {
                "id": "claude-x",
                "source": "anthropic",
                "upstream": "claude-x",
                "aliases": ["claude-x-20260101"],
                "expect": {
                    "input": 3,
                    "cache_read": 0.3,
                    "cache_write": 3.75,
                    "cache_write_1h": 6,
                    "output": 15,
                },
                "long_context": {"above_input_tokens": 200000, "rates": None},
            },
            {
                "id": "gemini-x",
                "source": "google",
                "upstream": "gemini/gemini-x",
                "aliases": [],
                "expect": {"input": 2, "cache_read": 0.2, "output": 12},
                "long_context": {
                    "above_input_tokens": 200000,
                    "upstream_suffix": "_above_200k_tokens",
                    "expect": {"input": 4, "cache_read": 0.4, "output": 18},
                },
            },
        ],
    }
    selection.update(changes)
    return selection


def test_build_produces_a_valid_deterministic_bundled_table() -> None:
    upstream = _upstream()

    rendered = update_pricing.render(
        update_pricing.build_table(_selection(upstream), upstream)
    )
    table = parse_pricing(rendered.encode(), bundled=True)

    assert rendered == update_pricing.render(
        update_pricing.build_table(_selection(upstream), upstream)
    )
    assert rendered.endswith("}\n")
    document = json.loads(rendered)
    assert document["models"]["claude-x"]["rates"] == {
        "input": 3,
        "cache_read": 0.3,
        "cache_write": 3.75,
        "cache_write_1h": 6,
        "output": 15,
    }
    # Reasoning priced as output is left implicit.
    assert "reasoning" not in document["models"]["gemini-x"]["rates"]
    assert document["models"]["gemini-x"]["long_context"]["rates"]["output"] == 18
    assert document["models"]["claude-x"]["long_context"]["rates"] is None
    assert table.resolve("claude-x-20260101") is not None


def test_digest_mismatch_is_refused() -> None:
    upstream = _upstream()

    with pytest.raises(update_pricing.PricingUpdateError, match="digest"):
        update_pricing.build_table(_selection(upstream), upstream + b" ")


def test_disagreement_with_the_official_transcription_is_refused() -> None:
    upstream = _upstream()
    selection = _selection(upstream)
    selection["models"][0]["expect"]["output"] = 16

    with pytest.raises(update_pricing.PricingUpdateError, match="official"):
        update_pricing.build_table(selection, upstream)


def test_unexpected_upstream_rate_is_refused() -> None:
    upstream = _upstream()
    selection = _selection(upstream)
    del selection["models"][0]["expect"]["cache_write_1h"]

    with pytest.raises(update_pricing.PricingUpdateError, match="official"):
        update_pricing.build_table(selection, upstream)


def test_alias_with_other_prices_is_refused() -> None:
    document = json.loads(_upstream())
    document["claude-x-20260101"]["output_cost_per_token"] = 7.5e-05
    upstream = json.dumps(document).encode()

    with pytest.raises(update_pricing.PricingUpdateError, match="alias rates"):
        update_pricing.build_table(_selection(upstream), upstream)


def test_missing_upstream_model_is_refused() -> None:
    upstream = _upstream()
    selection = _selection(upstream)
    selection["models"][0]["upstream"] = "claude-missing"

    with pytest.raises(update_pricing.PricingUpdateError, match="absent"):
        update_pricing.build_table(selection, upstream)


def test_check_mode_reports_stale_output(tmp_path: Path) -> None:
    upstream = _upstream()
    upstream_path = tmp_path / "upstream.json"
    upstream_path.write_bytes(upstream)
    selection_path = tmp_path / "selection.json"
    selection_path.write_text(json.dumps(_selection(upstream)), encoding="utf-8")
    output = tmp_path / "pricing.json"
    arguments = [
        "--upstream",
        str(upstream_path),
        "--selection",
        str(selection_path),
        "--output",
        str(output),
    ]

    assert update_pricing.main([*arguments, "--check"]) == 1
    assert update_pricing.main(arguments) == 0
    assert update_pricing.main([*arguments, "--check"]) == 0
    output.write_text("{}\n", encoding="utf-8")
    assert update_pricing.main([*arguments, "--check"]) == 1


def test_bundled_selection_pins_a_full_commit_and_digest() -> None:
    selection = json.loads(
        (ROOT / "tools" / "pricing_selection.json").read_text(encoding="utf-8")
    )

    assert len(selection["upstream"]["commit"]) == 40
    assert len(selection["upstream"]["sha256"]) == 64
    for item in selection["models"]:
        assert item["source"] in selection["sources"], item["id"]


def test_stale_pricing_is_checked_on_the_qualification_schedule() -> None:
    workflow = (
        ROOT / ".github" / "workflows" / "provider-qualification.yml"
    ).read_text(encoding="utf-8")

    assert "uv run python -m cli_consumption.pricing --max-age-days 90" in workflow

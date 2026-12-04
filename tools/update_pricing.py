"""Regenerate the bundled model price table from a pinned upstream snapshot.

Development-only. The selection file ``tools/pricing_selection.json`` pins one
commit of the LiteLLM model price map by SHA-256, lists the models to bundle with
their aliases, and records the rates transcribed from each vendor's official pricing
page. The script maps the upstream per-token prices to per-million rates and refuses
to write anything when they disagree with a transcription, so a bundled price is
always confirmed by two sources.

    uv run python tools/update_pricing.py            # download the pinned snapshot
    uv run python tools/update_pricing.py --upstream model_prices.json
    uv run python tools/update_pricing.py --check    # compare with the bundled file

To refresh prices, re-verify the vendor pages, update the transcriptions, the dates,
the version, the commit, and the digest in the selection file, then run the script
and commit both files. The runtime never performs a network request.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SELECTION = ROOT / "tools" / "pricing_selection.json"
OUTPUT = ROOT / "src" / "cli_consumption" / "pricing.json"
MAX_UPSTREAM_BYTES = 64 * 1024 * 1024
PER_MILLION = Decimal(1_000_000)
QUANTUM = Decimal("0.000001")
# Upstream field stem for each bundled rate; long-context fields append a suffix.
UPSTREAM_FIELDS = {
    "input": "input_cost_per_token",
    "cache_read": "cache_read_input_token_cost",
    "cache_write": "cache_creation_input_token_cost",
    "cache_write_1h": "cache_creation_input_token_cost_above_1hr",
    "output": "output_cost_per_token",
    "reasoning": "output_cost_per_reasoning_token",
}


class PricingUpdateError(Exception):
    """The upstream snapshot or the selection cannot produce a trusted table."""


def _per_million(value: object, where: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PricingUpdateError(f"{where}: upstream price is not a number")
    rate = (Decimal(repr(value)) * PER_MILLION).quantize(QUANTUM).normalize()
    if rate < 0:
        raise PricingUpdateError(f"{where}: upstream price is negative")
    return rate


def _decimal(value: object) -> Decimal:
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))


def upstream_rates(entry: dict[str, Any], suffix: str, where: str) -> dict[str, Any]:
    """Map one upstream entry to per-million rates for one context tier."""
    rates: dict[str, Decimal] = {}
    for name, stem in UPSTREAM_FIELDS.items():
        key = stem + suffix
        if entry.get(key) is not None:
            rates[name] = _per_million(entry[key], f"{where}.{key}")
    if "input" not in rates or "output" not in rates:
        raise PricingUpdateError(f"{where}: upstream input or output price missing")
    if rates.get("reasoning") == rates["output"]:
        # Reasoning billed as output is the runtime default; keep the file minimal.
        del rates["reasoning"]
    return rates


def _check_expected(
    actual: dict[str, Decimal], expected: dict[str, Any], where: str
) -> None:
    wanted = {name: _decimal(value) for name, value in expected.items()}
    if actual != wanted:
        raise PricingUpdateError(
            f"{where}: upstream rates {_show(actual)} differ from the official "
            f"transcription {_show(wanted)}"
        )


def _show(rates: dict[str, Decimal]) -> str:
    return ", ".join(
        f"{name}={format(rate, 'f')}" for name, rate in sorted(rates.items())
    )


def build_table(selection: dict[str, Any], upstream: bytes) -> dict[str, Any]:
    """Return the bundled pricing document for ``selection`` and ``upstream``."""
    pinned = selection["upstream"]
    digest = hashlib.sha256(upstream).hexdigest()
    if digest != pinned["sha256"]:
        raise PricingUpdateError(
            f"upstream digest {digest} does not match the pinned {pinned['sha256']}"
        )
    prices = json.loads(upstream)
    if not isinstance(prices, dict):
        raise PricingUpdateError("upstream document is not an object")
    models: dict[str, Any] = {}
    for item in selection["models"]:
        model_id = item["id"]
        if model_id in models:
            raise PricingUpdateError(f"{model_id}: selected twice")
        entry = prices.get(item["upstream"])
        if not isinstance(entry, dict):
            raise PricingUpdateError(f"{model_id}: absent from the upstream snapshot")
        rates = upstream_rates(entry, "", model_id)
        _check_expected(rates, item["expect"], model_id)
        output: dict[str, Any] = {"source": item["source"], "rates": rates}
        if item["aliases"]:
            output["aliases"] = list(item["aliases"])
        tier = item.get("long_context")
        if tier is not None:
            if "upstream_suffix" in tier:
                tier_rates: dict[str, Decimal] | None = upstream_rates(
                    entry, tier["upstream_suffix"], f"{model_id} long context"
                )
                _check_expected(tier_rates, tier["expect"], f"{model_id} long context")
            else:
                # The vendor documents no verified rate above this threshold.
                tier_rates = tier["rates"]
                if tier_rates is not None:
                    raise PricingUpdateError(
                        f"{model_id}: a long-context tier without upstream "
                        "rates must leave such calls unpriced"
                    )
            output["long_context"] = {
                "above_input_tokens": tier["above_input_tokens"],
                "rates": tier_rates,
            }
        for alias in item["aliases"]:
            alias_entry = prices.get(alias)
            if not isinstance(alias_entry, dict):
                raise PricingUpdateError(f"{alias}: alias absent upstream")
            if upstream_rates(alias_entry, "", alias) != rates:
                raise PricingUpdateError(f"{alias}: alias rates differ from {model_id}")
        models[model_id] = output
    return {
        "schema": "cli-consumption/pricing",
        "schema_version": 1,
        "version": selection["version"],
        "effective_date": selection["effective_date"],
        "currency": selection["currency"],
        "unit": "per-million-tokens",
        "basis": "public API list prices, standard tier",
        "license": {"data": "MIT", "notice": "PRICING_DATA_LICENSE.txt"},
        "upstream": pinned,
        "sources": selection["sources"],
        "models": dict(sorted(models.items())),
    }


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        text = format(value, "f")
        return int(text) if value == value.to_integral_value() else float(text)
    raise TypeError(type(value).__name__)


def render(document: dict[str, Any]) -> str:
    return json.dumps(document, indent=2, sort_keys=True, default=_json_value) + "\n"


def _download(pinned: dict[str, Any]) -> bytes:
    repository = pinned["repository"].removeprefix("https://github.com/")
    url = (
        f"https://raw.githubusercontent.com/{repository}/{pinned['commit']}/"
        f"{pinned['path']}"
    )
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read(MAX_UPSTREAM_BYTES + 1)
    if len(data) > MAX_UPSTREAM_BYTES:
        raise PricingUpdateError("upstream snapshot exceeds the size limit")
    return data


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--upstream", type=Path, help="Local copy of the snapshot.")
    parser.add_argument("--selection", type=Path, default=SELECTION)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail when the output file differs instead of writing it.",
    )
    args = parser.parse_args(argv)
    selection = json.loads(args.selection.read_text(encoding="utf-8"))
    try:
        upstream = (
            args.upstream.read_bytes()
            if args.upstream is not None
            else _download(selection["upstream"])
        )
        rendered = render(build_table(selection, upstream))
    except PricingUpdateError as error:
        print(f"Pricing update failed: {error}", file=sys.stderr)
        return 1
    if args.check:
        current = (
            args.output.read_text(encoding="utf-8") if args.output.exists() else ""
        )
        if current != rendered:
            print(f"{args.output} is stale; rerun without --check.", file=sys.stderr)
            return 1
        print(f"{args.output} matches the pinned snapshot.")
        return 0
    args.output.write_text(rendered, encoding="utf-8")
    print(f"Wrote {len(selection['models'])} models to {args.output}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

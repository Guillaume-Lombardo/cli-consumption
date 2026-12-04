"""Estimated model-call cost from versioned public list prices (ADR 0008).

Prices come from ``pricing.json``, a versioned file bundled in the package with its
effective date, upstream provenance, and license. A user may merge a local override
file on top of it. Override files are untrusted input: they are size-bounded, parsed
strictly, and every failure is reduced to a fixed code that never echoes content.

Estimates are computed per model call at read time and never persisted. They are
API-equivalent values at public list prices: an estimate, not an invoice. Nothing in
this module performs a network request.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

PRICING_SCHEMA = "cli-consumption/pricing"
PRICING_OVERRIDE_SCHEMA = "cli-consumption/pricing-override"
PRICING_SCHEMA_VERSION = 1
PRICING_UNIT = "per-million-tokens"
PRICING_BASIS = "public API list prices, standard tier"
COST_NOTICE = (
    "Estimated cost at public API list prices: an estimate, not an invoice. "
    "Subscription usage is shown as its API-equivalent value."
)
DEFAULT_MAX_AGE_DAYS = 90
MAX_OVERRIDE_BYTES = 256 * 1024
MAX_MODELS = 1_024
MAX_ALIASES = 64
MAX_RATE = Decimal(100_000)
MAX_THRESHOLD = 1_000_000_000
TOKENS_PER_UNIT = Decimal(1_000_000)
RATE_NAMES = (
    "input",
    "cache_read",
    "cache_write",
    "cache_write_1h",
    "output",
    "reasoning",
)
_REQUIRED_RATES = frozenset({"input", "output"})
_MODEL_ID = re.compile(r"[a-z0-9][a-z0-9._:@+-]{0,127}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_SOURCE = re.compile(r"[a-z][a-z0-9-]{0,31}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_BUNDLED = "pricing.json"


class PricingError(ValueError):
    """A pricing file is unusable; the code never carries file content or paths."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Rates:
    """Prices per million tokens; ``None`` means the counter has no list price."""

    input: Decimal
    output: Decimal
    cache_read: Decimal | None = None
    cache_write: Decimal | None = None
    cache_write_1h: Decimal | None = None
    reasoning: Decimal | None = None


@dataclass(frozen=True, slots=True)
class LongContext:
    """Rates for calls whose total input exceeds ``above_input_tokens``.

    ``rates`` is ``None`` when such calls have no verified list price; they are then
    left unpriced rather than estimated at the short-context rates.
    """

    above_input_tokens: int
    rates: Rates | None


@dataclass(frozen=True, slots=True)
class ModelPrice:
    id: str
    rates: Rates
    long_context: LongContext | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CallTokens:
    """The normalized token counters of one model call.

    ``input`` is uncached input plus cache reads and cache writes; ``output`` is
    visible output plus reasoning. ``cache_write_1h`` is the one-hour share of cache
    writes, or ``None`` when the provider reports no duration split.
    """

    input: int
    cache_read: int
    cache_write: int
    uncached_input: int
    output: int
    reasoning: int
    visible_output: int
    unattributed: int
    cache_write_1h: int | None = None


@dataclass(frozen=True, slots=True)
class PriceTable:
    version: str
    effective_date: date
    currency: str
    models: Mapping[str, ModelPrice]
    index: Mapping[str, str]
    override_version: str | None = None

    def resolve(self, model: object) -> ModelPrice | None:
        """Resolve a recorded model name or alias, ignoring a routing prefix."""
        if not isinstance(model, str):
            return None
        key = model.strip().lower()
        target = self.index.get(key)
        if target is None and "/" in key:
            target = self.index.get(key.rsplit("/", 1)[1])
        return None if target is None else self.models[target]

    def call_cost(self, model: object, tokens: CallTokens) -> Decimal | None:
        """Return one call's estimated cost, or ``None`` when it cannot be priced."""
        price = self.resolve(model)
        return None if price is None else price_call(price, tokens)

    def metadata(self) -> dict[str, Any]:
        """Return the report contract describing the prices that were applied."""
        return {
            "currency": self.currency,
            "version": self.version,
            "effective_date": self.effective_date.isoformat(),
            "override_version": self.override_version,
            "basis": PRICING_BASIS,
            "notice": COST_NOTICE,
        }


ADDITIVE_SEMANTICS = "additive"


def stored_call_tokens(row: Mapping[Any, Any]) -> CallTokens:
    """Read the normalized counters of one stored ``model_calls`` row."""
    one_hour = row.get("cache_write_1h_input_tokens")
    return CallTokens(
        input=int(row["input_tokens"]),
        cache_read=int(row["cached_input_tokens"]),
        cache_write=int(row["cache_write_input_tokens"]),
        uncached_input=int(row["uncached_input_tokens"]),
        output=int(row["output_tokens"]),
        reasoning=int(row["reasoning_output_tokens"]),
        visible_output=int(row["visible_output_tokens"]),
        unattributed=int(row["unattributed_tokens"]),
        cache_write_1h=None if one_hour is None else int(one_hour),
    )


def estimate_stored_call(
    prices: PriceTable, semantics: str, row: Mapping[Any, Any]
) -> Decimal | None:
    """Price one stored call; only additive token counters measure per-call usage.

    Every surface (terminal report, dashboard dataset, CSV export) prices calls through
    this function, so a call is priced, or left unpriced, identically everywhere.
    """
    if semantics != ADDITIVE_SEMANTICS:
        return None
    return prices.call_cost(row["model"], stored_call_tokens(row))


def price_call(price: ModelPrice, tokens: CallTokens) -> Decimal | None:
    """Price one call counter by counter; any unpriceable counter voids the call."""
    counters = (
        tokens.input,
        tokens.cache_read,
        tokens.cache_write,
        tokens.uncached_input,
        tokens.output,
        tokens.reasoning,
        tokens.visible_output,
        tokens.unattributed,
    )
    if any(value < 0 for value in counters) or tokens.unattributed:
        # Tokens not attributed to input or output have no defined price.
        return None
    if tokens.input != tokens.uncached_input + tokens.cache_read + tokens.cache_write:
        return None
    if tokens.output != tokens.visible_output + tokens.reasoning:
        return None
    if tokens.input == 0 and tokens.output == 0:
        # Adapters store absent usage as zero counters: no measurement, no price.
        return None
    one_hour = tokens.cache_write_1h or 0
    if one_hour < 0 or one_hour > tokens.cache_write:
        return None
    rates = call_rates(price, long_context=price_tier(price, tokens.input))
    if rates is None:
        return None
    return price_counters(rates, tokens)


def price_tier(price: ModelPrice, input_tokens: int) -> bool:
    """Return whether a call with this total input uses the long-context rates."""
    long_context = price.long_context
    return long_context is not None and input_tokens > long_context.above_input_tokens


def call_rates(price: ModelPrice, *, long_context: bool) -> Rates | None:
    """Return the rates of one pricing tier, or ``None`` when it has no price."""
    if long_context and price.long_context is not None:
        return price.long_context.rates
    return price.rates


def price_counters(rates: Rates, tokens: CallTokens) -> Decimal | None:
    """Price already validated counters, linear in every counter.

    Summing the counters of calls that share a model, a tier, and the set of
    non-zero counters therefore prices them exactly as pricing each call would.
    """
    one_hour = tokens.cache_write_1h or 0
    parts = (
        (tokens.uncached_input, rates.input),
        (tokens.cache_read, rates.cache_read),
        (tokens.cache_write - one_hour, rates.cache_write),
        (one_hour, rates.cache_write_1h),
        (tokens.visible_output, rates.output),
        # Every supported vendor bills reasoning tokens as output tokens.
        (
            tokens.reasoning,
            rates.output if rates.reasoning is None else rates.reasoning,
        ),
    )
    total = Decimal(0)
    for count, rate in parts:
        if count == 0:
            continue
        if rate is None:
            return None
        total += count * rate
    return total / TOKENS_PER_UNIT


@cache
def bundled_pricing() -> PriceTable:
    """Return the price table bundled with this release."""
    data = resources.files("cli_consumption").joinpath(_BUNDLED).read_bytes()
    return parse_pricing(data, bundled=True)


def load_pricing(path: Path | str | None) -> PriceTable:
    """Return the bundled prices, merged with an optional local override file."""
    base = bundled_pricing()
    if path is None:
        return base
    override = parse_pricing(_read_override(Path(path)), bundled=False)
    if override.currency != base.currency:
        raise PricingError("pricing_currency_mismatch")
    models = dict(base.models)
    index = {key: target for key, target in base.index.items()}
    for model_id in override.models:
        replaced = models.pop(model_id, None)
        if replaced is not None:
            for key in (replaced.id, *replaced.aliases):
                if index.get(key) == replaced.id:
                    del index[key]
    models.update(override.models)
    for model_id, price in override.models.items():
        if any(alias in models for alias in price.aliases):
            # A local alias must not shadow the price of a canonical model.
            raise PricingError("pricing_file_invalid")
        for key in (model_id, *price.aliases):
            index[key] = model_id
    return PriceTable(
        version=base.version,
        effective_date=base.effective_date,
        currency=base.currency,
        models=models,
        index=index,
        override_version=override.version,
    )


def _read_override(path: Path) -> bytes:
    """Read a regular file without blocking on FIFOs or trusting its declared size."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path.expanduser(), flags)
    except (OSError, RuntimeError, ValueError):
        raise PricingError("pricing_file_unreadable") from None
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise PricingError("pricing_file_unreadable")
        if metadata.st_size > MAX_OVERRIDE_BYTES:
            raise PricingError("pricing_file_too_large")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(MAX_OVERRIDE_BYTES + 1)
    except OSError:
        raise PricingError("pricing_file_unreadable") from None
    finally:
        os.close(descriptor)
    if len(data) > MAX_OVERRIDE_BYTES:
        raise PricingError("pricing_file_too_large")
    return data


def parse_pricing(data: bytes, *, bundled: bool) -> PriceTable:
    """Strictly parse a bundled pricing file or a user override file."""
    try:
        text = data.decode("utf-8")
        document = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_float=Decimal,
            parse_int=_integer,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError, InvalidOperation):
        raise PricingError("pricing_file_invalid") from None
    try:
        return _table(document, bundled=bundled)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise PricingError("pricing_file_invalid") from None


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _integer(text: str) -> int:
    if len(text) > 20:
        raise ValueError("integer too long")
    return int(text)


def _reject_constant(_: str) -> Any:
    raise ValueError("non-finite number")


def _object(value: object, required: set[str], optional: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError("object expected")
    keys = set(value)
    if not required <= keys or not keys <= required | optional:
        raise ValueError("unexpected keys")
    return value


def _text(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError("invalid text")
    return value


def _date(value: object) -> date:
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("invalid date")
    return date.fromisoformat(value)


def _url(value: object) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 512
        or not value.startswith("https://")
        or any(ord(character) <= 32 or ord(character) >= 127 for character in value)
    ):
        raise ValueError("invalid url")
    return value


def _table(document: object, *, bundled: bool) -> PriceTable:
    if bundled:
        root = _object(
            document,
            {
                "schema",
                "schema_version",
                "version",
                "effective_date",
                "currency",
                "unit",
                "basis",
                "license",
                "upstream",
                "sources",
                "models",
            },
            set(),
        )
        if root["schema"] != PRICING_SCHEMA:
            raise ValueError("schema")
        if root["unit"] != PRICING_UNIT or root["basis"] != PRICING_BASIS:
            raise ValueError("unit")
        _validate_provenance(root)
        sources = set(root["sources"])
        effective = _date(root["effective_date"])
    else:
        root = _object(
            document,
            {"schema", "schema_version", "version", "currency", "models"},
            set(),
        )
        if root["schema"] != PRICING_OVERRIDE_SCHEMA:
            raise ValueError("schema")
        sources = set()
        effective = date.min
    if type(root["schema_version"]) is not int or (
        root["schema_version"] != PRICING_SCHEMA_VERSION
    ):
        raise ValueError("schema version")
    entries = root["models"]
    if not isinstance(entries, dict) or len(entries) > MAX_MODELS:
        raise ValueError("models")
    if bundled and not entries:
        raise ValueError("models")
    models: dict[str, ModelPrice] = {}
    index: dict[str, str] = {}
    for model_id, entry in entries.items():
        price = _model(model_id, entry, bundled=bundled, sources=sources)
        models[price.id] = price
        for key in (price.id, *price.aliases):
            if key in index:
                raise ValueError("ambiguous alias")
            index[key] = price.id
    return PriceTable(
        version=_text(root["version"], _VERSION),
        effective_date=effective,
        currency=_text(root["currency"], _CURRENCY),
        models=models,
        index=index,
    )


def _validate_provenance(root: dict[str, Any]) -> None:
    license_info = _object(root["license"], {"data", "notice"}, set())
    if license_info["data"] != "MIT" or license_info["notice"] != (
        "PRICING_DATA_LICENSE.txt"
    ):
        raise ValueError("license")
    upstream = _object(
        root["upstream"],
        {"name", "repository", "path", "commit", "sha256", "retrieved_on"},
        set(),
    )
    _url(upstream["repository"])
    if not isinstance(upstream["name"], str) or not isinstance(upstream["path"], str):
        raise TypeError("upstream")
    if not re.fullmatch(r"[0-9a-f]{40}", str(upstream["commit"])):
        raise ValueError("commit")
    if not re.fullmatch(r"[0-9a-f]{64}", str(upstream["sha256"])):
        raise ValueError("digest")
    _date(upstream["retrieved_on"])
    sources = root["sources"]
    if not isinstance(sources, dict) or not sources:
        raise ValueError("sources")
    for name, source in sources.items():
        _text(name, _SOURCE)
        entry = _object(
            source, {"name", "pricing_url", "verified_on"}, {"reasoning_url"}
        )
        if not isinstance(entry["name"], str):
            raise TypeError("source name")
        _url(entry["pricing_url"])
        if "reasoning_url" in entry:
            _url(entry["reasoning_url"])
        _date(entry["verified_on"])


def _model(
    model_id: object, entry: object, *, bundled: bool, sources: set[str]
) -> ModelPrice:
    identifier = _text(model_id, _MODEL_ID)
    required = {"rates", "source"} if bundled else {"rates"}
    fields = _object(entry, required, {"aliases", "long_context"})
    if bundled and _text(fields["source"], _SOURCE) not in sources:
        raise ValueError("unknown source")
    aliases_value = fields.get("aliases", [])
    if not isinstance(aliases_value, list) or len(aliases_value) > MAX_ALIASES:
        raise ValueError("aliases")
    aliases = tuple(_text(alias, _MODEL_ID) for alias in aliases_value)
    if len(set(aliases)) != len(aliases) or identifier in aliases:
        raise ValueError("duplicate alias")
    rates = _rates(fields["rates"])
    long_context = None
    if "long_context" in fields:
        tier = _object(fields["long_context"], {"above_input_tokens", "rates"}, set())
        threshold = tier["above_input_tokens"]
        if type(threshold) is not int or not 0 < threshold <= MAX_THRESHOLD:
            raise ValueError("threshold")
        tier_rates = None if tier["rates"] is None else _rates(tier["rates"])
        if tier_rates is not None and _defined(tier_rates) != _defined(rates):
            # A tier must price exactly the counters the base rates price.
            raise ValueError("tier rates")
        long_context = LongContext(above_input_tokens=threshold, rates=tier_rates)
    return ModelPrice(
        id=identifier, rates=rates, long_context=long_context, aliases=aliases
    )


def _rates(value: object) -> Rates:
    fields = _object(value, set(_REQUIRED_RATES), set(RATE_NAMES) - _REQUIRED_RATES)
    parsed = {name: _rate(rate) for name, rate in fields.items()}
    return Rates(**parsed)


def _rate(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        raise TypeError("rate")
    rate = Decimal(value)
    if not rate.is_finite() or rate < 0 or rate > MAX_RATE:
        raise ValueError("rate")
    return rate


def _defined(rates: Rates) -> frozenset[str]:
    return frozenset(name for name in RATE_NAMES if getattr(rates, name) is not None)


# Freshness check ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PricingProblem:
    reason: str


def pricing_problems(
    *,
    as_of: date,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    table: PriceTable | None = None,
) -> tuple[PricingProblem, ...]:
    """Return why the bundled prices need maintainer attention, if they do."""
    if max_age_days < 0:
        raise ValueError("max_age_days must be non-negative")
    try:
        prices = bundled_pricing() if table is None else table
    except PricingError:
        return (PricingProblem("bundled pricing file is invalid"),)
    age_days = (as_of - prices.effective_date).days
    if age_days < 0:
        return (PricingProblem("effective date is in the future"),)
    if age_days > max_age_days:
        return (
            PricingProblem(
                f"pricing is {age_days} days old (maximum {max_age_days}); run "
                "tools/update_pricing.py after verifying vendor prices"
            ),
        )
    return ()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fail when the bundled model prices need attention."
    )
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        default=None,
        help="UTC date used for the age check (YYYY-MM-DD; defaults to today).",
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=DEFAULT_MAX_AGE_DAYS,
        help=f"Maximum pricing age (default: {DEFAULT_MAX_AGE_DAYS}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    as_of = args.as_of or datetime.now(UTC).date()
    try:
        problems = pricing_problems(as_of=as_of, max_age_days=args.max_age_days)
    except ValueError as error:
        _parser().error(str(error))
    if problems:
        print("Pricing freshness check failed:")
        for problem in problems:
            print(f"- {problem.reason}")
        return 1
    prices = bundled_pricing()
    print(
        f"Pricing {prices.version} ({len(prices.models)} models, effective "
        f"{prices.effective_date.isoformat()}) is current as of {as_of.isoformat()}."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through main()
    raise SystemExit(main())

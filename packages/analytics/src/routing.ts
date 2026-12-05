import type {
  DashboardModelCall,
  DashboardRoutingPrice,
  RoutingEstimate,
} from "@cli-consumption/contracts";

const PERCENT_SCALE = 100n;
const DECIMAL_PRECISION = 28;
const DECIMAL_LIMIT = 10n ** BigInt(DECIMAL_PRECISION);
// A safe integer counter has up to 16 digits. With 64 leading rate digits,
// at most one rounding boundary can fall within the discarded tail's interval.
const LEADING_RATE_DIGITS = 64;

interface CompiledRate {
  units: bigint;
  tailUnit: bigint;
  tail: string;
  comparison?: { numerator: bigint; denominator: bigint; order: number };
}

function rateParts(rate: string | null) {
  if (rate === null) return null;
  if (Number(rate) === 0) return { digits: 0n, decimals: 0, tail: "" };
  const [digits = "0", exponent = "0"] = rate.split("E");
  const [integer = "0", fraction = ""] = digits.split(".");
  const significant = (integer + fraction).replace(/^0+/, "");
  const tail = significant.slice(LEADING_RATE_DIGITS);
  return {
    digits: BigInt(significant.slice(0, LEADING_RATE_DIGITS)),
    decimals: fraction.length - Number(exponent) - tail.length,
    tail,
  };
}

function readRates(rates: DashboardRoutingPrice["rates"]) {
  return [
    rates.input,
    rates.cache_read,
    rates.cache_write,
    rates.cache_write_1h,
    rates.output,
    rates.reasoning ?? rates.output,
  ].map(rateParts);
}

function readPrice(price: DashboardRoutingPrice) {
  return {
    rates: readRates(price.rates),
    longRates: price.longContext?.rates ? readRates(price.longContext.rates) : null,
    threshold: price.longContext?.aboveInputTokens ?? Infinity,
  };
}

function compilePrice(price: ReturnType<typeof readPrice>, decimals: number) {
  function scale(rate: ReturnType<typeof rateParts>): CompiledRate | null {
    if (rate === null) return null;
    const tailUnit = 10n ** BigInt(decimals - rate.decimals);
    return { units: rate.digits * tailUnit, tailUnit, tail: rate.tail };
  }
  return {
    rates: price.rates.map(scale),
    longRates: price.longRates?.map(scale),
    threshold: price.threshold,
  };
}

function roundHalfEven(value: bigint, divisor: bigint): bigint {
  const magnitude = value < 0n ? -value : value;
  const remainder = (magnitude % divisor) * 2n;
  let rounded = magnitude / divisor;
  if (remainder > divisor || (remainder === divisor && rounded % 2n === 1n)) {
    rounded += 1n;
  }
  return value < 0n ? -rounded : rounded;
}

/** Mirror the precision of the Python Decimal context for intermediate operations. */
function roundOperation(value: bigint): bigint {
  if (value < DECIMAL_LIMIT && value > -DECIMAL_LIMIT) return value;
  const magnitude = value < 0n ? -value : value;
  const divisor = 10n ** BigInt(magnitude.toString().length - DECIMAL_PRECISION);
  return roundHalfEven(value, divisor) * divisor;
}

/** Compare the tail's decimal fraction with an exact rounding boundary. */
function compareTail(tail: string, numerator: bigint, denominator: bigint): number {
  for (const digit of tail) {
    numerator *= 10n;
    const order = Number(digit) - Number(numerator / denominator);
    if (order) return order;
    numerator %= denominator;
  }
  return numerator === 0n ? 0 : -1;
}

function priceTokens(tokens: number, rate: CompiledRate): bigint {
  const count = BigInt(tokens);
  const base = count * rate.units;
  const lower = roundOperation(base);
  if (!rate.tail) return lower;
  const denominator = count * rate.tailUnit;
  const upper = roundOperation(base + denominator);
  if (lower === upper) return lower;

  const boundary = (lower + upper) / 2n;
  const numerator = boundary - base;
  const previous = rate.comparison;
  const order =
    previous && numerator * previous.denominator === previous.numerator * denominator
      ? previous.order
      : compareTail(rate.tail, numerator, denominator);
  rate.comparison = { numerator, denominator, order };
  return order < 0 ? lower : order > 0 ? upper : roundOperation(boundary);
}

function reprice(call: DashboardModelCall, price: ReturnType<typeof compilePrice>) {
  const rates = call.input_tokens > price.threshold ? price.longRates : price.rates;
  if (!rates) return null;

  const oneHour = call.routingCacheWrite1h ?? 0;
  if (
    !Number.isSafeInteger(call.cache_write_input_tokens) ||
    !Number.isSafeInteger(oneHour)
  ) {
    return null;
  }
  const counts = [
    call.uncached_input_tokens,
    call.cached_input_tokens,
    call.cache_write_input_tokens - oneHour,
    oneHour,
    call.visible_output_tokens,
    call.reasoning_output_tokens,
  ];
  let cost = 0n;
  for (const [index, tokens] of counts.entries()) {
    if (!Number.isSafeInteger(tokens) || tokens < 0) return null;
    if (!tokens) continue;
    const rate = rates[index];
    if (rate == null) return null;
    cost = roundOperation(cost + priceTokens(tokens, rate));
  }
  return cost;
}

export function simulateRouting(
  calls: readonly DashboardModelCall[],
  source: string,
  sourcePrice: DashboardRoutingPrice | undefined,
  targetPrice: DashboardRoutingPrice | undefined,
  percentage: number,
): RoutingEstimate {
  const prices = [
    sourcePrice && readPrice(sourcePrice),
    targetPrice && readPrice(targetPrice),
  ];
  const decimals = Math.max(
    0,
    ...prices.flatMap((price) =>
      [...(price?.rates ?? []), ...(price?.longRates ?? [])].map(
        (rate) => rate?.decimals ?? 0,
      ),
    ),
  );
  const [original, target] = prices.map(
    (price) => price && compilePrice(price, decimals),
  );
  const costScale = 10n ** BigInt(decimals) * PERCENT_SCALE;
  const amount = (cost: bigint) => Number(`${roundHalfEven(cost, costScale)}e-6`);
  let pricedCalls = 0;
  let unpricedCalls = 0;
  let current = 0n;
  let repriced = 0n;
  for (const call of calls) {
    if (call.model !== source) continue;
    const cost =
      call.estimatedCost != null && original ? reprice(call, original) : null;
    const alternative = cost !== null && target ? reprice(call, target) : null;
    if (cost === null || alternative === null) {
      unpricedCalls += 1;
      continue;
    }
    pricedCalls += 1;
    current = roundOperation(current + cost);
    repriced = roundOperation(repriced + alternative);
  }
  const difference = roundOperation(
    roundOperation(repriced - current) * BigInt(percentage),
  );
  const currentScaled = current * PERCENT_SCALE;
  return {
    pricedCalls,
    unpricedCalls,
    currentCost: pricedCalls ? amount(currentScaled) : null,
    simulatedCost: pricedCalls
      ? amount(roundOperation(currentScaled + difference))
      : null,
    estimatedDifference: pricedCalls ? amount(difference) : null,
  };
}

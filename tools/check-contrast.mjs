// Measure WCAG contrast for every token pair the dashboards actually paint, in the
// dark and light themes of packages/ui/src/theme.css. Text needs 4.5:1, control
// borders and data marks 3:1 (WCAG 1.4.3 and 1.4.11). Rows marked "info" encode a
// magnitude that is also given as text, so they are reported but never fail.
import { readFileSync } from "node:fs";

const css = readFileSync(
  new URL("../packages/ui/src/theme.css", import.meta.url),
  "utf8",
);

function declarations(selector) {
  const start = css.indexOf(`${selector} {`);
  if (start < 0) throw new Error(`missing_block: ${selector}`);
  const end = css.indexOf("}", start);
  const tokens = new Map();
  for (const match of css.slice(start, end).matchAll(/(--[\w-]+):\s*([^;]+);/g)) {
    tokens.set(match[1], match[2].replace(/\s+/g, " ").trim());
  }
  return tokens;
}

const dark = declarations(":root");
const light = new Map([...dark, ...declarations(':root[data-theme="light"]')]);
const system = new Map([...dark, ...declarations(':root:not([data-theme="dark"])')]);
const drift = [...light].filter(([name, value]) => system.get(name) !== value);
if (drift.length) {
  console.error(
    `The prefers-color-scheme light block differs from [data-theme="light"]: ${drift
      .map(([name]) => name)
      .join(", ")}`,
  );
  process.exit(1);
}

function rgb(value) {
  const hex = value.replace("#", "");
  return [0, 2, 4].map((offset) => Number.parseInt(hex.slice(offset, offset + 2), 16));
}

function resolve(tokens, value, depth = 0) {
  if (depth > 10) throw new Error(`token_cycle: ${value}`);
  const reference = value.match(/^var\((--[\w-]+)\)$/);
  if (reference) return resolve(tokens, tokens.get(reference[1]) ?? "", depth + 1);
  const mix = value.match(
    /^color-mix\(in srgb, (var\(--[\w-]+\)|#[0-9a-f]{6}) (\d+)%, (var\(--[\w-]+\)|#[0-9a-f]{6})\)$/i,
  );
  if (mix) {
    const share = Number(mix[2]) / 100;
    const left = rgb(resolve(tokens, mix[1], depth + 1));
    const right = rgb(resolve(tokens, mix[3], depth + 1));
    return `#${left
      .map((channel, index) =>
        Math.round(channel * share + right[index] * (1 - share))
          .toString(16)
          .padStart(2, "0"),
      )
      .join("")}`;
  }
  if (/^#[0-9a-f]{6}$/i.test(value)) return value.toLowerCase();
  throw new Error(`unsupported_color: ${value}`);
}

function luminance(hex) {
  const [red, green, blue] = rgb(hex).map((channel) => {
    const value = channel / 255;
    return value <= 0.03928 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
}

function ratio(first, second) {
  const [high, low] = [luminance(first), luminance(second)].sort((a, b) => b - a);
  return (high + 0.05) / (low + 0.05);
}

const TEXT = 4.5;
const MARK = 3;
const INFO = 0;
// The peak also stands apart from regular columns in lightness, not only in hue.
const STEP = 1.5;
// Neighbouring calendar levels keep a modest lightness step; the label gives the level.
const ADJACENT = 1.4;
// [what is painted, foreground token, background token, minimum]
const PAIRS = [
  ["Body text", "--ink", "--bg", TEXT],
  ["Text on raised rows, inputs, callouts", "--ink", "--raised", TEXT],
  ["Text on sunken surfaces", "--ink", "--sunken", TEXT],
  ["Labels and notes", "--muted", "--bg", TEXT],
  ["Labels on raised surfaces", "--muted", "--raised", TEXT],
  ["Labels on sunken surfaces", "--muted", "--sunken", TEXT],
  ["Section numbers, links, share-safe badge", "--accent-ink", "--bg", TEXT],
  ["Primary button and text selection", "--on-accent", "--button-bg", TEXT],
  ["Error text", "--danger", "--bg", TEXT],
  ["Error text in a callout", "--danger", "--raised", TEXT],
  ["Calendar tooltip", "--bg", "--ink", TEXT],
  ["Input, select and secondary button border", "--control-border", "--bg", MARK],
  ["Control border inside a raised field", "--control-border", "--raised", MARK],
  ["Focus ring", "--focus", "--bg", MARK],
  ["Focus ring against error text (hue differs too)", "--focus", "--danger", INFO],
  ["Trend columns and bars", "--accent", "--bg", MARK],
  ["Observed quota marker", "--accent", "--bg", MARK],
  ["Heuristic activity marker", "--control-border", "--bg", MARK],
  ["Peak column", "--highlight", "--bg", MARK],
  [
    "Peak column beside a regular column (hue differs too)",
    "--highlight",
    "--accent",
    STEP,
  ],
  // The token ring and the turn outcome gauge share four tones; the ring adds a
  // hatch for unattributed tokens.
  ["Token ring and outcome tone 0", "--mix-0", "--bg", MARK],
  ["Token ring and outcome tone 1", "--mix-1", "--bg", MARK],
  ["Token ring and outcome tone 2 outline", "--mix-ring-2", "--bg", MARK],
  ["Token ring and outcome tone 3 outline", "--mix-ring-3", "--bg", MARK],
  ["Token ring unattributed hatch and outline", "--mix-4", "--bg", MARK],
  ["Token line, compaction line and their points", "--accent", "--bg", MARK],
  ["Peak point", "--highlight", "--bg", MARK],
  ["Context pressure median fill", "--accent", "--bg", MARK],
  ["Context pressure p95 tick", "--ink", "--bg", MARK],
  ["Context pressure p95 tick halo on the median fill", "--bg", "--mix-0", MARK],
  ["Context pressure saturation chevron", "--ink", "--bg", MARK],
  ["Context pressure chevron halo on the median fill", "--bg", "--mix-0", MARK],
  ["Context pressure track edge (scale; values written)", "--rule", "--bg", INFO],
  ["Token series colour 0", "--series-0", "--bg", MARK],
  ["Token series colour 1", "--series-1", "--bg", MARK],
  ["Token series colour 1 on a sunken surface", "--series-1", "--sunken", MARK],
  ["Token series colour 2", "--series-2", "--bg", MARK],
  ["Token series colour 3", "--series-3", "--bg", MARK],
  ["Token series colour 4", "--series-4", "--bg", MARK],
  ["Token series colour 5", "--series-5", "--bg", MARK],
  ["Calendar level 4 (busiest days)", "--heat-4", "--bg", MARK],
  ["Calendar zero day (value in label and table)", "--heat-0", "--bg", INFO],
  [
    "Calendar level 1 fill (level and value in label and tooltip)",
    "--heat-1",
    "--bg",
    MARK,
  ],
  [
    "Calendar level 2 fill (level and value in label and tooltip)",
    "--heat-2",
    "--bg",
    INFO,
  ],
  [
    "Calendar level 3 fill (level and value in label and tooltip)",
    "--heat-3",
    "--bg",
    INFO,
  ],
  // Five levels on one hue cannot keep 3:1 between neighbours: the scale orders
  // them, the tooltip, label and daily table give the value.
  ["Calendar level 1 against a zero day", "--heat-1", "--heat-0", MARK],
  [
    "Calendar adjacent levels 1 and 2 (level and value in label and tooltip)",
    "--heat-2",
    "--heat-1",
    ADJACENT,
  ],
  [
    "Calendar adjacent levels 2 and 3 (level and value in label and tooltip)",
    "--heat-3",
    "--heat-2",
    ADJACENT,
  ],
  [
    "Calendar adjacent levels 3 and 4 (level and value in label and tooltip)",
    "--heat-4",
    "--heat-3",
    ADJACENT,
  ],
  ["Zero-day column (value in table)", "--zero", "--bg", INFO],
];

// The calendar ramp must stand out more at every level: a zero day, then levels 1
// to 4, each further from the page than the one before; a low day never reads
// lighter than a zero-day column either.
const RAMP = ["--heat-0", "--heat-1", "--heat-2", "--heat-3", "--heat-4"];

let failures = 0;
const rows = [];
for (const [theme, tokens] of [
  ["dark", dark],
  ["light", light],
]) {
  for (const [label, foreground, background, minimum] of PAIRS) {
    const fg = resolve(tokens, `var(${foreground})`);
    const bg = resolve(tokens, `var(${background})`);
    const measured = ratio(fg, bg);
    const pass = measured >= minimum;
    if (!pass) failures += 1;
    rows.push(
      `| ${theme} | ${label} | ${fg} on ${bg} | ${measured.toFixed(2)}:1 | ${
        minimum === INFO ? "info" : `${minimum}:1 ${pass ? "pass" : "FAIL"}`
      } |`,
    );
  }
}
for (const [theme, tokens] of [
  ["dark", dark],
  ["light", light],
]) {
  const page = resolve(tokens, "var(--bg)");
  const steps = RAMP.map((token) => ratio(resolve(tokens, `var(${token})`), page));
  const zeroColumn = ratio(resolve(tokens, "var(--zero)"), page);
  const ordered =
    steps.every((value, index) => index === 0 || value > (steps[index - 1] ?? 0)) &&
    (steps[1] ?? 0) > zeroColumn;
  if (!ordered) failures += 1;
  rows.push(
    `| ${theme} | Calendar ramp order (zero, 1 to 4) | ${steps
      .map((value) => value.toFixed(2))
      .join(" < ")} (zero column ${zeroColumn.toFixed(2)}) | increasing | ${
      ordered ? "pass" : "FAIL"
    } |`,
  );
}
console.log("| Theme | Painted element | Colours | Ratio | Required |");
console.log("|---|---|---|---|---|");
console.log(rows.join("\n"));
if (failures) {
  console.error(`${failures} contrast pair(s) below their minimum.`);
  process.exit(1);
}

import { appendFileSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { type Browser, expect, type Page, test } from "@playwright/test";

/**
 * Reproducible design-review captures of both dashboard variants, rendered from the
 * synthetic public demo only (docs/demo). Run with `npm run screenshots`; images land
 * in SCREENSHOT_DIR (default `.agent-tmp/screens/latest`).
 */
const root = resolve(import.meta.dirname, "../../..");
const output = resolve(root, process.env.SCREENSHOT_DIR ?? ".agent-tmp/screens/latest");
const demo = pathToFileURL(resolve(root, "docs/demo/dashboard.html")).href;
const password = "screenshot dashboard password";
const collector = `http://127.0.0.1:${process.env.SCREENSHOT_COLLECTOR_PORT ?? 4321}`;
// Phone period views use eight-digit totals: the synthetic counters times 1000.
const TOKEN_SCALE = 1000;

/** The offline demo with every synthetic token counter multiplied. */
function scaledDemo(): string {
  const html = readFileSync(resolve(root, "docs/demo/dashboard.html"), "utf8");
  const start = "globalThis.__CLI_CONSUMPTION_DATASET__=";
  const end = ";globalThis.__CLI_CONSUMPTION_LAYOUT__=";
  const from = html.indexOf(start) + start.length;
  const to = html.indexOf(end, from);
  const scaled = html
    .slice(from, to)
    .replace(
      /"([a-z_]+_tokens|estimatedCost)":(\d+(?:\.\d+)?)/g,
      (_match, key: string, value: string) => `"${key}":${Number(value) * TOKEN_SCALE}`,
    );
  const path = resolve(output, "scaled-demo.html");
  writeFileSync(path, html.slice(0, from) + scaled + html.slice(to));
  return pathToFileURL(path).href;
}

/**
 * The offline demo with 20,000 provider-reported tokens left unattributed on one
 * synthetic conversation (its model call, turn and conversation alike), so the token
 * mix shows the fifth sector and its total still equals the headline's.
 */
function unattributedDemo(): string {
  const html = readFileSync(resolve(root, "docs/demo/dashboard.html"), "utf8");
  const patched = html.replaceAll(
    '"unattributed_tokens":0,"total_tokens":47100',
    '"unattributed_tokens":20000,"total_tokens":67100',
  );
  if (patched === html) throw new Error("demo conversation 2 token row not found");
  const path = resolve(output, "unattributed-demo.html");
  writeFileSync(path, patched);
  return pathToFileURL(path).href;
}

/** The offline demo labelled as a bounded export of 1–30 Aug 2026. */
function boundedDemo(): string {
  const html = readFileSync(resolve(root, "docs/demo/dashboard.html"), "utf8");
  const patched = html.replace(
    '"meta":{"shareSafe":false,',
    '"meta":{"shareSafe":false,"exportWindow":{"since":"2026-08-01T00:00:00Z","until":"2026-08-31T00:00:00Z"},',
  );
  if (patched === html) throw new Error("demo metadata not found");
  const path = resolve(output, "bounded-demo.html");
  writeFileSync(path, patched);
  return pathToFileURL(path).href;
}

/** The offline demo with a 32k context window: a median near 88% and a p95 above 100%. */
function pressureDemo(): string {
  const html = readFileSync(resolve(root, "docs/demo/dashboard.html"), "utf8");
  const patched = html.replaceAll(
    '"contextWindowTokens":64000',
    '"contextWindowTokens":32000',
  );
  if (patched === html) throw new Error("demo context samples not found");
  const path = resolve(output, "pressure-demo.html");
  writeFileSync(path, patched);
  return pathToFileURL(path).href;
}

const devices = {
  desktop: { viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 },
  mobile: {
    viewport: { width: 390, height: 844 },
    deviceScaleFactor: 2,
    isMobile: true,
    hasTouch: true,
  },
  narrow: {
    viewport: { width: 320, height: 720 },
    deviceScaleFactor: 2,
    isMobile: true,
    hasTouch: true,
  },
} as const;
type Device = keyof typeof devices;
type Theme = "light" | "dark";
const themes: Theme[] = ["light", "dark"];

async function open(browser: Browser, device: Device, theme: Theme) {
  const context = await browser.newContext({
    ...devices[device],
    colorScheme: theme,
    reducedMotion: "reduce",
  });
  // The demo spans August 2026; pin the browser clock so "latest 30 days" and its
  // previous period land on the synthetic data instead of the real date.
  await context.clock.setFixedTime(new Date("2026-08-24T12:00:00Z"));
  await context.addInitScript((value) => {
    window.localStorage.setItem("cli-consumption-theme", value);
  }, theme);
  return context;
}

async function settle(page: Page) {
  await page.waitForLoadState("load");
  // A just-filled date input keeps a selection highlight that is not part of the design.
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  // The persistent dashboard keeps background requests open, so wait for its
  // explicit loading states rather than network idleness.
  await page
    .locator(
      '[aria-busy="true"], .dashboard-skeleton, .callout[role="status"]:has-text("Loading")',
    )
    .first()
    .waitFor({ state: "detached", timeout: 15_000 })
    .catch(() => undefined);
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(400);
}

/** Record whether the page scrolls sideways, the failure mode of narrow phones. */
async function recordOverflow(page: Page, name: string) {
  const { client, scroll } = await page.evaluate(() => ({
    client: document.documentElement.clientWidth,
    scroll: document.documentElement.scrollWidth,
  }));
  appendFileSync(
    resolve(output, "overflow.tsv"),
    `${name}\t${client}\t${scroll}\t${scroll > client ? "OVERFLOW" : "ok"}\n`,
  );
}

/**
 * Record the scrolling tables that clip their columns. On a 1440 px desktop every
 * table outside the explorer must fit whole; phones may scroll a table sideways.
 */
async function recordTables(page: Page, name: string) {
  const clipped = await page.evaluate(() =>
    [
      ...document.querySelectorAll<HTMLElement>(
        ".table-scroll:not(.conversation-table)",
      ),
    ]
      .filter((region) => region.offsetParent !== null)
      .filter((region) => region.scrollWidth > region.clientWidth + 1)
      .map((region) => region.getAttribute("aria-label") ?? region.className),
  );
  appendFileSync(
    resolve(output, "overflow.tsv"),
    `${name}-tables\t${clipped.length}\t${clipped.join("; ") || "-"}\t${clipped.length ? "CLIPPED" : "ok"}\n`,
  );
}

/**
 * Record the phone tables that scroll sideways while a row label takes more than
 * half their visible width: the pinned label would then cover the measures.
 */
async function recordLabels(page: Page, name: string) {
  const wide = await page.evaluate(() =>
    [
      ...document.querySelectorAll<HTMLElement>(
        ".table-scroll:not(.conversation-table)",
      ),
    ]
      .filter((region) => region.offsetParent !== null)
      .filter((region) => region.scrollWidth > region.clientWidth + 1)
      .filter((region) =>
        [...region.querySelectorAll<HTMLElement>("tbody tr > :first-child")].some(
          (cell) => cell.offsetWidth > region.clientWidth / 2,
        ),
      )
      .map((region) => region.getAttribute("aria-label") ?? region.className),
  );
  appendFileSync(
    resolve(output, "overflow.tsv"),
    `${name}-labels\t${wide.length}\t${wide.join("; ") || "-"}\t${wide.length ? "COVERED" : "ok"}\n`,
  );
}

async function capture(page: Page, name: string, device: Device) {
  await recordOverflow(page, name);
  if (device === "desktop") await recordTables(page, name);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: resolve(output, `${name}-fold.png`) });
  await page.screenshot({ fullPage: true, path: resolve(output, `${name}-full.png`) });
}

async function signIn(page: Page) {
  await page.goto("/login");
  await page.getByLabel("Dashboard password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL(/\/dashboard/);
  await page.locator("[data-widget-type]").first().waitFor();
  await settle(page);
}

test.beforeAll(() => mkdirSync(output, { recursive: true }));

test("quota windows in both dashboards", async ({ browser }) => {
  const html = readFileSync(resolve(root, "docs/demo/dashboard.html"), "utf8");
  const quota = readFileSync(
    resolve(root, "tests/fixtures/dashboard_quota_snapshot.json"),
    "utf8",
  );
  const path = resolve(output, "quota-demo.html");
  writeFileSync(
    path,
    html.replace(
      '"meta":{"shareSafe":false,',
      `"meta":{"shareSafe":false,"exportWindow":{"since":null,"until":"2026-08-24T12:00:00.000001Z"},"quotaSnapshot":${quota.replace('"demo-laptop"', '"quota-only-machine"')},`,
    ),
  );
  for (const device of Object.keys(devices) as Device[]) {
    for (const theme of themes) {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(pathToFileURL(path).href);
      for (const renderer of ["offline", "persistent"] as const) {
        if (renderer === "persistent") await signIn(page);
        const panel = page.locator('[data-widget-type="quota-windows"]');
        await expect(panel.getByText("72.5%")).toBeVisible();
        await expect(
          page.getByText("Routing simulation", { exact: true }),
        ).toBeVisible();
        await expect(
          panel.getByText("Heuristic · 5-hour activity block"),
        ).toBeVisible();
        await expect(panel.getByText("2026-08-24 17:00 CEST")).toBeVisible();
        await expect(panel.getByText("2026-08-24 15:20 CEST")).toBeVisible();
        expect(
          await panel.evaluate((element) => element.scrollWidth - element.clientWidth),
        ).toBeLessThanOrEqual(1);
        await page.evaluate(() => document.fonts.ready);
        await panel.screenshot({
          path: resolve(output, `${renderer}-${device}-${theme}-quota.png`),
        });
        if (renderer === "offline" && device === "narrow" && theme === "light") {
          await page.locator("#machine").selectOption("quota-only-machine");
          await expect(panel.getByText("72.5%")).toBeVisible();
          await expect(
            panel.getByText("Heuristic · 5-hour activity block"),
          ).toHaveCount(0);
          await page.locator("#machine").selectOption("");
          await page.locator("#provider").selectOption("claude");
          await expect(panel.getByText("72.5%")).toHaveCount(0);
          await expect(
            panel.getByText("Heuristic · 5-hour activity block"),
          ).toBeVisible();
          await page.locator("#period").selectOption("custom");
          await page.locator("#customDates").getByLabel("To").fill("2026-08-20");
          await expect(panel.getByText("No active window available")).toBeVisible();
        }
      }
      await context.close();
    }
  }
});

for (const device of Object.keys(devices) as Device[]) {
  for (const theme of themes) {
    test(`offline ${device} ${theme}`, async ({ browser }) => {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(demo);
      await page.locator("[data-widget-type]").first().waitFor();
      await settle(page);
      if (device === "desktop" && theme === "light") {
        await page.locator(".usage-insights").screenshot({
          path: resolve(output, "offline-desktop-light-insights.png"),
        });
      }
      await capture(page, `offline-${device}-${theme}`, device);
      await context.close();
    });

    test(`persistent ${device} ${theme}`, async ({ browser }) => {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto("/login");
      await settle(page);
      await recordOverflow(page, `login-${device}-${theme}`);
      await page.screenshot({ path: resolve(output, `login-${device}-${theme}.png`) });
      await signIn(page);
      const outcomes = page.locator(".tool-outcomes");
      const coverage = outcomes.getByRole("table", { name: "Tool outcome coverage" });
      await expect(coverage).toBeVisible();
      expect(
        await coverage.evaluate(
          (table) => table.scrollWidth <= (table.parentElement?.clientWidth ?? 0) + 1,
        ),
      ).toBe(true);
      await outcomes.screenshot({
        path: resolve(output, `persistent-${device}-${theme}-tool-outcomes.png`),
      });
      await capture(page, `persistent-${device}-${theme}`, device);
      await context.close();
    });
  }
}

for (const device of Object.keys(devices) as Device[]) {
  for (const theme of themes) {
    test(`routing simulation ${device} ${theme}`, async ({ browser }) => {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(demo);
      const summary = page.getByText("Routing simulation", { exact: true });
      await summary.click();
      await page.getByLabel("Source model").selectOption("gpt-5.4");
      await page.getByLabel("Target model").selectOption("gpt-5.4-mini");
      await page.getByLabel("Share of calls (%)").fill("50");
      await expect(page.getByText("2 priced · 0 unpriced")).toBeVisible();
      await expect(page.getByText("Estimated change", { exact: true })).toBeVisible();
      await recordOverflow(page, `routing-${device}-${theme}`);
      await summary.locator("..").screenshot({
        path: resolve(output, `routing-${device}-${theme}.png`),
      });
      await context.close();
    });
  }
}

test("period comparison desktop", async ({ browser }) => {
  for (const theme of themes) {
    const context = await open(browser, "desktop", theme);
    const page = await context.newPage();
    // Offline: 13–23 Aug (inclusive) against the 11 days before.
    await page.goto(demo);
    await page.locator("[data-widget-type]").first().waitFor();
    await page.locator("#period").selectOption("custom");
    const dates = page.locator("#customDates");
    await dates.getByLabel("From").fill("2026-08-13");
    await dates.getByLabel("To").fill("2026-08-23");
    await settle(page);
    await page.screenshot({
      path: resolve(output, `offline-desktop-${theme}-period.png`),
    });
    // Persistent: a bounded custom window, so the collector also serves the prior one.
    await signIn(page);
    await page.goto("/dashboard?range=custom&from=2026-08-13&to=2026-08-24");
    await page.locator("[data-widget-type]").first().waitFor();
    await settle(page);
    await page.screenshot({
      path: resolve(output, `persistent-desktop-${theme}-period.png`),
    });
    await context.close();
  }
});

test("period comparison phones", async ({ browser }) => {
  const offline = scaledDemo();
  await fetch(`${collector}/__e2e/token-scale/${TOKEN_SCALE}`, { method: "POST" });
  try {
    for (const device of ["mobile", "narrow"] as const) {
      for (const theme of themes) {
        const context = await open(browser, device, theme);
        const page = await context.newPage();
        // The same 13–23 Aug period as on desktop, with eight-digit totals.
        await page.goto(offline);
        await page.locator("[data-widget-type]").first().waitFor();
        await page.locator("#period").selectOption("custom");
        const dates = page.locator("#customDates");
        await dates.getByLabel("From").fill("2026-08-13");
        await dates.getByLabel("To").fill("2026-08-23");
        await settle(page);
        await recordOverflow(page, `offline-${device}-${theme}-custom`);
        await page.locator("[data-widget-type]").first().scrollIntoViewIfNeeded();
        await page.screenshot({
          path: resolve(output, `offline-${device}-${theme}-period.png`),
        });
        await page.evaluate(() => window.scrollTo(0, 0));
        await page.screenshot({
          path: resolve(output, `offline-${device}-${theme}-custom.png`),
        });
        await signIn(page);
        await page.goto("/dashboard?range=custom&from=2026-08-13&to=2026-08-24");
        await page.locator("[data-widget-type]").first().waitFor();
        await settle(page);
        await recordOverflow(page, `persistent-${device}-${theme}-custom`);
        await page.screenshot({
          path: resolve(output, `persistent-${device}-${theme}-custom.png`),
        });
        await page.locator("[data-widget-type]").first().scrollIntoViewIfNeeded();
        await page.screenshot({
          path: resolve(output, `persistent-${device}-${theme}-period.png`),
        });
        await context.close();
      }
    }
  } finally {
    await fetch(`${collector}/__e2e/token-scale/1`, { method: "POST" });
  }
});

test("single bound desktop", async ({ browser }) => {
  for (const theme of themes) {
    const context = await open(browser, "desktop", theme);
    const page = await context.newPage();
    // Only an end date: the label names it rather than "All history". Offline
    // dates are inclusive; the persistent query's "to" is the exclusive midnight.
    await page.goto(demo);
    await page.locator("[data-widget-type]").first().waitFor();
    await page.locator("#period").selectOption("custom");
    await page.locator("#customDates").getByLabel("To").fill("2026-08-16");
    await settle(page);
    await page.screenshot({
      path: resolve(output, `offline-desktop-${theme}-until.png`),
    });
    await signIn(page);
    await page.goto("/dashboard?range=custom&to=2026-08-17");
    await page.locator("[data-widget-type]").first().waitFor();
    await settle(page);
    await page.screenshot({
      path: resolve(output, `persistent-desktop-${theme}-until.png`),
    });
    await context.close();
  }
});

test("long labels", async ({ browser }) => {
  // A valid 120-character project name must not push the measures out of view:
  // labels wrap, so no table scrolls at 1440 px and no pinned label covers a
  // phone table.
  const html = readFileSync(resolve(root, "docs/demo/dashboard.html"), "utf8");
  const name = `demo-api-${"long-synthetic-project-name-".repeat(5)}`.slice(0, 120);
  const path = resolve(output, "long-label-demo.html");
  writeFileSync(path, html.replaceAll('"project":"demo-api"', `"project":"${name}"`));
  for (const device of ["desktop", "mobile", "narrow"] as const) {
    for (const theme of themes) {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(pathToFileURL(path).href);
      await page.locator("[data-widget-type]").first().waitFor();
      await settle(page);
      const shot = `offline-${device}-${theme}-long`;
      await recordOverflow(page, shot);
      if (device === "desktop") await recordTables(page, shot);
      if (device !== "desktop") await recordLabels(page, shot);
      await page.locator(".usage-insights").screenshot({
        path: resolve(output, `${shot}.png`),
      });
      await context.close();
    }
  }
});

test("token series overall", async ({ browser }) => {
  // The overall series is a line on the headline's buckets; breakdowns stay columns.
  for (const device of ["desktop", "mobile"] as const) {
    for (const theme of themes) {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(demo);
      await page.locator("[data-widget-type]").first().waitFor();
      await page.getByLabel("Token series breakdown").selectOption("overall");
      await settle(page);
      await page.locator(".catalog-series").screenshot({
        path: resolve(output, `offline-${device}-${theme}-overall.png`),
      });
      await signIn(page);
      await page.getByLabel("Token series breakdown").selectOption("overall");
      await settle(page);
      await page.locator(".catalog-series").screenshot({
        path: resolve(output, `persistent-${device}-${theme}-overall.png`),
      });
      await context.close();
    }
  }
});

test("long period desktop", async ({ browser }) => {
  for (const theme of themes) {
    const context = await open(browser, "desktop", theme);
    const page = await context.newPage();
    // One year ending on the pinned day: the trend switches to weekly columns.
    await page.goto(demo);
    await page.locator("[data-widget-type]").first().waitFor();
    await page.locator("#period").selectOption("custom");
    const dates = page.locator("#customDates");
    await dates.getByLabel("From").fill("2025-08-24");
    await dates.getByLabel("To").fill("2026-08-24");
    await settle(page);
    await page.screenshot({
      path: resolve(output, `offline-desktop-${theme}-year.png`),
    });
    await signIn(page);
    await page.goto("/dashboard?range=custom&from=2025-08-24&to=2026-08-24");
    await page.locator("[data-widget-type]").first().waitFor();
    await settle(page);
    await page.screenshot({
      path: resolve(output, `persistent-desktop-${theme}-year.png`),
    });
    await context.close();
  }
});

test("persistent states desktop", async ({ browser }) => {
  for (const theme of themes) {
    const context = await open(browser, "desktop", theme);
    const page = await context.newPage();
    await signIn(page);
    await page.getByRole("button", { name: "Edit dashboard" }).click();
    await settle(page);
    await page.screenshot({
      path: resolve(output, `persistent-desktop-${theme}-edit.png`),
    });
    await page.goto("/dashboard?range=30");
    await page.locator("[data-widget-type]").first().waitFor();
    await settle(page);
    const inspect = page
      .locator(".conversation-card button:visible, .conversation-table button:visible")
      .first();
    await inspect.click();
    const detail = page.getByRole("region", { name: "Conversation detail" });
    await detail.waitFor();
    await detail.scrollIntoViewIfNeeded();
    await settle(page);
    await page.screenshot({
      path: resolve(output, `persistent-desktop-${theme}-detail.png`),
    });
    await context.close();
  }
});

test("round five states", async ({ browser }) => {
  // Unattributed tokens: the ring's fifth, hatched sector keeps its total equal to
  // the headline's. The two totals are written to totals.tsv as evidence.
  const unattributed = unattributedDemo();
  for (const device of ["desktop", "narrow"] as const) {
    for (const theme of themes) {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(unattributed);
      await page.locator("[data-widget-type]").first().waitFor();
      await settle(page);
      const shot = `offline-${device}-${theme}-unattributed`;
      await recordOverflow(page, shot);
      const hero = await page.locator(".headline-main strong").first().textContent();
      const ring = await page.locator(".token-ring").first().getAttribute("aria-label");
      appendFileSync(resolve(output, "totals.tsv"), `${shot}\t${hero}\t${ring}\n`);
      await page
        .locator(".token-composition")
        .first()
        .screenshot({
          path: resolve(output, `${shot}.png`),
        });
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.screenshot({ path: resolve(output, `${shot}-fold.png`) });
      await context.close();
    }
  }
  // One offline bound past either end of the export (1–30 Aug): the entered date,
  // an explicit "outside the export" and no invented length. The unbounded demo
  // has no window to name, so it reads "outside the exported data".
  const bounded = boundedDemo();
  for (const device of ["desktop", "narrow"] as const) {
    for (const theme of themes) {
      for (const [bound, value, source, suffix] of [
        ["From", "2026-09-10", bounded, ""],
        ["To", "2026-07-10", bounded, ""],
        ["From", "2026-09-10", demo, "-unbounded"],
      ] as const) {
        const context = await open(browser, device, theme);
        const page = await context.newPage();
        await page.goto(source);
        await page.locator("[data-widget-type]").first().waitFor();
        await page.locator("#period").selectOption("custom");
        await page.locator("#customDates").getByLabel(bound).fill(value);
        await settle(page);
        const shot = `offline-${device}-${theme}-outside-${bound.toLowerCase()}${suffix}`;
        await recordOverflow(page, shot);
        await page.screenshot({ path: resolve(output, `${shot}.png`) });
        await context.close();
      }
    }
  }
  // The key cards on phones, offline and persistent: the estimate's caveat sits under
  // its number, before the comparison line.
  for (const device of ["mobile", "narrow"] as const) {
    for (const theme of themes) {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(demo);
      await page.locator("[data-widget-type]").first().waitFor();
      await settle(page);
      await page
        .locator(".headline")
        .first()
        .screenshot({
          path: resolve(output, `offline-${device}-${theme}-keys.png`),
        });
      await signIn(page);
      await page
        .locator(".headline")
        .first()
        .screenshot({
          path: resolve(output, `persistent-${device}-${theme}-keys.png`),
        });
      await context.close();
    }
  }
  // Context pressure near and past the end of its track: the median label stays
  // inside it at 320px and the p95 above 100% ends the track with a chevron.
  const pressure = pressureDemo();
  for (const device of ["desktop", "narrow"] as const) {
    for (const theme of themes) {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(pressure);
      await page.locator("[data-widget-type]").first().waitFor();
      await settle(page);
      const shot = `offline-${device}-${theme}-pressure`;
      await recordOverflow(page, shot);
      await page
        .locator(".pressure-gauge")
        .first()
        .screenshot({
          path: resolve(output, `${shot}.png`),
        });
      await context.close();
    }
  }
  // The compaction trend on a wide and the narrowest plot.
  for (const device of ["desktop", "narrow"] as const) {
    for (const theme of themes) {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(demo);
      await page.locator("[data-widget-type]").first().waitFor();
      await settle(page);
      await page
        .locator(".compaction-trend")
        .first()
        .screenshot({
          path: resolve(output, `offline-${device}-${theme}-compaction.png`),
        });
      await page
        .locator(".usage-insights")
        .first()
        .screenshot({
          path: resolve(output, `offline-${device}-${theme}-insights.png`),
        });
      await context.close();
    }
  }
});

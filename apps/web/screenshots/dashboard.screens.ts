import { appendFileSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { type Browser, type Page, test } from "@playwright/test";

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

for (const device of Object.keys(devices) as Device[]) {
  for (const theme of themes) {
    test(`offline ${device} ${theme}`, async ({ browser }) => {
      const context = await open(browser, device, theme);
      const page = await context.newPage();
      await page.goto(demo);
      await page.locator("[data-widget-type]").first().waitFor();
      await settle(page);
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
      await capture(page, `persistent-${device}-${theme}`, device);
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

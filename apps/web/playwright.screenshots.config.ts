import { defineConfig } from "@playwright/test";

// Screenshot harness for design reviews: synthetic demo data only, dedicated ports so
// it never collides with a concurrent e2e run.
const dashboardPort = Number(process.env.SCREENSHOT_DASHBOARD_PORT ?? 4320);
const collectorPort = Number(process.env.SCREENSHOT_COLLECTOR_PORT ?? 4321);
const dashboardOrigin = `http://127.0.0.1:${dashboardPort}`;

export default defineConfig({
  fullyParallel: false,
  reporter: "line",
  testDir: "./screenshots",
  testMatch: "*.screens.ts",
  timeout: 120_000,
  use: { baseURL: dashboardOrigin, reducedMotion: "reduce" },
  webServer: [
    {
      command: "node e2e/mock-collector.mjs",
      env: {
        MOCK_COLLECTOR_DATASET: "demo",
        MOCK_COLLECTOR_PORT: String(collectorPort),
      },
      port: collectorPort,
      reuseExistingServer: false,
      timeout: 30_000,
    },
    {
      command: "npm run start",
      env: {
        CLI_CONSUMPTION_API_URL: `http://127.0.0.1:${collectorPort}`,
        CLI_CONSUMPTION_DASHBOARD_ORIGIN: dashboardOrigin,
        CLI_CONSUMPTION_DASHBOARD_PASSWORD: "screenshot dashboard password",
        CLI_CONSUMPTION_EXPORT_TOKEN: "e2e-export-token",
        CLI_CONSUMPTION_READ_TOKEN: "e2e-read-token",
        CLI_CONSUMPTION_LAYOUT_TOKEN: "e2e-layout-token",
        CLI_CONSUMPTION_SESSION_SECRET:
          "screenshot-session-secret-with-at-least-thirty-two-bytes",
        HOSTNAME: "127.0.0.1",
        PORT: String(dashboardPort),
      },
      port: dashboardPort,
      reuseExistingServer: false,
      timeout: 60_000,
    },
  ],
  workers: 1,
});

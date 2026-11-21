import { defineConfig, devices } from "@playwright/test";
import { API_PORT, WEB_PORT } from "./e2e/ports";

/**
 * Browser end-to-end tests of the persistent-program pages against the real demo product:
 * the production web build, served by Vite, in front of a demo API on a scratch database
 * (e2e/serve_api.py). Both servers are always started fresh and never reused, so the tests
 * cannot write to a developer's database.
 *
 * Run with `pnpm e2e` after `pnpm exec playwright install chromium`.
 */
export default defineConfig({
  testDir: "./e2e",
  // One worker: every test has its own project, but they share one SQLite database.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 30_000,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: `http://127.0.0.1:${WEB_PORT}`,
    // A control that cannot be clicked or typed into fails here, naming the control.
    actionTimeout: 10_000,
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command: `uv run python e2e/serve_api.py --port ${API_PORT}`,
      url: `http://127.0.0.1:${API_PORT}/api/health`,
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      command: "pnpm build && pnpm exec vite preview --config vite.e2e.config.ts",
      url: `http://127.0.0.1:${WEB_PORT}/`,
      reuseExistingServer: false,
      timeout: 180_000,
    },
  ],
});

// The suite tests/playwright.nix runs: a plain Playwright config, as a
// project's own is. The runner lays its settings over it (lib/playwright/kit).
import {defineConfig} from "@playwright/test";

export default defineConfig({
  testDir: "./tests",
  timeout: 30_000,
  reporter: [["dot"]],
  use: {baseURL: "http://127.0.0.1:1"},
  projects: [
    // Not tagged: it runs whole under E2E_GREP because a project depends on it.
    {name: "setup", testMatch: /.*\.setup\.ts/},
    {name: "chromium", testMatch: /.*\.spec\.ts/, dependencies: ["setup"]},
  ],
});

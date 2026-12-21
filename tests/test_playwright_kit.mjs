// lib/playwright/kit, without a browser: the config wrapper and the two
// renderers (checks/lib-playwright.nix runs it with `node --test`).
import assert from "node:assert/strict";
import {test} from "node:test";

const kit = process.env.KIT;
const {wrap, hostResolverRules, resolveRules} = await import(`${kit}/wrap.mjs`);
const prometheus = await import(`${kit}/prometheus.mjs`);
const github = await import(`${kit}/github-summary.mjs`);

const base = {
  testDir: "./e2e",
  reporter: [["dot"]],
  use: {baseURL: "http://127.0.0.1:1", trace: "on"},
  projects: [
    {name: "sign-in", testMatch: /setup/},
    {name: "chromium", dependencies: ["sign-in"], use: {storageState: "a.json"}},
  ],
};

test("dev changes nothing without variables", () => {
  const config = wrap(base, {});
  assert.deepEqual(config.reporter, base.reporter);
  assert.equal(config.use.baseURL, "http://127.0.0.1:1");
  assert.equal(config.projects[1].grep, undefined);
});

test("the address and the rules go on the config and every project", () => {
  const env = {
    E2E_MODE: "scheduled",
    E2E_BASE_URL: "https://shop.example.com",
    E2E_RESOLVE: "shop.example.com=127.0.0.1, cdn.example.com=127.0.0.1",
    E2E_BLOCK: "tracker.example",
    E2E_OUTPUT_DIR: "/out",
  };
  const config = wrap(base, env);
  for (const use of [config.use, config.projects[0].use, config.projects[1].use]) {
    assert.equal(use.baseURL, "https://shop.example.com");
    assert.equal(use.ignoreHTTPSErrors, true);
    assert.deepEqual(use.launchOptions.args, [
      "--host-resolver-rules=MAP tracker.example ~NOTFOUND, MAP shop.example.com 127.0.0.1, MAP cdn.example.com 127.0.0.1",
    ]);
  }
  assert.equal(config.projects[1].use.storageState, "a.json");
  assert.equal(config.outputDir, "/out/test-results");
  assert.equal(config.use.trace, "on", "the suite's own trace setting is kept");
  const names = config.reporter.map((r) => r[0]);
  assert.deepEqual(names.slice(0, 2), ["list", "html"]);
  assert.match(names[2], /summary\.mjs$/);
  assert.match(names[3], /prometheus\.mjs$/);
});

test("grep filters the projects nothing depends on", () => {
  const config = wrap(base, {E2E_MODE: "scheduled", E2E_GREP: "@prod"});
  assert.equal(config.projects[0].grep, undefined);
  assert.ok(config.projects[1].grep.test("menus @prod"));
  assert.ok(!config.projects[1].grep.test("menus"));
  assert.ok(wrap(base, {E2E_GREP: "a.b"}).projects[1].grep.test("a.b"));
  assert.ok(!wrap(base, {E2E_GREP: "a.b"}).projects[1].grep.test("axb"), "a pattern is literal");
});

test("ci reports to GitHub and forbids .only", () => {
  const config = wrap(base, {E2E_MODE: "ci", E2E_OUTPUT_DIR: "/out"});
  assert.equal(config.forbidOnly, true);
  assert.deepEqual(config.reporter.slice(0, 2), [["list"], ["github"]]);
  assert.match(config.reporter.at(-1)[0], /github-summary\.mjs$/);
});

test("a mode or a rule of another shape is refused", () => {
  assert.throws(() => wrap(base, {E2E_MODE: "nightly"}), /E2E_MODE/);
  assert.throws(() => resolveRules("shop.example.com=127.0.0.1:8443"), /without a port/);
  assert.throws(() => resolveRules("shop.example.com"), /host=address/);
  assert.equal(hostResolverRules({}), null);
});

const summary = {
  suite: "shop",
  durationSeconds: 12.3,
  status: "failed",
  totals: {passed: 2, failed: 1, flaky: 0, skipped: 1},
  projects: {chromium: {passed: 2, failed: 1, flaky: 0, skipped: 1}},
  failures: [
    {project: "chromium", title: "cart › adds | a line", file: "/w/e2e/cart.spec.ts", line: 7, error: "Expected: 2"},
  ],
};

test("prometheus: one gauge per result, success 0 on a failure", () => {
  const text = prometheus.render(summary, 1700000000);
  assert.match(text, /^e2e_last_run_success\{suite="shop"\} 0$/m);
  assert.match(text, /^e2e_last_run_timestamp_seconds\{suite="shop"\} 1700000000$/m);
  assert.match(text, /^e2e_tests\{suite="shop",project="chromium",result="failed"\} 1$/m);
  assert.match(
    prometheus.render({...summary, status: "passed", totals: {...summary.totals, failed: 0}}),
    /^e2e_last_run_success\{suite="shop"\} 1$/m
  );
  assert.match(prometheus.render({...summary, suite: 'a"b'}), /suite="a\\"b"/);
});

test("github: the table and each failure, pipes escaped", () => {
  const text = github.render(summary, {cwd: "/w"});
  assert.match(text, /^### ❌ Browser tests: shop$/m);
  assert.match(text, /^\| chromium \| 2 \| 1 \| 0 \| 1 \|$/m);
  assert.match(text, /<code>e2e\/cart\.spec\.ts:7<\/code> cart › adds \\\| a line/);
  assert.match(text, /^Expected: 2$/m);
});

// What lib.playwright's runner adds to a suite's own Playwright config
// (docs/library.md, Browser tests). The suite's config stays a plain one that
// `npx playwright test` runs as it is; the runner loads it through a config it
// writes beside it, which calls `wrap` on it:
//
//   import base from "./playwright.config.ts";
//   import { wrap } from "<kit>/wrap.mjs";
//   export default wrap(base);
//
// Everything is read from the environment the runner sets, so nothing here
// names a product or a site:
//
//   E2E_MODE         ci | scheduled | dev (dev, or unset, changes nothing but
//                    the variables below)
//   E2E_OUTPUT_DIR   where the reports go: playwright-report/, test-results/,
//                    summary.json, summary.md
//   E2E_SUITE_NAME   the suite's name, a label on every metric
//   E2E_BASE_URL     the address the tests open; set on every project
//   E2E_RESOLVE      "host=address ..." (spaces or commas): the browser and
//                    the test process send each host to the address, keeping
//                    the port, so a run inside an app's container reaches its
//                    own loopback listener under the public name
//   E2E_BLOCK        "host ..." the browser never reaches (analytics, pixels)
//   E2E_GREP         a tag or pattern; the projects no other depends on run
//                    only the tests it matches (setup projects run whole)
//   E2E_METRICS_DIR  where the prometheus reporter writes <suite>.prom
import path from "node:path";

const kit = path.dirname(new URL(import.meta.url).pathname);

function words(value) {
  return (value ?? "").split(/[\s,]+/).filter(Boolean);
}

/** "host=address" pairs, refused when one is not that shape. */
export function resolveRules(value) {
  return words(value).map((pair) => {
    const [host, address, extra] = pair.split("=");
    if (!host || !address || extra !== undefined || address.includes(":")) {
      throw new Error(
        `E2E_RESOLVE: "${pair}" is not host=address (an address without a port: the port is kept)`
      );
    }
    return {host, address};
  });
}

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Chromium's --host-resolver-rules for E2E_RESOLVE and E2E_BLOCK, or null. */
export function hostResolverRules(env = process.env) {
  // Chromium takes the first rule that matches: a blocked host stays blocked
  // even when it is also mapped.
  const rules = [
    ...words(env.E2E_BLOCK).map((host) => `MAP ${host} ~NOTFOUND`),
    ...resolveRules(env.E2E_RESOLVE).map(({host, address}) => `MAP ${host} ${address}`),
  ];
  return rules.length ? rules.join(", ") : null;
}

function reporters(mode, base, outputDir) {
  const html = ["html", {open: "never", outputFolder: path.join(outputDir, "playwright-report")}];
  const summary = [path.join(kit, "summary.mjs"), {outputDir}];
  if (mode === "ci") {
    return [
      ["list"],
      ["github"],
      html,
      summary,
      [path.join(kit, "github-summary.mjs"), {outputDir}],
    ];
  }
  if (mode === "scheduled") {
    return [["list"], html, summary, [path.join(kit, "prometheus.mjs"), {}]];
  }
  return base;
}

/** The suite's config with the runner's settings laid over it. */
export function wrap(base, env = process.env) {
  const mode = env.E2E_MODE ?? "dev";
  if (!["ci", "scheduled", "dev"].includes(mode)) {
    throw new Error(`E2E_MODE: "${mode}" is not ci, scheduled or dev`);
  }
  const outputDir = env.E2E_OUTPUT_DIR ?? path.resolve("e2e-output");
  const rules = hostResolverRules(env);
  const baseURL = env.E2E_BASE_URL || undefined;
  const grep = env.E2E_GREP ? new RegExp(escapeRegExp(env.E2E_GREP)) : undefined;

  const use = (own = {}) => {
    const out = {...own};
    if (baseURL) out.baseURL = baseURL;
    if (rules) {
      out.ignoreHTTPSErrors = true;
      out.launchOptions = {
        ...own.launchOptions,
        args: [...(own.launchOptions?.args ?? []), `--host-resolver-rules=${rules}`],
      };
    }
    return out;
  };

  const projects = base.projects ?? [{name: "default"}];
  const dependedOn = new Set(
    projects.flatMap((p) => [...(p.dependencies ?? []), ...(p.teardown ? [p.teardown] : [])])
  );

  const config = {
    ...base,
    use: use(base.use),
    projects: projects.map((project) => ({
      ...project,
      // A project's own `use` wins over the config's, so the address and the
      // resolver rules go on each project too.
      ...(baseURL || rules ? {use: use(project.use)} : {}),
      // A setup project runs whole: the tests that need it are the ones filtered.
      ...(grep && !dependedOn.has(project.name) ? {grep} : {}),
    })),
  };
  if (mode !== "dev") {
    config.outputDir = path.join(outputDir, "test-results");
    config.reporter = reporters(mode, base.reporter, outputDir);
    config.forbidOnly = mode === "ci" || base.forbidOnly;
    config.use.trace ??= "retain-on-failure";
    config.use.screenshot ??= "only-on-failure";
  }
  return config;
}

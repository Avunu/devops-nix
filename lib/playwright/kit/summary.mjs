// summary.json: what a run found, per project, for the runner, the CI action
// and anything that reads a run afterwards (lib/playwright/kit/wrap.mjs).
//
//   { suite, startedAt, finishedAt, durationSeconds, status,
//     totals: { passed, failed, flaky, skipped },
//     projects: { <name>: { passed, failed, flaky, skipped } },
//     failures: [ { project, title, file, line, error } ] }
//
// A test counts once, by its last attempt: a retry that passes is flaky.
// `status` is Playwright's own (passed, failed, timedout, interrupted).
import fs from "node:fs";
import path from "node:path";

export function outcomeOf(test) {
  const outcome = test.outcome();
  if (outcome === "expected") return "passed";
  if (outcome === "unexpected") return "failed";
  return outcome; // flaky, skipped
}

/** The first lines of an error, without the terminal's colours. */
export function errorText(error, lines = 12) {
  const text = (error?.message ?? error?.value ?? "").replace(/\u001b\[[0-9;]*m/g, "");
  return text.split("\n").slice(0, lines).join("\n").trim();
}

export function collect(rootSuite, result, startedAt) {
  const totals = {passed: 0, failed: 0, flaky: 0, skipped: 0};
  const projects = {};
  const failures = [];
  for (const test of rootSuite.allTests()) {
    const project = test.parent.project()?.name ?? "default";
    const outcome = outcomeOf(test);
    projects[project] ??= {passed: 0, failed: 0, flaky: 0, skipped: 0};
    projects[project][outcome] += 1;
    totals[outcome] += 1;
    if (outcome === "failed") {
      const last = test.results.at(-1);
      failures.push({
        project,
        title: test.titlePath().filter(Boolean).slice(1).join(" › "),
        file: test.location.file,
        line: test.location.line,
        error: errorText(last?.error ?? last?.errors?.[0]),
      });
    }
  }
  const finishedAt = new Date();
  return {
    suite: process.env.E2E_SUITE_NAME ?? "e2e",
    startedAt: startedAt.toISOString(),
    finishedAt: finishedAt.toISOString(),
    durationSeconds: Math.round(result.duration) / 1000,
    status: result.status,
    totals,
    projects,
    failures,
  };
}

export default class SummaryReporter {
  constructor(options = {}) {
    this.outputDir = options.outputDir ?? process.env.E2E_OUTPUT_DIR ?? "e2e-output";
  }

  onBegin(_config, suite) {
    this.suite = suite;
    this.startedAt = new Date();
  }

  onEnd(result) {
    const summary = collect(this.suite, result, this.startedAt);
    fs.mkdirSync(this.outputDir, {recursive: true});
    const file = path.join(this.outputDir, "summary.json");
    fs.writeFileSync(`${file}.tmp`, `${JSON.stringify(summary, null, 2)}\n`);
    fs.renameSync(`${file}.tmp`, file);
  }

  printsToStdio() {
    return false;
  }
}

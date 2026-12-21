// A node_exporter textfile for a scheduled run: E2E_METRICS_DIR/<suite>.prom,
// written to a temporary name and renamed, so a scrape never reads half of it
// (lib/playwright/kit/wrap.mjs).
//
//   e2e_last_run_timestamp_seconds{suite}      when the run ended
//   e2e_last_run_success{suite}                1 when nothing failed
//   e2e_last_run_duration_seconds{suite}
//   e2e_tests{suite,project,result}            passed, failed, flaky, skipped
import fs from "node:fs";
import path from "node:path";
import {collect} from "./summary.mjs";

function label(value) {
  return String(value).replace(/\\/g, "\\\\").replace(/"/g, '\\"').replace(/\n/g, "\\n");
}

export function render(summary, nowSeconds = Date.now() / 1000) {
  const suite = `suite="${label(summary.suite)}"`;
  const ok = summary.status === "passed" && summary.totals.failed === 0 ? 1 : 0;
  const lines = [
    "# HELP e2e_last_run_timestamp_seconds When the suite's last run ended.",
    "# TYPE e2e_last_run_timestamp_seconds gauge",
    `e2e_last_run_timestamp_seconds{${suite}} ${Math.floor(nowSeconds)}`,
    "# HELP e2e_last_run_success 1 when the suite's last run had no failed test.",
    "# TYPE e2e_last_run_success gauge",
    `e2e_last_run_success{${suite}} ${ok}`,
    "# HELP e2e_last_run_duration_seconds How long the suite's last run took.",
    "# TYPE e2e_last_run_duration_seconds gauge",
    `e2e_last_run_duration_seconds{${suite}} ${summary.durationSeconds}`,
    "# HELP e2e_tests The suite's tests in its last run, by project and result.",
    "# TYPE e2e_tests gauge",
  ];
  for (const [project, counts] of Object.entries(summary.projects)) {
    for (const result of ["passed", "failed", "flaky", "skipped"]) {
      lines.push(`e2e_tests{${suite},project="${label(project)}",result="${result}"} ${counts[result]}`);
    }
  }
  return `${lines.join("\n")}\n`;
}

export default class PrometheusReporter {
  constructor(options = {}) {
    this.dir = options.dir ?? process.env.E2E_METRICS_DIR;
  }

  onBegin(_config, suite) {
    this.suite = suite;
    this.startedAt = new Date();
  }

  onEnd(result) {
    if (!this.dir) return;
    const summary = collect(this.suite, result, this.startedAt);
    fs.mkdirSync(this.dir, {recursive: true});
    const file = path.join(this.dir, `${summary.suite}.prom`);
    fs.writeFileSync(`${file}.tmp`, render(summary));
    fs.renameSync(`${file}.tmp`, file);
  }

  printsToStdio() {
    return false;
  }
}

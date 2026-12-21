// summary.md for a CI run: one table of the projects and each failure's first
// lines, appended to the job summary ($GITHUB_STEP_SUMMARY) and left in the
// output directory, where the playwright-report action takes it for the pull
// request's check report (lib/playwright/kit/wrap.mjs).
import fs from "node:fs";
import path from "node:path";
import {collect} from "./summary.mjs";

const MAX_FAILURES = 10;

function cell(text) {
  return String(text).replace(/\|/g, "\\|").replace(/\n/g, " ");
}

export function render(summary, {cwd = process.cwd()} = {}) {
  const {totals} = summary;
  const icon = summary.status === "passed" && totals.failed === 0 ? "✅" : "❌";
  const out = [
    `### ${icon} Browser tests: ${summary.suite}`,
    "",
    `${totals.passed} passed, ${totals.failed} failed, ${totals.flaky} flaky, ${totals.skipped} skipped in ${Math.round(summary.durationSeconds)} s (${summary.status}).`,
    "",
    "| Project | Passed | Failed | Flaky | Skipped |",
    "| --- | ---: | ---: | ---: | ---: |",
    ...Object.entries(summary.projects).map(
      ([name, c]) => `| ${cell(name)} | ${c.passed} | ${c.failed} | ${c.flaky} | ${c.skipped} |`
    ),
  ];
  const shown = summary.failures.slice(0, MAX_FAILURES);
  for (const failure of shown) {
    const where = `${path.relative(cwd, failure.file)}:${failure.line}`;
    out.push(
      "",
      `<details><summary><code>${cell(where)}</code> ${cell(failure.title)} (${cell(failure.project)})</summary>`,
      "",
      "```",
      failure.error || "(no message)",
      "```",
      "</details>"
    );
  }
  if (summary.failures.length > shown.length) {
    out.push("", `…and ${summary.failures.length - shown.length} more failed tests: see the report artifact.`);
  }
  return `${out.join("\n")}\n`;
}

export default class GithubSummaryReporter {
  constructor(options = {}) {
    this.outputDir = options.outputDir ?? process.env.E2E_OUTPUT_DIR ?? "e2e-output";
  }

  onBegin(config, suite) {
    this.rootDir = config.rootDir;
    this.suite = suite;
    this.startedAt = new Date();
  }

  onEnd(result) {
    const markdown = render(collect(this.suite, result, this.startedAt), {cwd: this.rootDir});
    fs.mkdirSync(this.outputDir, {recursive: true});
    fs.writeFileSync(path.join(this.outputDir, "summary.md"), markdown);
    if (process.env.GITHUB_STEP_SUMMARY) {
      fs.appendFileSync(process.env.GITHUB_STEP_SUMMARY, markdown);
    }
  }

  printsToStdio() {
    return false;
  }
}

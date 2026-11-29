"""Exercise the browser's snapshot and supplementary history gates offline."""

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node is required for browser JS checks")
class SnapshotStatusTests(unittest.TestCase):
    def run_js(self, program):
        script = """
const vm = require("node:vm"), fs = require("node:fs");
const assert = require("node:assert/strict");
const ctx = vm.createContext({document: {addEventListener() {}}, console: {warn() {}, error() {}}});
vm.runInContext(fs.readFileSync("docs/app.js", "utf8"), ctx);
""" + program
        subprocess.run(
            ["node", "-e", script], check=True, cwd=Path(__file__).resolve().parents[1]
        )

    def test_cutoff_age_ignores_weekends_and_the_current_partial_day(self):
        self.run_js("""
const message = (cutoff, now) => vm.runInContext(
  `snapshotFreshness({data_cutoff:${JSON.stringify(cutoff)}},new Date(${JSON.stringify(now)}))`,ctx);
assert.equal(message("2026-11-27T00:00:00Z", "2026-11-30T09:00:00Z"), "");
assert.equal(message("2026-11-27", "2026-12-01T09:00:00Z"), "");
assert.match(message("2026-11-27", "2026-12-02T09:00:00Z"), /may be out of date/);
assert.match(message("2026-12-03", "2026-12-02T09:00:00Z"), /Freshness unknown/);
assert.match(message("2026-11-31", "2026-12-02T09:00:00Z"), /Freshness unknown/);
""")

    def test_a_missing_or_invalid_history_does_not_hide_snapshot(self):
        self.run_js("""
(async () => {
  for (const history of [null, new Error("missing"), []]) {
    ctx.historyFixture = history;
    const result = await vm.runInContext(`
      (async () => {
        const recorded = {};
        const snapshot = {model: {version:"fixture"}};
        loadJson = async (path) => {
          if (path.includes("latest")) return snapshot;
          if (historyFixture instanceof Error || historyFixture?.message) throw historyFixture;
          return historyFixture;
        };
        renderSnapshot = (value) => { recorded.assessment = value === snapshot; };
        renderHistory = (value) => { recorded.history = value.length; };
        renderLineChart = () => { recorded.chart = true; };
        setText = (id, value) => { recorded[id] = value; };
        await main();
        return recorded;
      })()
    `,ctx);
    assert.equal(result.assessment,true);
    assert.equal(result.history,0);
    assert.equal(result["house-call-title"],undefined);
    if (Array.isArray(history)) assert.equal(result.chart,true);
    else assert.match(result["score-chart-meta"],/still available/);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


if __name__ == "__main__":
    unittest.main()

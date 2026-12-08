"""testharness-run-testlist --jobs: the tests of a list run at the same time,
and the report is the one a run of one test at a time gives.

Needs Cook's own packages (typer, rich), which the plan job does not install:
skipped there, run where Cook runs.
"""

import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[3]
COOK_PACKAGES = all(importlib.util.find_spec(name) for name in ("typer", "rich"))
NAMES = ["alpha", "bravo", "charlie", "delta", "echo"]


@unittest.skipUnless(COOK_PACKAGES, "Cook's packages are not installed")
class TestlistJobsTest(unittest.TestCase):
    def run_list(self, jobs, failing=()):
        """Run NAMES through the recipe with a stand-in for the simulation,
        the first test ending last. Returns (exit code, rows, the Summary
        rows of the report, most tests running at once, order they ended)."""
        sys.path.insert(0, str(ROOT))
        # pylint: disable=import-outside-toplevel,import-error
        import typer
        from flows.recipes import testharness_run_testlist as recipe
        from flows.utils.autocompletion import CompMode, TraceMode, UvmVerbosity

        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        testlist = root / "port-x-base.yaml"
        testlist.write_text(
            yaml.safe_dump({"testlist": [{"test": name} for name in NAMES]})
        )
        lock = threading.Lock()
        state = {"running": 0, "peak": 0, "ended": []}

        def simulation(**arguments):
            name = arguments["test_name"].rsplit("_", 1)[0]
            with lock:
                state["running"] += 1
                state["peak"] = max(state["peak"], state["running"])
            time.sleep(0.04 * (len(NAMES) - NAMES.index(name)))
            with lock:
                state["running"] -= 1
                state["ended"].append(name)
            if name in failing:
                raise typer.Exit(code=1)

        previous = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        code = 0
        with mock.patch.object(recipe, "verilator_testharness_run", simulation):
            try:
                recipe.testharness_run_testlist(
                    simulator=recipe.Simulator.verilator,
                    target="t",
                    testlist=str(testlist),
                    comp_mode=CompMode.rtl,
                    trace_mode=TraceMode.notrace,
                    sim_timeout=500,
                    tandem_enabled=False,
                    uvm_verbosity=UvmVerbosity.low,
                    quiet=True,
                    jobs=jobs,
                )
            except typer.Exit as end:
                code = end.exit_code
        report = yaml.safe_load(
            (
                root
                / "build/t/simulation/testharness_verilator_port-x-base"
                / "cook_report.yml"
            ).read_text()
        )
        metrics = {metric["name"]: metric["data"] for metric in report["metrics"]}
        summary = [
            row for row in metrics["Summary"] if "at a time" not in row["message"]
        ]
        return code, metrics["Test results"], summary, state["peak"], state["ended"]

    def test_tests_run_at_the_same_time_and_rows_keep_the_list_order(self):
        code, rows, summary, peak, ended = self.run_list(3, failing=("charlie",))
        self.assertEqual(code, 1)
        self.assertGreaterEqual(peak, 2)
        self.assertLessEqual(peak, 3)
        self.assertNotEqual(ended, NAMES)  # the first tests ended last
        self.assertEqual([row["test"] for row in rows], [f"{n}_0" for n in NAMES])
        self.assertEqual(
            {row["test"]: row["status"] for row in rows},
            {f"{n}_0": "fail" if n == "charlie" else "pass" for n in NAMES},
        )
        errors = [(r["step"], r["message"]) for r in summary if r["status"] == "fail"]
        self.assertEqual(
            errors,
            [
                ("Run charlie_0", "charlie_0: Returned error"),
                ("Run echo_0", "1 test(s) failed"),
            ],
        )

    def test_one_job_runs_one_test_at_a_time(self):
        code, rows, _, peak, ended = self.run_list(1)
        self.assertEqual(code, 0)
        self.assertEqual(peak, 1)
        self.assertEqual(ended, NAMES)
        self.assertEqual([row["status"] for row in rows], ["pass"] * len(NAMES))

    def test_both_give_the_same_report(self):
        failing = ("bravo", "delta")
        _, serial_rows, serial, _, _ = self.run_list(1, failing=failing)
        _, parallel_rows, parallel, peak, _ = self.run_list(4, failing=failing)
        self.assertGreaterEqual(peak, 2)
        self.assertEqual(
            [(r["test"], r["status"]) for r in serial_rows],
            [(r["test"], r["status"]) for r in parallel_rows],
        )
        self.assertEqual(serial, parallel)


if __name__ == "__main__":
    unittest.main()

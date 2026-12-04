# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Evidence checks of the tier regressions on synthetic Cook reports.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
import regression_summary as rs
from prepare_testlists import REGRESSION_CONFIG

SHA = "0123456789abcdef0123456789abcdef01234567"


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


class Workspace:
    "Reports a passing run of `profile` would leave; tests then break them."

    def __init__(self, root, profile):
        self.root, self.profile = root, profile
        self.config = REGRESSION_CONFIG["profiles"][profile]
        self.target = self.config["target"]
        self.tandem = self.config["tandem_enabled"]
        self.suffix = "_tandem" if self.tandem else ""
        self.plan = rs.planned_tests(profile)
        (root / "ci-results").mkdir(parents=True)
        (root / "ci-results" / "source-revision.txt").write_text(SHA + "\n")
        dump(
            root / "build" / "tier-regression" / profile / "cook_report.yml",
            {
                "recipe": "tier-regression",
                "status": "pass",
                "job_started_at": 100,
                "job_end_at": 200,
                "metrics": [{"name": "Selected tests", "data": self.plan}],
            },
        )
        dump(
            root / "artifacts" / "reports" / "pipeline_report.yml",
            {"jobs_pass": 7, "jobs_total": 7},
        )
        for suite, tests in self.plan.items():
            self.batch(suite, {test: "pass" for test in tests})
            for test in tests:
                self.run(test)

    def run_dir(self, test):
        return (
            self.root
            / "build"
            / self.target
            / "simulation"
            / f"sim_rtl_verilator_testharness{self.suffix}"
            / test
        )

    def run(self, test, status="pass", native=None, tandem=None, log=None):
        metrics = []
        if self.tandem:
            metrics.append(
                {
                    "name": "Tandem report",
                    "data": native
                    or {
                        "exit_cause": "SUCCESS",
                        "instr_count": 100,
                        "mismatches_count": 0,
                        "csrs_match_count": 13,
                    },
                }
            )
        dump(
            self.run_dir(test) / "cook_report.yml",
            {
                "recipe": "verilator-testharness-run",
                "status": status,
                "fail_kind": None if status == "pass" else "test",
                "job_started_at": 10,
                "job_end_at": 40,
                "context": {
                    "target": self.target,
                    "test_name": test,
                    "tandem_enabled": self.tandem if tandem is None else tandem,
                },
                "metrics": metrics,
            },
        )
        (self.run_dir(test) / "testharness.log").write_text(
            log if log is not None else f"{rs.TOHOST_SUCCESS} after 1000 cycles\n"
        )
        dump(
            self.root / "build" / self.target / "compile" / test / "cook_report.yml",
            {"status": "pass", "context": {"march": "rv32imc", "mabi": "ilp32"}},
        )

    def batch(self, suite, rows):
        dump(
            self.root
            / "build"
            / self.target
            / "simulation"
            / f"testharness_verilator_{self.profile}-{suite}{self.suffix}"
            / "cook_report.yml",
            {
                "status": "pass",
                "label": "PASS",
                "metrics": [
                    {
                        "name": "Test results",
                        "data": [{"test": t, "status": s} for t, s in rows.items()],
                    }
                ],
            },
        )

    def first(self):
        suite, tests = next(iter(self.plan.items()))
        return suite, tests[0]

    def summarize(self, outcome="success", expect=None):
        return rs.validate(
            rs.summarize(
                self.root,
                self.profile,
                regression_outcome=outcome,
                expect_target=expect,
            )
        )


class RepoRootTest(unittest.TestCase):
    "Testlist sources are read from the repository root, like in CI."

    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def fresh(self):
        "A new empty workspace directory."
        return Path(tempfile.mkdtemp(dir=self.tmp))


class SummaryTest(RepoRootTest):
    def workspace(self, profile="rv32-scalar"):
        return Workspace(self.fresh(), profile)

    def test_complete_live_run_passes(self):
        summary = self.workspace().summarize(expect="fpga_linux_cv32a6")
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(summary["counts"]["passed"], 8)
        self.assertEqual(summary["totals"], {"compared": 800, "mismatches": 0})
        self.assertEqual(summary["cook_jobs"], {"passed": 7, "total": 7})
        self.assertEqual(summary["source"]["dut_sha"], SHA)

    def test_complete_self_check_run_passes(self):
        summary = self.workspace("rv64").summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(summary["mode"], "self-check")
        self.assertIsNone(summary["cases"][0]["compared"])

    def assert_not_pass(self, summary, verdict, reason):
        self.assertEqual(summary["verdict"], verdict)
        self.assertTrue(
            any(reason in text for case in summary["cases"] for text in case["reasons"])
            or any(reason in text for text in summary["reasons"]),
            summary,
        )

    def live_case(self, **native):
        ws = self.workspace()
        _, test = ws.first()
        base = {"exit_cause": "SUCCESS", "instr_count": 100, "mismatches_count": 0}
        ws.run(test, native={**base, **native})
        return ws.summarize()

    def test_zero_comparisons_fail(self):
        self.assert_not_pass(self.live_case(instr_count=0), "fail", "compared no")

    def test_missing_comparison_count_fails(self):
        self.assert_not_pass(self.live_case(instr_count=None), "fail", "compared no")

    def test_mismatch_fails(self):
        self.assert_not_pass(self.live_case(mismatches_count=1), "fail", "mismatches")

    def test_malformed_mismatch_counts_fail(self):
        # The shared analyzer accepts -1 and false; the gate must not.
        for value in (-1, False, None, "many"):
            with self.subTest(value=value):
                self.assert_not_pass(
                    self.live_case(mismatches_count=value), "fail", "mismatches"
                )

    def test_tandem_end_other_than_success_fails(self):
        self.assert_not_pass(self.live_case(exit_cause="TIMEOUT"), "fail", "exit cause")

    def test_cook_failure_fails(self):
        ws = self.workspace()
        _, test = ws.first()
        ws.run(test, status="fail")
        self.assert_not_pass(ws.summarize(), "fail", "Cook status")

    def test_missing_run_report_is_incomplete(self):
        ws = self.workspace()
        _, test = ws.first()
        (ws.run_dir(test) / "cook_report.yml").unlink()
        summary = ws.summarize()
        self.assertEqual(summary["verdict"], "incomplete")
        self.assertEqual(summary["counts"]["missing"], 1)

    def test_success_banner_alone_is_not_a_pass(self):
        ws = self.workspace()
        _, test = ws.first()
        ws.run(test, status="fail")  # the log still holds the banner
        self.assertNotEqual(ws.summarize()["verdict"], "pass")

    def test_missing_tohost_result_fails(self):
        ws = self.workspace("rv64")
        _, test = ws.first()
        ws.run(test, log="simulation ended\n")
        self.assert_not_pass(ws.summarize(), "fail", "tohost")

    def test_run_without_tandem_in_live_profile_fails(self):
        ws = self.workspace()
        _, test = ws.first()
        ws.run(test, tandem=False)
        self.assert_not_pass(ws.summarize(), "fail", "tandem_enabled")

    def test_missing_testlist_row_fails(self):
        ws = self.workspace()
        suite, test = ws.first()
        ws.batch(suite, {t: "pass" for t in ws.plan[suite] if t != test})
        self.assert_not_pass(ws.summarize(), "fail", "testlist row")

    def test_failed_or_cancelled_step_is_not_a_pass(self):
        for outcome in ("failure", "cancelled", ""):
            with self.subTest(outcome=outcome):
                ws = Workspace(self.fresh(), "rv64")
                summary = ws.summarize(outcome=outcome)
                self.assertEqual(summary["verdict"], "incomplete")

    def test_matrix_target_mismatch_is_not_a_pass(self):
        summary = self.workspace().summarize(expect="summit_titlis")
        self.assertNotEqual(summary["verdict"], "pass")

    def test_other_selection_is_not_a_pass(self):
        ws = self.workspace()
        dump(
            ws.root / "build" / "tier-regression" / ws.profile / "cook_report.yml",
            {
                "status": "pass",
                "metrics": [{"name": "Selected tests", "data": {"basic": ["x_0"]}}],
            },
        )
        self.assertNotEqual(ws.summarize()["verdict"], "pass")

    def test_missing_runner_report_is_incomplete(self):
        ws = self.workspace()
        (
            ws.root / "build" / "tier-regression" / ws.profile / "cook_report.yml"
        ).unlink()
        self.assertEqual(ws.summarize()["verdict"], "incomplete")


class ValidateTest(RepoRootTest):
    def summary(self):
        return Workspace(self.fresh(), "rv64").summarize()

    def test_pass_with_failed_case_is_rejected(self):
        summary = self.summary()
        summary["cases"][0]["verdict"] = "fail"
        with self.assertRaises(ValueError):
            rs.validate(summary)

    def test_bad_values_are_rejected(self):
        for field, value in (
            ("schema", "other"),
            ("verdict", "green"),
            ("profile", "<script>"),
        ):
            with self.subTest(field=field):
                summary = self.summary()
                summary[field] = value
                with self.assertRaises(ValueError):
                    rs.validate(summary)
        summary = self.summary()
        summary["cases"][0]["test"] = "../escape"
        with self.assertRaises(ValueError):
            rs.validate(summary)
        summary = self.summary()
        summary["source"]["dut_sha"] = "main"
        with self.assertRaises(ValueError):
            rs.validate(summary)


class GateAndAggregateTest(RepoRootTest):
    def write(self, profile, artifact, **change):
        summary = Workspace(self.fresh(), profile).summarize()
        summary.update(change)
        path = self.tmp / "artifacts" / artifact / rs.SUMMARY_PATH
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(summary))
        return path

    def plan(self):
        from prepare_testlists import (  # pylint: disable=import-outside-toplevel
            matrix,
        )

        return matrix("tier1")

    def test_gate_exit_codes(self):
        good = self.write("rv64", "good")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(rs.main(["gate", "--summary", str(good)]), 0)
        bad = self.write("rv32-scalar", "bad", verdict="incomplete")
        with contextlib.redirect_stdout(out):
            self.assertEqual(rs.main(["gate", "--summary", str(bad)]), 1)
            self.assertEqual(
                rs.main(["gate", "--summary", str(self.tmp / "missing.json")]), 1
            )

    def test_all_profiles_pass(self):
        plan = self.plan()
        for entry in plan["include"]:
            self.write(entry["profile"], entry["artifact"])
        result = rs.aggregate(plan, self.tmp / "artifacts", "success")
        self.assertEqual(result["verdict"], "pass", result["reasons"])
        self.assertEqual(result["dut_sha"], SHA)

    def test_missing_profile_is_not_a_pass(self):
        plan = self.plan()
        for entry in plan["include"][1:]:
            self.write(entry["profile"], entry["artifact"])
        result = rs.aggregate(plan, self.tmp / "artifacts", "failure")
        self.assertEqual(result["verdict"], "incomplete")

    def test_failed_profile_fails_the_run(self):
        plan = self.plan()
        for index, entry in enumerate(plan["include"]):
            change = {"verdict": "fail"} if index == 0 else {}
            self.write(entry["profile"], entry["artifact"], **change)
        result = rs.aggregate(plan, self.tmp / "artifacts", "failure")
        self.assertEqual(result["verdict"], "fail")

    def test_cancelled_matrix_is_not_a_pass(self):
        plan = self.plan()
        for entry in plan["include"]:
            self.write(entry["profile"], entry["artifact"])
        result = rs.aggregate(plan, self.tmp / "artifacts", "cancelled")
        self.assertNotEqual(result["verdict"], "pass")

    def test_summary_of_another_profile_fails(self):
        plan = self.plan()
        entries = plan["include"]
        for entry in entries:
            self.write(entry["profile"], entry["artifact"])
        swapped = self.tmp / "artifacts" / entries[0]["artifact"] / rs.SUMMARY_PATH
        swapped.write_text(
            (
                self.tmp / "artifacts" / entries[1]["artifact"] / rs.SUMMARY_PATH
            ).read_text()
        )
        result = rs.aggregate(plan, self.tmp / "artifacts", "success")
        self.assertEqual(result["verdict"], "fail")


if __name__ == "__main__":
    unittest.main()

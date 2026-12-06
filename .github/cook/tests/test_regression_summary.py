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


def native_text(value):
    "A value as the native tandem YAML writes it: counts in hex."
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return f"0x{value:016x}"
    return yaml.safe_dump(value).splitlines()[0]


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


class Workspace:
    "Reports a passing run of `profile` would leave; tests then break them."

    def __init__(self, root, profile):
        self.root, self.profile = root, profile
        config = REGRESSION_CONFIG["profiles"][profile]
        self.target = config["target"]
        self.tandem = config["tandem_enabled"]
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
        # The unified report is merged from the tree when summarize() runs,
        # unless a test wrote its own (merge_pipeline).
        self.merged = False
        (root / "artifacts" / "reports").mkdir(parents=True)
        (root / "artifacts" / "reports" / "pipeline_report.html").write_text(
            "<html>report</html>\n"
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

    def run(  # pylint: disable=too-many-arguments
        self, test, status="pass", native=None, tandem=None, log=None, yaml_text=None
    ):
        metrics = []
        values = native or {
            "exit_cause": "SUCCESS",
            "instr_count": 100,
            "mismatches_count": 0,
            "csrs_match_count": 13,
        }
        if self.tandem:
            metrics.append({"name": "Tandem report", "data": values})
            # The native YAML of the run, as the tandem model writes it.
            self.run_dir(test).mkdir(parents=True, exist_ok=True)
            (self.run_dir(test) / rs.NATIVE_YAML).write_text(
                yaml_text
                if yaml_text is not None
                else "".join(
                    f"{key}: {native_text(values.get(key))}\n"
                    for key in ("exit_cause", "instr_count", "mismatches_count")
                )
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

    def pipeline(self):
        """The unified report Cook's merge_reports writes for the tree: each
        run report is a child of its suite's batch report, every other report
        a job, with the status its file holds."""
        build = self.root / "build"
        status = {
            path.relative_to(self.root)
            .as_posix(): (yaml.safe_load(path.read_text()) or {})
            .get("status")
            for path in sorted(build.glob("**/cook_report.yml"))
        }
        runs = f"build/{self.target}/simulation/sim_rtl_verilator_testharness{self.suffix}/"
        children = {path for path in status if path.startswith(runs)}
        jobs = []
        for path, value in status.items():
            if path in children:
                continue
            job = {"report_path": path, "status": value, "label": "PASS"}
            batch = path.split("/")[-2]
            if batch.startswith(f"testharness_verilator_{self.profile}-"):
                suite = batch[len(f"testharness_verilator_{self.profile}-") :]
                suite = suite.removesuffix(self.suffix)
                job["children"] = {
                    f"{runs}{test}/cook_report.yml": {
                        "status": status[f"{runs}{test}/cook_report.yml"]
                    }
                    for test in self.plan.get(suite, [])
                    if f"{runs}{test}/cook_report.yml" in status
                }
            jobs.append(job)
        listed = {path for job in jobs for path in job.get("children", {})}
        for path in children - listed:  # a run of no planned suite
            jobs.append({"report_path": path, "status": status[path]})
        passed = sum(job["status"] == "pass" for job in jobs)
        return {
            "sha": SHA,
            "env": {"cva6": {"sha": SHA, "branch": "topic"}},
            "status": "pass" if passed == len(jobs) else "fail",
            "label": f"{passed}/{len(jobs)} PASS",
            "jobs_pass": passed,
            "jobs_total": len(jobs),
            "jobs": jobs,
        }

    def merge_pipeline(self, **changes):
        "Write the unified report now, with `changes`; summarize() keeps it."
        report = self.pipeline()
        report.update(changes)
        dump(self.root / rs.PIPELINE, report)
        self.merged = True
        return report

    def summarize(self, outcome="success", expect=None):
        if not self.merged:
            dump(self.root / rs.PIPELINE, self.pipeline())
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
        jobs = summary["cook_jobs"]
        self.assertGreater(jobs["total"], 0)
        self.assertEqual(jobs["passed"], jobs["total"])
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


class NativeEvidenceTest(RepoRootTest):
    "The native tandem YAML and the reports confirm Cook; they never replace it."

    workspace = SummaryTest.workspace
    assert_not_pass = SummaryTest.assert_not_pass

    def case_of(self, summary, test):
        return next(case for case in summary["cases"] if case["test"] == test)

    def broken(self, **run):
        ws = self.workspace()
        _, test = ws.first()
        ws.run(test, **run)
        return ws, test

    def assert_unproven(self, ws, test, reason):
        summary = ws.summarize()
        case = self.case_of(summary, test)
        self.assertEqual(case["verdict"], "unproven", case)
        self.assertEqual(summary["verdict"], "incomplete")
        self.assertEqual(summary["counts"]["unproven"], 1)
        self.assertEqual(summary["counts"]["failed"], 0)
        self.assertTrue(any(reason in text for text in case["reasons"]), case)

    def test_native_yaml_is_recorded(self):
        summary = self.workspace().summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(
            summary["cases"][0]["native"],
            {"instr_count": 100, "mismatches_count": 0, "exit_cause": "SUCCESS"},
        )

    def test_missing_native_yaml_is_unproven(self):
        ws, test = self.broken()
        (ws.run_dir(test) / rs.NATIVE_YAML).unlink()
        self.assert_unproven(ws, test, "no native tandem YAML")

    def test_unreadable_native_yaml_is_unproven(self):
        for text in ("exit_cause: [unclosed\n", "- a list\n", ""):
            with self.subTest(text=text):
                ws, test = self.broken(yaml_text=text)
                self.assert_unproven(ws, test, "native tandem YAML")

    def test_native_yaml_without_a_field_is_unproven(self):
        ws, test = self.broken(yaml_text="exit_cause: SUCCESS\ninstr_count: 0x64\n")
        self.assert_unproven(ws, test, "without mismatches_count")

    def test_native_yaml_disagreeing_with_cook_is_unproven(self):
        ws, test = self.broken(
            yaml_text="exit_cause: SUCCESS\ninstr_count: 0x63\nmismatches_count: 0x0\n"
        )
        self.assert_unproven(ws, test, "disagree on instr_count (99 vs 100)")

    def test_failure_in_native_yaml_fails_a_cook_pass(self):
        for text, reason in (
            (
                "exit_cause: SUCCESS\ninstr_count: 0x64\nmismatches_count: 0x3\n",
                "3 mismatch",
            ),
            (
                "exit_cause: SUCCESS\ninstr_count: 0x0\nmismatches_count: 0x0\n",
                "no instruction",
            ),
            (
                "exit_cause: MISMATCH\ninstr_count: 0x64\nmismatches_count: 0x0\n",
                "MISMATCH",
            ),
        ):
            with self.subTest(reason=reason):
                ws, test = self.broken(yaml_text=text)
                summary = ws.summarize()
                self.assertEqual(self.case_of(summary, test)["verdict"], "fail")
                self.assert_not_pass(summary, "fail", reason)

    def test_clean_native_yaml_does_not_override_a_cook_failure(self):
        ws, test = self.broken(status="fail")
        self.assertTrue((ws.run_dir(test) / rs.NATIVE_YAML).is_file())
        summary = ws.summarize()
        self.assertEqual(self.case_of(summary, test)["verdict"], "fail")
        self.assert_not_pass(summary, "fail", "Cook status")

    def test_self_check_needs_no_native_yaml(self):
        ws = self.workspace("rv64")
        self.assertFalse(list(ws.root.rglob(rs.NATIVE_YAML)))
        summary = ws.summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertIsNone(summary["cases"][0]["native"])

    def test_missing_simulation_log_is_unproven(self):
        ws, test = self.broken()
        (ws.run_dir(test) / "testharness.log").unlink()
        self.assert_unproven(ws, test, "no simulation log")

    def test_missing_or_empty_report_is_incomplete(self):
        for report in rs.REPORTS:
            for empty in (False, True):
                with self.subTest(report=report.name, empty=empty):
                    ws = self.workspace("rv64")
                    ws.merge_pipeline()
                    if empty:
                        (ws.root / report).write_text("")
                    else:
                        (ws.root / report).unlink()
                    summary = ws.summarize()
                    self.assertEqual(summary["verdict"], "incomplete")
                    self.assertIn(
                        f"no unified Cook report {report.as_posix()}",
                        summary["reasons"],
                    )

    def test_unrecorded_commit_is_not_a_pass(self):
        for text in ("", "main\n"):
            with self.subTest(text=text):
                ws = self.workspace("rv64")
                (ws.root / "ci-results" / "source-revision.txt").write_text(text)
                summary = ws.summarize()
                self.assertEqual(summary["verdict"], "incomplete")
                self.assertIsNone(summary["source"]["dut_sha"])

    def test_other_commit_than_the_planned_one_is_not_a_pass(self):
        ws = self.workspace("rv64")
        ws.merge_pipeline()
        good = rs.summarize(
            ws.root, ws.profile, regression_outcome="success", expect_sha=SHA
        )
        self.assertEqual(good["verdict"], "pass", good["reasons"])
        bad = rs.summarize(
            ws.root, ws.profile, regression_outcome="success", expect_sha="f" * 40
        )
        self.assertEqual(bad["verdict"], "incomplete")
        self.assertIn(f"not the planned {'f' * 40}", bad["reasons"][0])


class UnifiedReportTest(RepoRootTest):
    """Cook's unified report (pipeline_report.yml) is evidence, not a file
    that only has to exist: it must agree with the reports it merged."""

    def workspace(self, profile="rv32-scalar"):
        return Workspace(self.fresh(), profile)

    def assert_verdict(self, ws, verdict, reason):
        summary = ws.summarize()
        self.assertEqual(summary["verdict"], verdict, summary["reasons"])
        self.assertTrue(
            any(reason in text for text in summary["reasons"]), summary["reasons"]
        )
        self.assertIsNone(summary["cook_jobs"])
        return summary

    def test_report_merged_from_the_tree_passes(self):
        for profile in ("rv32-scalar", "rv64"):
            with self.subTest(profile=profile):
                ws = self.workspace(profile)
                report = ws.merge_pipeline()
                summary = ws.summarize()
                self.assertEqual(summary["verdict"], "pass", summary["reasons"])
                self.assertEqual(
                    summary["cook_jobs"],
                    {"passed": len(report["jobs"]), "total": len(report["jobs"])},
                )
                # Run reports are children of batch reports, as in Cook.
                self.assertTrue(any(job.get("children") for job in report["jobs"]))

    def test_reported_failure_fails_clean_tests(self):
        "A failure the report shows fails the profile, whatever the tests say."
        ws = self.workspace()
        jobs = ws.pipeline()["jobs"]
        ws.merge_pipeline(
            status="fail",
            jobs_pass=0,
            label=f"0/{len(jobs)} PASS",
            jobs=[dict(job, status="fail") for job in jobs],
        )
        summary = ws.summarize()
        self.assertEqual(summary["counts"]["failed"], 0)
        self.assertEqual(summary["verdict"], "fail", summary["reasons"])
        self.assertTrue(any("Cook's unified report" in r for r in summary["reasons"]))

    def test_status_fail_alone_is_a_failure(self):
        "The repro of the review: only status and counts edited to 0/N."
        ws = self.workspace()
        jobs = ws.pipeline()["jobs"]
        ws.merge_pipeline(status="fail", jobs_pass=0, label=f"0/{len(jobs)} PASS")
        self.assert_verdict(ws, "fail", "Cook's unified report: 'fail'")

    def test_consistent_failure_is_recorded_with_its_counts(self):
        "A job that failed outside the planned tests, such as a compilation."
        ws = self.workspace()
        compiled = next((ws.root / "build").glob("*/compile/*/cook_report.yml"))
        dump(compiled, {"status": "fail", "context": {}})
        summary = ws.summarize()
        self.assertEqual(summary["counts"]["failed"], 0)
        self.assertEqual(summary["verdict"], "fail", summary["reasons"])
        jobs = summary["cook_jobs"]
        self.assertEqual(jobs["passed"], jobs["total"] - 1)

    def test_corrupt_or_empty_report_is_incomplete(self):
        for text, reason in (
            ("jobs: [unclosed\n", "unreadable unified Cook report"),
            ("- a list\n", "unreadable unified Cook report"),
            ("status: pass\njobs_pass: 3\njobs_total: 3\n", "lists no job"),
            ("status: pass\njobs: []\n", "lists no job"),
        ):
            with self.subTest(text=text):
                ws = self.workspace()
                ws.merge_pipeline()
                (ws.root / rs.PIPELINE).write_text(text)
                self.assert_verdict(ws, "incomplete", reason)

    def test_report_of_another_commit_is_incomplete(self):
        other = "f" * 40
        for change in (
            {"sha": other},
            {"env": {"cva6": {"sha": other}}},
            {"sha": None},
        ):
            with self.subTest(change=change):
                ws = self.workspace()
                ws.merge_pipeline(**change)
                self.assert_verdict(ws, "incomplete", "not the tested")

    # env values of any type, and the reason each one gives.
    MALFORMED_ENV = (
        ("f" * 40, "env is not a mapping (str)"),
        (["x"], "env is not a mapping (list)"),
        (7, "env is not a mapping (int)"),
        ({"cva6": "f" * 40}, "env.cva6 is not a mapping (str)"),
        ({"cva6": ["x"]}, "env.cva6 is not a mapping (list)"),
        ({"cva6": 7}, "env.cva6 is not a mapping (int)"),
        ({"cva6": True}, "env.cva6 is not a mapping (bool)"),
        ({"cva6": None}, "env.cva6.sha is None, not the tested"),
        ({"branch": "topic"}, "env.cva6.sha is None, not the tested"),
        ({"cva6": {"sha": 7}}, "env.cva6.sha is 7, not the tested"),
        ({"cva6": {"sha": ["x"]}}, "env.cva6.sha is ['x'], not the tested"),
    )

    def test_malformed_env_is_incomplete_with_its_reason(self):
        "A type error in the report is a reason, never a crash or a pass."
        for env, reason in self.MALFORMED_ENV:
            with self.subTest(env=env):
                ws = self.workspace()
                ws.merge_pipeline(env=env)
                self.assert_verdict(ws, "incomplete", reason)

    def test_malformed_env_keeps_a_reported_failure(self):
        for env, reason in self.MALFORMED_ENV:
            with self.subTest(env=env):
                ws = self.workspace()
                jobs = ws.pipeline()["jobs"]
                ws.merge_pipeline(
                    env=env, status="fail", jobs_pass=0, label=f"0/{len(jobs)} PASS"
                )
                summary = self.assert_verdict(ws, "fail", reason)
                self.assertTrue(
                    any(
                        "Cook's unified report: 'fail'" in r for r in summary["reasons"]
                    )
                )

    def test_any_type_in_a_report_field_is_judged(self):
        "Each field of a passing report set to any other type: never a pass."
        for field in ("sha", "status", "jobs_pass", "jobs_total", "jobs", "env"):
            for value in ("x", ["x"], {"x": 1}, 7, True, None):
                with self.subTest(field=field, value=value):
                    ws = self.workspace()
                    ws.merge_pipeline(**{field: value})
                    summary = ws.summarize()
                    # Without env the report names its commit in sha only.
                    expected = (
                        "pass" if (field, value) == ("env", None) else "incomplete"
                    )
                    self.assertEqual(summary["verdict"], expected, summary["reasons"])

    def test_inconsistent_counts_are_incomplete(self):
        for change, reason in (
            ({"jobs_total": 99}, "counts 99 jobs"),
            ({"jobs_pass": 1}, "counts 1 passing jobs"),
            ({"jobs_pass": "all"}, "passing jobs"),
            ({"status": "green"}, "status 'green'"),
            ({"status": None}, "status None"),
        ):
            with self.subTest(change=change):
                ws = self.workspace()
                ws.merge_pipeline(**change)
                self.assert_verdict(ws, "incomplete", reason)

    def test_report_must_cover_every_cook_report(self):
        ws = self.workspace()
        ws.merge_pipeline()
        dump(ws.root / "build" / "extra" / "cook_report.yml", {"status": "pass"})
        self.assert_verdict(ws, "incomplete", "missing from the unified report")

        ws = self.workspace()
        report = ws.pipeline()
        report["jobs"].append(
            {"report_path": "build/gone/cook_report.yml", "status": "pass"}
        )
        ws.merge_pipeline(
            jobs=report["jobs"],
            jobs_total=len(report["jobs"]),
            jobs_pass=len(report["jobs"]),
        )
        self.assert_verdict(ws, "incomplete", "not delivered")

        ws = self.workspace()
        report = ws.pipeline()
        report["jobs"].append(dict(report["jobs"][0]))
        ws.merge_pipeline(
            jobs=report["jobs"],
            jobs_total=len(report["jobs"]),
            jobs_pass=len(report["jobs"]),
        )
        self.assert_verdict(ws, "incomplete", "listed twice")

    def test_status_contradicting_a_merged_report_is_incomplete(self):
        "The unified report says pass for a report whose file does not."
        for child in (False, True):
            with self.subTest(child=child):
                ws = self.workspace()
                ws.merge_pipeline()
                if child:
                    _, test = ws.first()
                    path = ws.run_dir(test) / "cook_report.yml"
                    data = yaml.safe_load(path.read_text())
                    data["status"] = "skipped"
                    dump(path, data)
                else:
                    path = next((ws.root / "build").glob("*/compile/*/cook_report.yml"))
                    dump(path, {"status": "skipped", "context": {}})
                summary = ws.summarize()
                self.assertNotEqual(summary["verdict"], "pass")
                self.assertTrue(
                    any("disagrees with 1 report" in r for r in summary["reasons"]),
                    summary["reasons"],
                )

    def test_self_check_needs_no_tandem_report(self):
        ws = self.workspace("rv64")
        ws.merge_pipeline()
        self.assertFalse(list(ws.root.rglob(rs.NATIVE_YAML)))
        self.assertEqual(ws.summarize()["verdict"], "pass")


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

    def test_unproven_needs_schema_2(self):
        summary = Workspace(self.fresh(), "rv32-scalar").summarize()
        summary["cases"][0]["verdict"] = "unproven"
        summary["counts"].update(passed=7, unproven=1)
        summary["verdict"] = "incomplete"
        rs.validate(summary)
        summary["schema_version"] = 1
        with self.assertRaises(ValueError):
            rs.validate(summary)

    def test_pass_needs_a_passing_unified_report_from_schema_3(self):
        for jobs in (None, {"passed": 6, "total": 7}, {"passed": 0, "total": 0}):
            with self.subTest(jobs=jobs):
                summary = self.summary()
                summary["cook_jobs"] = jobs
                with self.assertRaises(ValueError):
                    rs.validate(summary)
                summary["schema_version"] = 2  # summaries of earlier runs
                rs.validate(summary)

    def test_pass_without_commit_is_rejected(self):
        summary = self.summary()
        summary["source"]["dut_sha"] = None
        with self.assertRaises(ValueError):
            rs.validate(summary)
        summary["schema_version"] = 1  # summaries of earlier runs stay readable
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
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "pass", result["reasons"])
        self.assertEqual(result["dut_sha"], SHA)

    def test_missing_profile_is_not_a_pass(self):
        plan = self.plan()
        for entry in plan["include"][1:]:
            self.write(entry["profile"], entry["artifact"])
        result = rs.aggregate(plan, self.tmp / "artifacts", "failure", SHA)
        self.assertEqual(result["verdict"], "incomplete")

    def test_failed_profile_fails_the_run(self):
        plan = self.plan()
        for index, entry in enumerate(plan["include"]):
            change = {"verdict": "fail"} if index == 0 else {}
            self.write(entry["profile"], entry["artifact"], **change)
        result = rs.aggregate(plan, self.tmp / "artifacts", "failure", SHA)
        self.assertEqual(result["verdict"], "fail")

    def test_cancelled_matrix_is_not_a_pass(self):
        plan = self.plan()
        for entry in plan["include"]:
            self.write(entry["profile"], entry["artifact"])
        result = rs.aggregate(plan, self.tmp / "artifacts", "cancelled", SHA)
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
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "fail")

    def write_all(self, plan, **change):
        for entry in plan["include"]:
            path = self.write(entry["profile"], entry["artifact"])
            summary = json.loads(path.read_text())
            for key, value in change.items():
                if key == "dut_sha":
                    summary["source"]["dut_sha"] = value
                else:
                    summary[key] = value
            path.write_text(json.dumps(summary))

    def test_same_wrong_commit_everywhere_is_rejected(self):
        plan = self.plan()
        self.write_all(plan, dut_sha="f" * 40)
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "fail")
        self.assertIsNone(result["dut_sha"])
        self.assertTrue(all(p["status"] == "fail" for p in result["profiles"]))
        self.assertIn(f"not the planned {SHA}", result["reasons"][0])

    def test_no_commit_anywhere_is_rejected(self):
        # Earlier summaries without a commit are still read, and rejected here.
        plan = self.plan()
        self.write_all(plan, dut_sha=None, schema_version=1)
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "fail", result["reasons"])
        self.assertIn("an unrecorded commit", result["reasons"][0])

    def test_passing_summary_without_commit_is_invalid(self):
        plan = self.plan()
        self.write_all(plan, dut_sha=None)
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "incomplete", result["reasons"])
        self.assertTrue(all(p["status"] == "missing" for p in result["profiles"]))

    def test_plan_without_a_commit_is_rejected(self):
        plan = self.plan()
        self.write_all(plan)
        for sha in ("", None, "main"):
            with self.subTest(sha=sha):
                result = rs.aggregate(plan, self.tmp / "artifacts", "success", sha)
                self.assertNotEqual(result["verdict"], "pass")

    def test_other_mode_or_run_is_rejected(self):
        plan = self.plan()
        self.write_all(plan)
        entries = json.loads(json.dumps(plan))
        entries["include"][0]["mode"] = "self-check"
        result = rs.aggregate(entries, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "fail")
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA, (7, 1))
        self.assertEqual(result["verdict"], "fail")
        self.assertIn("another run", result["reasons"][0])

    def test_aggregate_cli_needs_the_plan_commit(self):
        plan = self.plan()
        self.write_all(plan)
        out = io.StringIO()
        args = ["aggregate", "--plan", json.dumps(plan), "--artifacts"]
        args += [str(self.tmp / "artifacts"), "--execute-result", "success"]
        args += ["--output", str(self.tmp / "run.json")]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with self.assertRaises(SystemExit):
                rs.main(args)
            self.assertEqual(rs.main([*args, "--expect-sha", SHA]), 0)
            self.assertEqual(rs.main([*args, "--expect-sha", "f" * 40]), 1)
        rs.validate_run(json.loads((self.tmp / "run.json").read_text()))


if __name__ == "__main__":
    unittest.main()

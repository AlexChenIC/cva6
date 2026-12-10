# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Evidence checks of the tier regressions on synthetic Cook reports.

Every report here is a fixture: no simulation runs. Run from the repository
root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
import regression_summary as rs
from prepare_testlists import REGRESSION_CONFIG, matrix

# The DUT the fixtures tested, and the launcher: another commit on purpose.
SHA = "0123456789abcdef0123456789abcdef01234567"
LAUNCHER = "89abcdef0123456789abcdef0123456789abcdef"
RUN = {"run_id": 100, "run_attempt": 1, "event": "workflow_dispatch"}
RUN_ENV = {
    "GITHUB_RUN_ID": "100",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_SHA": LAUNCHER,
    "GITHUB_REF": "refs/heads/topic",
    "GITHUB_REPOSITORY": "owner/cva6",
}
# Set by the workflows; a test sets them itself when it needs them.
WORKFLOW_ENV = (
    "PR_NUMBER",
    "PR_BASE_SHA",
    "PR_HEAD_SHA",
    "TIER_TRIGGER",
    "DUT_REF",
)


def fixture_env(**extra):
    "The environment of a matrix job of run RUN, without the caller's GitHub one."
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GITHUB_") and key not in WORKFLOW_ENV
    }
    env.update(RUN_ENV)
    env.update(extra)
    return env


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
        if isinstance(rows, dict):
            rows = [{"test": test, "status": status} for test, status in rows.items()]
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
                        "data": rows,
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

    def summarize(self, outcome="success", expect=None, sha=SHA):
        if not self.merged:
            dump(self.root / rs.PIPELINE, self.pipeline())
        return rs.validate(
            rs.summarize(
                self.root,
                self.profile,
                regression_outcome=outcome,
                expect_target=expect,
                expect_sha=sha,
            )
        )


class RepoRootTest(unittest.TestCase):
    """Testlist sources are read from the repository root, like in CI, in the
    environment of one matrix job of run RUN."""

    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.environ = mock.patch.dict(os.environ, fixture_env(), clear=True)
        self.environ.start()

    def tearDown(self):
        self.environ.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def fresh(self):
        "A new empty workspace directory."
        return Path(tempfile.mkdtemp(dir=self.tmp))


class RawBatchTest(RepoRootTest):
    def batch_fixture(self):
        ws = Workspace(self.fresh(), "rv64")
        suite, test = ws.first()
        rows = [{"test": t, "status": "pass"} for t in ws.plan[suite]]
        return ws, suite, test, rows

    def test_conflicting_rows_fail_in_either_order(self):
        for statuses in (("fail", "pass"), ("pass", "fail")):
            with self.subTest(statuses=statuses):
                ws, suite, test, rows = self.batch_fixture()
                duplicates = [{"test": test, "status": s} for s in statuses]
                ws.batch(suite, duplicates + rows[1:])
                summary = ws.summarize()
                case = next(c for c in summary["cases"] if c["test"] == test)
                self.assertEqual(summary["verdict"], "fail")
                self.assertEqual(case["verdict"], "fail")
                self.assertTrue(
                    any("duplicate" in r and test in r for r in summary["reasons"])
                )

    def test_duplicate_pass_rows_are_unproven(self):
        ws, suite, test, rows = self.batch_fixture()
        ws.batch(suite, [rows[0], *rows])
        summary = ws.summarize()
        case = next(c for c in summary["cases"] if c["test"] == test)
        self.assertEqual(summary["verdict"], "incomplete")
        self.assertEqual(case["verdict"], "unproven")
        self.assertTrue(any("duplicate" in r and test in r for r in summary["reasons"]))

    def test_second_results_table_cannot_hide_a_failed_row(self):
        ws, suite, test, _ = self.batch_fixture()
        path = (
            ws.root
            / "build"
            / ws.target
            / "simulation"
            / f"testharness_verilator_{ws.profile}-{suite}"
            / "cook_report.yml"
        )
        batch = rs.read_yaml(path)
        batch["metrics"].append(
            {"name": "Test results", "data": [{"test": test, "status": "fail"}]}
        )
        dump(path, batch)
        summary = ws.summarize()
        self.assertEqual(summary["verdict"], "fail")
        self.assertTrue(any("multiple Test results" in r for r in summary["reasons"]))

    def test_extra_row_is_diagnosed_and_its_failure_is_preserved(self):
        for status, verdict in (("pass", "incomplete"), ("fail", "fail")):
            with self.subTest(status=status):
                ws, suite, _, rows = self.batch_fixture()
                ws.batch(suite, rows + [{"test": "other", "status": status}])
                summary = ws.summarize()
                self.assertEqual(summary["verdict"], verdict)
                self.assertTrue(
                    any("unplanned" in r and "other" in r for r in summary["reasons"])
                )

    def test_bad_row_identity_is_diagnosed(self):
        for status, verdict in (("pass", "incomplete"), ("fail", "fail")):
            with self.subTest(status=status):
                ws, suite, _, rows = self.batch_fixture()
                ws.batch(suite, [{"test": [], "status": status}] + rows[1:])
                summary = ws.summarize()
                self.assertEqual(summary["verdict"], verdict)
                self.assertTrue(any("test identity" in r for r in summary["reasons"]))

    def test_raw_failure_survives_missing_run_report(self):
        ws, suite, test, rows = self.batch_fixture()
        ws.batch(suite, [{"test": test, "status": "fail"}, *rows])
        (ws.run_dir(test) / "cook_report.yml").unlink()
        summary = ws.summarize()
        self.assertEqual(summary["verdict"], "fail")
        self.assertTrue(any("fail" in r and test in r for r in summary["reasons"]))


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
        source = summary["source"]
        self.assertEqual((source["dut_sha"], source["expected_sha"]), (SHA, SHA))
        self.assertEqual({k: source[k] for k in rs.RUN_KEYS}, RUN)

    def test_complete_self_check_run_passes(self):
        summary = self.workspace("rv64").summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(summary["mode"], "self-check")
        self.assertIsNone(summary["cases"][0]["compared"])
        self.assertTrue(all(case["tohost"] for case in summary["cases"]))

    def test_launcher_is_recorded_apart_from_the_dut(self):
        "A launcher on another commit is recorded; the DUT is what is judged."
        summary = self.workspace("rv64").summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(summary["source"]["launcher"]["sha"], LAUNCHER)
        self.assertNotEqual(summary["source"]["launcher"]["sha"], SHA)
        self.assertIsNone(summary["source"]["pull_request"])

    def test_pull_request_merge_is_recorded_with_base_and_head(self):
        base, head = "a" * 40, "b" * 40
        os.environ.update(
            PR_NUMBER="42",
            PR_BASE_SHA=base,
            PR_HEAD_SHA=head,
            GITHUB_EVENT_NAME="pull_request",
        )
        summary = self.workspace("rv64").summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(
            summary["source"]["pull_request"],
            {"number": 42, "base_sha": base, "head_sha": head},
        )
        self.assertEqual(summary["source"]["event"], "pull_request")

    def test_without_run_identity_is_incomplete(self):
        for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_EVENT_NAME"):
            with self.subTest(missing=name), mock.patch.dict(os.environ):
                del os.environ[name]
                summary = self.workspace("rv64").summarize()
                self.assertEqual(summary["verdict"], "incomplete")
                self.assertTrue(
                    any("no GitHub run identity" in r for r in summary["reasons"])
                )

    def test_expected_commit_must_be_a_full_sha(self):
        for sha in ("", None, "main", SHA[:12], SHA.upper()):
            with self.subTest(sha=sha):
                summary = self.workspace("rv64").summarize(sha=sha)
                self.assertEqual(summary["verdict"], "incomplete")
                self.assertIsNone(summary["source"]["expected_sha"])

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

    def test_missing_comparison_count_is_incomplete(self):
        self.assert_not_pass(
            self.live_case(instr_count=None), "incomplete", "instr_count"
        )

    def test_mismatch_fails(self):
        self.assert_not_pass(self.live_case(mismatches_count=1), "fail", "mismatches")

    def test_malformed_mismatch_counts_are_incomplete(self):
        # The shared analyzer accepts -1 and false; the gate must not.
        for value in (-1, False, None, "many"):
            with self.subTest(value=value):
                self.assert_not_pass(
                    self.live_case(mismatches_count=value), "incomplete", "mismatches"
                )

    def test_tandem_end_other_than_success_fails(self):
        self.assert_not_pass(self.live_case(exit_cause="TIMEOUT"), "fail", "exit cause")
        self.assert_not_pass(self.live_case(exit_code=3), "fail", "exit code 3")
        self.assert_not_pass(
            self.live_case(exit_code="unknown"), "incomplete", "exit code"
        )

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

    def test_failed_step_fails_and_a_step_that_did_not_end_is_incomplete(self):
        "A runner that exited non-zero is a known failure, even on clean reports."
        for outcome, verdict in (
            ("failure", "fail"),
            ("cancelled", "incomplete"),
            ("skipped", "incomplete"),
            ("", "incomplete"),
        ):
            with self.subTest(outcome=outcome):
                ws = Workspace(self.fresh(), "rv64")
                summary = ws.summarize(outcome=outcome)
                self.assertEqual(summary["verdict"], verdict)
                self.assertTrue(any("regression step" in r for r in summary["reasons"]))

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
                "exit_cause: SUCCESS\nexit_code: 3\ninstr_count: 0x64\nmismatches_count: 0\n",
                "exit code 3",
            ),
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

    def test_other_commit_than_the_expected_one_is_not_a_pass(self):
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
        self.assertIn(f"not the expected {'f' * 40}", bad["reasons"][0])

    def test_planned_value_is_never_copied_as_the_tested_one(self):
        "The tested commit is read from the checkout record, not from the plan."
        ws = self.workspace("rv64")
        (ws.root / "ci-results" / "source-revision.txt").unlink()
        summary = ws.summarize(sha=SHA)
        self.assertEqual(summary["verdict"], "incomplete")
        self.assertIsNone(summary["source"]["dut_sha"])
        self.assertEqual(summary["source"]["expected_sha"], SHA)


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
        "Only status and counts edited to 0/N."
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
    def summary(self, profile="rv64"):
        return Workspace(self.fresh(), profile).summarize()

    def test_pass_with_failed_case_is_rejected(self):
        summary = self.summary()
        summary["cases"][0]["verdict"] = "fail"
        with self.assertRaises(ValueError):
            rs.validate(summary)

    def test_bad_values_are_rejected(self):
        for field, value in (
            ("schema", "other"),
            ("schema_version", 3),
            ("schema_version", 4.0),
            ("schema_version", True),
            ("verdict", "green"),
            ("profile", "<script>"),
        ):
            with self.subTest(field=field, value=value):
                summary = self.summary()
                summary[field] = value
                with self.assertRaises(ValueError):
                    rs.validate(summary)
        summary = self.summary()
        summary["cases"][0]["test"] = "../escape"
        with self.assertRaises(ValueError):
            rs.validate(summary)
        for field in ("dut_sha", "expected_sha"):
            with self.subTest(field=field):
                summary = self.summary()
                summary["source"][field] = "main"
                with self.assertRaises(ValueError):
                    rs.validate(summary)

    def test_counted_unproven_case_is_valid(self):
        summary = self.summary("rv32-scalar")
        summary["cases"][0]["verdict"] = "unproven"
        summary["counts"].update(passed=7, unproven=1)
        summary["verdict"] = "incomplete"
        rs.validate(summary)
        summary["counts"].update(passed=8, unproven=0)
        with self.assertRaises(ValueError):
            rs.validate(summary)

    def test_counts_must_agree_with_the_cases(self):
        for change in (
            {"executed": 1},
            {"missing": 1},
            {"failed": 1},
            {"planned": 3},
        ):
            with self.subTest(change=change):
                summary = self.summary()
                summary["counts"].update(change)
                with self.assertRaises(ValueError):
                    rs.validate(summary)

    def test_duplicate_case_is_rejected(self):
        summary = self.summary()
        summary["cases"][1] = dict(summary["cases"][0])
        with self.assertRaises(ValueError) as caught:
            rs.validate(summary)
        self.assertIn("listed twice", str(caught.exception))

    def test_pass_needs_a_passing_unified_report(self):
        for jobs in (None, {"passed": 6, "total": 7}, {"passed": 0, "total": 0}):
            with self.subTest(jobs=jobs):
                summary = self.summary()
                summary["cook_jobs"] = jobs
                with self.assertRaises(ValueError):
                    rs.validate(summary)

    def test_pass_needs_the_expected_tested_commit(self):
        for change in (
            {"dut_sha": None},
            {"expected_sha": None},
            {"expected_sha": "f" * 40},
        ):
            with self.subTest(change=change):
                summary = self.summary()
                summary["source"].update(change)
                with self.assertRaises(ValueError):
                    rs.validate(summary)

    def test_pass_needs_the_run_that_produced_it(self):
        for key, value in (
            ("run_id", None),
            ("run_attempt", 0),
            ("run_attempt", True),
            ("event", ""),
        ):
            with self.subTest(key=key, value=value):
                summary = self.summary()
                summary["source"][key] = value
                with self.assertRaises(ValueError):
                    rs.validate(summary)


class MalformedEvidenceTest(RepoRootTest):
    def test_summarize_writes_diagnostics_and_preserves_known_failure(self):
        for location, field, value, reason in (
            ("compile", "context", "bad", "compile context"),
            ("run", "context", ["bad"], "run context"),
            ("run", "metrics", 17, "Tandem report metrics"),
            ("runner", "metrics", 17, "runner metrics"),
        ):
            for failed in (False, True):
                with self.subTest(location=location, field=field, failed=failed):
                    ws = Workspace(self.fresh(), "rv32-scalar")
                    _, test = ws.first()
                    build = ws.root / "build"
                    directory = {
                        "compile": build / ws.target / "compile" / test,
                        "run": ws.run_dir(test),
                        "runner": build / "tier-regression" / ws.profile,
                    }[location]
                    path = directory / "cook_report.yml"
                    report = rs.read_yaml(path)
                    report[field] = value
                    dump(path, report)
                    if failed:
                        (ws.run_dir(test) / "testharness.log").write_text(
                            "simulation failed\n"
                        )
                    ws.merge_pipeline()
                    (ws.root / "verif").symlink_to(
                        ROOT / "verif", target_is_directory=True
                    )
                    with (
                        contextlib.chdir(ws.root),
                        contextlib.redirect_stdout(io.StringIO()),
                    ):
                        rc = rs.main(
                            [
                                "summarize",
                                "--profile",
                                ws.profile,
                                "--expect-sha",
                                SHA,
                                "--regression-outcome",
                                "success",
                            ]
                        )
                    self.assertEqual(rc, 0)
                    summary = rs.validate(
                        json.loads((ws.root / rs.SUMMARY_PATH).read_text())
                    )
                    self.assertEqual(
                        summary["verdict"], "fail" if failed else "incomplete"
                    )
                    case = next(c for c in summary["cases"] if c["test"] == test)
                    reasons = summary["reasons"] + case["reasons"]
                    self.assertTrue(any(reason in r for r in reasons), reasons)
                    if failed:
                        self.assertTrue(
                            any("tohost" in r for r in case["reasons"]), case
                        )

    def test_unreadable_cook_report_preserves_native_failure(self):
        ws = Workspace(self.fresh(), "rv32-scalar")
        _, test = ws.first()
        ws.merge_pipeline()
        (ws.run_dir(test) / "cook_report.yml").write_bytes(b"\xff")
        dump(ws.run_dir(test) / rs.NATIVE_YAML, {"mismatches_count": 1})
        summary = ws.summarize()
        self.assertEqual(summary["verdict"], "fail", summary["reasons"])
        case = next(c for c in summary["cases"] if c["test"] == test)
        self.assertTrue(
            any("no readable Cook run report" in r for r in case["reasons"])
        )
        self.assertTrue(
            any("native tandem YAML: 1 mismatch" in r for r in case["reasons"])
        )

    def test_bad_pipeline_keeps_failure_in_build_report(self):
        ws = Workspace(self.fresh(), "rv64")
        ws.merge_pipeline(jobs="invalid")
        _, test = ws.first()
        path = ws.root / "build" / ws.target / "compile" / test / "cook_report.yml"
        dump(path, {"context": "bad", "status": "fail"})
        summary = ws.summarize()
        self.assertEqual(summary["verdict"], "fail", summary["reasons"])
        self.assertTrue(any("lists no job" in r for r in summary["reasons"]))
        self.assertTrue(any(path.parent.name in r for r in summary["reasons"]))


class GateAndAggregateTest(RepoRootTest):
    def write(self, profile, artifact, **change):
        summary = Workspace(self.fresh(), profile).summarize()
        summary.update(change)
        path = self.tmp / "artifacts" / artifact / rs.SUMMARY_PATH
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(summary))
        return path

    def edit(self, path, change):
        summary = json.loads(path.read_text())
        change(summary)
        path.write_text(json.dumps(summary))

    def write_all(self, plan, **change):
        paths = []
        for entry in plan["include"]:
            path = self.write(entry["profile"], entry["artifact"])
            summary = json.loads(path.read_text())
            for key, value in change.items():
                if key in ("dut_sha", "expected_sha", *rs.RUN_KEYS):
                    summary["source"][key] = value
                else:
                    summary[key] = value
            path.write_text(json.dumps(summary))
            paths.append(path)
        return paths

    def aggregate(self, plan, result="success", sha=SHA, run=None):
        return rs.aggregate(
            plan, self.tmp / "artifacts", result, sha, RUN if run is None else run
        )

    def gate(self, path, profile="rv64", target=None, sha=SHA):
        if target is None:
            target = REGRESSION_CONFIG["profiles"][profile]["target"]
        with contextlib.redirect_stdout(io.StringIO()):
            return rs.main(
                [
                    "gate",
                    "--summary",
                    str(path),
                    "--expect-profile",
                    profile,
                    "--expect-target",
                    target,
                    "--expect-sha",
                    sha,
                ]
            )

    @staticmethod
    def drop_case(summary):
        "A passing summary that silently leaves out one planned test."
        summary["cases"].pop()
        for key in ("planned", "executed", "passed"):
            summary["counts"][key] -= 1

    @staticmethod
    def rename_case(summary):
        summary["cases"][-1]["test"] = "another_test_0"

    def test_gate_exit_codes(self):
        good = self.write("rv64", "good")
        self.assertEqual(self.gate(good), 0)
        bad = self.write("rv32-scalar", "bad", verdict="incomplete")
        self.assertEqual(self.gate(bad, profile="rv32-scalar"), 1)
        self.assertEqual(self.gate(self.tmp / "missing.json"), 1)

    def test_testharness_log_verdicts_at_both_gates(self):
        for entry in matrix("tier2")["include"]:
            profile = entry["profile"]
            if profile not in ("tier2-rv64", "tier2-rv32-scalar"):
                continue
            ws = Workspace(self.fresh(), profile)
            suite, test = ws.first()
            log = ws.run_dir(test) / "testharness.log"
            success = log.read_text()
            failure = "*** FAILED *** (tohost = 3) after 1001 cycles\n"
            path = self.tmp / "artifacts" / entry["artifact"] / rs.SUMMARY_PATH
            path.parent.mkdir(parents=True)
            for label, text, verdict in (
                ("success only", success, "pass"),
                (
                    "ordinary diagnostics",
                    "UVM_ERROR_COUNT=0, 0 failed checks\n" + success,
                    "pass",
                ),
                ("success then failure", success + failure, "fail"),
                ("failure then success", failure + success, "fail"),
            ):
                with self.subTest(profile=profile, log=label):
                    log.write_text(text)
                    summary = ws.summarize()
                    case = next(
                        c
                        for c in summary["cases"]
                        if (c["suite"], c["test"]) == (suite, test)
                    )
                    path.write_text(json.dumps(summary))
                    gate = self.gate(path, profile=profile)
                    run = self.aggregate({"include": [entry]})
                    self.assertEqual(
                        (case["verdict"], summary["verdict"], gate, run["verdict"]),
                        (verdict, verdict, int(verdict == "fail"), verdict),
                    )
                    if verdict == "fail":
                        self.assertIn("*** FAILED ***", " ".join(case["reasons"]))

    def test_other_explicit_cook_log_failure_markers(self):
        ws = Workspace(self.fresh(), "rv64")
        _, test = ws.first()
        log = ws.run_dir(test) / "testharness.log"
        success = log.read_text()
        for marker in ("SIMULATION FAILED", "[FAILED]", "UVM_ERROR", "UVM_FATAL"):
            with self.subTest(marker=marker):
                log.write_text(success + marker + "\n")
                summary = ws.summarize()
                case = next(c for c in summary["cases"] if c["test"] == test)
                self.assertEqual(
                    (case["verdict"], summary["verdict"]), ("fail", "fail")
                )
                self.assertIn(marker, " ".join(case["reasons"]))

    def test_gate_needs_the_summary_of_this_run(self):
        good = self.write("rv64", "good")
        for name, value in (
            ("GITHUB_RUN_ID", "101"),
            ("GITHUB_RUN_ATTEMPT", "2"),
            ("GITHUB_EVENT_NAME", "schedule"),
        ):
            with self.subTest(name=name), mock.patch.dict(os.environ, {name: value}):
                self.assertEqual(self.gate(good), 1)
        with mock.patch.dict(os.environ):
            del os.environ["GITHUB_RUN_ID"]
            self.assertEqual(self.gate(good), 1)

    def test_gate_checks_the_callers_profile_target_and_dut(self):
        path = self.write("rv32-scalar", "tier1-regression-fpga_linux_cv32a6")
        # Every check sees the same summary and GitHub run, attempt and event.
        self.assertEqual(self.gate(path, profile="rv32-scalar"), 0)
        for profile, target, sha in (
            ("rv32-scalar", "summit_titlis", SHA),
            ("rv32-superscalar", "fpga_linux_cv32a6", SHA),
            ("rv32-superscalar", "summit_titlis", SHA),
            ("rv32-scalar", "fpga_linux_cv32a6", LAUNCHER),
        ):
            with self.subTest(profile=profile, target=target, sha=sha):
                self.assertEqual(self.gate(path, profile, target, sha), 1)

    def test_gate_needs_exactly_the_planned_tests(self):
        for change in (self.drop_case, self.rename_case):
            with self.subTest(change=change.__name__):
                path = self.write("rv64", change.__name__)
                self.edit(path, change)
                rs.validate(json.loads(path.read_text()))  # well formed, still
                self.assertEqual(self.gate(path), 1)

    def test_all_profiles_pass(self):
        for tier in ("tier1", "tier2"):
            with self.subTest(tier=tier), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                plan = matrix(tier)
                self.write_all(plan)
                result = self.aggregate(plan)
                self.assertEqual(result["verdict"], "pass", result["reasons"])
                self.assertEqual((result["dut_sha"], result["tier"]), (SHA, tier))
                self.assertEqual(result["run"], RUN)
                planned = sum(
                    p["summary"]["counts"]["planned"] for p in result["profiles"]
                )
                self.assertEqual(planned, {"tier1": 18, "tier2": 34}[tier])

    def test_gate_and_aggregate_reject_contradictory_live_pass(self):
        plan = matrix("tier2")
        path = self.write_all(plan)[0]
        profile = plan["include"][0]["profile"]
        original = path.read_text()
        summary = json.loads(original)
        summary["cases"][0].update(compared=0, mismatches=1)
        summary["totals"]["mismatches"] = 1
        path.write_text(json.dumps(summary))
        self.assertEqual(self.gate(path, profile=profile), 1)
        self.assertEqual(self.aggregate(plan)["verdict"], "incomplete")

        # Change only one piece of otherwise passing evidence per subtest.
        for field_path, value in (
            (("cases", 0, "compared"), 0),
            (("cases", 0, "mismatches"), False),
            (("cases", 0, "end"), "FAILED"),
            (("cases", 0, "native"), None),
            (("cases", 0, "native", "instr_count"), 101),
            (("cases", 0, "native", "mismatches_count"), 1),
            (("cases", 0, "native", "exit_cause"), None),
            (("cases", 0, "native", "exit_code"), 3),
            (("cases", 0, "tohost"), False),
            (("cases", 0, "batch"), "fail"),
            (("cases", 0, "cook"), "fail"),
            (("cases", 0, "reasons"), ["test failed"]),
            (("totals", "compared"), 1),
            (("totals", "mismatches"), None),
            (("runner", "status"), "fail"),
            (("regression_step",), "failure"),
            (("reasons",), ["runner failed"]),
        ):
            with self.subTest(field=field_path):
                summary = json.loads(original)
                block = summary
                for key in field_path[:-1]:
                    block = block[key]
                if value is None:
                    del block[field_path[-1]]
                else:
                    block[field_path[-1]] = value
                path.write_text(json.dumps(summary))
                self.assertEqual(self.gate(path, profile=profile), 1)
                result = self.aggregate(plan)
                self.assertEqual(result["verdict"], "incomplete")
                self.assertIn("no valid summary", result["reasons"][0])

    def test_gate_and_aggregate_require_software_evidence_for_self_check(self):
        plan = matrix("tier2")
        path = self.write_all(plan)[-1]
        profile = plan["include"][-1]["profile"]
        summary = json.loads(path.read_text())
        for case in summary["cases"]:
            for key in ("native", "compared", "mismatches", "end", "csrs_matched"):
                del case[key]
        path.write_text(json.dumps(summary))
        self.assertEqual(self.gate(path, profile=profile), 0)
        self.assertEqual(self.aggregate(plan)["verdict"], "pass")

        del summary["cases"][0]["tohost"]
        path.write_text(json.dumps(summary))
        self.assertEqual(self.gate(path, profile=profile), 1)
        self.assertEqual(self.aggregate(plan)["verdict"], "incomplete")

    def test_gate_and_aggregate_check_suite_counts(self):
        plan = matrix("tier2")
        path = self.write_all(plan)[0]
        profile = plan["include"][0]["profile"]
        self.edit(path, lambda s: s["suites"][0].update(planned=0))
        self.assertEqual(self.gate(path, profile=profile), 1)
        self.assertIn("suite counts", self.aggregate(plan)["reasons"][0])

    def test_missing_profile_is_not_a_pass(self):
        plan = matrix("tier1")
        for entry in plan["include"][1:]:
            self.write(entry["profile"], entry["artifact"])
        result = self.aggregate(plan, "failure")
        self.assertEqual(result["verdict"], "incomplete")
        self.assertIsNone(result["dut_sha"])

    def test_failed_profile_fails_the_run(self):
        plan = matrix("tier1")
        for index, entry in enumerate(plan["include"]):
            change = {"verdict": "fail"} if index == 0 else {}
            self.write(entry["profile"], entry["artifact"], **change)
        result = self.aggregate(plan, "failure")
        self.assertEqual(result["verdict"], "fail")

    def test_cancelled_matrix_is_not_a_pass(self):
        plan = matrix("tier1")
        self.write_all(plan)
        result = self.aggregate(plan, "cancelled")
        self.assertNotEqual(result["verdict"], "pass")

    def test_summary_of_another_profile_fails(self):
        plan = matrix("tier1")
        entries = plan["include"]
        self.write_all(plan)
        swapped = self.tmp / "artifacts" / entries[0]["artifact"] / rs.SUMMARY_PATH
        swapped.write_text(
            (
                self.tmp / "artifacts" / entries[1]["artifact"] / rs.SUMMARY_PATH
            ).read_text()
        )
        result = self.aggregate(plan)
        self.assertEqual(result["verdict"], "fail")

    def test_same_wrong_commit_everywhere_is_rejected(self):
        plan = matrix("tier1")
        self.write_all(plan, dut_sha="f" * 40, expected_sha="f" * 40)
        result = self.aggregate(plan)
        self.assertEqual(result["verdict"], "fail")
        self.assertIsNone(result["dut_sha"])
        self.assertTrue(all(p["status"] == "fail" for p in result["profiles"]))
        self.assertIn(f"not the planned {SHA}", result["reasons"][0])

    def test_passing_summary_without_commit_is_invalid(self):
        plan = matrix("tier1")
        self.write_all(plan, dut_sha=None)
        result = self.aggregate(plan)
        self.assertEqual(result["verdict"], "incomplete", result["reasons"])
        self.assertTrue(all(p["status"] == "missing" for p in result["profiles"]))

    def test_plan_without_a_commit_is_rejected(self):
        plan = matrix("tier1")
        self.write_all(plan)
        for sha in ("", None, "main", SHA[:7]):
            with self.subTest(sha=sha):
                result = self.aggregate(plan, sha=sha)
                self.assertNotEqual(result["verdict"], "pass")

    def test_other_mode_is_rejected(self):
        plan = matrix("tier1")
        self.write_all(plan)
        entries = json.loads(json.dumps(plan))
        entries["include"][0]["mode"] = "self-check"
        result = self.aggregate(entries)
        self.assertEqual(result["verdict"], "fail")

    def test_summary_of_another_run_attempt_or_event_is_rejected(self):
        plan = matrix("tier1")
        self.write_all(plan)
        for key, value in (
            ("run_id", 7),
            ("run_attempt", 2),
            ("event", "schedule"),
        ):
            with self.subTest(key=key):
                result = self.aggregate(plan, run={**RUN, key: value})
                # Not evidence of this run: incomplete, never a pass.
                self.assertEqual(result["verdict"], "incomplete")
                self.assertIsNone(result["dut_sha"])
                for profile in result["profiles"]:
                    self.assertEqual(profile["status"], "incomplete")
                    self.assertIn("summary of another run", profile["detail"])

    def test_failed_summary_of_another_attempt_is_not_a_pass(self):
        plan = matrix("tier1")
        self.write_all(plan, verdict="fail")
        result = self.aggregate(plan, run={**RUN, "run_attempt": 2})
        self.assertNotEqual(result["verdict"], "pass")

    def test_other_commit_of_another_attempt_still_fails(self):
        plan = matrix("tier1")
        self.write_all(plan, dut_sha="f" * 40, expected_sha="f" * 40)
        result = self.aggregate(plan, run={**RUN, "run_attempt": 2})
        self.assertEqual(result["verdict"], "fail")

    def test_unknown_run_is_not_a_pass(self):
        plan = matrix("tier1")
        self.write_all(plan)
        for run in ({}, {**RUN, "run_id": None}, {**RUN, "event": ""}):
            with self.subTest(run=run):
                result = self.aggregate(plan, run=run)
                self.assertEqual(result["verdict"], "incomplete")
                self.assertTrue(
                    any("no GitHub run identity" in r for r in result["reasons"])
                )

    def test_missing_duplicate_or_renamed_test_fails(self):
        "A summary that is well formed but does not report the planned tests."

        def duplicate(summary):
            summary["cases"][-1] = dict(summary["cases"][0])

        for change, status in (
            (self.drop_case, "fail"),
            (self.rename_case, "fail"),
            (duplicate, "missing"),  # invalid: a case listed twice
        ):
            with self.subTest(
                change=change.__name__
            ), tempfile.TemporaryDirectory() as tmp:
                self.tmp = Path(tmp)
                plan = matrix("tier2")
                paths = self.write_all(plan)
                self.edit(paths[-1], change)
                result = self.aggregate(plan)
                self.assertNotEqual(result["verdict"], "pass")
                self.assertEqual(result["profiles"][-1]["status"], status)

    def test_plan_other_than_the_registry_is_not_a_pass(self):
        tier1, tier2 = matrix("tier1"), matrix("tier2")
        self.write_all(tier1)
        renamed = json.loads(json.dumps(tier1))
        renamed["include"][0]["artifact"] = "tier1-regression-elsewhere"
        for label, plan in (
            ("duplicate entry", {"include": tier1["include"] + tier1["include"][:1]}),
            ("other artifact", renamed),
            ("mixed tiers", {"include": tier1["include"] + tier2["include"][:1]}),
            ("unknown profile", {"include": [{"profile": "x", "artifact": "x"}]}),
            ("empty plan", {"include": []}),
            ("not a plan", None),
        ):
            with self.subTest(label):
                result = self.aggregate(plan)
                self.assertNotEqual(result["verdict"], "pass", result["reasons"])
                self.assertIsNone(result["dut_sha"])

    def test_aggregate_cli_needs_the_plan_commit(self):
        plan = matrix("tier1")
        self.write_all(plan)
        out = io.StringIO()
        args = ["aggregate", "--plan", json.dumps(plan), "--artifacts"]
        args += [str(self.tmp / "artifacts"), "--execute-result", "success"]
        args += ["--output", str(self.tmp / "run.json")]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with self.assertRaises(SystemExit):
                rs.main(args)
            self.assertEqual(rs.main([*args, "--expect-sha", SHA]), 0)
            result = rs.validate_run(json.loads((self.tmp / "run.json").read_text()))
            self.assertEqual(result["launcher"]["sha"], LAUNCHER)
            self.assertEqual(rs.main([*args, "--expect-sha", "f" * 40]), 1)
            bad = [*args[:2], "{not json", *args[3:], "--expect-sha", SHA]
            self.assertEqual(rs.main(bad), 1)
        rs.validate_run(json.loads((self.tmp / "run.json").read_text()))

    def test_run_summary_cannot_claim_a_pass_it_lacks(self):
        plan = matrix("tier1")
        self.write_all(plan)
        good = self.aggregate(plan)
        for change in (
            {"dut_sha": None},
            {"reasons": ["x"]},
            {"run": None},
            {"profiles": []},
            {"planned_sha": "f" * 40},
            {"schema_version": 3},
        ):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    rs.validate_run({**good, **change})


class MissingExecutionTest(RepoRootTest):
    gate = GateAndAggregateTest.gate
    aggregate = GateAndAggregateTest.aggregate
    case_of = NativeEvidenceTest.case_of

    def without_run(self, profile):
        ws = Workspace(self.fresh(), profile)
        suite, test = ws.first()
        ws.batch(suite, {name: "pass" for name in ws.plan[suite] if name != test})
        shutil.rmtree(ws.run_dir(test))
        return ws, suite, test

    def assert_rejected(self, ws, summary, verdict):
        self.assertEqual(summary["verdict"], verdict, summary["reasons"])
        entry = next(
            e for e in matrix("tier2")["include"] if e["profile"] == ws.profile
        )
        path = self.tmp / "artifacts" / entry["artifact"] / rs.SUMMARY_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary))
        self.assertEqual(self.gate(path, ws.profile), 1)
        self.assertEqual(self.aggregate({"include": [entry]})["verdict"], verdict)

    def test_absent_case_is_missing_on_live_and_self_check_profiles(self):
        for profile, planned in (("tier2-rv32-scalar", 12), ("tier2-rv64", 11)):
            with self.subTest(profile=profile):
                ws, suite, test = self.without_run(profile)
                summary = ws.summarize()
                case = self.case_of(summary, test)
                self.assertEqual(case["verdict"], "missing", case)
                self.assertIn("no simulation log", case["reasons"])
                self.assertTrue(any(f"{suite}/{test}" in r for r in summary["reasons"]))
                self.assertEqual(
                    summary["counts"],
                    dict(
                        planned=planned,
                        executed=planned - 1,
                        passed=planned - 1,
                        failed=0,
                        unproven=0,
                        missing=1,
                    ),
                )
                self.assert_rejected(ws, summary, "incomplete")

    def test_independent_failure_does_not_count_the_missing_case(self):
        for source in ("runner step", "batch report", "another test"):
            with self.subTest(source=source):
                ws, suite, test = self.without_run("tier2-rv64")
                other = ws.plan[suite][1]
                if source == "batch report":
                    batch = f"testharness_verilator_{ws.profile}-{suite}"
                    path = (
                        ws.root
                        / "build"
                        / ws.target
                        / "simulation"
                        / batch
                        / "cook_report.yml"
                    )
                    dump(path, {**rs.read_yaml(path), "status": "fail"})
                    reason = batch
                elif source == "another test":
                    ws.run(other, status="fail")
                    reason = "Cook status 'fail'"
                else:
                    reason = "regression step failure"
                outcome = "failure" if source == "runner step" else "success"
                summary = ws.summarize(outcome=outcome)
                self.assertEqual(self.case_of(summary, test)["verdict"], "missing")
                failed = int(source == "another test")
                self.assertEqual(
                    summary["counts"],
                    dict(
                        planned=11,
                        executed=10,
                        passed=10 - failed,
                        failed=failed,
                        unproven=0,
                        missing=1,
                    ),
                )
                reasons = summary["reasons"]
                if failed:
                    case = self.case_of(summary, other)
                    self.assertEqual(case["verdict"], "fail")
                    reasons = case["reasons"]
                self.assertTrue(any(reason in r for r in reasons), reasons)
                self.assert_rejected(ws, summary, "fail")

    def test_failure_evidence_for_the_case_still_counts_as_executed(self):
        for source in ("log", "batch row", "native"):
            with self.subTest(source=source):
                ws, suite, test = self.without_run("tier2-rv32-scalar")
                if source == "batch row":
                    ws.batch(
                        suite,
                        {t: "fail" if t == test else "pass" for t in ws.plan[suite]},
                    )
                    reason = "testlist row"
                elif source == "log":
                    ws.run_dir(test).mkdir()
                    (ws.run_dir(test) / "testharness.log").write_text(
                        "*** FAILED *** (tohost = 3)\n"
                    )
                    reason = "*** FAILED ***"
                else:
                    dump(ws.run_dir(test) / rs.NATIVE_YAML, {"mismatches_count": 1})
                    reason = "native tandem YAML: 1 mismatch"
                summary = ws.summarize()
                case = self.case_of(summary, test)
                self.assertEqual(case["verdict"], "fail")
                self.assertTrue(any(reason in r for r in case["reasons"]), case)
                self.assertEqual(
                    summary["counts"],
                    dict(
                        planned=12,
                        executed=12,
                        passed=11,
                        failed=1,
                        unproven=0,
                        missing=0,
                    ),
                )
                self.assert_rejected(ws, summary, "fail")


if __name__ == "__main__":
    unittest.main()

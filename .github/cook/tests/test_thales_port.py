"""The Thales ports: the frozen selection, its plan and its evidence.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import importlib.util
import io
import contextlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import types
import unittest
from unittest import mock

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import port_evidence as pe  # pylint: disable=wrong-import-position
import regression_summary as rs  # pylint: disable=wrong-import-position
from prepare_testlists import (  # pylint: disable=wrong-import-position
    DIAG_KIND,
    DIAG_TARGETS,
    NATIVE_HELLO,
    PK_SUITE,
    PK_TEST,
    PORT_KIND,
    PORT_MODE,
    REGRESSION_CONFIG,
    THALES_PORT,
    diag_profile,
    load_thales_port,
    matrix,
    planned_profiles,
    port_plan,
    port_profile,
    port_targets,
    required_sha256,
)
from test_native_hello import (  # pylint: disable=wrong-import-position
    SHA,
    HelloWorkspace,
    InRoot,
    dump,
)

FIXTURE = Path(__file__).resolve().parent / "data" / "axi24-plans.json"


def merge_pipeline(root):
    "The unified Cook report merge-reports would write from the tree."
    jobs = [
        {
            "report_path": path.relative_to(root).as_posix(),
            "status": (yaml.safe_load(path.read_text()) or {}).get("status"),
        }
        for path in sorted((root / "build").glob("**/cook_report.yml"))
    ]
    passed = sum(job["status"] == "pass" for job in jobs)
    dump(
        root / rs.PIPELINE,
        {
            "sha": SHA,
            "env": {"cva6": {"sha": SHA}},
            "status": "pass" if passed == len(jobs) else "fail",
            "jobs_pass": passed,
            "jobs_total": len(jobs),
            "jobs": jobs,
        },
    )
    (root / rs.PIPELINE_HTML).write_text("<html/>")


class PortWorkspace:  # pylint: disable=too-many-instance-attributes
    "What a passing Thales port job leaves; tests then break it."

    def __init__(self, root, target, stage=None, profile=None):
        self.root, self.target, self.stage = root, target, stage
        self.profile = profile or port_profile(target)
        self.config = REGRESSION_CONFIG["profiles"][self.profile]
        self.plan = rs.planned_tests(self.profile, stage)
        self.build = root / "build" / target
        self.results = root / "ci-results" / self.profile
        self.results.mkdir(parents=True, exist_ok=True)
        (root / "ci-results" / "source-revision.txt").write_text(SHA + "\n")
        environment = root / "ci-results" / "cook-config" / "environment.yml"
        if not environment.exists():
            dump(environment, {"toolchains": {}, "validation_mode": "rtl-only"})
        self.runner()
        self.digests = {}
        self.live = False
        for suite, tests in self.plan.items():
            if suite == PK_SUITE:
                continue
            tandem = self.config["suites"][suite]["tandem"]
            self.live |= tandem
            self.batch(suite, {test: "pass" for test in tests})
            for test in tests:
                self.case(test, tandem)
        self.model()
        if PK_SUITE in self.plan:
            self.pk()
        self.identity()

    def runner(self, status="pass", selected=None, stage=None):
        dump(
            self.root / "build" / "tier-regression" / self.profile / "cook_report.yml",
            {
                "recipe": "tier-regression",
                "status": status,
                "job_started_at": 100,
                "job_end_at": 900,
                "context": {"stage": self.stage if stage is None else stage},
                "metrics": [{"name": "Selected tests", "data": selected or self.plan}],
            },
        )

    def suffix(self, tandem):
        return "_tandem" if tandem else ""

    def batch(self, suite, rows):
        tandem = self.config["suites"][suite]["tandem"]
        dump(
            self.build
            / "simulation"
            / f"testharness_verilator_{self.profile}-{suite}{self.suffix(tandem)}"
            / "cook_report.yml",
            {
                "recipe": "testharness-run-testlist",
                "status": "pass" if set(rows.values()) == {"pass"} else "fail",
                "label": f"{sum(v == 'pass' for v in rows.values())}/{len(rows)} PASS",
                "metrics": [
                    {
                        "name": "Test results",
                        "data": [{"test": t, "status": s} for t, s in rows.items()],
                    }
                ],
            },
        )

    def run_dir(self, test, tandem=False):
        return (
            self.build
            / "simulation"
            / f"sim_rtl_verilator_testharness{self.suffix(tandem)}"
            / test
        )

    def case(
        self, test, tandem, status="pass", log=None, mismatches=0
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        run_dir = self.run_dir(test, tandem)
        metrics = []
        if tandem:
            values = {
                "exit_cause": "SUCCESS",
                "instr_count": 120,
                "mismatches_count": mismatches,
                "csrs_match_count": 9,
            }
            metrics.append({"name": "Tandem report", "data": values})
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / rs.NATIVE_YAML).write_text(
                "".join(
                    f"{k}: {values[k]}\n"
                    for k in ("exit_cause", "instr_count", "mismatches_count")
                )
            )
        dump(
            run_dir / "cook_report.yml",
            {
                "recipe": "verilator-testharness-run",
                "status": status,
                "fail_kind": None if status == "pass" else "test",
                "job_started_at": 10,
                "job_end_at": 30,
                "context": {
                    "target": self.target,
                    "test_name": test,
                    "tandem_enabled": tandem,
                },
                "metrics": metrics,
            },
        )
        elf = (
            f"/home/runner/work/cva6/cva6/build/{self.target}/compile/{test}/{test}.elf"
            if test != PK_TEST
            else f"/home/runner/work/cva6/cva6/build/{self.target}/pk/install"
            "/riscv-none-elf/bin/pk"
        )
        # pk-hello-world prints its text with no newline: the harness's end
        # follows it on the same line, as in the logs of the fork's runs.
        said = "0: Hello World !" if test == PK_TEST else ""
        (run_dir / "testharness.log").write_text(
            log
            if log is not None
            else f"{said}{elf} *** SUCCESS *** (tohost = 0) after 4321 cycles\n"
        )
        compile_dir = self.build / "compile" / test
        dump(
            compile_dir / "cook_report.yml",
            {
                "recipe": "sw-compile",
                "status": "pass",
                "context": {"march": self.config["march"], "mabi": self.config["mabi"]},
            },
        )
        self.digests[test] = f"{len(self.digests):064x}"

    def model(self, status="pass"):
        "The model without trace, and the live Spike one if a suite is live."
        for tandem in (False, True) if self.live else (False,):
            dump(
                self.build
                / "elab"
                / f"sim_rtl_verilator_testharness{self.suffix(tandem)}"
                / "cook_report.yml",
                {"recipe": "verilator-testharness-comp", "status": status},
            )

    def pk(self, status="pass"):
        dump(
            self.build / "pk" / "cook_report.yml",
            {"recipe": "pk-build", "status": status},
        )
        self.case(PK_TEST, False)

    def identity(self, **change):
        identity = {
            "target": self.target,
            "profile": self.profile,
            "stage": self.stage or "all",
            "models": {
                "notrace": "a" * 64,
                **({"tandem": "b" * 64} if self.live else {}),
            },
            "elf_sha256": dict(self.digests),
        }
        if PK_SUITE in self.plan:
            identity["pk"] = {
                "riscv_pk": "e5563d1044bd6790325c4602c49f89e1182fa91a",
                "march": self.config["march"],
                "mabi": self.config["mabi"],
                "toolchain": "default_toolchain",
                "pk_sha256": "d" * 64,
                "dtm_lib_sha256": "e" * 64,
            }
        identity.update(change)
        dump(self.results / "identity.yml", identity)

    def summarize(self, outcome="success", stage=None):
        merge_pipeline(self.root)
        return rs.validate(
            rs.summarize(
                self.root,
                self.profile,
                regression_outcome=outcome,
                expect_target=self.target,
                expect_sha=SHA,
                stage=self.stage if stage is None else stage,
            )
        )


class FrozenSelectionTest(unittest.TestCase):
    def test_digest_and_revision_1(self):
        data = load_thales_port()
        self.assertEqual(required_sha256(data["targets"]), data["required_sha256"])
        # Revision 1 is the reference: its targets plus whatever a later
        # revision removed give back its digest; a removal names its run.
        targets = json.loads(json.dumps(data["targets"]))
        for removed in data["removed"]:
            for field in ("run", "artifact", "diagnosis", "revision"):
                self.assertTrue(removed.get(field), (removed, field))
            suite = targets[removed["target"]]["suites"].setdefault(
                removed["suite"], removed["suite_spec"]
            )
            suite["tests"].append(removed["item"])
            suite["tests"].sort(key=lambda t: (t["test"], t["iteration"]))
        self.assertEqual(required_sha256(targets), data["v1_required_sha256"])
        self.assertEqual(
            data["revision"], 1 + len({r["revision"] for r in data["removed"]})
        )

    def test_the_frozen_size_of_revision_1(self):
        targets = THALES_PORT["targets"]
        self.assertEqual(list(targets), list(NATIVE_HELLO))
        tests = sum(
            len(s["tests"]) for t in targets.values() for s in t["suites"].values()
        )
        self.assertEqual(tests + len(THALES_PORT["removed"]), 1079)
        self.assertEqual(
            [t for t, spec in targets.items() if spec["pk"]],
            ["fpga_linux_cv32a6", "fpga_linux_cv64a6"],
        )
        self.assertEqual(len(THALES_PORT["diagnostic"]), 24)
        live = [
            (t, s)
            for t, spec in targets.items()
            for s, suite in spec["suites"].items()
            if suite["mode"] == "live Spike"
        ]
        self.assertEqual(live, [("fpga_linux_cv32a6", "base_rv32_p-live")])

    def test_only_tests_that_passed_on_that_target(self):
        for target, spec in THALES_PORT["targets"].items():
            for suite, data in spec["suites"].items():
                for test in data["tests"]:
                    with self.subTest(target=target, suite=suite, test=test["test"]):
                        self.assertEqual(test["thales"]["status"], "pass")
                        self.assertGreater(test["thales"]["cycles"], 0)
            if spec["pk"]:
                self.assertEqual(spec["pk"]["thales"]["status"], "pass")

    def test_isa_of_the_tested_tree(self):
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        try:
            from flows.recipes.riscv_isa_modify import (  # pylint: disable=import-outside-toplevel
                add_extension,
            )
        except ImportError:  # the plan job has no Cook requirements
            add_extension = None
        for target, spec in THALES_PORT["targets"].items():
            isa = yaml.safe_load(
                (ROOT / "config/target" / target / "isa.yml").read_text()
            )
            self.assertEqual((spec["march"], spec["mabi"]), (isa["march"], isa["mabi"]))
            for suite, data in spec["suites"].items():
                if Path(data["source"]).stem.endswith("_v"):
                    self.assertIn("march", data, (target, suite))
                    if add_extension:
                        self.assertEqual(
                            data["march"], add_extension(spec["march"], "f")
                        )
                else:
                    self.assertNotIn("march", data, (target, suite))

    def test_no_program_of_the_original_tiers_and_no_diagnostic(self):
        original = {}
        for group in ("tiers",):
            for members in REGRESSION_CONFIG[group].values():
                for profile in members:
                    config = REGRESSION_CONFIG["profiles"][profile]
                    for spec in config["suites"].values():
                        original.setdefault(config["target"], set()).update(
                            spec["tests"]
                        )
        diagnostic = {(d["target"], d["test"]) for d in THALES_PORT["diagnostic"]}
        for target in THALES_PORT["targets"]:
            tests = {
                t
                for s in REGRESSION_CONFIG["profiles"][port_profile(target)][
                    "suites"
                ].values()
                for t in s["tests"]
            }
            self.assertFalse(tests & original.get(target, set()), target)
            self.assertFalse({(target, t) for t in tests} & diagnostic, target)


class PortPlanTest(unittest.TestCase):
    def test_plans_without_ports_do_not_change(self):
        fixture = json.loads(FIXTURE.read_text())
        for key, expected in fixture["plans"].items():
            tier, profiles, hello = key.split("|")
            with self.subTest(key=key):
                if tier == "tier2":
                    plan = matrix(tier, profiles, hello)
                    self.assertEqual(plan, matrix(tier, profiles, hello, ""))
                    self.assertEqual(plan, matrix(tier, profiles, hello, "none"))
                else:
                    plan = matrix(tier)
                self.assertEqual(
                    json.dumps(plan, separators=(",", ":")) + "\n", expected
                )

    def test_ports_with_and_without_native_hello(self):
        alone = matrix("tier2", "none", "", "all")["include"]
        self.assertEqual([e["core"] for e in alone], list(NATIVE_HELLO))
        self.assertEqual({e["kind"] for e in alone}, {PORT_KIND})
        self.assertEqual({e["mode"] for e in alone}, {PORT_MODE})
        self.assertEqual(
            [e["artifact"] for e in alone], [f"tier2-port-{t}" for t in NATIVE_HELLO]
        )
        together = matrix("tier2", "", "all", "all")["include"]
        self.assertEqual(len(together), 3 + 24)
        for entry in together[3:]:
            self.assertEqual(entry["kind"], "native-hello")
            self.assertEqual(entry["job"], "native Hello + Thales port")
            self.assertEqual(entry["port"], port_profile(entry["core"]))
            self.assertEqual(entry["port_artifact"], f"tier2-port-{entry['core']}")
            self.assertNotIn("port_stage", entry)
            self.assertEqual(
                [p[0] for p in planned_profiles(entry)],
                [f"hello-{entry['core']}", port_profile(entry["core"])],
            )
        # The nightly plan never holds a diagnostic item.
        self.assertNotIn(DIAG_KIND, json.dumps(together))

    def test_batches_stages_and_diagnostics(self):
        self.assertEqual(
            [t for t, _, _ in port_targets("A2")],
            [t for t, s in NATIVE_HELLO.items() if s["batch"] == "A2"],
        )
        specific = [t for t, _, _ in port_targets("A2@specific")]
        self.assertNotIn("summit_eiger", specific)  # it has generic suites only
        for target, profile, stage in port_targets("A0@generic"):
            plan = port_plan(profile, stage)
            suites = REGRESSION_CONFIG["profiles"][profile]["suites"]
            self.assertTrue(
                all(suites[s]["stage"] == "generic" for s in plan if s != PK_SUITE)
            )
            self.assertEqual(PK_SUITE in plan, target == "fpga_linux_cv32a6")
        entry = matrix("tier2", "none", "profile_rva20s64", "diag:profile_rva20s64")[
            "include"
        ][0]
        self.assertEqual(entry["port"], diag_profile("profile_rva20s64"))
        self.assertEqual(entry["port_kind"], DIAG_KIND)
        self.assertEqual(entry["port_artifact"], "tier2-diag-profile_rva20s64")
        self.assertEqual(len(DIAG_TARGETS), 24)
        staged = matrix("tier2", "none", "A0", "A0@specific")["include"]
        self.assertEqual({e.get("port_stage") for e in staged}, {"specific"})

    def test_bad_selections_are_refused(self):
        for ports in (
            "A9",
            "nope",
            "none,A0",
            "A0@other",
            "diag:profile_rva20s64@generic",
            "profile_rva20s64,diag:profile_rva20s64",
            "A0@generic,A0@specific",
        ):
            with self.subTest(ports=ports):
                with self.assertRaises(ValueError):
                    matrix("tier2", "none", "", ports)
        with self.assertRaises(ValueError):
            matrix("tier1", "", "", "A0")

    def test_cli_plan_and_preview(self):
        out = subprocess.run(
            [
                sys.executable,
                str(COOK / "prepare_testlists.py"),
                "port-plan",
                "--select",
                "A0",
            ],
            capture_output=True,
            text=True,
            check=True,
            cwd=ROOT,
        ).stdout.splitlines()
        self.assertEqual(len(out), 3)
        self.assertIn("1 live, pk", out[0])


class PortEvidenceTest(InRoot):
    def workspace(self, target="fpga_linux_cv32a6", **kwargs):
        return PortWorkspace(self.fresh(), target, **kwargs)

    def test_complete_runs_pass_with_a_mode_and_reference_per_case(self):
        for target in ("fpga_linux_cv32a6", "summit_titlis", "profile_rva20s64"):
            with self.subTest(target=target):
                work = self.workspace(target)
                summary = work.summarize()
                self.assertEqual(summary["verdict"], "pass", summary["reasons"])
                self.assertEqual(summary["schema_version"], 5)
                self.assertEqual(summary["kind"], PORT_KIND)
                self.assertEqual(summary["thales"]["pipeline"], 66508)
                for case in summary["cases"]:
                    self.assertIn(case["mode"], rs.CASE_MODES)
                    self.assertEqual(case["thales"]["status"], "pass")
                    self.assertEqual(case["cycles"], 4321)
                    self.assertTrue(case["elf_sha256"] and case["model_sha256"])
        work = self.workspace("fpga_linux_cv32a6")
        summary = work.summarize()
        self.assertEqual(summary["by_mode"]["live Spike"], {"planned": 1, "passed": 1})
        self.assertEqual(summary["by_mode"]["native"], {"planned": 1, "passed": 1})
        self.assertEqual(summary["totals"], {"compared": 120, "mismatches": 0})
        pk = next(c for c in summary["cases"] if c["suite"] == PK_SUITE)
        self.assertEqual(pk["pk"]["build"], "pass")

    def test_a_stage_plans_its_own_suites(self):
        work = self.workspace("profile_rva22s64", stage="generic")
        summary = work.summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(summary["stage"], "generic")
        self.assertTrue(all(s["stage"] == "generic" for s in summary["suites"]))
        # A runner of another stage is not the planned one.
        work.runner(stage="specific")
        self.assertNotEqual(work.summarize()["verdict"], "pass")

    def assert_case(self, summary, test, verdict, reason):
        self.assertNotEqual(summary["verdict"], "pass")
        case = next(c for c in summary["cases"] if c["test"] == test)
        self.assertEqual(case["verdict"], verdict, case["reasons"])
        self.assertTrue(any(reason in r for r in case["reasons"]), case["reasons"])

    def first(self, work, live=False):
        for suite, tests in work.plan.items():
            if suite != PK_SUITE and work.config["suites"][suite]["tandem"] == live:
                return suite, tests[0]
        raise AssertionError("no such case")

    def test_failures_fail_and_gaps_are_unproven(self):
        work = self.workspace("profile_rva20s64")
        suite, test = self.first(work)
        work.case(test, False, log="*** FAILED *** (tohost = 1337)\n")
        work.batch(suite, {**{t: "pass" for t in work.plan[suite]}, test: "fail"})
        self.assert_case(work.summarize(), test, "fail", "FAILED")

        work = self.workspace("profile_rva20s64")
        suite, test = self.first(work)
        work.identity(elf_sha256={})
        self.assert_case(work.summarize(), test, "unproven", "no ELF digest")

        work = self.workspace("profile_rva20s64")
        suite, test = self.first(work)
        work.case(test, False, log="something *** SUCCESS *** (tohost = 0)\n")
        self.assert_case(work.summarize(), test, "unproven", "tohost success lines")

        work = self.workspace("profile_rva20s64")
        suite, test = self.first(work)
        other = "/x/build/profile_rva20s64/compile/other_0/other_0.elf"
        work.case(
            test, False, log=f"{other} *** SUCCESS *** (tohost = 0) after 5 cycles\n"
        )
        self.assert_case(work.summarize(), test, "fail", "the run loaded")

    def test_live_mismatch_and_pk_build_fail(self):
        work = self.workspace("fpga_linux_cv32a6")
        _, test = self.first(work, live=True)
        work.case(test, True, mismatches=2)
        self.assert_case(work.summarize(), test, "fail", "mismatch")

        work = self.workspace("fpga_linux_cv32a6")
        dump(
            work.build / "pk" / "cook_report.yml",
            {"recipe": "pk-build", "status": "fail"},
        )
        summary = work.summarize()
        self.assert_case(summary, PK_TEST, "fail", "pk-build")

        work = self.workspace("fpga_linux_cv32a6")
        work.identity(pk={"riscv_pk": None})
        self.assert_case(work.summarize(), PK_TEST, "unproven", "pk build without")

    def test_extra_and_missing_cases_are_never_pass(self):
        work = self.workspace("summit_titlis")
        work.case("not_planned_0", False)
        summary = work.summarize()
        self.assertEqual(summary["verdict"], "incomplete")
        self.assertTrue(any("unplanned" in r for r in summary["reasons"]))

        work = self.workspace("summit_titlis")
        _, test = self.first(work)
        shutil.rmtree(work.run_dir(test))
        summary = work.summarize()
        self.assertNotEqual(summary["verdict"], "pass")
        self.assertEqual(summary["counts"]["missing"], 1)

    def test_diagnostic_items_fail_on_their_own(self):
        target = "profile_rva20s64"
        work = self.workspace(target, profile=diag_profile(target))
        (test,) = [t for tests in work.plan.values() for t in tests]
        self.assertEqual(test, "mcause_warl_0")
        work.case(test, False, log="*** FAILED *** (tohost = 1337)\n")
        suite = next(iter(work.plan))
        work.batch(suite, {test: "fail"})
        summary = work.summarize()
        self.assertEqual(summary["kind"], DIAG_KIND)
        self.assert_case(summary, test, "fail", "FAILED")


class MaskingTest(InRoot):
    """A native Hello and a Thales port in one job: each verdict comes from
    its own evidence only. The order is the workflow's: Hello summarized and
    uploaded, its evidence set aside, then the port run and summarized."""

    TARGET = "profile_rva20s64"

    def job(  # pylint: disable=too-many-arguments
        self, hello_ok=True, hello_ran=True, port_ok=True, port_ran=True, model_ok=True
    ):
        root = self.fresh()
        hello = HelloWorkspace(root, self.TARGET)
        if not model_ok:
            hello.build(status="fail")
        if not hello_ran:
            shutil.rmtree(hello.run_dir)
            dump(
                root / "build" / "tier-regression" / hello.profile / "cook_report.yml",
                {"recipe": "tier-regression", "status": "fail"},
            )
        elif not hello_ok:
            hello.run(status="fail", step="fail", log="*** FAILED *** (tohost = 3)\n")
        hello_summary = hello.summarize(
            "success" if hello_ok and hello_ran else "failure"
        )
        aside = self.fresh()
        moved = rs.set_aside(root, hello.profile, aside)
        self.assertIn(f"build/tier-regression/{hello.profile}", moved)
        self.assertIn(f"ci-results/{hello.profile}", moved)
        self.assertFalse(
            (root / "build" / self.TARGET / "compile" / "hello-world").exists()
        )
        self.assertTrue((root / "build" / self.TARGET / "elab").exists())
        port = PortWorkspace(root, self.TARGET)
        if not model_ok:
            port.model(status="fail")
        if not port_ran:
            for suite in list(port.plan):
                shutil.rmtree(
                    port.build
                    / "simulation"
                    / f"testharness_verilator_{port.profile}-{suite}",
                    ignore_errors=True,
                )
            shutil.rmtree(port.build / "simulation" / "sim_rtl_verilator_testharness")
            port.runner(status="fail")
        elif not port_ok:
            suite, tests = next(iter(port.plan.items()))
            port.case(tests[0], False, log="*** FAILED *** (tohost = 1337)\n")
            port.batch(suite, {**{t: "pass" for t in tests}, tests[0]: "fail"})
        port_summary = port.summarize("success" if port_ok and port_ran else "failure")
        return hello_summary, port_summary

    def test_hello_pass_port_fail(self):
        hello, port = self.job(port_ok=False)
        self.assertEqual(hello["verdict"], "pass", hello["reasons"])
        self.assertEqual(port["verdict"], "fail")
        self.assertFalse(any("hello" in r for r in port["reasons"]), port["reasons"])

    def test_hello_fail_port_pass(self):
        hello, port = self.job(hello_ok=False)
        self.assertEqual(hello["verdict"], "fail")
        self.assertEqual(port["verdict"], "pass", port["reasons"])

    def test_hello_crash_port_still_runs(self):
        hello, port = self.job(hello_ran=False)
        self.assertNotEqual(hello["verdict"], "pass")
        self.assertEqual(port["verdict"], "pass", port["reasons"])

    def test_port_crash_after_hello(self):
        hello, port = self.job(port_ran=False)
        self.assertEqual(hello["verdict"], "pass", hello["reasons"])
        self.assertNotEqual(port["verdict"], "pass")
        self.assertGreater(port["counts"]["missing"], 0)

    def test_shared_model_failure_fails_both(self):
        hello, port = self.job(model_ok=False)
        self.assertEqual(hello["verdict"], "fail")
        self.assertEqual(port["verdict"], "fail")

    def test_set_aside_is_for_a_native_hello_only(self):
        with self.assertRaises(ValueError):
            rs.set_aside(self.fresh(), port_profile(self.TARGET), self.fresh())


class PortAggregateTest(InRoot):
    # A target with suites of both stages in the frozen set.
    TARGET = "profile_rva22s64"

    def write(self, artifacts, entry, summary):
        for _, kind, _, artifact, _ in planned_profiles(entry):
            if summary.get(kind) is None:
                continue
            path = artifacts / artifact / rs.SUMMARY_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(summary[kind]))

    def summaries(self):
        root = self.fresh()
        hello = HelloWorkspace(root, self.TARGET).summarize()
        rs.set_aside(root, f"hello-{self.TARGET}", self.fresh())
        port = PortWorkspace(root, self.TARGET).summarize()
        for summary in (hello, port):
            summary["source"]["run_id"], summary["source"]["run_attempt"] = 7, 1
        return {"native-hello": hello, PORT_KIND: port}

    def test_each_kind_is_checked_from_its_own_artifact(self):
        plan = matrix("tier2", "none", self.TARGET, self.TARGET)
        self.assertEqual(len(plan["include"]), 1)
        entry = plan["include"][0]
        artifacts = self.fresh()
        summaries = self.summaries()
        self.write(artifacts, entry, summaries)
        result = rs.aggregate(plan, artifacts, "success", SHA, (7, 1))
        self.assertEqual(result["verdict"], "pass", result["reasons"])
        self.assertEqual(result["schema_version"], 5)
        self.assertEqual(
            {
                k: (v["profiles"], v["passed_profiles"])
                for k, v in result["counts"].items()
            },
            {"native-hello": (1, 1), PORT_KIND: (1, 1)},
        )
        # A missing Hello artifact leaves the Hello missing, the port green.
        artifacts = self.fresh()
        self.write(artifacts, entry, {PORT_KIND: summaries[PORT_KIND]})
        result = rs.aggregate(plan, artifacts, "success", SHA, (7, 1))
        status = {p["kind"]: p["status"] for p in result["profiles"]}
        self.assertEqual(status, {"native-hello": "missing", PORT_KIND: "pass"})
        self.assertNotEqual(result["verdict"], "pass")
        # A port summary of another stage does not stand for the planned one.
        plan = matrix("tier2", "none", self.TARGET, f"{self.TARGET}@generic")
        artifacts = self.fresh()
        self.write(artifacts, plan["include"][0], summaries)
        result = rs.aggregate(plan, artifacts, "success", SHA, (7, 1))
        status = {p["kind"]: p["status"] for p in result["profiles"]}
        self.assertEqual(status[PORT_KIND], "fail")

    def test_regression_runs_keep_schema_4(self):
        plan = matrix("tier2", "none", self.TARGET)
        self.assertEqual(len(plan["include"]), 1)
        entry = plan["include"][0]
        artifacts = self.fresh()
        self.write(artifacts, entry, self.summaries())
        result = rs.aggregate(plan, artifacts, "success", SHA, (7, 1))
        self.assertEqual(result["schema_version"], 4)
        self.assertEqual(result["verdict"], "pass", result["reasons"])


class TargetInfoTest(InRoot):
    def test_name_of_each_target_from_its_own_config(self):
        generated = []
        for target in NATIVE_HELLO:
            info = rs.target_info(ROOT, target)
            self.assertEqual(info["id"], target)
            doc = yaml.safe_load(
                (ROOT / "config/target" / target / "doc.yml").read_text()
            )
            described = (doc.get("matrix") or {}).get("description")
            if described:
                self.assertEqual((info["name"], info["generated"]), (described, False))
            else:
                self.assertTrue(info["generated"])
                generated.append((target, info["name"]))
        self.assertEqual(
            generated,
            [
                ("fpga_linux_cv32a6", "Genesys 2 · RV32IMAC · Sv32 · AXI"),
                ("fpga_linux_cv64a6", "Genesys 2 · RV64GC · Sv39 · AXI"),
            ],
        )
        # Nothing to build a name from: no name, never an invented one.
        self.assertIsNone(rs.target_info(self.fresh(), "summit_nowhere"))


def load_runner():
    """run-tier-regression.py as a module (its file name is not an
    identifier). Where Cook's packages are not installed, as in the plan job,
    typer and Cook's RecipeReport are stand-ins: the port runner only uses
    the report it is given."""
    stubs = {}
    if not all(importlib.util.find_spec(name) for name in ("typer", "rich")):
        typer = types.ModuleType("typer")
        typer.Exit = type("Exit", (Exception,), {"exit_code": 1})
        recipe_report = types.ModuleType("flows.utils.recipe_report")
        recipe_report.RecipeReport = object
        stubs = {"typer": typer, "flows.utils.recipe_report": recipe_report}
    spec = importlib.util.spec_from_file_location(
        "run_tier_regression", COOK / "run-tier-regression.py"
    )
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(module)
    return module


class FakeReport:
    "The RecipeReport calls of the port runner, recorded."

    def __init__(self):
        self.errors = []

    def step(self, _name):
        pass

    def add_context(self, _context):
        pass

    def metric(self, _name, _value=None):
        return self

    def success(self, _message):
        pass

    def error(self, message):
        self.errors.append(message)

    def end(self):
        pass


class RunnerIdentityTest(InRoot):
    """The identity the runner records after a port, also when a batch
    failed: run 48031653877 lost it on targets without pk."""

    commands = {}  # label -> arguments of the last port's Cook commands

    def port(self, profile, failing=("batch-",)):
        runner = load_runner()
        root = self.fresh()
        output = root / "ci-results" / profile
        output.mkdir(parents=True)
        target = REGRESSION_CONFIG["profiles"][profile]["target"]
        build = root / "build" / target
        calls = []
        self.commands = {}

        def run(label, arguments, directory, recipe=None):
            del recipe
            calls.append(label)
            self.commands[label] = arguments
            if label.startswith(failing):
                raise ValueError(f"{label}: exit=1, timed_out=False")
            directory.mkdir(parents=True, exist_ok=True)
            if label.startswith("compile-") and label != "compile-testharness":
                for tests in port_plan(profile, "generic").values():
                    for test in tests:
                        elf = build / "compile" / f"{test}_0" / f"{test}_0.elf"
                        elf.parent.mkdir(parents=True, exist_ok=True)
                        elf.write_bytes(test.encode())
            if label == "compile-testharness":
                (directory / "Variane_testharness").write_bytes(b"model")

        args = type("Args", (), {"profile": profile, "stage": "generic"})()
        args.expect_target = target
        report = FakeReport()
        with contextlib.redirect_stderr(io.StringIO()):
            code = runner.thales_port(args, root, output, report, run)
        identity = yaml.safe_load((output / "identity.yml").read_text())
        return code, identity, calls, report

    def test_identity_without_pk_after_a_failed_batch(self):
        code, identity, calls, report = self.port(port_profile("summit_titlis"))
        self.assertEqual(code, 0)  # the report's end gives the exit code
        self.assertTrue(any(c.startswith("batch-") for c in calls))
        self.assertTrue(report.errors)
        self.assertNotIn("pk", identity)
        self.assertEqual(set(identity["models"]), {"notrace"})
        self.assertTrue(identity["elf_sha256"])
        self.assertTrue(all(identity["elf_sha256"].values()))

    def test_batches_run_one_test_per_cpu_and_models_keep_num_jobs(self):
        with mock.patch.dict(os.environ, {"PORT_TEST_JOBS": "3", "NUM_JOBS": "2"}):
            self.port(port_profile("summit_titlis"), failing=())
        batches = {k: v for k, v in self.commands.items() if k.startswith("batch-")}
        self.assertTrue(batches)
        for label, arguments in batches.items():
            self.assertEqual(arguments[arguments.index("--jobs") + 1], "3", label)
        model = self.commands["compile-testharness"]
        self.assertEqual(model[model.index("--jobs") + 1], "2")
        for label, arguments in self.commands.items():
            if label.startswith("compile-") and label != "compile-testharness":
                self.assertNotIn("--jobs", arguments, label)

    def test_identity_names_pk_once_it_was_built(self):
        _, identity, calls, _ = self.port(
            port_profile("fpga_linux_cv32a6"), failing=("pk-run",)
        )
        self.assertIn("pk-build", calls)
        self.assertIn("pk", identity)
        self.assertIsNone(identity["pk"]["march"])  # no manifest in this fake
        self.assertIn(PK_TEST, identity["elf_sha256"])


class ReferenceTest(InRoot):
    def test_every_planned_case_has_its_own_targets_reference(self):
        for target in THALES_PORT["targets"]:
            profile = port_profile(target)
            for suite, tests in rs.planned_tests(profile).items():
                for test in tests:
                    ref = pe.reference(profile, suite, test)
                    self.assertIsNotNone(ref, (target, suite, test))
                    self.assertEqual(ref["status"], "pass")
                    self.assertEqual(ref["pipeline"], 66508)


if __name__ == "__main__":
    unittest.main()

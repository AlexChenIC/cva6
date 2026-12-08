# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The native Hello smoke: its registry, its plan and its evidence.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
import native_hello as nh
import regression_summary as rs
from prepare_testlists import (
    HELLO_BATCHES,
    NATIVE_HELLO,
    NATIVE_HELLO_KIND,
    NATIVE_HELLO_MODE,
    NATIVE_HELLO_SOURCE,
    REGRESSION_CONFIG,
    hello_profile,
    hello_targets,
    main,
    matrix,
)

SHA = "0123456789abcdef0123456789abcdef01234567"
BANNER = "riscv-none-elf-gcc (GCC) 15.2.0"
XPACK_BANNER = "riscv-none-elf-gcc (xPack GNU RISC-V Embedded GCC x86_64) 15.2.0"
PINNED = {
    name: {"version": source["version"], "sha256": source["sha256"]}
    for name, source in nh.GCC15["sources"].items()
}
# The table of the task: the order of adoption, each row a batch.
BATCHES = {
    "A0": ["fpga_linux_cv32a6", "summit_titlis", "profile_rva20s64"],
    "A1": [
        "fpga_linux_cv64a6",
        "profile_perf32_axi",
        "profile_perf64_axi",
        "profile_rva22s64",
    ],
    "A2": [
        "summit_eiger",
        "summit_pilatus",
        "summit_pizpalue",
        "summit_saentis",
        "summit_galenstock",
        "summit_toedi",
    ],
    "A3": [
        "summit_nadelhorn",
        "summit_grandcombin",
        "summit_finsteraarhorn",
        "summit_monterosa",
        "summit_lyskamm",
    ],
    "A4": [
        "profile_rva23s64",
        "summit_dentblanche",
        "summit_dom",
        "summit_grandesjorasses",
        "summit_matterhorn",
        "summit_weisshorn",
    ],
}
TIER2_PLAN = {
    "include": [
        {
            "profile": "tier2-rv32-scalar",
            "core": "fpga_linux_cv32a6",
            "mode": "live Spike",
            "artifact": "tier2-regression-fpga_linux_cv32a6",
        },
        {
            "profile": "tier2-rv32-superscalar",
            "core": "summit_titlis",
            "mode": "live Spike",
            "artifact": "tier2-regression-summit_titlis",
        },
        {
            "profile": "tier2-rv64",
            "core": "profile_rva20s64",
            "mode": "self-check",
            "artifact": "tier2-regression-profile_rva20s64",
        },
    ]
}


class InRoot(unittest.TestCase):
    "Target configurations are read from the repository root, like in CI."

    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def fresh(self):
        return Path(tempfile.mkdtemp(dir=self.tmp))


class RegistryTest(InRoot):
    def test_the_24_targets_of_the_thales_pipeline(self):
        text = "".join(f"{target}\n" for target in sorted(NATIVE_HELLO))
        digest = hashlib.sha256(text.encode()).hexdigest()
        self.assertEqual(len(NATIVE_HELLO), 24)
        self.assertEqual(digest, NATIVE_HELLO_SOURCE["targets_sha256"])
        self.assertEqual(
            digest, "d2c2023e3d3d7f98c942ef382ff7a6c2aac9922755942eb09e0d3ff7f6a952a8"
        )
        self.assertEqual(
            NATIVE_HELLO_SOURCE["cva6"], "c6ef9a6b53272c1e708ef2ba85229a57eb4a4f4f"
        )

    def test_batches_are_the_rows_of_the_task(self):
        self.assertEqual(HELLO_BATCHES, tuple(BATCHES))
        total = 0
        for batch, targets in BATCHES.items():
            with self.subTest(batch=batch):
                self.assertEqual(hello_targets(batch), targets)
                total += len(targets)
                self.assertEqual(
                    len(
                        hello_targets(
                            ",".join(HELLO_BATCHES[: HELLO_BATCHES.index(batch) + 1])
                        )
                    ),
                    total,
                )
        self.assertEqual(
            [len(hello_targets(",".join(HELLO_BATCHES[: i + 1]))) for i in range(5)],
            [3, 7, 13, 18, 24],
        )
        everyone = [t for targets in BATCHES.values() for t in targets]
        self.assertEqual(len(set(everyone)), 24)
        self.assertEqual(set(everyone), set(NATIVE_HELLO))

    def test_each_target_is_configured_as_thales_compiled_it(self):
        for target, spec in NATIVE_HELLO.items():
            with self.subTest(target=target):
                directory = ROOT / "config" / "target" / target
                isa = yaml.safe_load((directory / "isa.yml").read_text())
                self.assertEqual(
                    (isa["march"], isa["mabi"]), (spec["march"], spec["mabi"])
                )
                bench = yaml.safe_load((directory / "testbench_cfg.yml").read_text())
                self.assertEqual(bench["hier"], "axi")
                rvh = re.search(
                    r"RVH:\s*bit'\((\d)\)", (directory / "rtl_cfg_pkg.sv").read_text()
                )
                self.assertEqual(rvh.group(1) == "1", spec["rvh"])
                self.assertTrue(spec["march"].startswith(f"rv{spec['xlen']}"))
                profile = REGRESSION_CONFIG["profiles"][hello_profile(target)]
                self.assertEqual(profile["kind"], NATIVE_HELLO_KIND)
                self.assertFalse(profile["tandem_enabled"])
                self.assertEqual(profile["toolchain"], "default_toolchain")

    def test_batch_themes(self):
        a4 = {t for t, s in NATIVE_HELLO.items() if s["rvh"]}
        self.assertEqual(a4, set(BATCHES["A4"]))
        for target in BATCHES["A3"]:
            spec = NATIVE_HELLO[target]
            self.assertTrue(target.startswith("summit_"))
            self.assertEqual((spec["xlen"], spec["rvh"]), (64, False))
        for target in BATCHES["A2"]:
            self.assertTrue(target.startswith("summit_"))
            self.assertEqual(NATIVE_HELLO[target]["xlen"], 32)

    def test_the_tier_and_its_full_plan_do_not_change(self):
        self.assertEqual(
            REGRESSION_CONFIG["tiers"]["tier2"],
            [p["profile"] for p in TIER2_PLAN["include"]],
        )
        self.assertEqual(matrix("tier2"), TIER2_PLAN)
        self.assertEqual(matrix("tier2", "", "none"), TIER2_PLAN)
        self.assertEqual(len(REGRESSION_CONFIG["smoke"]["tier2"]), 24)

    def test_plans_with_native_hello(self):
        plan = matrix("tier2", "none", "A0")["include"]
        self.assertEqual([e["core"] for e in plan], BATCHES["A0"])
        for entry in plan:
            self.assertEqual(entry["mode"], NATIVE_HELLO_MODE)
            self.assertEqual(entry["kind"], NATIVE_HELLO_KIND)
            self.assertEqual(entry["artifact"], f"tier2-hello-{entry['core']}")
        both = matrix("tier2", "", "all")["include"]
        self.assertEqual(len(both), 27)
        artifacts = [e["artifact"] for e in both]
        self.assertEqual(len(set(artifacts)), 27)
        names = [f"{e['core']} / {e['mode']}" for e in both]
        self.assertEqual(len(set(names)), 27)
        self.assertEqual(
            [e["core"] for e in matrix("tier2", "none", "A0,summit_titlis")["include"]],
            BATCHES["A0"],
        )
        self.assertEqual(
            [e["core"] for e in matrix("tier2", "none", "summit_dom")["include"]],
            ["summit_dom"],
        )

    def test_bad_selections_are_refused(self):
        for profiles, hello in (
            ("none", ""),
            ("none", "none"),
            ("", "A5"),
            ("", "none,A0"),
            ("", "cv32a65x"),
        ):
            with self.subTest(profiles=profiles, hello=hello):
                with self.assertRaises(ValueError):
                    matrix("tier2", profiles, hello)
        with self.assertRaises(ValueError):
            matrix("tier1", "", "A0")
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.assertEqual(main(["matrix", "--tier", "tier2", "--hello", "A9"]), 1)

    def test_hello_plan_preview(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["hello-plan", "--select", "A3"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual([line.split()[1] for line in lines], BATCHES["A3"])
        self.assertTrue(all(line.startswith("A3 ") for line in lines))

    def test_c_and_float_abi_expectations(self):
        self.assertTrue(nh.has_c("rv32imac_zicsr"))
        self.assertTrue(nh.has_c("rv64gc_zba"))
        self.assertTrue(nh.has_c("rv32im_zicsr_zcb"))
        self.assertFalse(nh.has_c("rv64imah_zicsr_zifencei"))
        self.assertFalse(nh.has_c("rv64imfd_zicsr_zifencei"))
        self.assertFalse(nh.has_c("rv32im_zicsr_zifencei_zba_zbb_zbs_zbc_zbkb"))
        without_c = {t for t, s in NATIVE_HELLO.items() if not nh.has_c(s["march"])}
        self.assertEqual(
            without_c,
            {
                "summit_eiger",
                "summit_saentis",
                "summit_grandcombin",
                "summit_monterosa",
                "summit_dentblanche",
                "summit_grandesjorasses",
            },
        )


def elf_bytes(xlen, flags, machine=nh.EM_RISCV):
    "The header of an ELF file, enough for elf_header()."
    word = 8 if xlen == 64 else 4
    ident = b"\x7fELF" + bytes([2 if xlen == 64 else 1, 1, 1]) + bytes(9)
    head = ident + (2).to_bytes(2, "little") + machine.to_bytes(2, "little")
    head += (1).to_bytes(4, "little") + bytes(3 * word) + flags.to_bytes(4, "little")
    return head.ljust(64, b"\0")


def target_flags(target):
    spec = NATIVE_HELLO[target]
    flags = nh.EF_RISCV_RVC if nh.has_c(spec["march"]) else 0
    return flags | {"soft": 0, "single": 2, "double": 4}[nh.ABI_FLOAT[spec["mabi"]]]


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


class HelloWorkspace:
    "What a passing native Hello job leaves; tests then break it."

    def __init__(self, root, target):
        self.root, self.target = root, target
        self.profile = hello_profile(target)
        spec = NATIVE_HELLO[target]
        build = root / "build" / target
        self.compile_dir = build / "compile" / "hello-world"
        self.elab_dir = build / "elab" / "sim_rtl_verilator_testharness"
        self.run_dir = (
            build / "simulation" / "sim_rtl_verilator_testharness" / "hello-world"
        )
        self.results = root / "ci-results" / self.profile
        self.results.mkdir(parents=True)
        (root / "ci-results" / "source-revision.txt").write_text(SHA + "\n")
        dump(
            root / "ci-results" / "cook-config" / "environment.yml",
            {
                "toolchains": {
                    "github_actions_gcc": {"version": "riscv32-unknown-elf-gcc 13.2.0"},
                    "gcc-15": {
                        "version": BANNER,
                        "build": "source",
                        "sources": PINNED,
                        "multilibs": nh.multilibs(),
                    },
                },
                "simulation_tools": {"verilator": {"version": "Verilator 5.050"}},
                "validation_mode": "rtl-only",
            },
        )
        dump(
            root / "build" / "tier-regression" / self.profile / "cook_report.yml",
            {
                "recipe": "tier-regression",
                "status": "pass",
                "job_started_at": 100,
                "job_end_at": 900,
                "metrics": [
                    {
                        "name": "Selected tests",
                        "data": {NATIVE_HELLO_KIND: ["hello-world"]},
                    }
                ],
            },
        )
        self.compile(march=spec["march"], mabi=spec["mabi"])
        self.elf(spec["xlen"], target_flags(target))
        self.build()
        self.run()
        (root / "artifacts" / "reports").mkdir(parents=True)
        (root / "artifacts" / "reports" / "pipeline_report.html").write_text("<html/>")

    def compile(self, status="pass", **context):
        values = {
            "target": self.target,
            "test_name": "hello-world",
            "toolchain": "default_toolchain",
            "compiler_version": BANNER,
            **context,
        }
        dump(
            self.compile_dir / "cook_report.yml",
            {"recipe": "sw-compile", "status": status, "context": values},
        )

    def elf(self, xlen, flags, recorded=None):
        path = self.results / "hello-world.elf"
        path.write_bytes(elf_bytes(xlen, flags))
        identity = {
            "target": self.target,
            "elf_sha256": recorded or nh.sha256(path),
            "testharness_sha256": "c" * 64,
        }
        dump(self.results / "identity.yml", identity)

    def build(self, status="pass", **options):
        dump(
            self.elab_dir / "cook_report.yml",
            {"recipe": "verilator-testharness-comp", "status": status},
        )
        dump(
            self.elab_dir / "cook_manifest.yml",
            {
                "recipe": "verilator-testharness-comp",
                "options": {
                    "target": self.target,
                    "comp_mode": "rtl",
                    "trace_mode": "notrace",
                    "stats": False,
                    "tandem_enabled": False,
                    **options,
                },
            },
        )

    def run(self, status="pass", step="pass", log=None, **context):
        dump(
            self.run_dir / "cook_report.yml",
            {
                "recipe": "verilator-testharness-run",
                "status": status,
                "fail_kind": None if status == "pass" else "test",
                "label": "3.96 kCycles",
                "job_started_at": 10,
                "job_end_at": 25,
                "context": {
                    "target": self.target,
                    "test_name": "hello-world",
                    "tandem_enabled": False,
                    "sim_timeout": nh.SIM_TIMEOUT,
                    **context,
                },
                "metrics": [
                    {
                        "name": "Summary",
                        "data": [
                            {"step": "Check prerequisites", "status": "pass"},
                            {"step": "Run hello-world", "status": step},
                        ],
                    }
                ],
            },
        )
        elf = f"/home/runner/work/cva6/cva6/build/{self.target}/compile/hello-world/hello-world.elf"
        (self.run_dir / "testharness.log").write_text(
            log
            if log is not None
            else f"{elf} *** SUCCESS *** (tohost = 0) after 3960 cycles\n"
        )

    def summarize(self, outcome="success"):
        build = self.root / "build"
        jobs = [
            {
                "report_path": path.relative_to(self.root).as_posix(),
                "status": (yaml.safe_load(path.read_text()) or {}).get("status"),
            }
            for path in sorted(build.glob("**/cook_report.yml"))
        ]
        passed = sum(job["status"] == "pass" for job in jobs)
        dump(
            self.root / rs.PIPELINE,
            {
                "sha": SHA,
                "env": {"cva6": {"sha": SHA}},
                "status": "pass" if passed == len(jobs) else "fail",
                "jobs_pass": passed,
                "jobs_total": len(jobs),
                "jobs": jobs,
            },
        )
        return rs.validate(
            rs.summarize(
                self.root,
                self.profile,
                regression_outcome=outcome,
                expect_target=self.target,
                expect_sha=SHA,
            )
        )


class HelloEvidenceTest(InRoot):  # pylint: disable=too-many-public-methods
    def workspace(self, target="fpga_linux_cv32a6"):
        return HelloWorkspace(self.fresh(), target)

    def assert_not_pass(self, summary, verdict, reason):
        case = summary["cases"][0]
        self.assertEqual(summary["verdict"], verdict, summary["reasons"])
        self.assertNotEqual(case["verdict"], "pass")
        self.assertTrue(any(reason in r for r in case["reasons"]), case["reasons"])

    def test_complete_runs_pass(self):
        for target in (
            "fpga_linux_cv32a6",
            "summit_dentblanche",
            "summit_saentis",
            "profile_rva23s64",
        ):
            with self.subTest(target=target):
                summary = self.workspace(target).summarize()
                self.assertEqual(summary["verdict"], "pass", summary["reasons"])
                self.assertEqual(summary["kind"], NATIVE_HELLO_KIND)
                self.assertEqual(summary["mode"], NATIVE_HELLO_MODE)
                self.assertFalse(summary["tandem"])
                self.assertEqual(summary["schema_version"], 4)
                self.assertEqual(summary["counts"]["planned"], 1)
                self.assertEqual(summary["totals"], {})
                case = summary["cases"][0]
                self.assertEqual(case["test"], "hello-world")
                self.assertIsNone(case["batch"])
                self.assertIsNone(case["compared"])
                hello = case["hello"]
                self.assertEqual(hello["batch"], NATIVE_HELLO[target]["batch"])
                self.assertEqual(hello["elf"]["class"], NATIVE_HELLO[target]["xlen"])
                self.assertEqual(hello["run"]["cycles"], 3960)
                self.assertEqual(hello["compile"]["compiler"], BANNER)
                self.assertEqual(summary["tools"]["hello_gcc"], BANNER)

    def test_missing_uart_text_is_not_a_failure(self):
        ws = self.workspace()
        self.assertNotIn("Hello", (ws.run_dir / "testharness.log").read_text())
        self.assertEqual(ws.summarize()["verdict"], "pass")

    def test_elf_of_another_width_fails(self):
        ws = self.workspace("fpga_linux_cv32a6")
        ws.elf(64, target_flags("fpga_linux_cv32a6"))
        self.assert_not_pass(ws.summarize(), "fail", "ELF64 on an RV32 target")

    def test_c_flag_on_a_target_without_c_fails(self):
        ws = self.workspace("summit_dentblanche")
        ws.elf(64, target_flags("summit_dentblanche") | nh.EF_RISCV_RVC)
        self.assert_not_pass(ws.summarize(), "fail", "with the C flag")

    def test_missing_c_flag_on_a_c_target_fails(self):
        ws = self.workspace("summit_titlis")
        ws.elf(32, target_flags("summit_titlis") & ~nh.EF_RISCV_RVC)
        self.assert_not_pass(ws.summarize(), "fail", "without the C flag")

    def test_other_float_abi_fails(self):
        ws = self.workspace("summit_saentis")
        ws.elf(32, 0)
        self.assert_not_pass(ws.summarize(), "fail", "float ABI soft")

    def test_missing_elf_is_unproven(self):
        ws = self.workspace()
        (ws.results / "hello-world.elf").unlink()
        self.assert_not_pass(ws.summarize(), "incomplete", "no hello-world ELF")

    def test_elf_the_runner_did_not_record_is_unproven(self):
        ws = self.workspace()
        ws.elf(32, target_flags("fpga_linux_cv32a6"), recorded="d" * 64)
        self.assert_not_pass(ws.summarize(), "incomplete", "not the one the runner")

    def test_other_march_or_compiler_fails(self):
        for context, reason in (
            (
                {"march": "rv32imc_zicsr_zifencei"},
                "compiled for rv32imc_zicsr_zifencei",
            ),
            ({"mabi": "ilp32d"}, "compiled for"),
            ({"compiler_version": "riscv32-unknown-elf-gcc 13.2.0"}, "compiled with"),
        ):
            with self.subTest(context=context):
                ws = self.workspace()
                spec = NATIVE_HELLO["fpga_linux_cv32a6"]
                ws.compile(**{"march": spec["march"], "mabi": spec["mabi"], **context})
                self.assert_not_pass(ws.summarize(), "fail", reason)

    def test_unpinned_toolchain_fails(self):
        path = Path("ci-results") / "cook-config" / "environment.yml"
        for change, reason in (
            (lambda g: g["sources"]["newlib"].update(sha256="e" * 64), "pinned GCC15"),
            (lambda g: g.update(build="prebuilt"), "pinned GCC15"),
            (lambda g: g["multilibs"].pop(), "other multilibs"),
        ):
            with self.subTest(reason=reason):
                ws = self.workspace()
                environment = yaml.safe_load((ws.root / path).read_text())
                change(environment["toolchains"]["gcc-15"])
                dump(ws.root / path, environment)
                self.assert_not_pass(ws.summarize(), "fail", reason)

    def test_xpack_banner_fails(self):
        # The emulated-TLS xPack build is not the compiler of the smoke.
        ws = self.workspace()
        spec = NATIVE_HELLO[ws.target]
        ws.compile(
            march=spec["march"], mabi=spec["mabi"], compiler_version=XPACK_BANNER
        )
        self.assert_not_pass(
            ws.summarize(), "fail", "compiled with 'riscv-none-elf-gcc (xPack"
        )

    def test_missing_compile_report_is_unproven(self):
        ws = self.workspace()
        (ws.compile_dir / "cook_report.yml").unlink()
        self.assert_not_pass(
            ws.summarize(), "incomplete", "no hello-world compile report"
        )

    def test_model_of_another_target_or_mode_fails(self):
        for options in (
            {"target": "summit_titlis"},
            {"tandem_enabled": True},
            {"trace_mode": "fast"},
        ):
            with self.subTest(options=options):
                ws = self.workspace()
                ws.build(**options)
                self.assert_not_pass(ws.summarize(), "fail", "TestHarness built with")

    def test_failed_or_timed_out_run_fails(self):
        ws = self.workspace()
        ws.run(status="fail", step="fail")
        self.assert_not_pass(ws.summarize(), "fail", "Cook status 'fail'")

    def test_success_banner_without_its_step_is_not_a_pass(self):
        # The banner a stopped simulator can print is not the recipe's verdict.
        ws = self.workspace()
        ws.run(step="fail")
        self.assert_not_pass(
            ws.summarize(), "fail", "no passing 'Run hello-world' step"
        )

    def test_banner_without_cycle_count_is_unproven(self):
        ws = self.workspace()
        ws.run(log=f"x.elf {rs.TOHOST_SUCCESS}\n")
        self.assert_not_pass(ws.summarize(), "incomplete", "tohost success lines")

    def test_run_of_another_elf_fails(self):
        ws = self.workspace()
        other = "/w/build/summit_titlis/compile/hello-world/hello-world.elf"
        ws.run(log=f"{other} {rs.TOHOST_SUCCESS} after 10 cycles\n")
        self.assert_not_pass(ws.summarize(), "fail", "the run loaded")

    def test_other_timeout_is_unproven(self):
        ws = self.workspace()
        ws.run(sim_timeout=500)
        self.assert_not_pass(ws.summarize(), "incomplete", "sim_timeout 500")

    def test_failed_step_or_other_matrix_target_is_not_a_pass(self):
        ws = self.workspace()
        self.assertNotEqual(ws.summarize("failure")["verdict"], "pass")
        summary = rs.validate(
            rs.summarize(
                ws.root,
                ws.profile,
                regression_outcome="success",
                expect_target="summit_titlis",
            )
        )
        self.assertNotEqual(summary["verdict"], "pass")

    def test_validate_keeps_native_hello_out_of_tandem(self):
        summary = self.workspace().summarize()
        summary["tandem"] = True
        with self.assertRaises(ValueError):
            rs.validate(summary)
        summary = self.workspace().summarize()
        summary["kind"] = "other"
        with self.assertRaises(ValueError):
            rs.validate(summary)
        summary = self.workspace().summarize()
        summary["mode"] = "self-check"
        with self.assertRaises(ValueError):
            rs.validate(summary)

    def test_step_summary(self):
        text = rs.markdown(self.workspace().summarize())
        self.assertIn("N/A (native Hello, RTL only)", text)
        self.assertIn("No Spike comparison", text)
        self.assertIn("ELF32 C soft float ABI", text)


class HelloAggregateTest(InRoot):
    def write(self, entry, **change):
        if entry.get("kind") == NATIVE_HELLO_KIND:
            summary = HelloWorkspace(self.fresh(), entry["core"]).summarize()
        else:
            # pylint: disable-next=import-outside-toplevel
            from test_regression_summary import Workspace

            ws = Workspace(self.fresh(), entry["profile"])
            summary = ws.summarize()
        summary.update(change)
        path = self.tmp / "artifacts" / entry["artifact"] / rs.SUMMARY_PATH
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(summary))
        return path

    def test_a0_with_one_evidence_missing_is_never_green(self):
        plan = matrix("tier2", "none", "A0")
        for entry in plan["include"][:-1]:
            self.write(entry)
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "incomplete", result["reasons"])
        self.assertIsNone(result["dut_sha"])
        missing = result["profiles"][-1]
        self.assertEqual(missing["status"], "missing")
        self.assertEqual(missing["target"], "profile_rva20s64")
        self.assertEqual(
            result["counts"][NATIVE_HELLO_KIND],
            {
                "profiles": 3,
                "passed_profiles": 2,
                "tests_planned": 2,
                "tests_passed": 2,
            },
        )

    def test_regressions_and_native_hello_are_counted_apart(self):
        plan = matrix("tier2", "", "A0")
        for entry in plan["include"]:
            self.write(entry)
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "pass", result["reasons"])
        self.assertEqual(
            result["counts"],
            {
                "regression": {
                    "profiles": 3,
                    "passed_profiles": 3,
                    "tests_planned": 34,
                    "tests_passed": 34,
                },
                NATIVE_HELLO_KIND: {
                    "profiles": 3,
                    "passed_profiles": 3,
                    "tests_planned": 3,
                    "tests_passed": 3,
                },
            },
        )
        rs.validate_run(result)

    def test_native_hello_never_stands_for_the_regression_of_its_target(self):
        plan = matrix("tier2", "", "A0")
        for entry in plan["include"]:
            self.write(entry)
        regression = (
            self.tmp / "artifacts" / "tier2-regression-summit_titlis" / rs.SUMMARY_PATH
        )
        hello = self.tmp / "artifacts" / "tier2-hello-summit_titlis" / rs.SUMMARY_PATH
        regression.write_text(hello.read_text())
        result = rs.aggregate(plan, self.tmp / "artifacts", "success", SHA)
        self.assertEqual(result["verdict"], "fail")
        record = next(
            p for p in result["profiles"] if p["profile"] == "tier2-rv32-superscalar"
        )
        self.assertEqual(record["status"], "fail")
        self.assertIn("summary of a native-hello profile", record["detail"])

    def test_cli_reports_the_counts(self):
        plan = matrix("tier2", "none", "A0")
        for entry in plan["include"]:
            self.write(entry)
        args = ["aggregate", "--plan", json.dumps(plan), "--artifacts"]
        args += [str(self.tmp / "artifacts"), "--execute-result", "success"]
        args += ["--expect-sha", SHA, "--output", str(self.tmp / "run.json")]
        # The step summary, as in Actions, also when this test runs there.
        step_summary = self.tmp / "step-summary.md"
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(step_summary)}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rs.main(args), 0)
        self.assertIn(
            "native-hello: 3/3 profiles, 3/3 executions passed",
            step_summary.read_text(encoding="utf-8"),
        )


class ToolchainTest(unittest.TestCase):
    def test_elf_header(self):
        for xlen in (32, 64):
            with tempfile.NamedTemporaryFile() as handle:
                Path(handle.name).write_bytes(elf_bytes(xlen, 0x5))
                header = nh.elf_header(Path(handle.name))
                self.assertEqual(
                    (header["class"], header["rvc"], header["float_abi"]),
                    (xlen, True, "double"),
                )
        with tempfile.NamedTemporaryFile() as handle:
            Path(handle.name).write_bytes(b"#!/bin/sh\n" * 8)
            with self.assertRaises(ValueError):
                nh.elf_header(Path(handle.name))

    def test_multilibs_cover_every_target(self):
        # One library per base ISA and ABI; each target finds one of its ABI
        # whose ISA is a subset of its own, as GCC selects it.
        self.assertEqual(len(nh.multilibs()), 12)
        letters = lambda arch: set(arch[4:].split("_")[0].replace("g", "imafd"))
        for target, spec in NATIVE_HELLO.items():
            with self.subTest(target=target):
                own = [
                    entry
                    for entry in nh.multilibs()
                    if entry.split("-")[1] == spec["mabi"]
                    and entry[:4] == spec["march"][:4]
                    and letters(entry) == letters(spec["march"]) & set("imafdc")
                ]
                self.assertEqual(len(own), 1)
        self.assertEqual(
            nh.gcc15_spec()["multilib_generator"], ";".join(nh.multilibs())
        )

    def test_gcc15_key_follows_its_inputs(self):
        spec = nh.gcc15_spec()
        text = json.dumps(spec, indent=2, sort_keys=True) + "\n"
        key = nh.gcc15_key(ROOT, text)
        self.assertTrue(key.startswith("cook-gcc-15.2.0-source-"))
        self.assertEqual(key, nh.gcc15_key(ROOT, text))
        self.assertNotEqual(key, nh.gcc15_key(ROOT, text.replace("4.5.0", "4.6.0")))
        for source in nh.GCC15["sources"].values():
            self.assertRegex(source["sha256"], "^[0-9a-f]{64}$")
            self.assertRegex(source["commit"], "^[0-9a-f]{40}$")
            self.assertIn(source["version"], source["url"])
            self.assertTrue(source["url"].startswith("https://"))

    def test_probe_targets(self):
        self.assertEqual(nh.probe_targets("all"), list(NATIVE_HELLO))
        self.assertEqual(
            nh.probe_targets("summit_titlis,fpga_linux_cv32a6"),
            ["fpga_linux_cv32a6", "summit_titlis"],
        )
        for wrong in ("", ",", "summit_titlis,cv32a65x"):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                nh.probe_targets(wrong)

    def test_workflow_builds_gcc15_once(self):
        text = (WORKFLOWS / "cook-tier2-regression.yml").read_text(encoding="utf-8")
        flow = yaml.safe_load(text)
        self.assertNotIn("xpack", text.lower())
        toolchain = flow["jobs"]["toolchain"]
        # Native Hello and Thales ports both compile with it.
        self.assertEqual(toolchain["if"], "needs.plan.outputs.gcc15 == 'true'")
        self.assertLessEqual(toolchain["timeout-minutes"], 180)
        steps = {
            step.get("name") or step.get("uses"): step for step in toolchain["steps"]
        }
        build = steps["Build GCC 15.2.0 from the pinned sources"]
        # Built only when the cache has no build of this key, then saved.
        self.assertEqual(build["if"], "steps.cache.outputs.cache-hit != 'true'")
        self.assertIn(".github/cook/build-gcc15.sh", build["run"])
        saves = [
            s
            for s in toolchain["steps"]
            if s.get("uses", "").startswith("actions/cache/save")
        ]
        self.assertEqual(len(saves), 1)
        self.assertEqual(saves[0]["with"]["key"], "${{ steps.spec.outputs.key }}")
        # The matrix jobs run native Hello only after the compile check, with
        # the same build, never building their own.
        execute = flow["jobs"]["execute"]
        self.assertEqual(execute["needs"], ["plan", "toolchain"])
        steps = {step.get("name"): step for step in execute["steps"]}
        self.assertIn(
            "needs.toolchain.result != 'success'",
            steps["Require the native Hello compile check"]["if"],
        )
        restore = steps["Restore GCC 15.2.0 for native Hello"]
        self.assertEqual(restore["with"]["key"], "${{ needs.toolchain.outputs.key }}")
        self.assertTrue(restore["with"]["fail-on-cache-miss"])
        for name in (
            "Restore GCC 15.2.0 for native Hello",
            "Install GCC 15.2.0 for native Hello",
        ):
            # Also in the job of a Thales port; never in a regression's.
            self.assertEqual(
                steps[name]["if"],
                "matrix.kind == 'native-hello' || startsWith(matrix.kind, 'thales-')",
            )
        self.assertNotIn("build-gcc15", json.dumps(execute))


if __name__ == "__main__":
    unittest.main()

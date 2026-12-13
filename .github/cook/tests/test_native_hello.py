# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The AXI24 native Hello: its runner, its evidence gate and its workflow.

Every Cook report here is a fixture, modelled on those of the pilot's native
Hello of fpga_linux_cv32a6 (run 47812985203): no program is compiled or
simulated. Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
import axi24
import gcc15
import native_hello as nh
import prepare_dependencies as pd
import regression_summary as rs

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "89abcdef0123456789abcdef0123456789abcdef"
TARGET = "fpga_linux_cv32a6"
BANNER = gcc15.GCC15["banner"]
XPACK_BANNER = "riscv-none-elf-gcc (xPack GNU RISC-V Embedded GCC x86_64) 15.2.0"
RUN_ENV = {
    "GITHUB_RUN_ID": "100",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REPOSITORY": "owner/cva6",
}
RUN = {"run_id": 100, "run_attempt": 1, "event": "workflow_dispatch"}
PINNED = {
    name: {"version": source["version"], "sha256": source["sha256"]}
    for name, source in gcc15.GCC15["sources"].items()
}
SUCCESS_LINE = (
    "/home/runner/work/cva6/cva6/build/{target}/compile/hello-world/hello-world.elf"
    " *** SUCCESS *** (tohost = 0) after 3939 cycles\n"
)


def elf_bytes(xlen, flags, machine=nh.EM_RISCV):
    "The header of an ELF file, enough for elf_header()."
    word = 8 if xlen == 64 else 4
    ident = b"\x7fELF" + bytes([2 if xlen == 64 else 1, 1, 1]) + bytes(9)
    head = ident + (2).to_bytes(2, "little") + machine.to_bytes(2, "little")
    head += (1).to_bytes(4, "little") + bytes(3 * word) + flags.to_bytes(4, "little")
    return head.ljust(64, b"\0")


def target_flags(spec):
    flags = nh.EF_RISCV_RVC if nh.has_c(spec["march"]) else 0
    return flags | {"soft": 0, "single": 2, "double": 4}[nh.ABI_FLOAT[spec["mabi"]]]


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def edit(path, change):
    """Rewrite the YAML or JSON file `path` with change(data), or with what
    change() returns when it returns something."""
    json_file = path.suffix == ".json"
    data = (
        json.loads(path.read_text()) if json_file else yaml.safe_load(path.read_text())
    )
    result = change(data)
    data = data if result is None else result
    path.write_text(json.dumps(data) if json_file else yaml.safe_dump(data))


def contradicted():
    "Ways a summary can say pass against its own evidence."
    return {
        "run failed": lambda s: s["hello"]["run"].update(status="fail"),
        "compile failed": lambda s: s["hello"]["compile"].update(status="fail"),
        "build failed": lambda s: s["hello"]["build"].update(status="fail"),
        "runner on another commit": lambda s: s["runner"].update(
            source_revision=OTHER_SHA
        ),
        "runner of another target": lambda s: s["runner"].update(
            target="summit_titlis"
        ),
        "identity of another target": lambda s: s["hello"]["identity"].update(
            target="summit_titlis"
        ),
        "no model digest": lambda s: s["hello"]["identity"].update(
            testharness_sha256="not-recorded"
        ),
        "not the recorded model": lambda s: s["hello"].update(
            testharness_sha256="d" * 64
        ),
        "not the recorded ELF": lambda s: s["hello"]["identity"].update(
            elf_sha256="d" * 64
        ),
        "patch not in place": lambda s: s["dependencies"]["submodule_patches"].update(
            {"verif/core-v-verif": False}
        ),
        "no required patch": lambda s: s["dependencies"].update(required_patches=[]),
        "dependency problems": lambda s: s["dependencies"].update(problems=["x"]),
    }


def ill_typed():
    "Summaries whose fields are not of their type."
    return {
        "hello": lambda s: s.update(hello=[]),
        "hello.run": lambda s: s["hello"].update(run=[]),
        "hello.elf": lambda s: s["hello"].update(elf=[]),
        "runner": lambda s: s.update(runner=[]),
        "failures": lambda s: s.update(failures="none"),
        "mode": lambda s: s.update(mode=1),
        "incomplete with failures": lambda s: s.update(
            verdict="incomplete", failures=["x"]
        ),
    }


def misconfigured():
    """Ways a passing summary can record a build, compilation or ELF other
    than the one the registry gives its target: (name, change, field named)."""

    def options(**changes):
        return lambda s: s["hello"]["build"]["options"].update(changes)

    def compiled(**changes):
        return lambda s: s["hello"]["compile"].update(changes)

    def elf(**changes):
        return lambda s: s["hello"]["elf"].update(changes)

    cases = {
        "model of another target": (
            options(target="summit_titlis"),
            "hello.build.options.target",
        ),
        "gate-level model": (
            options(comp_mode="gate"),
            "hello.build.options.comp_mode",
        ),
        "model with a trace": (
            options(trace_mode="fst"),
            "hello.build.options.trace_mode",
        ),
        "model with the tandem": (
            options(tandem_enabled=True),
            "hello.build.options.tandem_enabled",
        ),
        "tandem recorded as 0": (
            options(tandem_enabled=0),
            "hello.build.options.tandem_enabled",
        ),
        "no model options": (
            lambda s: s["hello"]["build"].pop("options"),
            "hello.build.options.target",
        ),
        "compiled for RV64": (
            compiled(march="rv64imac_zicsr_zbkb_zifencei"),
            "hello.compile.march",
        ),
        "compiled for lp64": (compiled(mabi="lp64"), "hello.compile.mabi"),
        "ELF64": (elf(**{"class": 64}), "hello.elf.class"),
        "ELF without C": (elf(rvc=False), "hello.elf.rvc"),
        "ELF of another float ABI": (elf(float_abi="double"), "hello.elf.float_abi"),
        "ELF of another machine": (elf(machine=62), "hello.elf.machine"),
    }
    return [(name, change, field) for name, (change, field) in cases.items()]


def fixture_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
    env.pop("TIER_TRIGGER", None)
    env.pop("DUT_REF", None)
    return {**env, **RUN_ENV, **extra}


class HelloWorkspace:
    "What a passing native Hello job leaves; tests then break it."

    def __init__(self, root, target=TARGET):
        self.root, self.target = root, target
        self.registry = axi24.load()
        self.spec = self.registry["targets"][target]
        self.where = nh.paths(root, target)
        self.where["results"].mkdir(parents=True)
        (root / "ci-results" / "source-revision.txt").write_text(SHA + "\n")
        self.dependencies()
        self.environment()
        self.runner()
        self.compile(march=self.spec["march"], mabi=self.spec["mabi"])
        self.elf(self.spec["xlen"], target_flags(self.spec))
        self.build()
        self.run()
        (root / "artifacts" / "reports").mkdir(parents=True)
        (root / rs.PIPELINE_HTML).write_text("<html/>")
        self.merged = False

    def dependencies(self, **changes):
        "The record of `prepare_dependencies.py --repos none`, as prepare() writes it."
        record = {
            "schema": pd.SCHEMA,
            "schema_version": 1,
            "started": "2026-12-11T00:00:00+00:00",
            "requested": [],
            "not_requested": list(pd.declared(ROOT)),
            "repos": {},
            # Cook's patch state of each series the tree declares.
            "submodule_patches": {path: True for path in nh.required_patches(ROOT)},
            "problems": [],
            "status": "ready",
            "finished": "2026-12-11T00:00:01+00:00",
            **changes,
        }
        path = self.root / "ci-results" / "prepare-dependencies.json"
        path.write_text(json.dumps(record))
        return record

    def runner(self, **context):
        "The runner's RecipeReport, with the context run() gives it."
        dump(
            self.where["runner"] / "cook_report.yml",
            {
                "recipe": nh.RUNNER,
                "status": "pass",
                "job_started_at": 100,
                "job_end_at": 900,
                "context": {
                    "target": self.target,
                    "mode": self.registry["hello"]["mode"],
                    "test": nh.TEST,
                    "source_revision": SHA,
                    "batch": self.spec["batch"],
                    "toolchain": self.registry["hello"]["toolchain"],
                    "tandem_enabled": False,
                    **context,
                },
                "metrics": [{"name": "Selected tests", "data": {nh.KIND: [nh.TEST]}}],
            },
        )

    def environment(self, **entry):
        dump(
            self.root / "ci-results" / "cook-config" / "environment.yml",
            {
                "toolchains": {
                    "github_actions_gcc": {"version": "riscv32-unknown-elf-gcc 13.2.0"},
                    "gcc-15": {
                        "version": BANNER,
                        "build": "source",
                        "sources": PINNED,
                        "multilibs": gcc15.multilibs(),
                        **entry,
                    },
                },
                "simulation_tools": {"verilator": {"version": "Verilator 5.050"}},
                "validation_mode": "rtl-only",
            },
        )

    def compile(self, status="pass", **context):
        dump(
            self.where["compile"] / "cook_report.yml",
            {
                "recipe": "sw-compile",
                "status": status,
                "context": {
                    "target": self.target,
                    "test_name": nh.TEST,
                    "toolchain": "default_toolchain",
                    "compiler_version": BANNER,
                    **context,
                },
            },
        )

    def elf(self, xlen, flags, recorded=None, machine=nh.EM_RISCV):
        path = self.where["results"] / "hello-world.elf"
        path.write_bytes(elf_bytes(xlen, flags, machine))
        dump(
            self.where["results"] / "identity.yml",
            {
                "target": self.target,
                "elf_sha256": recorded or nh.sha256(path),
                "testharness_sha256": "c" * 64,
            },
        )

    def build(self, status="pass", **options):
        dump(
            self.where["elab"] / "cook_report.yml",
            {"recipe": "verilator-testharness-comp", "status": status},
        )
        dump(
            self.where["elab"] / "cook_manifest.yml",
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
            self.where["run"] / "cook_report.yml",
            {
                "recipe": "verilator-testharness-run",
                "status": status,
                "fail_kind": None if status == "pass" else "test",
                "label": "3.94 kCycles",
                "context": {
                    "target": self.target,
                    "test_name": nh.TEST,
                    "comp_mode": "rtl",
                    "tandem_enabled": False,
                    "trace_mode": "notrace",
                    "sim_timeout": 300,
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
        (self.where["run"] / "testharness.log").write_text(
            log if log is not None else SUCCESS_LINE.format(target=self.target)
        )

    def pipeline(self, **changes):
        jobs = [
            {
                "report_path": path.relative_to(self.root).as_posix(),
                "status": (yaml.safe_load(path.read_text()) or {}).get("status"),
            }
            for path in sorted((self.root / "build").glob("**/cook_report.yml"))
        ]
        passed = sum(job["status"] == "pass" for job in jobs)
        report = {
            "sha": SHA,
            "env": {"cva6": {"sha": SHA}},
            "status": "pass" if passed == len(jobs) else "fail",
            "jobs_pass": passed,
            "jobs_total": len(jobs),
            "jobs": jobs,
            **changes,
        }
        dump(self.root / rs.PIPELINE, report)
        self.merged = True

    def summarize(self, outcome="success", toolchain="success", sha=SHA, target=None):
        if not self.merged:
            self.pipeline()
        return nh.validate(
            nh.summarize(
                self.root,
                target or self.target,
                expect_sha=sha,
                run_outcome=outcome,
                toolchain_result=toolchain,
                registry=self.registry,
            )
        )


class InRoot(unittest.TestCase):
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
        return Path(tempfile.mkdtemp(dir=self.tmp))

    def workspace(self, target=TARGET):
        return HelloWorkspace(self.fresh(), target)

    def assert_verdict(self, summary, verdict, reason):
        self.assertEqual(summary["verdict"], verdict, summary["reasons"])
        self.assertTrue(
            any(reason in text for text in summary["reasons"]),
            f"{reason!r} not in {summary['reasons']}",
        )


class ElfTest(unittest.TestCase):
    def test_elf_header(self):
        self.assertEqual(
            nh.elf_header_from(elf_bytes(32, 0x1)),
            {
                "class": 32,
                "machine": nh.EM_RISCV,
                "flags": "0x1",
                "rvc": True,
                "float_abi": "soft",
            },
        )
        self.assertEqual(nh.elf_header_from(elf_bytes(64, 0x4))["float_abi"], "double")
        for data in (b"", b"MZ" + bytes(62), b"\x7fELF" + bytes(60)):
            with self.assertRaises(ValueError):
                nh.elf_header_from(data)

    def test_c_and_float_abi_expectations(self):
        self.assertTrue(nh.has_c("rv32imac_zicsr"))
        self.assertTrue(nh.has_c("rv64gc_zba"))
        self.assertTrue(nh.has_c("rv32im_zicsr_zcb"))
        self.assertFalse(nh.has_c("rv64imah_zicsr_zifencei"))
        self.assertFalse(nh.has_c("rv32im_zicsr_zifencei_zba_zbb_zbs_zbc_zbkb"))
        for target, spec in axi24.load()["targets"].items():
            with self.subTest(target):
                self.assertIn(spec["mabi"], nh.ABI_FLOAT)


class EvidenceTest(InRoot):  # pylint: disable=too-many-public-methods
    def test_complete_run_passes(self):
        summary = self.workspace().summarize()
        self.assertEqual(summary["verdict"], "pass", summary["reasons"])
        self.assertEqual(summary["hello"]["run"]["cycles"], 3939)
        self.assertEqual(summary["hello"]["compile"]["compiler"], BANNER)
        self.assertEqual(summary["hello"]["elf"]["class"], 32)
        self.assertTrue(summary["hello"]["elf"]["rvc"])
        self.assertEqual(summary["source"]["dut_sha"], SHA)
        self.assertEqual(summary["source"]["run_id"], 100)
        self.assertEqual(summary["batch"], "A0")
        self.assertEqual(summary["cook_jobs"], {"passed": 4, "total": 4})

    def test_elf_of_another_isa_fails(self):
        cases = {
            "ELF64 on an RV32 target": (64, 0x1, nh.EM_RISCV),
            "without the C flag": (32, 0x0, nh.EM_RISCV),
            "float ABI single": (32, 0x3, nh.EM_RISCV),
            "not RISC-V": (32, 0x1, 62),
        }
        for reason, (xlen, flags, machine) in cases.items():
            with self.subTest(reason):
                ws = self.workspace()
                ws.elf(xlen, flags, machine=machine)
                self.assert_verdict(ws.summarize(), "fail", reason.split(" on ")[0])

    def test_missing_or_unrecorded_elf_is_incomplete(self):
        ws = self.workspace()
        (ws.where["results"] / "hello-world.elf").unlink()
        self.assert_verdict(ws.summarize(), "incomplete", "no hello-world ELF")
        ws = self.workspace()
        ws.elf(32, 0x1, recorded="d" * 64)
        self.assert_verdict(
            ws.summarize(), "incomplete", "not the one the runner recorded"
        )

    def test_other_march_or_compiler_fails(self):
        cases = {
            "compiled for rv32imc": {"march": "rv32imc"},
            "compiled with 'riscv32-unknown-elf-gcc": {
                "compiler_version": "riscv32-unknown-elf-gcc (GCC) 13.2.0"
            },
            "xPack": {"compiler_version": XPACK_BANNER},
        }
        for reason, context in cases.items():
            with self.subTest(reason):
                ws = self.workspace()
                ws.compile(
                    **{"march": ws.spec["march"], "mabi": ws.spec["mabi"], **context}
                )
                self.assert_verdict(ws.summarize(), "fail", reason)

    def test_toolchain_not_built_as_pinned_fails(self):
        cases = {
            "not built from the pinned": {"build": "download"},
            "other multilibs": {"multilibs": gcc15.multilibs()[:-1]},
        }
        for reason, entry in cases.items():
            with self.subTest(reason):
                ws = self.workspace()
                ws.environment(**entry)
                self.assert_verdict(ws.summarize(), "fail", reason)
        ws = self.workspace()
        (ws.root / "ci-results" / "cook-config" / "environment.yml").unlink()
        self.assert_verdict(
            ws.summarize(), "incomplete", "no gcc-15 toolchain recorded"
        )

    def test_missing_compile_report_is_incomplete(self):
        ws = self.workspace()
        (ws.where["compile"] / "cook_report.yml").unlink()
        self.assert_verdict(
            ws.summarize(), "incomplete", "no hello-world compile report"
        )

    def test_model_of_another_target_or_mode_fails(self):
        for options in (
            {"target": "summit_titlis"},
            {"trace_mode": "fst"},
            {"tandem_enabled": True},
            {"comp_mode": "gate"},
        ):
            with self.subTest(options):
                ws = self.workspace()
                ws.build(**options)
                self.assert_verdict(ws.summarize(), "fail", "TestHarness built with")

    def test_failed_run_fails(self):
        ws = self.workspace()
        ws.run(status="fail", step="fail")
        summary = ws.summarize(outcome="failure")
        self.assert_verdict(summary, "fail", "hello-world run 'fail'")

    def test_success_line_without_its_step_or_with_tandem_fails(self):
        ws = self.workspace()
        ws.run(step="fail")
        self.assert_verdict(ws.summarize(), "fail", "no passing 'Run hello-world' step")
        ws = self.workspace()
        ws.run(tandem_enabled=True)
        self.assert_verdict(ws.summarize(), "fail", "run with tandem_enabled True")

    def test_log_without_one_cycle_count_is_incomplete(self):
        for log in (
            "",
            "*** SUCCESS *** (tohost = 0)\n",
            SUCCESS_LINE.format(target=TARGET) * 2,
        ):
            with self.subTest(log=log):
                ws = self.workspace()
                ws.run(log=log)
                self.assertEqual(ws.summarize()["verdict"], "incomplete")

    def test_failure_marker_or_another_elf_fails(self):
        ws = self.workspace()
        ws.run(log=SUCCESS_LINE.format(target=TARGET) + "*** FAILED *** (tohost = 3)\n")
        self.assert_verdict(ws.summarize(), "fail", "failure marker")
        ws = self.workspace()
        ws.run(log=SUCCESS_LINE.format(target="summit_titlis"))
        self.assert_verdict(ws.summarize(), "fail", "the run loaded")

    def test_other_timeout_is_incomplete(self):
        ws = self.workspace()
        ws.run(sim_timeout=3000)
        self.assert_verdict(ws.summarize(), "incomplete", "sim_timeout 3000")

    def test_uart_bytes_do_not_hide_the_verdict(self):
        ws = self.workspace()
        (ws.where["run"] / "testharness.log").write_bytes(
            b"\xff\xfeHello\n" + SUCCESS_LINE.format(target=TARGET).encode()
        )
        self.assertEqual(ws.summarize()["verdict"], "pass")

    def test_toolchain_failure_leaves_the_target_missing(self):
        root = self.fresh()
        (root / "ci-results").mkdir()
        (root / "ci-results" / "source-revision.txt").write_text(SHA + "\n")
        summary = nh.validate(
            nh.summarize(
                root,
                TARGET,
                expect_sha=SHA,
                run_outcome="skipped",
                toolchain_result="failure",
                registry=axi24.load(),
            )
        )
        self.assert_verdict(summary, "missing", "GCC 15.2.0 toolchain job failure")
        self.assertIn("no record of the dependency preparation", summary["reasons"])

    def test_dependencies_not_ready_or_step_not_successful_is_not_a_pass(self):
        ws = self.workspace()
        (ws.root / "ci-results" / "prepare-dependencies.json").write_text(
            json.dumps({"status": "failed", "problems": ["patches not in place"]})
        )
        self.assert_verdict(ws.summarize(), "incomplete", "dependencies not prepared")
        ws = self.workspace()
        self.assert_verdict(
            ws.summarize(outcome="failure"), "incomplete", "native Hello step failure"
        )
        ws = self.workspace()
        self.assert_verdict(
            ws.summarize(toolchain="cancelled"), "incomplete", "toolchain job cancelled"
        )

    def test_other_commit_or_no_commit(self):
        ws = self.workspace()
        self.assert_verdict(
            ws.summarize(sha=OTHER_SHA), "fail", f"not the expected {OTHER_SHA}"
        )
        ws = self.workspace()
        (ws.root / "ci-results" / "source-revision.txt").unlink()
        self.assert_verdict(ws.summarize(), "incomplete", "no checked-out commit")

    def test_unified_report_must_agree(self):
        ws = self.workspace()
        ws.pipeline(sha=OTHER_SHA)
        self.assert_verdict(ws.summarize(), "incomplete", "unified Cook report sha")
        ws = self.workspace()
        (ws.root / rs.PIPELINE_HTML).unlink()
        self.assert_verdict(ws.summarize(), "incomplete", "no unified Cook report")
        ws = self.workspace()
        ws.build(status="fail")
        self.assertEqual(ws.summarize()["verdict"], "fail")

    def test_target_not_enabled_or_not_axi_fails(self):
        for target in ("summit_titlis", "cv32a65x"):
            with self.subTest(target):
                ws = self.workspace()
                ws.registry["targets"]["summit_titlis"]["hello"] = "pending"
                self.assert_verdict(
                    ws.summarize(target=target), "fail", "not an enabled AXI24"
                )

    def test_validate_refuses_a_pass_without_its_evidence(self):
        summary = self.workspace().summarize()
        tampered = {
            "reasons": lambda s: s.update(reasons=["x"]),
            "cycles": lambda s: s["hello"]["run"].update(cycles=None),
            "toolchain": lambda s: s.update(toolchain_job="failure"),
            "dependencies": lambda s: s.update(dependencies=None),
            "sha": lambda s: s["source"].update(expected_sha=OTHER_SHA),
            "run": lambda s: s["source"].update(run_attempt=None),
            "compiler": lambda s: s["hello"]["compile"].update(compiler=XPACK_BANNER),
            "jobs": lambda s: s.update(cook_jobs={"passed": 3, "total": 4}),
            "schema": lambda s: s.update(schema_version=2),
            "verdict": lambda s: s.update(verdict="green"),
            "target": lambda s: s.update(target="../x"),
        }
        for name, change in tampered.items():
            with self.subTest(name):
                broken = json.loads(json.dumps(summary))
                change(broken)
                with self.assertRaises(ValueError):
                    nh.validate(broken)
        with self.assertRaises(ValueError):
            nh.validate({**summary, "verdict": "fail", "failures": []})


class IdentityTest(InRoot):
    "One commit and one target, from the plan to the runner and its files."

    def test_runner_on_another_commit_fails(self):
        ws = self.workspace()
        ws.runner(source_revision=OTHER_SHA)
        summary = ws.summarize()
        self.assert_verdict(
            summary, "fail", f"the runner ran on {OTHER_SHA}, not the checked-out {SHA}"
        )
        self.assertEqual(summary["runner"]["source_revision"], OTHER_SHA)
        ws = self.workspace()
        ws.runner(source_revision=OTHER_SHA)
        (ws.root / "ci-results" / "source-revision.txt").unlink()
        self.assert_verdict(
            ws.summarize(), "fail", f"the runner ran on {OTHER_SHA}, not the planned"
        )

    def test_runner_of_no_commit_or_another_target_is_incomplete(self):
        runner = ("build", nh.RUNNER, TARGET, "cook_report.yml")
        cases = {
            "the runner recorded no commit (source_revision None)": {
                "source_revision": None
            },
            "the runner recorded no commit (source_revision 'abc')": {
                "source_revision": "abc"
            },
            "runner report of target 'summit_titlis'": {"target": "summit_titlis"},
            "runner context mode 'live Spike'": {"mode": "live Spike"},
            "runner context batch 'A1'": {"batch": "A1"},
        }
        for reason, context in cases.items():
            with self.subTest(reason):
                ws = self.workspace()
                ws.runner(**context)
                self.assert_verdict(ws.summarize(), "incomplete", reason)
        ws = self.workspace()
        edit(ws.root.joinpath(*runner), lambda r: r.update(recipe="other"))
        self.assert_verdict(ws.summarize(), "incomplete", "runner report of recipe")

    def test_identity_of_another_target_or_no_model_digest_is_incomplete(self):
        identity = ("ci-results", f"hello-{TARGET}", "identity.yml")
        cases = {
            "identity.yml of target 'summit_titlis'": {"target": "summit_titlis"},
            "testharness_sha256 'not-recorded' is not a SHA-256": {
                "testharness_sha256": "not-recorded"
            },
            f"testharness_sha256 '{'C' * 64}' is not": {"testharness_sha256": "C" * 64},
            f"testharness_sha256 '{'c' * 63}' is not": {"testharness_sha256": "c" * 63},
            "testharness_sha256 7 is not": {"testharness_sha256": 7},
            "no TestHarness model digest recorded": {"testharness_sha256": None},
        }
        for reason, change in cases.items():
            with self.subTest(reason):
                ws = self.workspace()
                edit(ws.root.joinpath(*identity), lambda i, c=change: i.update(c))
                summary = ws.summarize()
                self.assert_verdict(summary, "incomplete", reason)
                if "testharness_sha256" in change:
                    # Only a well-formed digest is reported as the model's.
                    self.assertIsNone(summary["hello"]["testharness_sha256"])

    def test_dependency_record_must_agree_with_the_declared_patches(self):
        hpdcache, verif = nh.required_patches(ROOT)
        cases = {
            f"the patch series of {verif} is not in place": {
                "submodule_patches": {verif: False, hpdcache: True}
            },
            f"no patch state recorded for {hpdcache}": {
                "submodule_patches": {verif: True}
            },
            f"submodule_patches.{verif} is a string, not true or false": {
                "submodule_patches": {verif: "yes", hpdcache: True}
            },
            "submodule_patches is a list, not a mapping": {
                "submodule_patches": [verif, hpdcache]
            },
            "dependencies recorded ready with problems: ['x']": {"problems": ["x"]},
            "problems is a string, not a list": {"problems": "none"},
            "of schema 'other' version 1": {"schema": "other"},
            "requested dependency 'riscv-tests' not recorded ready": {
                "requested": ["riscv-tests"]
            },
        }
        for reason, change in cases.items():
            with self.subTest(reason):
                ws = self.workspace()
                record = ws.dependencies(**change)
                self.assertEqual(record["status"], "ready")
                self.assert_verdict(ws.summarize(), "incomplete", reason)

    def test_required_patches_are_those_the_commit_declares(self):
        self.assertEqual(
            nh.required_patches(ROOT),
            ["core/cache_subsystem/hpdcache", "verif/core-v-verif"],
        )
        self.assertEqual(nh.required_patches(), nh.required_patches(ROOT))
        tree = self.fresh()
        dump(
            tree / "flows" / "repo_config" / "dependencies.yml",
            {
                "submodule_patches": {
                    "a": {"patches": ["p.patch"]},
                    "b": {"patches": []},
                }
            },
        )
        self.assertEqual(nh.required_patches(tree), ["a"])
        ws = self.workspace()
        with mock.patch.object(nh, "TREE", self.fresh()):
            self.assert_verdict(
                ws.summarize(), "incomplete", "cannot read the declared submodule"
            )


class BadEvidenceTest(InRoot):
    """Evidence of another type than expected: a reason naming the file and
    field, a summary written all the same, and never a hidden failure."""

    def cases(self, ws):
        root, where = ws.root, ws.where
        runner = where["runner"] / "cook_report.yml"
        return {
            "prepare-dependencies.json: the top level is a list, not a mapping": lambda: (
                root / "ci-results" / "prepare-dependencies.json"
            ).write_text(
                "[]"
            ),
            "prepare-dependencies.json is not valid JSON": lambda: (
                root / "ci-results" / "prepare-dependencies.json"
            ).write_text("{"),
            "environment.yml: toolchains is a list, not a mapping": lambda: edit(
                root / nh.ENVIRONMENT, lambda e: e.update(toolchains=["gcc-15"])
            ),
            "environment.yml: toolchains.gcc-15 is a list, not a mapping": lambda: edit(
                root / nh.ENVIRONMENT,
                lambda e: e["toolchains"].update({"gcc-15": ["15.2.0"]}),
            ),
            "environment.yml: the top level is a list, not a mapping": lambda: edit(
                root / nh.ENVIRONMENT, lambda e: [e]
            ),
            f"{nh.RUNNER}/{TARGET}/cook_report.yml: the top level is a list": lambda: edit(
                runner, lambda r: [r]
            ),
            "the runner report: context is a list, not a mapping": lambda: edit(
                runner, lambda r: r.update(context=[TARGET])
            ),
            "identity.yml: the top level is a list, not a mapping": lambda: edit(
                where["results"] / "identity.yml", lambda i: [i]
            ),
            "the hello-world compile report: context is a list": lambda: edit(
                where["compile"] / "cook_report.yml",
                lambda r: r.update(context=[TARGET]),
            ),
            "the TestHarness manifest: options is a list, not a mapping": lambda: edit(
                where["elab"] / "cook_manifest.yml", lambda m: m.update(options=["rtl"])
            ),
            "the hello-world run report: context is a list, not a mapping": lambda: edit(
                where["run"] / "cook_report.yml", lambda r: r.update(context=[TARGET])
            ),
            "/cook_report.yml is not valid YAML": lambda: (
                where["run"] / "cook_report.yml"
            ).write_text("status: [pass\n"),
        }

    def test_bad_evidence_alone_is_incomplete_with_its_field(self):
        for reason in self.cases(self.workspace()):
            with self.subTest(reason):
                ws = self.workspace()
                ws.pipeline()
                self.cases(ws)[reason]()
                summary = ws.summarize()
                self.assert_verdict(summary, "incomplete", reason)
                self.assertEqual(summary["failures"], [])
                json.dumps(summary)

    def test_bad_evidence_does_not_hide_a_clear_failure(self):
        for reason in self.cases(self.workspace()):
            if "run report" in reason or "valid YAML" in reason:
                continue  # the run report itself: see below
            with self.subTest(reason):
                ws = self.workspace()
                ws.run(status="fail", step="fail", log="*** FAILED *** (tohost = 3)\n")
                ws.pipeline()
                self.cases(ws)[reason]()
                summary = ws.summarize(outcome="failure")
                self.assert_verdict(summary, "fail", reason)
                self.assertIn(
                    "simulation log failure marker", " ".join(summary["failures"])
                )
        ws = self.workspace()
        ws.run(status="fail", step="fail", log="*** FAILED *** (tohost = 3)\n")
        ws.pipeline()
        edit(ws.where["run"] / "cook_report.yml", lambda r: r.update(context=[TARGET]))
        summary = ws.summarize(outcome="failure")
        self.assert_verdict(summary, "fail", "context is a list, not a mapping")
        self.assertIn("hello-world run 'fail'", summary["failures"])

    def test_bad_evidence_of_a_program_that_did_not_run_is_missing(self):
        ws = self.workspace()
        (ws.where["run"] / "cook_report.yml").unlink()
        (ws.where["run"] / "testharness.log").unlink()
        (ws.root / "ci-results" / "prepare-dependencies.json").write_text("[]")
        summary = ws.summarize(outcome="failure")
        self.assert_verdict(summary, "missing", "the top level is a list")

    def test_cli_writes_target_and_run_summaries_from_bad_evidence(self):
        ws = self.workspace()
        ws.run(status="fail", step="fail", log="*** FAILED *** (tohost = 3)\n")
        ws.pipeline()
        (ws.root / "ci-results" / "prepare-dependencies.json").write_text("[]")
        edit(ws.root / nh.ENVIRONMENT, lambda e: e.update(toolchains=["gcc-15"]))
        os.chdir(ws.root)
        with contextlib.redirect_stdout(io.StringIO()):
            code = nh.main(
                [
                    "summarize",
                    "--target",
                    TARGET,
                    "--expect-sha",
                    SHA,
                    "--run-outcome",
                    "failure",
                    "--toolchain-result",
                    "success",
                ]
            )
        self.assertEqual(code, 0)
        summary = json.loads((ws.root / nh.SUMMARY_PATH).read_text())
        self.assertEqual(summary["verdict"], "fail")
        for reason in ("the top level is a list", "toolchains is a list", "tohost = 3"):
            self.assertTrue(any(reason in r for r in summary["reasons"]), reason)
        files = self.fresh()
        archive = files / f"{axi24.ARTIFACT_PREFIX}{TARGET}" / nh.SUMMARY_PATH
        archive.parent.mkdir(parents=True)
        archive.write_text(json.dumps(summary))
        output = self.fresh() / "run.json"
        plan = {"include": [axi24.matrix_entry(axi24.load(), TARGET)]}
        with contextlib.redirect_stdout(io.StringIO()):
            code = nh.main(
                [
                    "aggregate",
                    "--plan",
                    json.dumps(plan),
                    "--artifacts",
                    str(files),
                    "--expect-sha",
                    SHA,
                    "--toolchain-result",
                    "success",
                    "--hello-result",
                    "failure",
                    "--output",
                    str(output),
                ]
            )
        self.assertEqual(code, 1)
        result = json.loads(output.read_text())
        self.assertEqual(result["verdict"], "fail")
        self.assertEqual(result["targets"][0]["status"], "fail")


class GateTest(InRoot):
    def gate(self, summary, *args):
        path = self.fresh() / "summary.json"
        path.write_text(json.dumps(summary))
        step = self.fresh() / "step.md"
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(step)}):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = nh.main(
                    [
                        "gate",
                        "--target",
                        TARGET,
                        "--expect-sha",
                        SHA,
                        "--summary",
                        str(path),
                        *args,
                    ]
                )
        return code, step.read_text(), out.getvalue()

    def test_pass_and_its_step_summary(self):
        code, step, _ = self.gate(
            self.workspace().summarize(),
            "--artifact-name",
            "a",
            "--artifact-url",
            "https://x/a",
        )
        self.assertEqual(code, 0)
        self.assertIn("Evidence gate: **PASS**", step)
        self.assertIn("ELF32 C soft", step)
        self.assertIn("3939", step)
        self.assertIn("no Spike comparison", step)

    def test_other_run_target_or_commit_is_refused(self):
        summary = self.workspace().summarize()
        cases = {
            "attempt": {**summary, "source": {**summary["source"], "run_attempt": 2}},
            "target": {**summary, "target": "summit_titlis"},
        }
        for name, broken in cases.items():
            with self.subTest(name):
                code, step, out = self.gate(broken)
                self.assertEqual(code, 1)
                self.assertIn("**FAIL**", step)
                self.assertIn("::error::", out)
        code, _, _ = self.gate({"schema": "other"})
        self.assertEqual(code, 1)

    def test_missing_is_refused_with_its_reasons(self):
        ws = self.workspace()
        summary = ws.summarize(toolchain="failure")
        code, step, out = self.gate(summary)
        self.assertEqual(code, 1)
        self.assertIn("toolchain job failure", step)
        self.assertIn("toolchain job failure", out)

    def test_pass_contradicted_by_its_own_evidence_is_refused(self):
        summary = self.workspace().summarize()
        for name, change in contradicted().items():
            with self.subTest(name):
                broken = json.loads(json.dumps(summary))
                change(broken)
                self.assertEqual(broken["verdict"], "pass")
                with self.assertRaises(ValueError):
                    nh.validate(broken)
                code, step, out = self.gate(broken)
                self.assertEqual(code, 1)
                self.assertIn("**FAIL**", step)
                self.assertIn("the summary says pass, but", out)

    def test_ill_typed_summary_is_refused_without_a_crash(self):
        summary = self.workspace().summarize()
        for name, change in ill_typed().items():
            with self.subTest(name):
                broken = json.loads(json.dumps(summary))
                change(broken)
                code, step, out = self.gate(broken)
                self.assertEqual(code, 1)
                self.assertIn("no valid summary", step)
                self.assertIn("::error::", out)

    def test_pass_of_another_target_configuration_is_refused(self):
        summary = self.workspace().summarize()
        for name, change, field in misconfigured():
            with self.subTest(name):
                broken = json.loads(json.dumps(summary))
                change(broken)
                self.assertEqual(broken["verdict"], "pass")
                with self.assertRaises(ValueError):
                    nh.validate(broken)
                code, step, out = self.gate(broken)
                self.assertEqual(code, 1)
                self.assertIn("**FAIL**", step)
                self.assertIn(
                    f"::error::{TARGET}: the summary says pass, but {field}", out
                )

    def test_the_planned_target_and_the_registry_are_the_reference(self):
        summary = self.workspace().summarize()
        registry = axi24.load()
        self.assertEqual(
            nh.configuration_problems(summary["hello"], TARGET, registry), []
        )
        # A summary of another target, consistent with itself, is compared
        # with what the registry gives the planned target.
        other = json.loads(json.dumps(summary))
        other["target"] = "summit_titlis"
        other["hello"]["build"]["options"]["target"] = "summit_titlis"
        code, _, out = self.gate(other)
        self.assertEqual(code, 1)
        self.assertIn(
            "hello.build.options.target is 'summit_titlis', where the registry's"
            f" {TARGET} needs '{TARGET}'",
            out,
        )
        # The same summary against a registry giving the target another ABI.
        changed = json.loads(json.dumps(registry))
        changed["targets"][TARGET]["mabi"] = "ilp32f"
        self.assertEqual(
            nh.configuration_problems(summary["hello"], TARGET, changed),
            [
                f"hello.compile.mabi is 'ilp32', where the registry's {TARGET}"
                " needs 'ilp32f'",
                f"hello.elf.float_abi is 'soft', where the registry's {TARGET}"
                " needs 'single'",
            ],
        )
        with self.assertRaises(ValueError):
            nh.validate(summary, changed)
        nh.validate(summary, registry)
        # A target the registry does not enable has no configuration to pass.
        registry["targets"]["summit_titlis"]["hello"] = "pending"
        self.assertEqual(
            nh.configuration_problems(summary["hello"], "summit_titlis", registry),
            ["'summit_titlis' is no enabled native Hello target of the registry"],
        )


class AggregateTest(InRoot):
    def plan(self, *targets):
        registry = axi24.load()
        return {"include": [axi24.matrix_entry(registry, t) for t in targets]}

    def artifacts(self, summary=None, target=TARGET):
        root = self.fresh()
        if summary is not None:
            path = root / f"{axi24.ARTIFACT_PREFIX}{target}" / nh.SUMMARY_PATH
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(summary))
        return root

    def aggregate(self, plan, artifacts, results=None, sha=SHA, run=None, registry=None):
        return nh.aggregate(
            plan,
            artifacts,
            sha,
            RUN if run is None else run,
            axi24.load() if registry is None else registry,
            (
                {"toolchain": "success", "native Hello": "success"}
                if results is None
                else results
            ),
        )

    def test_one_passing_target_passes_the_run(self):
        result = self.aggregate(
            self.plan(TARGET), self.artifacts(self.workspace().summarize())
        )
        self.assertEqual(result["verdict"], "pass", result["reasons"])
        self.assertEqual(result["dut_sha"], SHA)
        self.assertEqual(
            result["counts"],
            {"planned": 1, "pass": 1, "fail": 0, "incomplete": 0, "missing": 0},
        )

    def test_missing_evidence_is_never_green(self):
        result = self.aggregate(
            self.plan(TARGET),
            self.artifacts(),
            {"toolchain": "failure", "native Hello": "failure"},
        )
        self.assertEqual(result["verdict"], "fail")
        self.assertIsNone(result["dut_sha"])
        self.assertEqual(result["counts"]["missing"], 1)
        root = self.fresh()
        (root / "ci-results").mkdir()
        (root / "ci-results" / "source-revision.txt").write_text(SHA + "\n")
        missing = nh.summarize(
            root,
            TARGET,
            expect_sha=SHA,
            run_outcome="skipped",
            toolchain_result="failure",
            registry=axi24.load(),
        )
        for files in (self.artifacts(missing), self.artifacts()):
            with self.subTest(files=files):
                result = self.aggregate(self.plan(TARGET), files)
                self.assertEqual(result["verdict"], "fail")
                self.assertEqual(result["targets"][0]["status"], "missing")

    def test_plan_must_be_the_registry_one(self):
        summary = self.workspace().summarize()
        registry = axi24.load()
        registry["targets"]["summit_titlis"]["hello"] = "pending"
        entry = axi24.matrix_entry(registry, TARGET)
        plans = {
            "empty": {"include": []},
            "not a plan": None,
            "pending": self.plan(TARGET, "summit_titlis"),
            "unknown": {"include": [entry, {**entry, "target": "cv32a65x"}]},
            "altered": {"include": [{**entry, "mode": "live Spike"}]},
            "twice": {"include": [entry, entry]},
        }
        for name, plan in plans.items():
            with self.subTest(name):
                result = self.aggregate(plan, self.artifacts(summary), registry=registry)
                self.assertEqual(result["verdict"], "fail")
                self.assertTrue(result["reasons"])

    def test_evidence_of_another_target_commit_or_run_fails(self):
        summary = self.workspace().summarize()
        cases = {
            "target": ({**summary, "target": "summit_titlis"}, RUN, SHA),
            "attempt": (summary, {**RUN, "run_attempt": 2}, SHA),
            "commit": (summary, RUN, OTHER_SHA),
        }
        for name, (data, run, sha) in cases.items():
            with self.subTest(name):
                result = self.aggregate(
                    self.plan(TARGET), self.artifacts(data), run=run, sha=sha
                )
                self.assertEqual(result["verdict"], "fail")
                self.assertEqual(result["targets"][0]["status"], "fail")

    def test_pass_contradicted_by_its_own_evidence_fails_the_target(self):
        summary = self.workspace().summarize()
        for name, change in contradicted().items():
            with self.subTest(name):
                broken = json.loads(json.dumps(summary))
                change(broken)
                result = self.aggregate(self.plan(TARGET), self.artifacts(broken))
                self.assertEqual(result["verdict"], "fail")
                self.assertIsNone(result["dut_sha"])
                self.assertEqual(result["targets"][0]["status"], "fail")
                self.assertIn(
                    "the summary says pass, but", result["targets"][0]["detail"]
                )

    def test_pass_of_another_target_configuration_fails_the_run(self):
        summary = self.workspace().summarize()
        for name, change, field in misconfigured():
            with self.subTest(name):
                broken = json.loads(json.dumps(summary))
                change(broken)
                result = self.aggregate(self.plan(TARGET), self.artifacts(broken))
                self.assertEqual(result["verdict"], "fail")
                self.assertIsNone(result["dut_sha"])
                self.assertEqual(result["counts"]["fail"], 1)
                self.assertIn(
                    f"the summary says pass, but {field}",
                    result["targets"][0]["detail"],
                )
                self.assertIn(field, nh.run_markdown(result))

    def test_ill_typed_summary_is_missing_without_a_crash(self):
        summary = self.workspace().summarize()
        for name, change in ill_typed().items():
            with self.subTest(name):
                broken = json.loads(json.dumps(summary))
                change(broken)
                result = self.aggregate(self.plan(TARGET), self.artifacts(broken))
                self.assertEqual(result["verdict"], "fail")
                self.assertEqual(result["targets"][0]["status"], "missing")

    def test_artifacts_must_be_those_of_the_plan(self):
        summary = self.workspace().summarize()
        prefix = axi24.ARTIFACT_PREFIX
        files = self.artifacts(summary)
        other = files / f"{prefix}summit_titlis" / nh.SUMMARY_PATH
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({**summary, "target": "summit_titlis"}))
        (files / f"{prefix}summit_dom").mkdir()
        result = self.aggregate(self.plan(TARGET), files)
        self.assertEqual(result["verdict"], "fail")
        self.assertIsNone(result["dut_sha"])
        self.assertEqual(result["counts"]["pass"], 1)
        self.assertEqual(
            result["artifacts"]["unplanned"],
            [f"{prefix}summit_dom", f"{prefix}summit_titlis"],
        )
        self.assertIn(
            f"artifact {prefix}summit_titlis of no planned target", result["reasons"]
        )
        files = self.artifacts(summary)
        twin = files / f"{prefix}cv32a65x" / nh.SUMMARY_PATH
        twin.parent.mkdir(parents=True)
        twin.write_text(json.dumps(summary))
        result = self.aggregate(self.plan(TARGET), files)
        self.assertEqual(result["verdict"], "fail")
        self.assertIn(
            f"evidence of {TARGET} in 2 artifacts: {prefix}cv32a65x, {prefix}{TARGET}",
            result["reasons"],
        )

    def test_run_summary_and_other_entries_are_not_targets(self):
        summary = self.workspace().summarize()
        files = self.artifacts(summary)
        earlier = files / nh.RUN_ARTIFACT / "axi24-hello-run-summary.json"
        earlier.parent.mkdir()
        earlier.write_text(json.dumps({"verdict": "fail", "target": TARGET}))
        (files / "notes.txt").write_text("not an artifact\n")
        result = self.aggregate(self.plan(TARGET), files)
        self.assertEqual(result["verdict"], "pass", result["reasons"])
        self.assertEqual(
            result["artifacts"],
            {
                "received": [f"{axi24.ARTIFACT_PREFIX}{TARGET}"],
                "unplanned": [],
                "not_targets": [nh.RUN_ARTIFACT, "notes.txt"],
            },
        )
        # The tested commit is the one the summary says was checked out.
        self.assertEqual(result["dut_sha"], summary["source"]["dut_sha"])

    def test_failed_job_fails_the_run_even_with_passing_evidence(self):
        result = self.aggregate(
            self.plan(TARGET),
            self.artifacts(self.workspace().summarize()),
            {"toolchain": "success", "native Hello": "cancelled"},
        )
        self.assertEqual(result["verdict"], "fail")
        self.assertIn("native Hello job result: cancelled", result["reasons"])

    def test_cli_writes_the_run_summary(self):
        files = self.artifacts(self.workspace().summarize())
        output = self.fresh() / "run" / "run.json"
        step = self.fresh() / "step.md"
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(step)}):
            with contextlib.redirect_stdout(io.StringIO()):
                code = nh.main(
                    [
                        "aggregate",
                        "--plan",
                        json.dumps(self.plan(TARGET)),
                        "--artifacts",
                        str(files),
                        "--expect-sha",
                        SHA,
                        "--toolchain-result",
                        "success",
                        "--hello-result",
                        "success",
                        "--output",
                        str(output),
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.read_text())["verdict"], "pass")
        self.assertIn("1/1 passed", step.read_text())


FAKE_COOK = textwrap.dedent("""\
    import json, sys
    from pathlib import Path
    import yaml
    args = sys.argv[1:]
    with open("cook-calls.jsonl", "a") as stream:
        stream.write(json.dumps(args) + "\\n")
    fail = Path("fail-" + args[0]).exists()
    target = args[args.index("-t") + 1]
    build = Path("build") / target
    def report(directory, recipe, **extra):
        directory.mkdir(parents=True, exist_ok=True)
        data = {"recipe": recipe, "status": "fail" if fail else "pass", **extra}
        (directory / "cook_report.yml").write_text(yaml.safe_dump(data))
    if args[0] == "hello-world":
        out = build / "compile" / "hello-world"
        report(out, "sw-compile")
        (out / "hello-world.elf").write_bytes(b"\\x7fELF" + bytes(60))
    elif args[0] == "verilator-testharness-comp":
        out = build / "elab" / "sim_rtl_verilator_testharness"
        report(out, "verilator-testharness-comp")
        (out / "Variane_testharness").write_bytes(b"model")
    else:
        report(build / "simulation" / "sim_rtl_verilator_testharness" / "hello-world",
               "verilator-testharness-run")
    sys.exit(1 if fail else 0)
    """)


# The runner writes its report with Cook's RecipeReport, which needs Cook's
# own requirements: the Tier 2 plan job, which installs only pyyaml and
# jinja2, skips these tests; the AXI24 plan job installs typer and rich.
COOK_REQUIREMENTS = all(importlib.util.find_spec(name) for name in ("typer", "rich"))


@unittest.skipUnless(
    COOK_REQUIREMENTS, "Cook's requirements (typer, rich) not installed"
)
class RunnerTest(InRoot):
    """run(): the three Cook commands of full_regression.py, in order, and what
    the job keeps, with a fake cook.py."""

    def tree(self):
        root = self.fresh()
        (root / "cook.py").write_text(FAKE_COOK)
        (root / "flows").symlink_to(ROOT / "flows", target_is_directory=True)
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=f",
                "-c",
                "user.email=f@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "fixture",
            ],
            cwd=root,
            check=True,
        )
        return root

    def run_hello(self, root):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ):
            return nh.run(root, TARGET, axi24.load(), num_jobs="4")

    def calls(self, root):
        return [
            json.loads(line)
            for line in (root / "cook-calls.jsonl").read_text().splitlines()
        ]

    def test_commands_and_kept_files(self):
        root = self.tree()
        self.assertEqual(self.run_hello(root), 0)
        self.assertEqual(
            self.calls(root),
            [
                ["hello-world", "-t", TARGET, "-c", "default_toolchain", "--quiet"],
                [
                    "verilator-testharness-comp",
                    "-t",
                    TARGET,
                    "--trace-mode",
                    "notrace",
                    "--quiet",
                    "--jobs",
                    "4",
                ],
                [
                    "verilator-testharness-run",
                    "-t",
                    TARGET,
                    "-n",
                    "hello-world",
                    "--trace-mode",
                    "notrace",
                    "--sim-timeout",
                    "300",
                    "--quiet",
                ],
            ],
        )
        where = nh.paths(root, TARGET)
        identity = yaml.safe_load((where["results"] / "identity.yml").read_text())
        self.assertEqual(
            identity["elf_sha256"], nh.sha256(where["results"] / "hello-world.elf")
        )
        self.assertEqual(
            identity["testharness_sha256"],
            nh.sha256(where["elab"] / "Variane_testharness"),
        )
        runner = rs.read_yaml(where["runner"] / "cook_report.yml")
        self.assertEqual(runner["status"], "pass")
        self.assertEqual(rs.metric(runner, "Selected tests"), {nh.KIND: [nh.TEST]})
        # What summarize() checks against the checkout and the target.
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip()
        self.assertEqual(runner["recipe"], nh.RUNNER)
        self.assertEqual(runner["context"]["source_revision"], head)
        self.assertEqual(runner["context"]["target"], TARGET)
        self.assertEqual(identity["target"], TARGET)

    def test_failed_compilation_stops_and_is_reported(self):
        root = self.tree()
        (root / "fail-hello-world").touch()
        self.assertEqual(self.run_hello(root), 1)
        self.assertEqual(len(self.calls(root)), 1)
        where = nh.paths(root, TARGET)
        self.assertEqual(
            rs.read_yaml(where["runner"] / "cook_report.yml")["status"], "fail"
        )
        identity = yaml.safe_load((where["results"] / "identity.yml").read_text())
        self.assertIn("elf_sha256", identity)
        self.assertNotIn("testharness_sha256", identity)

    def test_pending_target_runs_nothing(self):
        root = self.tree()
        registry = axi24.load()
        registry["targets"]["summit_titlis"]["hello"] = "pending"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            io.StringIO()
        ):
            code = nh.run(root, "summit_titlis", registry)
        self.assertEqual(code, 1)
        self.assertFalse((root / "cook-calls.jsonl").exists())


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = (WORKFLOWS / "cook-axi24-hello.yml").read_text(encoding="utf-8")
        self.workflow = yaml.safe_load(self.text)
        self.jobs = self.workflow["jobs"]

    def steps(self, job):
        return self.jobs[job]["steps"]

    def runs(self, job):
        return "\n".join(step.get("run", "") for step in self.steps(job))

    def test_manual_only_and_read_only(self):
        # PyYAML reads the key `on` as True.
        self.assertEqual(list(self.workflow[True]), ["workflow_dispatch"])
        self.assertEqual(
            self.workflow[True]["workflow_dispatch"]["inputs"]["hello"]["default"],
            TARGET,
        )
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})
        self.assertFalse(self.workflow["concurrency"]["cancel-in-progress"])
        self.assertNotIn("secrets.", self.text)
        for step in (s for job in self.jobs for s in self.steps(job)):
            if "actions/checkout" in step.get("uses", ""):
                self.assertFalse(step["with"]["persist-credentials"])

    def test_plan_checks_the_registry(self):
        runs = self.runs("plan")
        self.assertIn("python3 .github/cook/axi24.py check", runs)
        self.assertIn('axi24.py matrix --hello "$HELLO"', runs)
        self.assertIn("unittest discover -s .github/cook/tests", runs)

    def test_toolchain_job_runs_no_cook_and_clones_nothing(self):
        job = self.jobs["toolchain"]
        runs = self.runs("toolchain")
        self.assertNotIn("cook.py", runs)
        self.assertNotIn("git clone", runs)
        uses = [step.get("uses", "") for step in job["steps"]]
        self.assertFalse(any(use.startswith("./.github/cook/") for use in uses))
        checkout = job["steps"][0]
        self.assertNotIn("submodules", checkout["with"])
        names = [step.get("name") or step.get("uses") for step in job["steps"]]
        # The cache keeps only a build that passed its check.
        self.assertLess(
            names.index("Check the GCC 15.2.0 build"),
            names.index("actions/cache/save@v6"),
        )
        save = job["steps"][names.index("actions/cache/save@v6")]
        self.assertNotIn("always()", save["if"])

    def test_hello_job_order_and_evidence(self):
        job = self.jobs["hello"]
        self.assertIn("!cancelled()", job["if"])
        names = [step.get("name") or step.get("uses") for step in job["steps"]]
        order = [
            "Record source",
            "Require the GCC 15.2.0 toolchain",
            "Apply the submodule patches, clone nothing",
            "Prepare tools",
            "Restore GCC 15.2.0",
            "Check GCC 15.2.0",
            "Run the native Hello",
            "Summarize evidence",
            "Upload available evidence, including failures",
            "Check evidence",
        ]
        self.assertEqual([n for n in names if n in order], order)
        for name in order[-4:]:
            step = job["steps"][names.index(name)]
            if name != "Run the native Hello":
                self.assertEqual(step["if"], "always()")
        restore = job["steps"][names.index("Restore GCC 15.2.0")]
        self.assertTrue(restore["with"]["fail-on-cache-miss"])
        self.assertIn("--repos none", self.runs("hello"))
        self.assertIn("--gcc15 tools/gcc15", self.runs("hello"))

    def test_aggregate_reads_every_planned_artifact(self):
        job = self.jobs["aggregate"]
        self.assertEqual(job["needs"], ["plan", "toolchain", "hello"])
        self.assertIn("always()", job["if"])
        download = next(
            s for s in job["steps"] if "download-artifact" in s.get("uses", "")
        )
        self.assertEqual(download["with"]["pattern"], f"{axi24.ARTIFACT_PREFIX}*")
        self.assertIn("native_hello.py aggregate", self.runs("aggregate"))

    def test_run_summary_artifact_is_not_a_target(self):
        upload = next(
            step
            for step in self.steps("aggregate")
            if "upload-artifact" in step.get("uses", "")
        )
        # The download pattern matches it: the aggregate leaves it out.
        self.assertEqual(upload["with"]["name"], nh.RUN_ARTIFACT)
        self.assertTrue(nh.RUN_ARTIFACT.startswith(axi24.ARTIFACT_PREFIX))
        name = nh.RUN_ARTIFACT[len(axi24.ARTIFACT_PREFIX) :]
        self.assertIsNone(axi24.TARGET_NAME.fullmatch(name))

    def test_tier_workflows_do_not_run_it(self):
        for path in WORKFLOWS.glob("*.yml"):
            if path.name == "cook-axi24-hello.yml":
                continue
            with self.subTest(path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("axi24", text)
                self.assertNotIn("native_hello", text)
                self.assertNotIn("gcc15", text)


if __name__ == "__main__":
    unittest.main()

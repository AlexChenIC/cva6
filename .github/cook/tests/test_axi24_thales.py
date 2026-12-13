# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Keep the pipeline 66508 IDs, inputs and per-package evidence independent."""

import copy
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))

import axi24
import axi24_thales as port
import axi24_thales_run as runner
import native_hello


class ReferenceTest(unittest.TestCase):
    def test_complete_source_identity_and_history(self):
        rows = port.records()
        self.assertEqual(len(rows), len({r["id"] for r in rows}))
        self.assertEqual(len(rows), 1081)
        self.assertEqual({r["target"] for r in rows}, set(axi24.load()["targets"]))
        self.assertEqual(
            Counter(r["pilot_group"] for r in rows),
            {"accepted": 1043, "memory-map": 26, "thales-config": 12},
        )
        self.assertEqual(
            Counter(r["mode"] for r in rows),
            {"self-check": 1078, "live Spike": 1, "native": 2},
        )
        self.assertEqual(
            {r["target"]: r["source_recipe"] for r in rows if r["mode"] == "native"},
            {
                "fpga_linux_cv32a6": "verilator-testharness-run",
                "fpga_linux_cv64a6": "vcs-testharness-run",
            },
        )

    def test_original_stanzas_and_iterations(self):
        groups = defaultdict(list)
        for row in port.records():
            if row["mode"] != "native":
                groups[row["target"], row["suite"]].append(row)
        for key, group in groups.items():
            with self.subTest(key=key):
                materialized = runner.original_entries(ROOT, group)
                self.assertEqual(len(materialized["testlist"]), len(group))

    def test_a0_and_dependencies(self):
        rows = port.records()
        sums = {}
        for target in ("fpga_linux_cv32a6", "summit_titlis", "profile_rva20s64"):
            cases = port.target_cases(target, axi24.load(), rows)
            sums[target] = len(cases)
            self.assertEqual(
                "riscv-pk" in port.dependencies(cases), target == "fpga_linux_cv32a6"
            )
        self.assertEqual(
            sums, {"fpga_linux_cv32a6": 82, "summit_titlis": 14, "profile_rva20s64": 50}
        )
        registry = axi24.load()
        registry["targets"]["summit_titlis"]["hello"] = "pending"
        with self.assertRaises(ValueError):
            port.target_cases("summit_titlis", registry, rows)


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.case = next(
            r
            for r in port.records()
            if r["target"] == "summit_titlis" and r["pilot_group"] == "accepted"
        )
        c = self.case
        target = c["target"]
        self.test = c["test"] + "_0"
        base = self.root / "build" / target
        mode = "sim_rtl_verilator_testharness"
        self.sim = base / "simulation" / mode / self.test
        self.comp = base / "compile" / self.test
        self.sha = "a" * 40
        self.launcher = {
            "sha": self.sha,
            "workflow_sha": self.sha,
            "ref": "refs/heads/candidate",
        }
        self.run = {
            "run_id": 41,
            "run_attempt": 1,
            "event": "workflow_dispatch",
            "ref": "candidate",
            "repository": "example/cva6",
        }
        source = {
            **self.run,
            "expected_sha": self.sha,
            "dut_sha": self.sha,
            "dut_ref": "candidate",
            "launcher": self.launcher,
        }
        context = dict(
            target=target,
            test_name=self.test,
            compiler_version="riscv-none-elf-gcc (GCC) 15.2.0",
            toolchain="default_toolchain",
            march=c["march"],
            mabi=c["mabi"],
            src_files=[c["program"]],
        )
        self.dump(
            self.comp / "cook_report.yml",
            dict(recipe="sw-compile", status="pass", context=context),
        )
        self.dump(
            self.sim / "cook_report.yml",
            dict(
                recipe="verilator-testharness-run",
                status="pass",
                context=dict(target=target, test_name=self.test, tandem_enabled=False),
            ),
        )
        elf = bytearray(64)
        elf[:7] = b"\x7fELF\x01\x01\x01"
        elf[18:20] = (243).to_bytes(2, "little")
        elf[36:40] = (1).to_bytes(4, "little")
        self.elf = (
            self.root
            / "ci-results"
            / ("thales-" + target)
            / "elf"
            / (self.test + ".elf")
        )
        self.elf.parent.mkdir(parents=True)
        self.elf.write_bytes(elf)
        input_file = (
            self.elf.parent.parent / "inputs" / (self.test + Path(c["program"]).suffix)
        )
        input_file.parent.mkdir()
        source_bytes = (ROOT / c["program"]).read_bytes()
        input_file.write_bytes(source_bytes)
        self.log = self.sim / "testharness.log"
        self.log.write_text(
            f"{self.comp}/{self.test}.elf *** SUCCESS *** (tohost = 0) after 193 cycles\n"
        )
        stem = c["suite"] + "-reference"
        for directory, name in (
            (base / "compile" / stem, "Compilation results"),
            (base / "simulation" / ("testharness_verilator_" + stem), "Test results"),
        ):
            self.dump(
                directory / "cook_report.yml",
                {
                    "metrics": [
                        {"name": name, "data": [{"test": self.test, "status": "pass"}]}
                    ]
                },
            )
        self.dump(
            base / "elab" / mode / "cook_manifest.yml",
            {
                "options": {
                    "target": target,
                    "trace_mode": "notrace",
                    "comp_mode": "rtl",
                    "tandem_enabled": False,
                }
            },
        )
        (self.root / "ci-results/source-revision.txt").write_text(self.sha + "\n")
        self.item = dict(
            reference=c,
            id=c["id"],
            status="pass",
            executed=True,
            cycles=193,
            tohost=0,
            errors=[],
            compiler=context["compiler_version"],
            march=c["march"],
            mabi=c["mabi"],
            program_sha256=hashlib.sha256(source_bytes).hexdigest(),
            source_program_match=hashlib.sha256(source_bytes).hexdigest()
            == c["source_program_sha256"],
            elf_sha256=hashlib.sha256(elf).hexdigest(),
            model_sha256="b" * 64,
            header=native_hello.elf_header(self.elf),
        )
        self.pack = dict(
            anchor=port.ANCHOR,
            case_list_sha256=port.CASES_SHA256,
            target=target,
            source=source,
            plan=[c["id"]],
            cases=[self.item],
            models={"notrace": {"sha256": "b" * 64}},
        )

    @staticmethod
    def dump(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data))

    def evaluate(self, pack=None):
        return port.evaluate(
            pack or self.pack,
            self.case["target"],
            [self.case],
            self.sha,
            self.run,
            self.launcher,
            self.root,
        )

    def test_same_id_run_and_elf_pass(self):
        self.assertEqual(self.evaluate(), {"pass": 1, "executed": 1})

    def test_missing_duplicate_and_other_attempt(self):
        for change in (
            lambda p: p.update(cases=[]),
            lambda p: p["cases"].append(p["cases"][0]),
            lambda p: p["source"].update(run_attempt=2),
            lambda p: p["source"].update(dut_sha="c" * 40),
            lambda p: p["cases"][0].update(
                reference={**self.case, "target": "another"}
            ),
            lambda p: p["models"]["notrace"].update(sha256="0" * 64),
        ):
            pack = copy.deepcopy(self.pack)
            change(pack)
            with self.assertRaises(ValueError):
                self.evaluate(pack)

    def test_conflicting_log_and_wrong_elf_are_refused(self):
        good = self.log.read_text()
        self.log.write_text(good + "%Error: assertion failed\n")
        with self.assertRaises(ValueError):
            self.evaluate()
        self.log.write_text(good)
        self.elf.write_bytes(self.elf.read_bytes() + b"other")
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_compile_only_is_unproven(self):
        self.log.unlink()
        with self.assertRaises(FileNotFoundError):
            self.evaluate()
        self.item.update(status="not_run", executed=False, errors=["no simulation log"])
        self.assertEqual(self.evaluate(), {"not_run": 1, "executed": 0})


if __name__ == "__main__":
    unittest.main()

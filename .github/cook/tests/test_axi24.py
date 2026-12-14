# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The AXI24 registry: its 24 targets against config/target, and its plan.

Run from the repository root:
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

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
import axi24
import regression_summary as rs
from prepare_testlists import REGRESSION_CONFIG, matrix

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
# The Tier 1 and Tier 2 plans before this registry existed (C3 ba37a75f).
TIER_PLANS = {
    "tier1": [
        ("rv32-scalar", "fpga_linux_cv32a6", "live Spike"),
        ("rv32-superscalar", "summit_titlis", "live Spike"),
        ("rv64", "profile_rva20s64", "self-check"),
    ],
    "tier2": [
        ("tier2-rv32-scalar", "fpga_linux_cv32a6", "live Spike"),
        ("tier2-rv32-superscalar", "summit_titlis", "live Spike"),
        ("tier2-rv64", "profile_rva20s64", "self-check"),
    ],
}
TIER_TESTS = {"tier1": 18, "tier2": 34}
A0_ENTRY = {
    "target": "fpga_linux_cv32a6",
    "batch": "A0",
    "mode": "native Hello",
    "artifact": "axi24-hello-fpga_linux_cv32a6",
}


class InRoot(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.registry = axi24.load()

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def tree(self):
        "A copy of the files of config/target that the check reads."
        root = Path(tempfile.mkdtemp(dir=self.tmp))
        for directory in (ROOT / "config" / "target").iterdir():
            if not directory.is_dir():
                continue
            copy = root / "config" / "target" / directory.name
            copy.mkdir(parents=True)
            for name in ("testbench_cfg.yml", "isa.yml", "rtl_cfg_pkg.sv"):
                if (directory / name).is_file():
                    shutil.copy2(directory / name, copy / name)
        return root


class RegistryTest(InRoot):
    def test_the_24_axi_targets_in_their_batches(self):
        targets = self.registry["targets"]
        self.assertEqual(len(targets), 24)
        self.assertEqual(self.registry["batches"], list(BATCHES))
        for batch, names in BATCHES.items():
            self.assertEqual(
                sorted(t for t, s in targets.items() if s["batch"] == batch),
                sorted(names),
                batch,
            )
        # A4 is the batch of the RVH targets, and only it.
        self.assertEqual(
            sorted(t for t, s in targets.items() if s["rvh"]), sorted(BATCHES["A4"])
        )

    def test_registry_is_the_tree(self):
        self.assertEqual(axi24.check(self.registry, ROOT), [])
        self.assertEqual(axi24.tree_axi_targets(ROOT), sorted(self.registry["targets"]))

    def test_enabled_targets(self):
        enabled = [
            t for t, s in self.registry["targets"].items() if s["hello"] == "enabled"
        ]
        self.assertEqual(enabled, [t for names in BATCHES.values() for t in names])
        self.assertEqual(
            self.registry["targets"]["fpga_linux_cv32a6"],
            {
                "batch": "A0",
                "xlen": 32,
                "rvh": False,
                "march": "rv32imac_zicsr_zbkb_zifencei",
                "mabi": "ilp32",
                "hello": "enabled",
            },
        )

    def test_evidence_names_its_pipelines_and_digests(self):
        evidence = self.registry["hello"]["evidence"]
        self.assertEqual([e["pipeline"] for e in evidence], [66508, 66860])
        for entry in evidence:
            self.assertTrue(rs.is_commit(entry["cva6"]))
            self.assertRegex(entry["data_sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(self.registry["hello"]["sim_timeout"], 300)
        self.assertEqual(
            self.registry["hello"]["compiler"], "riscv-none-elf-gcc (GCC) 15.2.0"
        )

    def test_structure_errors_are_refused(self):
        data = json.loads(axi24.REGISTRY.read_text(encoding="utf-8"))
        changes = {
            "schema": lambda d: d.update(schema_version=2),
            "renamed": lambda d: d["targets"].update(
                extra=d["targets"].pop("summit_dom")
            ),
            "dropped": lambda d: d["targets"].pop("summit_dom"),
            "batch": lambda d: d["targets"]["summit_dom"].update(batch="A9"),
            "xlen": lambda d: d["targets"]["summit_dom"].update(xlen=128),
            "march": lambda d: d["targets"]["summit_dom"].update(march="rv32imac"),
            "state": lambda d: d["targets"]["summit_dom"].update(hello="maybe"),
            "field": lambda d: d["targets"]["summit_dom"].pop("rvh"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                broken = json.loads(json.dumps(data))
                change(broken)
                path = self.tmp / f"{name}.json"
                path.write_text(json.dumps(broken), encoding="utf-8")
                with self.assertRaises(ValueError):
                    axi24.load(path)


class TreeCheckTest(InRoot):
    def test_copy_of_the_tree_passes(self):
        self.assertEqual(axi24.check(self.registry, self.tree()), [])

    def test_reconfigured_target_is_reported(self):
        cases = {
            "march": (
                "isa.yml",
                "march: rv32imac_zicsr_zbkb_zifencei",
                "march: rv32imc",
            ),
            "mabi": ("isa.yml", "mabi: ilp32", "mabi: ilp32f"),
            "xlen": ("rtl_cfg_pkg.sv", "CVA6ConfigXlen = 32", "CVA6ConfigXlen = 64"),
        }
        for field, (name, old, new) in cases.items():
            with self.subTest(field):
                root = self.tree()
                path = root / "config" / "target" / "fpga_linux_cv32a6" / name
                text = path.read_text(encoding="utf-8")
                self.assertIn(old, text)
                path.write_text(text.replace(old, new), encoding="utf-8")
                problems = axi24.check(self.registry, root)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(f"fpga_linux_cv32a6: {field}", problems[0])

    def test_rvh_of_a_target_is_checked(self):
        root = self.tree()
        path = root / "config" / "target" / "summit_dom" / "rtl_cfg_pkg.sv"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("RVH: bit'(1)", "RVH: bit'(0)"), encoding="utf-8")
        self.assertEqual(
            axi24.check(self.registry, root),
            ["summit_dom: rvh True registered, False in config/target"],
        )

    def test_added_or_removed_axi_target_is_reported(self):
        root = self.tree()
        shutil.copytree(
            root / "config" / "target" / "summit_dom",
            root / "config" / "target" / "summit_new",
        )
        shutil.rmtree(root / "config" / "target" / "summit_toedi")
        self.assertEqual(
            axi24.check(self.registry, root),
            [
                "summit_new: an AXI target of the tree, not registered",
                "summit_toedi: registered, not an AXI target of the tree",
            ],
        )

    def test_target_moved_to_another_bus_is_reported(self):
        root = self.tree()
        path = root / "config" / "target" / "summit_titlis" / "testbench_cfg.yml"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("axi", "obi"), encoding="utf-8")
        self.assertEqual(
            axi24.check(self.registry, root),
            ["summit_titlis: registered, not an AXI target of the tree"],
        )


class PlanTest(InRoot):
    def test_representative_target_alone_or_by_name(self):
        self.assertEqual(
            axi24.matrix(self.registry, "fpga_linux_cv32a6"), {"include": [A0_ENTRY]}
        )
        self.assertEqual(
            axi24.matrix(self.registry, " fpga_linux_cv32a6 , fpga_linux_cv32a6 "),
            {"include": [A0_ENTRY]},
        )

    def test_pending_unknown_or_empty_selections_are_refused(self):
        self.registry["targets"]["summit_titlis"]["hello"] = "pending"
        for selection in ("", " , ", "A0", "summit_titlis", "nothere", "cv32a6"):
            with self.subTest(selection):
                with self.assertRaises(ValueError):
                    axi24.matrix(self.registry, selection)

    def test_a0_and_explicit_pair_keep_separate_artifacts(self):
        names = BATCHES["A0"]
        rows = [
            {**A0_ENTRY, "target": name, "artifact": f"axi24-hello-{name}"}
            for name in names
        ]
        self.assertEqual(axi24.matrix(self.registry, "A0"), {"include": rows})
        self.assertEqual(
            axi24.matrix(self.registry, ",".join(names[1:])), {"include": rows[1:]}
        )

    def test_a1_and_a2_plan_only_the_selected_batch(self):
        self.check_selected_batches("A1", "A2")

    def test_a3_and_a4_plan_only_the_selected_batch(self):
        self.check_selected_batches("A3", "A4")

    def check_selected_batches(self, *batches):
        for batch in batches:
            with self.subTest(batch=batch):
                rows = [
                    {
                        "target": name,
                        "batch": batch,
                        "mode": "native Hello",
                        "artifact": f"axi24-hello-{name}",
                    }
                    for name in BATCHES[batch]
                ]
                self.assertEqual(axi24.matrix(self.registry, batch), {"include": rows})

    def test_pending_batches_and_mixed_selections_are_refused(self):
        for batch in ("A3", "A4"):
            for target in BATCHES[batch]:
                self.registry["targets"][target]["hello"] = "pending"
            for selection in (batch, f"A1,{batch}", *BATCHES[batch]):
                with self.subTest(selection=selection):
                    with self.assertRaisesRegex(ValueError, "native Hello not enabled"):
                        axi24.matrix(self.registry, selection)

    def test_one_pending_target_blocks_the_whole_selection(self):
        self.registry["targets"]["summit_dom"]["hello"] = "pending"
        for selection in ("A4", "A3,A4", "summit_lyskamm,summit_dom"):
            with self.subTest(selection=selection):
                with self.assertRaisesRegex(ValueError, "not enabled for summit_dom"):
                    axi24.matrix(self.registry, selection)

    def test_cli(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(axi24.main(["matrix", "--hello", "fpga_linux_cv32a6"]), 0)
            self.assertEqual(axi24.main(["check"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(json.loads(lines[0]), {"include": [A0_ENTRY]})
        self.assertIn("24 AXI targets registered", lines[1])
        self.registry["targets"]["summit_titlis"]["hello"] = "pending"
        partial = self.tmp / "partial.json"
        partial.write_text(json.dumps(self.registry), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(
                axi24.main(["--registry", str(partial), "matrix", "--hello", "A0"]), 1
            )
        self.assertIn(
            "native Hello not enabled for summit_titlis (selected by A0)", err.getvalue()
        )

    def test_tier1_and_tier2_do_not_change(self):
        for tier, plan in TIER_PLANS.items():
            with self.subTest(tier):
                self.assertEqual(
                    [
                        (e["profile"], e["core"], e["mode"])
                        for e in matrix(tier)["include"]
                    ],
                    plan,
                )
                self.assertEqual(
                    sum(
                        len(tests)
                        for profile in REGRESSION_CONFIG["tiers"][tier]
                        for tests in rs.planned_tests(profile).values()
                    ),
                    TIER_TESTS[tier],
                )
        # No regression profile names the native Hello or its toolchain.
        text = json.dumps(REGRESSION_CONFIG)
        for word in ("hello-world", "gcc-15", axi24.ARTIFACT_PREFIX):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()

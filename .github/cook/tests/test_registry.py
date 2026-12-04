# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The tier registry is the single source of the workflows' matrices.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import os
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
from prepare_testlists import (
    REGRESSION_CONFIG,
    TIER2_EXCLUSIONS,
    check_config,
    main,
    materialize,
    matrix,
    mode,
)


def workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def step_runs(job):
    return "\n".join(step.get("run", "") for step in job["steps"])


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)

    def tearDown(self):
        os.chdir(self._cwd)

    def test_config_is_consistent(self):
        check_config()

    def test_tier1_workflow_matrix_matches_registry(self):
        job = workflow("cook-tier-ci-regression.yml")["jobs"]["execute-tier1"]
        static = [
            {key: entry[key] for key in ("profile", "core", "mode")}
            for entry in job["strategy"]["matrix"]["include"]
        ]
        planned = [
            {key: entry[key] for key in ("profile", "core", "mode")}
            for entry in matrix("tier1")["include"]
        ]
        self.assertEqual(static, planned)
        self.assertEqual(
            job["env"]["ARTIFACT_NAME"], "tier1-regression-${{ matrix.core }}"
        )
        self.assertEqual(
            [entry["artifact"] for entry in matrix("tier1")["include"]],
            [f"tier1-regression-{entry['core']}" for entry in static],
        )

    def test_tiers_share_runner_and_evidence_steps(self):
        tier1 = workflow("cook-tier-ci-regression.yml")["jobs"]["execute-tier1"]
        tier2 = workflow("cook-tier2-regression.yml")["jobs"]["execute"]
        for command in (
            "run-tier-regression.py --profile",
            "regression_summary.py summarize",
            "regression_summary.py gate",
            "cook.py merge-reports",
            "prepare_toolchains.py",
        ):
            self.assertIn(command, step_runs(tier1))
            self.assertIn(command, step_runs(tier2))

        def upload(job):
            return next(
                step["with"]["path"]
                for step in job["steps"]
                if str(step.get("uses", "")).startswith("actions/upload-artifact")
            )

        self.assertEqual(upload(tier1), upload(tier2))
        self.assertIn("./.github/cook/setup", [s.get("uses") for s in tier2["steps"]])

    def test_tier2_never_runs_on_pull_requests(self):
        triggers = workflow("cook-tier2-regression.yml")[True]
        self.assertEqual(set(triggers), {"workflow_dispatch", "workflow_call"})

    def test_tier2_extends_tier1_on_each_target(self):
        profiles = REGRESSION_CONFIG["profiles"]
        tier1 = {profiles[p]["target"]: p for p in REGRESSION_CONFIG["tiers"]["tier1"]}
        for profile in REGRESSION_CONFIG["tiers"]["tier2"]:
            config = profiles[profile]
            base = tier1[config["target"]]
            with self.subTest(profile=profile):
                self.assertEqual(mode(profile), mode(base))
                for suite, spec in profiles[base]["suites"].items():
                    self.assertEqual(config["suites"][suite], spec)
                self.assertGreater(len(config["suites"]), len(profiles[base]["suites"]))

    def test_atomics_are_compiled_for_a_target_with_a(self):
        for profile, config in REGRESSION_CONFIG["profiles"].items():
            for suite, spec in config["suites"].items():
                if "amo" not in spec["source"]:
                    continue
                with self.subTest(profile=profile, suite=suite):
                    isa = yaml.safe_load(
                        (
                            ROOT / "config/target" / config["target"] / "isa.yml"
                        ).read_text()
                    )["march"]
                    base = isa.split("_")[0]
                    self.assertIn("a", base[4:])
                    self.assertIn("a", spec["march"].split("_")[0][4:])

    def test_exclusions_are_real_and_not_selected(self):
        profiles = REGRESSION_CONFIG["profiles"]
        tier2 = {profiles[p]["target"]: p for p in REGRESSION_CONFIG["tiers"]["tier2"]}
        for exclusion in TIER2_EXCLUSIONS:
            with self.subTest(exclusion=exclusion["test"]):
                testlist = yaml.safe_load(
                    (ROOT / exclusion["source"]).read_text(encoding="utf-8")
                )
                self.assertIn(
                    exclusion["test"], [t["test"] for t in testlist["testlist"]]
                )
                self.assertTrue(exclusion["reason"] and exclusion["cause"])
                for target in exclusion["targets"]:
                    selected = [
                        test
                        for spec in profiles[tier2[target]]["suites"].values()
                        for test in spec["tests"]
                    ]
                    self.assertNotIn(exclusion["test"], selected)

    def test_every_profile_materializes(self):
        for profile in REGRESSION_CONFIG["profiles"]:
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as out:
                _, lists = materialize(profile, Path(out))
                self.assertEqual(
                    set(lists), set(REGRESSION_CONFIG["profiles"][profile]["suites"])
                )

    def test_matrix_rejects_profiles_of_another_tier(self):
        with self.assertRaises(ValueError):
            matrix("tier2", "rv64")
        with self.assertRaises(ValueError):
            matrix("tier3")
        self.assertEqual(main(["matrix", "--tier", "tier2", "--profiles", "x"]), 1)


if __name__ == "__main__":
    unittest.main()

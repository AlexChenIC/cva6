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
        """Both tiers run the same steps; only their deliberate differences
        (the commit checked out, the ref named in the reports, the planned
        commit of Tier 2) are allowed."""
        tier1 = workflow("cook-tier-ci-regression.yml")["jobs"]["execute-tier1"]
        tier2 = workflow("cook-tier2-regression.yml")["jobs"]["execute"]
        names = [step.get("name") or step.get("uses") for step in tier1["steps"]]
        self.assertEqual(
            names, [s.get("name") or s.get("uses") for s in tier2["steps"]]
        )
        allowed = {
            ("actions/checkout@v7", "with", "ref"),
            ("Render unified Cook reports", "env", "CI_COMMIT_REF_NAME"),
            ("Summarize evidence", "env", "TIER_TRIGGER"),
            ("Summarize evidence", "env", "DUT_REF"),
            ("Summarize evidence", "env", "EXPECT_SHA"),
        }
        for one, two in zip(tier1["steps"], tier2["steps"]):
            name = one.get("name") or one.get("uses")
            for field in set(one) | set(two):
                if isinstance(one.get(field), dict) or isinstance(two.get(field), dict):
                    first, second = one.get(field) or {}, two.get(field) or {}
                    for key in set(first) | set(second):
                        if (name, field, key) not in allowed:
                            self.assertEqual(
                                first.get(key), second.get(key), (name, field, key)
                            )
                elif (name, field, None) not in allowed:
                    self.assertEqual(one.get(field), two.get(field), (name, field))
        for job in (tier1, tier2):
            uses = {step.get("uses"): step for step in job["steps"]}
            self.assertIn("./.github/cook/prepare-job", uses)
            upload = uses["./.github/cook/upload-evidence"]
            self.assertEqual(upload["if"], "always()")
            self.assertEqual(upload["id"], "evidence")
            self.assertFalse(
                any("upload-artifact" in str(s.get("uses")) for s in job["steps"])
            )
            regression = next(s for s in job["steps"] if s.get("id") == "regression")
            self.assertIn("run-tier-regression.py --profile", regression["run"])
            self.assertIn('--expect-target "${{ matrix.core }}"', regression["run"])
            summarize = next(
                s for s in job["steps"] if s.get("name") == "Summarize evidence"
            )
            self.assertIn('--expect-sha "$EXPECT_SHA"', summarize["run"])
            for side in ("BASE", "HEAD"):
                self.assertEqual(
                    summarize["env"][f"PR_{side}_SHA"],
                    "${{ github.event.pull_request.%s.sha }}" % side.lower(),
                )
        # Tier 1 tests the commit the event names: for a pull request the
        # merge commit, recorded with the base and head; Tier 2 the one the
        # plan froze.
        self.assertEqual(
            next(s for s in tier1["steps"] if s.get("name") == "Summarize evidence")[
                "env"
            ]["EXPECT_SHA"],
            "${{ github.sha }}",
        )
        summarize = next(
            s for s in tier2["steps"] if s.get("name") == "Summarize evidence"
        )
        self.assertEqual(
            summarize["env"]["EXPECT_SHA"], "${{ needs.plan.outputs.sha }}"
        )
        checkout = tier2["steps"][0]
        self.assertEqual(checkout["with"]["ref"], "${{ needs.plan.outputs.sha }}")
        aggregate = workflow("cook-tier2-regression.yml")["jobs"]["aggregate"]
        check = next(
            s
            for s in aggregate["steps"]
            if s.get("name") == "Check every planned profile"
        )
        self.assertEqual(check["env"]["PLAN_SHA"], "${{ needs.plan.outputs.sha }}")
        self.assertIn('--expect-sha "$PLAN_SHA"', check["run"])

    def test_aggregate_checks_out_what_it_reads(self):
        "The aggregate job re-derives the plan: registry and testlists."
        aggregate = workflow("cook-tier2-regression.yml")["jobs"]["aggregate"]
        checkout = aggregate["steps"][0]
        self.assertEqual(checkout["with"]["ref"], "${{ needs.plan.outputs.sha }}")
        paths = checkout["with"]["sparse-checkout"].split()
        profiles = REGRESSION_CONFIG["profiles"].values()
        read = {".github/cook/constraints.txt", ".github/cook/regression_summary.py"}
        read |= {s["source"] for p in profiles for s in p["suites"].values()}
        for path in sorted(read):
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).exists())
                self.assertTrue(
                    any(path == d or path.startswith(d + "/") for d in paths)
                )

    def test_tier2_is_manual_or_called_only_and_reads_only(self):
        document = workflow("cook-tier2-regression.yml")
        self.assertEqual(document["permissions"], {"contents": "read"})
        self.assertFalse(document["concurrency"]["cancel-in-progress"])
        for job in document["jobs"].values():
            self.assertNotIn("permissions", job)
            self.assertNotIn("secrets", job)

    def test_one_list_of_evidence_paths(self):
        action = yaml.safe_load(
            (COOK / "upload-evidence" / "action.yml").read_text(encoding="utf-8")
        )
        upload = action["runs"]["steps"][0]
        self.assertEqual(upload["if"], "always()")
        paths = upload["with"]["path"].split()
        for needed in (
            "ci-results/",
            "artifacts/reports/pipeline_report.html",
            "artifacts/reports/pipeline_report.yml",
            "build/**/cook_report.yml",
            "build/**/testharness.log.yaml",
            "build/**/*.log",
        ):
            self.assertIn(needed, paths)

    def test_tier2_never_runs_on_pull_requests(self):
        triggers = workflow("cook-tier2-regression.yml")[True]
        self.assertEqual(set(triggers), {"workflow_dispatch", "workflow_call"})
        self.assertNotIn("secrets", triggers["workflow_call"] or {})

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
                self.assertTrue(exclusion["evidence"] and exclusion["retry_when"])
                self.assertIn(exclusion["root_cause"], ("confirmed", "pending"))
                self.assertLessEqual(set(exclusion["targets"]), set(tier2))
                for target in exclusion["targets"]:
                    selected = [
                        test
                        for spec in profiles[tier2[target]]["suites"].values()
                        for test in spec["tests"]
                    ]
                    self.assertNotIn(exclusion["test"], selected)

    def test_exclusions_are_per_target(self):
        "rv32mi-p-ma_fetch is excluded on fpga_linux_cv32a6 only: titlis runs it."
        profiles = REGRESSION_CONFIG["profiles"]
        titlis = [
            test
            for spec in profiles["tier2-rv32-superscalar"]["suites"].values()
            for test in spec["tests"]
        ]
        ma_fetch = next(e for e in TIER2_EXCLUSIONS if e["test"] == "rv32mi-p-ma_fetch")
        self.assertEqual(ma_fetch["targets"], ["fpga_linux_cv32a6"])
        self.assertIn("rv32mi-p-ma_fetch", titlis)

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

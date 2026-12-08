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
    NATIVE_HELLO_KIND,
    REGRESSION_CONFIG,
    TIER2_EXCLUSIONS,
    check_config,
    kind,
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
        commit of Tier 2, the native Hello toolchain of Tier 2) are allowed."""
        tier1 = workflow("cook-tier-ci-regression.yml")["jobs"]["execute-tier1"]
        tier2 = dict(workflow("cook-tier2-regression.yml")["jobs"]["execute"])
        # Steps of the native Hello jobs only, which the regressions skip.
        hello = [
            s
            for s in tier2["steps"]
            if "matrix.kind == 'native-hello'" in str(s.get("if"))
        ]
        self.assertEqual(
            [s["name"] for s in hello],
            [
                "Require the native Hello compile check",
                "Restore GCC 15.2.0 for native Hello",
                "Install GCC 15.2.0 for native Hello",
            ],
        )
        # Steps of a Thales port in the job of a native Hello, after the
        # Hello's own evidence steps.
        port = [s for s in tier2["steps"] if "matrix.port" in str(s.get("if"))]
        self.assertEqual(
            [s["name"] for s in port],
            [
                "Set the native Hello evidence aside",
                "Run the Thales port",
                "Render the port's unified Cook reports",
                "Summarize the port evidence",
                "Upload the port evidence, including failures",
                "Check the port evidence",
            ],
        )
        tier2["steps"] = [s for s in tier2["steps"] if s not in hello + port]
        names = [step.get("name") or step.get("uses") for step in tier1["steps"]]
        self.assertEqual(
            names, [s.get("name") or s.get("uses") for s in tier2["steps"]]
        )
        # The runner step only adds GCC 15.2.0 when a native Hello set it.
        runs = [
            next(s for s in job["steps"] if s.get("id") == "regression")["run"]
            for job in (tier1, tier2)
        ]
        added = (
            "          # Native Hello only: GCC 15.2.0 as the targets' default_toolchain.\n"
            '          if [[ -n "${GCC15_DIR:-}" ]]; then\n'
            '            tandem_args+=(--gcc15 "$GCC15_DIR")\n'
            "          fi\n"
        ).replace("          ", "")
        stage = ' --stage "$STAGE"'
        self.assertEqual(runs[1].replace(added, "").replace(stage, ""), runs[0])
        allowed = {
            ("actions/checkout@v7", "with", "ref"),
            ("Render unified Cook reports", "env", "CI_COMMIT_REF_NAME"),
            ("Summarize evidence", "env", "TIER_TRIGGER"),
            ("Summarize evidence", "env", "DUT_REF"),
            ("Summarize evidence", "env", "PLAN_SHA"),
            ("Summarize evidence", "run", None),
            ("Summarize evidence", "env", "STAGE"),
            ("Run selected tests", "env", "STAGE"),
            ("Run selected tests", "run", None),  # compared above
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
        summarize = next(
            s for s in tier2["steps"] if s.get("name") == "Summarize evidence"
        )
        self.assertEqual(summarize["env"]["PLAN_SHA"], "${{ needs.plan.outputs.sha }}")
        self.assertIn('--expect-sha "$PLAN_SHA"', summarize["run"])
        checkout = tier2["steps"][0]
        self.assertEqual(checkout["with"]["ref"], "${{ needs.plan.outputs.sha }}")
        aggregate = workflow("cook-tier2-regression.yml")["jobs"]["aggregate"]
        check = next(
            s
            for s in aggregate["steps"]
            if s.get("name") == "Check every planned profile"
        )
        self.assertIn('--expect-sha "$PLAN_SHA"', check["run"])

    def test_dashboard_checks_out_what_it_reads(self):
        "The site job's sparse checkout holds every file the dashboard reads."
        steps = yaml.safe_load((WORKFLOWS / "cook-ci-dashboard.yml").read_text())[
            "jobs"
        ]["site"]["steps"]
        checkout = next(
            s for s in steps if s.get("uses", "").startswith("actions/checkout")
        )
        paths = checkout["with"]["sparse-checkout"].split()
        profiles = REGRESSION_CONFIG["profiles"].values()
        read = {".github/cook", "docs/_static/openhw-landscape.svg"}
        read |= {f"config/target/{p['target']}/isa.yml" for p in profiles}
        # The testlists it plans from; the native Hello plans from the registry.
        read |= {
            s["source"]
            for p in profiles
            if p.get("kind") != NATIVE_HELLO_KIND
            for s in p["suites"].values()
        }
        for path in sorted(read):
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).exists())
                self.assertTrue(
                    any(path == d or path.startswith(d + "/") for d in paths)
                )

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
            if config.get("kind") in ("thales-port", "thales-diagnostic"):
                continue  # test_registry_ports checks the ports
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
                if kind(profile) == NATIVE_HELLO_KIND:
                    # Built by the hello-world pattern, never from a testlist.
                    with self.assertRaises(ValueError):
                        materialize(profile, Path(out))
                    continue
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

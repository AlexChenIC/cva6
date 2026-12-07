# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The native Hello smokes in the dashboard: collected apart from the
regressions of the same targets, and shown apart from them.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
from datetime import timedelta
import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest

# The fixtures of the collection tests; their test classes are not imported.
from test_dashboard import (  # pylint: disable=wrong-import-order
    NOW,
    REPO,
    ROOT,
    SHA,
    TARGETS,
    TIER2,
    FakeGitHub,
    archive,
    collect,
    ThalesTest,
    passing,
    run_summary,
    thales,
    thales_data,
)

# pylint: disable=wrong-import-order,wrong-import-position
import render
from prepare_testlists import NATIVE_HELLO, hello_targets
from regression_summary import SCHEMA

SOURCE = f"tier2:{TIER2}@main"
A0 = hello_targets("A0")


def hello_summary(target, run_id=100, verdict="pass"):
    "regression-summary.json of the native Hello of `target`."
    spec = NATIVE_HELLO[target]
    ok = verdict == "pass"
    return {
        "schema": SCHEMA,
        "schema_version": 4,
        "tier": "tier2",
        "kind": "native-hello",
        "profile": f"hello-{target}",
        "target": target,
        "mode": "native Hello",
        "tandem": False,
        "source": {"run_id": run_id, "run_attempt": 1, "dut_sha": SHA},
        "tools": {
            "gcc": "13.2.0",
            "hello_gcc": "riscv-none-elf-gcc (GCC) 15.2.0",
            "verilator": "5.050",
        },
        "cook_jobs": {"passed": 3, "total": 3},
        "suites": [{"name": "native-hello", "basis": "thales-observed"}],
        "counts": {
            "planned": 1,
            "executed": 1,
            "passed": int(ok),
            "failed": int(not ok),
            "unproven": 0,
            "missing": 0,
        },
        "totals": {},
        "cases": [
            {
                "suite": "native-hello",
                "test": "hello-world",
                "march": spec["march"],
                "verdict": "pass" if ok else "fail",
                "compared": None,
                "mismatches": None,
                "tohost": True,
                "seconds": 15,
                "reasons": [] if ok else ["ELF64 on an RV32 target"],
                "hello": {
                    "batch": spec["batch"],
                    "compile": {
                        "compiler": "riscv-none-elf-gcc (GCC) 15.2.0",
                        "march": spec["march"],
                        "mabi": spec["mabi"],
                    },
                    "elf": {"class": spec["xlen"], "rvc": True, "float_abi": "soft"},
                    "run": {"cycles": 3960},
                    "testharness_sha256": "c" * 64,
                },
            }
        ],
        "verdict": verdict,
        "reasons": [] if ok else ["ELF64 on an RV32 target"],
    }


def add_hello(gh, run_id, targets, *, verdicts=None, planned=None, regression=True):
    """Add native Hello jobs and artifacts of `targets` to run `run_id`, and
    rewrite its run summary for a plan of the regressions (when `regression`)
    plus `planned` native Hello targets (`targets` by default)."""
    verdicts = verdicts or {}
    jobs, artifacts = gh.jobs[(run_id, 1)], gh.artifacts[run_id]
    for target in targets:
        data = hello_summary(target, run_id, verdicts.get(target, "pass"))
        jobs.insert(
            0,
            {
                "name": f"tier2 / {target} / native Hello",
                "conclusion": "success" if data["verdict"] == "pass" else "failure",
                "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/2",
                "started_at": "2026-12-04T10:00:00Z",
                "completed_at": "2026-12-04T10:10:00Z",
                "steps": [
                    {"name": collect.UPLOAD_STEPS["bundle"], "conclusion": "success"}
                ],
            },
        )
        aid = run_id * 100 + 50 + len(artifacts)
        artifacts.append({"id": aid, "name": f"tier2-hello-{target}", "expired": False})
        gh.blobs[aid] = data
    aggregate = run_summary(targets=tuple(TARGETS) if regression else ())
    aggregate["schema_version"] = 4
    aggregate["profiles"] += [
        {
            "profile": f"hello-{target}",
            "kind": "native-hello",
            "target": target,
            "mode": "native Hello",
            "artifact": f"tier2-hello-{target}",
            "status": verdicts.get(target, "pass"),
        }
        for target in (planned if planned is not None else targets)
    ]
    if any(v != "pass" for v in verdicts.values()):
        aggregate.update(
            verdict="fail", dut_sha=None, reasons=["a native Hello failed"]
        )
    summary_id = next(a["id"] for a in artifacts if a["name"] == "tier2-run-summary")
    gh.blobs[summary_id] = archive(aggregate, "tier2-run-summary.json")


def hello_only_run(gh, run_id, targets, **kwargs):
    "A manual run of native Hello smokes alone (profiles=none)."
    gh.add_run(run_id, TIER2, tier="tier2", results={})
    add_hello(gh, run_id, targets, regression=False, **kwargs)


class HelloCase(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def tearDown(self):
        os.chdir(self._cwd)

    def collect(self, gh, now=NOW):
        history = collect.empty_history(REPO, [SOURCE])
        report = collect.collect(gh, REPO, [SOURCE], history, now=now)
        return history, report


class HelloCollectTest(HelloCase):
    def test_regression_and_hello_of_one_target_are_kept_apart(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        add_hello(gh, 100, A0)
        history, _ = self.collect(gh)
        run = history["runs"][0]
        self.assertEqual(run["status"], "pass", run["problems"])
        self.assertEqual(run["matrix"], "full")
        self.assertEqual(run["planned_targets"], list(TARGETS))
        self.assertEqual(
            [(r["target"], r["mode"]) for r in run["results"]],
            [(t, spec[1]) for t, spec in TARGETS.items()]
            + [(t, "native Hello") for t in A0],
        )
        for result in run["results"]:
            kind = "hello" if result["mode"] == "native Hello" else "regression"
            self.assertEqual(
                result["artifact"]["name"], f"tier2-{kind}-{result['target']}"
            )
            self.assertEqual(result["status"], "pass")
        self.assertEqual(
            run["hello"],
            {
                "planned": A0,
                "scope": "subset",
                "of": 24,
                "passed": 3,
                "runner_seconds": 1800,
            },
        )
        hello = run["results"][-1]
        self.assertFalse(hello["tandem"])
        self.assertEqual(hello["cases"][0]["hello"]["cycles"], 3960)

    def test_regression_only_run_has_no_hello_field(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        history, _ = self.collect(gh)
        self.assertNotIn("hello", history["runs"][0])

    def test_hello_only_run_is_a_regression_subset(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, A0)
        run = self.collect(gh)[0]["runs"][0]
        self.assertEqual(run["status"], "pass", run["problems"])
        self.assertEqual(run["matrix"], "subset")
        self.assertEqual(run["planned_targets"], [])
        self.assertEqual(len(run["results"]), 3)

    def test_all_24_are_all(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        add_hello(gh, 100, list(NATIVE_HELLO))
        run = self.collect(gh)[0]["runs"][0]
        self.assertEqual(run["hello"]["scope"], "all")
        self.assertEqual(len(run["results"]), 27)

    def test_failed_hello_fails_the_run(self):
        gh = FakeGitHub()
        gh.add_run(
            100, TIER2, tier="tier2", conclusion="failure", results=passing("tier2")
        )
        add_hello(gh, 100, A0, verdicts={"summit_titlis": "fail"})
        run = self.collect(gh)[0]["runs"][0]
        self.assertNotEqual(run["status"], "pass")
        self.assertEqual(run["hello"]["passed"], 2)

    def test_planned_hello_not_listed_yet_is_read_later(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        add_hello(gh, 100, A0[:2], planned=A0)
        history, report = self.collect(gh)
        self.assertEqual(history["runs"], [])
        self.assertIn(
            "native Hello job(s) not listed yet", report["deferred"][0]["reason"]
        )
        # After the retention, the job never listed is missing, never green.
        later = NOW + timedelta(days=collect.RETENTION_DAYS["bundle"] + 1)
        run = self.collect(gh, later)[0]["runs"][0]
        self.assertNotEqual(run["status"], "pass")
        missing = [r for r in run["results"] if r["status"] == "missing"]
        self.assertEqual(
            [(r["target"], r["mode"]) for r in missing], [(A0[2], "native Hello")]
        )

    def test_uploaded_hello_artifact_not_listed_yet_is_read_later(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        add_hello(gh, 100, A0)
        gh.hidden_artifacts[100] = {f"tier2-hello-{A0[1]}"}
        history, report = self.collect(gh)
        self.assertEqual(history["runs"], [])
        self.assertEqual(len(report["deferred"]), 1)
        gh.hidden_artifacts.clear()
        run = self.collect(gh)[0]["runs"][0]
        self.assertEqual(run["status"], "pass")

    def test_hello_outside_the_plan_is_not_green(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        add_hello(gh, 100, A0, planned=A0[:2])
        run = self.collect(gh)[0]["runs"][0]
        self.assertNotEqual(run["status"], "pass")
        self.assertIn(f"native Hello job(s) outside the plan: {A0[2]}", run["problems"])

    def test_hello_summary_never_stands_for_a_regression(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        add_hello(gh, 100, A0)
        regression = next(
            a["id"]
            for a in gh.artifacts[100]
            if a["name"] == "tier2-regression-summit_titlis"
        )
        gh.blobs[regression] = hello_summary("summit_titlis")
        run = self.collect(gh)[0]["runs"][0]
        self.assertNotEqual(run["status"], "pass")
        swapped = next(
            r
            for r in run["results"]
            if r["target"] == "summit_titlis" and r["mode"] == "live Spike"
        )
        self.assertEqual(swapped["status"], "invalid")
        self.assertIn("summary of a native-hello profile", swapped["reasons"][0])

    def test_duplicate_jobs_are_not_green(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        add_hello(gh, 100, A0)
        gh.jobs[(100, 1)].append(dict(gh.jobs[(100, 1)][0]))
        run = self.collect(gh)[0]["runs"][0]
        self.assertIn("duplicate matrix jobs", run["problems"])
        self.assertNotEqual(run["status"], "pass")

    def test_tier1_never_plans_hello(self):
        gh = FakeGitHub()
        tier1 = ".github/workflows/cook-tier-ci-regression.yml"
        gh.add_run(100, tier1, results=passing())
        gh.jobs[(100, 1)].insert(
            0,
            {
                "name": "fpga_linux_cv32a6 / native Hello",
                "conclusion": "success",
                # No artifact was uploaded: missing, not left for later.
                "steps": [
                    {"name": collect.UPLOAD_STEPS["bundle"], "conclusion": "failure"}
                ],
            },
        )
        history = collect.empty_history(REPO, [])
        collect.collect(gh, REPO, [f"tier1:{tier1}@main"], history, now=NOW)
        run = history["runs"][0]
        self.assertNotEqual(run["status"], "pass")
        self.assertIn(
            "native Hello job(s) outside the plan: fpga_linux_cv32a6", run["problems"]
        )


class HelloRenderTest(HelloCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        self.out = Path(self._tmp.name) / "site"

    def tearDown(self):
        self._tmp.cleanup()
        super().tearDown()

    @staticmethod
    def reference():
        return thales.reference(
            ["summit_titlis"],
            ThalesTest.selected,
            base="https://ref.example/data",
            now=NOW,
            read=thales_data(),
        )

    def site(self, history):
        shutil.rmtree(self.out, ignore_errors=True)
        render.render(history, self.reference(), self.out, generated_at=NOW)
        return (self.out / "index.html").read_text()

    def test_hello_is_shown_apart_and_never_as_tandem(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", event="schedule", results=passing("tier2"))
        add_hello(gh, 100, A0)
        history, _ = self.collect(gh)
        index = self.site(history)
        self.assertIn("Native Hello Smoke", index)
        self.assertIn("RTL only, no Spike", index)
        self.assertIn("3/3 passed · subset, 3 of 24 AXI targets", index)
        section = index[index.index('id="native-hello"') :]
        section = section[: section.index("</section>")]
        self.assertEqual(section.count("<tr>"), 25)  # header and the 24 targets
        self.assertEqual(section.count("not selected"), 21)
        self.assertNotIn("Compared", section)
        # The test counts are the regressions' only: 3 tests, one per target.
        card = index[index.index('id="tier2"') : index.index('id="thales"')]
        self.assertIn("3/3 passed", card)
        self.assertIn("Native Hello:</strong> 3/3 passed", card)
        page = (self.out / "runs" / "100-1.html").read_text()
        self.assertIn('id="t-summit_titlis"', page)
        self.assertIn('id="t-hello-summit_titlis"', page)
        self.assertIn("no Spike comparison", page)
        self.assertIn("summit_titlis · native Hello", page)

    def test_hello_never_enters_rates_or_the_matrix(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", event="schedule", results=passing("tier2"))
        add_hello(gh, 100, A0)
        history, _ = self.collect(gh)
        data = render.view(history, self.reference(), generated_at=NOW)
        point = data["trends"][1]["series"][0]["points"][0]
        self.assertEqual(
            (point["passed"], point["planned"], point["rate"]), (3, 3, 100.0)
        )
        heads = data["matrices"][1]["columns"]
        self.assertEqual(
            [h["mode"] for h in heads], ["live Spike", "live Spike", "self-check"]
        )
        self.assertTrue(all(h["result"]["mode"] != "native Hello" for h in heads))
        self.assertEqual(data["tier2"]["card"]["planned"], 3)
        self.assertEqual(data["tier2"]["card"]["hello"]["planned"], 3)

    def test_hello_only_run_renders(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, A0)
        history, _ = self.collect(gh)
        index = self.site(history)
        self.assertIn("No regression in this run: native Hello smokes only.", index)
        page = (self.out / "runs" / "100-1.html").read_text()
        self.assertNotIn("This run has no matrix job.", page)
        self.assertIn("Subset: 3 of 24 AXI targets planned.", page)

    def test_runs_without_hello_render_as_before(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", event="schedule", results=passing("tier2"))
        history, _ = self.collect(gh)
        index = self.site(history)
        self.assertNotIn("Native Hello", index)
        page = (self.out / "runs" / "100-1.html").read_text()
        self.assertNotIn("native Hello", page)


if __name__ == "__main__":
    unittest.main()

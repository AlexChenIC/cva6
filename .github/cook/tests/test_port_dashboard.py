# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The Thales ports in the dashboard: a job that ran a native Hello and a
port gives two results, each judged from its own artifact, summary and check
step; the ports are shown in their own 24-row table and trend, and a Thales
result never counts as a fork PASS.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import io
import json
import shutil
import tempfile
import unittest
import zipfile
from datetime import timedelta
from pathlib import Path

# The fixtures of the collection tests; their test classes are not imported.
from test_dashboard import (  # pylint: disable=wrong-import-order
    NOW,
    REPO,
    SHA,
    TIER2,
    FakeGitHub,
    ThalesTest,
    archive,
    collect,
    passing,
    thales,
    thales_data,
)
from test_hello_dashboard import A0, HelloCase, add_hello, hello_only_run

# pylint: disable=wrong-import-order,wrong-import-position
import render
from prepare_testlists import NATIVE_HELLO, THALES_PORT, diag_profile, port_profile
from regression_summary import SCHEMA

INFO = {
    "fpga_linux_cv32a6": {
        "id": "fpga_linux_cv32a6",
        "name": "Genesys 2 · RV32IMAC · Sv32 · AXI",
        "generated": True,
        "source": "config/target/fpga_linux_cv32a6: doc.yml role, isa.yml",
    }
}


def port_summary(
    target, run_id=100, verdict="pass", diag=False, stage="generic"
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    "regression-summary.json of the Thales port (or diagnostic items) of `target`."
    ok = verdict == "pass"
    cases = [
        {
            "suite": "base_csr",
            "test": f"csr_case_{index}_0",
            "verdict": "pass" if ok or index else "fail",
            "mode": "self-check",
            "stage": "diagnostic" if diag else stage,
            "cycles": 2000 + index,
            "thales": {"status": "pass", "cycles": 1900 + index},
            "compared": None,
            "mismatches": None,
            "seconds": 3,
            "reasons": [] if ok or index else ["tohost 1337"],
        }
        for index in range(3)
    ]
    passed = sum(c["verdict"] == "pass" for c in cases)
    return {
        "schema": SCHEMA,
        "schema_version": 5,
        "tier": "tier2",
        "kind": "thales-diagnostic" if diag else "thales-port",
        "profile": diag_profile(target) if diag else port_profile(target),
        "target": target,
        "target_info": INFO.get(target)
        or {"id": target, "name": f"{target} name", "generated": False},
        "mode": "Thales diagnostic" if diag else "Thales port",
        "tandem": False,
        "stage": "diagnostic" if diag else stage,
        "batch": NATIVE_HELLO[target]["batch"],
        "thales": {"pipeline": 66508, "revision": THALES_PORT["revision"]},
        "by_mode": {"self-check": {"planned": 3, "passed": passed}},
        "source": {"run_id": run_id, "run_attempt": 1, "dut_sha": SHA},
        "tools": {"gcc": "15.2.0", "verilator": "5.050"},
        "cook_jobs": {"passed": 4, "total": 4},
        "suites": [{"name": "base_csr", "basis": "thales-observed"}],
        "counts": {
            "planned": 3,
            "executed": 3,
            "passed": passed,
            "failed": 3 - passed,
            "unproven": 0,
            "missing": 0,
        },
        "totals": {},
        "cases": cases,
        "verdict": verdict,
        "reasons": [] if ok else ["base_csr/csr_case_0_0: fail"],
    }


def steps(hello_check, port_check, port_upload="success"):
    "Steps of a job of a native Hello (4 min) and a Thales port (6 min)."

    def step(name, conclusion, start, end):
        return {
            "name": name,
            "conclusion": conclusion,
            "started_at": f"2026-12-04T10:{start:02d}:00Z",
            "completed_at": f"2026-12-04T10:{end:02d}:00Z",
        }

    return [
        step("Run selected tests", "success", 0, 3),
        step(collect.UPLOAD_STEPS["bundle"], "success", 3, 3),
        step("Check evidence", hello_check, 3, 4),
        step(collect.PORT_STEPS_FROM, "success", 4, 4),
        step("Run the Thales port", "success", 4, 9),
        step(collect.UPLOAD_STEPS["port-bundle"], port_upload, 9, 9),
        step("Check the port evidence", port_check, 9, 10),
    ]


def add_ports(
    gh, run_id, targets, *, verdicts=None, diag=(), missing=(), stage="generic"
):  # pylint: disable=too-many-arguments,too-many-locals
    """Give run `run_id` the Thales ports of `targets` (diagnostic items for
    those in `diag`): in the job of the target's native Hello when the run
    has one, else in a job of their own. `missing` uploaded no artifact. The
    run summary plans them."""
    verdicts = verdicts or {}
    jobs, artifacts = gh.jobs[(run_id, 1)], gh.artifacts[run_id]
    summary_id = next(a["id"] for a in artifacts if a["name"] == "tier2-run-summary")
    with zipfile.ZipFile(io.BytesIO(gh.blobs[summary_id])) as zf:
        aggregate = json.loads(zf.read("tier2-run-summary.json"))
    for target in targets:
        is_diag = target in diag
        mode = "Thales diagnostic" if is_diag else "Thales port"
        verdict = verdicts.get(target, "pass")
        data = port_summary(target, run_id, verdict, is_diag, stage)
        port_check = "success" if verdict == "pass" else "failure"
        if target in missing:
            port_check = "failure"
        hello = next(
            (j for j in jobs if j["name"] == f"tier2 / {target} / native Hello"), None
        )
        if hello is not None:
            hello["name"] += f" + {mode}"
            hello["steps"] = steps(
                "success" if hello["conclusion"] == "success" else "failure",
                port_check,
                "failure" if target in missing else "success",
            )
            if port_check != "success":
                hello["conclusion"] = "failure"
        else:
            jobs.insert(
                0,
                {
                    "name": f"tier2 / {target} / {mode}",
                    "conclusion": port_check,
                    "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/3",
                    "started_at": "2026-12-04T10:00:00Z",
                    "completed_at": "2026-12-04T10:10:00Z",
                    "steps": [
                        {
                            "name": collect.UPLOAD_STEPS["port-bundle"],
                            "conclusion": (
                                "failure" if target in missing else "success"
                            ),
                        }
                    ],
                },
            )
        if target not in missing:
            aid = run_id * 100 + 80 + len(artifacts)
            prefix = "diag" if is_diag else "port"
            artifacts.append(
                {"id": aid, "name": f"tier2-{prefix}-{target}", "expired": False}
            )
            gh.blobs[aid] = data
        aggregate["schema_version"] = 5
        aggregate["profiles"].append(
            {
                "profile": data["profile"],
                "kind": data["kind"],
                "target": target,
                "mode": mode,
                "stage": data["stage"],
                "artifact": f"tier2-{'diag' if is_diag else 'port'}-{target}",
                "status": "missing" if target in missing else verdict,
            }
        )
        if target in missing or verdict != "pass":
            aggregate.update(verdict="fail", dut_sha=None, reasons=["a port failed"])
    gh.blobs[summary_id] = archive(aggregate, "tier2-run-summary.json")


class CoverageReferenceTest(unittest.TestCase):
    def test_reference_is_of_the_frozen_set(self):
        source = render.COVERAGE["source"]
        for field in ("pipeline", "data_sha256", "cva6", "inventory_sha256"):
            self.assertEqual(source[field], THALES_PORT["source"][field])
        self.assertEqual(set(render.COVERAGE["targets"]), set(NATIVE_HELLO))
        self.assertEqual(set(render.COVERAGE["targets"]), set(THALES_PORT["targets"]))
        categories = render.COVERAGE["categories"]
        for target, entry in render.COVERAGE["targets"].items():
            self.assertEqual(entry["batch"], NATIVE_HELLO[target]["batch"])
            self.assertLessEqual(set(entry["gaps"]), set(categories))
            # Every diagnostic item of the freeze is listed as such, and no
            # gap is a required test.
            diagnostic = {
                f"{Path(d['source']).stem}/{d['test']}"
                for d in THALES_PORT["diagnostic"]
                if d["target"] == target
            }
            self.assertEqual(set(entry["gaps"].get("diagnostic", [])), diagnostic)
            required = {
                f"{Path(s['source']).stem}/{test['test']}"
                for s in THALES_PORT["targets"][target]["suites"].values()
                for test in s["tests"]
            }
            for key, tests in entry["gaps"].items():
                if key != "later":
                    self.assertFalse(required & set(tests), (target, key))


class PortCollectTest(HelloCase):
    def results(self, run):
        return {(r["target"], r["mode"]): r for r in run["results"]}

    def test_hello_and_port_of_one_job_are_two_results(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, A0)
        add_ports(gh, 100, A0)
        run = self.collect(gh)[0]["runs"][0]
        self.assertEqual(run["status"], "pass", run["problems"])
        found = self.results(run)
        for target in A0:
            hello = found[(target, "native Hello")]
            port = found[(target, "Thales port")]
            self.assertEqual(hello["job"], port["job"])
            self.assertEqual(hello["artifact"]["name"], f"tier2-hello-{target}")
            self.assertEqual(port["artifact"]["name"], f"tier2-port-{target}")
            self.assertEqual((hello["status"], port["status"]), ("pass", "pass"))
            # Runner time split by steps: 4 min of Hello, 6 of port.
            self.assertEqual((hello["seconds"], port["seconds"]), (240, 360))
            self.assertEqual(port["kind"], "thales-port")
            self.assertEqual(port["stage"], "generic")
        ports = run["ports"]
        self.assertEqual(ports["planned"], A0)
        self.assertEqual(ports["scope"], "subset")
        self.assertEqual((ports["tests_passed"], ports["tests_planned"]), (9, 9))
        self.assertEqual(ports["required_sha256"], THALES_PORT["required_sha256"])
        self.assertEqual(ports["runner_seconds"], 3 * 360)
        self.assertEqual(run["hello"]["runner_seconds"], 3 * 240)
        self.assertEqual(
            found[("fpga_linux_cv32a6", "Thales port")]["target_info"],
            INFO["fpga_linux_cv32a6"],
        )

    def test_failing_port_never_fails_the_hello_of_its_job(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, A0)
        add_ports(gh, 100, A0, verdicts={"summit_titlis": "fail"})
        run = self.collect(gh)[0]["runs"][0]
        found = self.results(run)
        hello = found[("summit_titlis", "native Hello")]
        port = found[("summit_titlis", "Thales port")]
        self.assertEqual(hello["job_conclusion"], "success")
        self.assertEqual(hello["status"], "pass")
        self.assertEqual(port["status"], "fail")
        self.assertNotEqual(run["status"], "pass")

    def test_failing_hello_never_fails_the_port_of_its_job(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, A0, verdicts={"summit_titlis": "fail"})
        add_ports(gh, 100, A0)
        found = self.results(self.collect(gh)[0]["runs"][0])
        self.assertEqual(found[("summit_titlis", "native Hello")]["status"], "fail")
        port = found[("summit_titlis", "Thales port")]
        self.assertEqual((port["job_conclusion"], port["status"]), ("success", "pass"))

    def test_missing_port_artifact_is_missing_while_its_hello_passes(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, A0)
        add_ports(gh, 100, A0, missing=("profile_rva20s64",))
        run = self.collect(gh)[0]["runs"][0]
        found = self.results(run)
        self.assertEqual(found[("profile_rva20s64", "native Hello")]["status"], "pass")
        port = found[("profile_rva20s64", "Thales port")]
        self.assertEqual(port["status"], "missing")
        self.assertIn("tier2-port-profile_rva20s64", port["reasons"][0])
        self.assertNotEqual(run["status"], "pass")

    def test_diagnostic_items_are_never_counted(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, ["profile_rva20s64"])
        add_ports(
            gh,
            100,
            ["profile_rva20s64"],
            diag=("profile_rva20s64",),
            verdicts={"profile_rva20s64": "fail"},
        )
        run = self.collect(gh)[0]["runs"][0]
        found = self.results(run)
        self.assertEqual(found[("profile_rva20s64", "native Hello")]["status"], "pass")
        diag = found[("profile_rva20s64", "Thales diagnostic")]
        self.assertEqual(diag["artifact"]["name"], "tier2-diag-profile_rva20s64")
        self.assertEqual(diag["status"], "fail")
        self.assertEqual(run["ports"]["diagnostic"], ["profile_rva20s64"])
        self.assertEqual(run["ports"]["tests_planned"], 0)

    def test_planned_port_never_listed_is_missing_in_its_own_mode(self):
        gh = FakeGitHub()
        hello_only_run(gh, 100, A0)
        add_ports(gh, 100, A0, diag=("profile_rva20s64",))
        gh.hidden_jobs[100] = ["profile_rva20s64"]
        later = NOW + timedelta(days=30)
        run = self.collect(gh, now=later)[0]["runs"][0]
        found = self.results(run)
        self.assertEqual(
            found[("profile_rva20s64", "Thales diagnostic")]["status"], "missing"
        )
        self.assertNotIn(("profile_rva20s64", "Thales port"), found)

    def test_port_only_run_is_a_regression_subset(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results={})
        add_hello(gh, 100, [], regression=False, planned=[])
        add_ports(gh, 100, A0)
        run = self.collect(gh)[0]["runs"][0]
        self.assertEqual(run["status"], "pass", run["problems"])
        self.assertEqual(run["matrix"], "subset")
        self.assertNotIn("hello", run)
        self.assertEqual(len(run["results"]), 3)


class PortRenderTest(HelloCase):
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

    def history(self, **kwargs):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", event="schedule", results=passing("tier2"))
        add_hello(gh, 100, A0)
        add_ports(gh, 100, A0, **kwargs)
        return self.collect(gh)[0]

    def test_ports_are_shown_apart_with_the_thales_reference(self):
        index = self.site(self.history(verdicts={"summit_titlis": "fail"}))
        section = index[index.index('id="thales-port"') :]
        section = section[: section.index("</section>")]
        # Header, then a row and a detail row per AXI target.
        self.assertEqual(section.count("<tr>"), 1 + 24 + 3 * 4)
        self.assertEqual(section.count('<tr class="detail">'), 24)
        self.assertEqual(section.count("not selected"), 21)
        self.assertIn("never counted as a fork PASS", section)
        self.assertIn("8/9 required tests passed on 2/3 targets", section)
        self.assertIn("Genesys 2 · RV32IMAC · Sv32 · AXI", section)
        self.assertIn('<em class="gen"', section)
        self.assertIn("UVM tests passed", section)
        self.assertIn("Not reproduced, irq-agent", section)
        rows = render.port_table(
            render.shown(self.history(missing=("summit_titlis",))["runs"][0])
        )["rows"]
        pending = {row["target"]: row["pending"] for row in rows}
        # Planned without evidence: not known; not selected: all of them.
        self.assertIsNone(pending["summit_titlis"])
        required = {t: render.required_counts(t)["total"] for t in pending}
        self.assertEqual(
            pending["fpga_linux_cv32a6"], required["fpga_linux_cv32a6"] - 3
        )
        self.assertEqual(pending["summit_eiger"], required["summit_eiger"])
        # An item a freeze revision removed is shown blocked, with its run.
        removed = [
            r for r in render.THALES_PORT["removed"] if r["target"] == "summit_titlis"
        ]
        if removed:
            self.assertIn(
                f"Blocked by freeze revision {removed[0]['revision']}:</strong> "
                f"{removed[0]['suite']}/{removed[0]['item']['test']}",
                index,
            )
            self.assertIn(f'<a href="{removed[0]["run"]}">Failing run</a>', index)
        # The regression counts and rate are the regressions' only.
        data = render.view(self.history(), self.reference(), generated_at=NOW)
        self.assertEqual(data["tier2"]["card"]["planned"], 3)
        self.assertEqual(data["tier2"]["card"]["ports"]["planned"], 9)
        point = data["trends"][1]["series"][0]["points"][0]
        self.assertEqual((point["passed"], point["planned"]), (3, 3))
        page = (self.out / "runs" / "100-1.html").read_text()
        self.assertIn('id="t-port-summit_titlis"', page)
        self.assertIn("tohost 1337", page)
        # The published pages link the public Thales report, never the
        # pipeline on Thales's own GitLab, which their readers cannot open.
        public = "https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/#r=66508"
        for html in (section, page):
            self.assertIn(f'href="{public}"', html)
            self.assertNotIn("gitlab.thales-invia.fr", html)

    def test_port_trend_is_its_own_series_of_full_runs(self):
        data = render.view(self.history(), self.reference(), generated_at=NOW)
        ports = data["trends"][-1]
        self.assertEqual(ports["tier"], "ports")
        self.assertTrue(ports["label"].startswith("AXI24 port (since 2026-"))
        # A subset of the targets is not a point of the series.
        self.assertEqual([s["count"] for s in ports["series"]], [0, 0])
        self.assertEqual(ports["subsets"], 1)

    def test_runs_without_ports_render_as_before(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", event="schedule", results=passing("tier2"))
        add_hello(gh, 100, A0)
        history = self.collect(gh)[0]
        index = self.site(history)
        self.assertNotIn("Thales Port", index)
        self.assertNotIn("AXI24 port", index)
        self.assertEqual(
            len(render.view(history, self.reference(), generated_at=NOW)["trends"]), 2
        )
        # Records without target names show the ID alone.
        for record in history["runs"]:
            for result in record["results"]:
                result.pop("target_info", None)
        self.assertNotIn('class="cfg"', self.site(history))


if __name__ == "__main__":
    unittest.main()

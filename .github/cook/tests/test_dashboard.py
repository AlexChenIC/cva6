# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Dashboard collection, history and reference, without the network.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

from datetime import datetime, timedelta, timezone
import contextlib
import copy
import gzip
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import zipfile

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))
sys.path.insert(0, str(COOK / "dashboard"))

# pylint: disable=wrong-import-position
import collect
import dashboard
import thales
from regression_summary import RUN_SCHEMA, SCHEMA, SCHEMA_VERSION

REPO = "example/cva6"
TIER1 = ".github/workflows/cook-tier-ci-regression.yml"
TIER2 = ".github/workflows/cook-tier2-regression.yml"
SHA = "a" * 40
LAUNCHER = "d" * 40  # the commit of the workflow run, never the DUT
NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
TARGETS = {
    "fpga_linux_cv32a6": ("rv32-scalar", "live Spike", True),
    "summit_titlis": ("rv32-superscalar", "live Spike", True),
    "profile_rva20s64": ("rv64", "self-check", False),
}


def summary(  # pylint: disable=too-many-arguments
    target, tier="tier1", verdict="pass", run_id=100, attempt=1, event=None
):
    """A schema 4 evidence summary of one profile, as regression_summary.py
    writes it: one test, passing or failing. Without `event`, FakeGitHub
    gives it the event of the run it serves it for."""
    profile, mode, tandem = TARGETS[target]
    if tier == "tier2":
        profile = f"tier2-{profile}"
    passing = verdict == "pass"
    case = {
        "suite": "basic",
        "test": "rv32ui-p-add_0",
        "march": "rv32imc_zicsr_zifencei",
        "verdict": "pass" if passing else "fail",
        "cook": "pass" if passing else "fail",
        "batch": "pass" if passing else "fail",
        "tohost": True,
        "fail_kind": None if passing else "cook",
        "reasons": [] if passing else ["Cook reported fail"],
        "seconds": 3,
    }
    if tandem:
        case.update(
            compared=120,
            mismatches=0,
            end="SUCCESS",
            native={"instr_count": 120, "mismatches_count": 0, "exit_cause": "SUCCESS"},
        )
    source = {
        "run_id": run_id,
        "run_attempt": attempt,
        "dut_sha": SHA,
        "expected_sha": SHA,
        "launcher": {"sha": LAUNCHER, "workflow_ref": f"{REPO}/{TIER1}@refs/heads/main"},
    }
    if event is not None:
        source["event"] = event
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "tier": tier,
        "profile": profile,
        "target": target,
        "mode": mode,
        "tandem": tandem,
        "source": source,
        "regression_step": "success" if passing else "failure",
        "runner": {"status": "pass" if passing else "fail", "seconds": 60},
        "tools": {"gcc": "13.2.0", "verilator": "5.008"},
        "cook_jobs": {"passed": 3 if passing else 2, "total": 3},
        "suites": [{"name": "basic", "basis": "thales-observed", "planned": 1}],
        "counts": {
            "planned": 1,
            "executed": 1,
            "passed": int(passing),
            "failed": int(not passing),
            "unproven": 0,
            "missing": 0,
        },
        "totals": {"compared": 120, "mismatches": 0} if tandem else {},
        "cases": [case],
        "verdict": verdict,
        "reasons": [] if passing else ["a test failed"],
    }


def archive(data, name="ci-results/regression-summary.json"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(name, json.dumps(data))
        zf.writestr("build/x/testharness.log", "log")
    return out.getvalue()


def run_summary(verdict="pass", sha=SHA, targets=tuple(TARGETS), run=None):
    "tier2-run-summary.json (schema 4) of an aggregate job that planned `targets`."
    return {
        "schema": RUN_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "tier": "tier2",
        "run": run or {"run_id": 100, "run_attempt": 1, "event": "workflow_dispatch"},
        "launcher": {"sha": LAUNCHER},
        "execute_result": "success" if verdict == "pass" else "failure",
        "planned_sha": sha if verdict == "pass" else SHA,
        "dut_sha": sha if verdict == "pass" else None,
        "profiles": [
            {
                "profile": f"tier2-{TARGETS[target][0]}",
                "target": target,
                "mode": TARGETS[target][1],
                "artifact": f"tier2-regression-{target}",
                "status": verdict,
            }
            for target in targets
        ],
        "verdict": verdict,
        "reasons": [] if verdict == "pass" else ["tier2-rv64: fail"],
    }


class FakeGitHub:  # pylint: disable=too-many-instance-attributes
    "Serves runs, jobs and artifacts from memory; counts downloads."

    def __init__(self):
        self.runs, self.jobs, self.artifacts, self.blobs = {}, {}, {}, {}
        self.downloads = 0
        self.flaky_downloads = 0  # downloads that fail as transient first
        self.missing = set()  # workflow file names that do not exist
        self.unlisted = set()  # runs whose artifacts GitHub does not list yet
        self.refuse = {}  # artifact id -> HTTP status of its download
        self.flaky_listing = 0  # run listings that fail as transient first
        # run id -> targets whose matrix jobs, or ends of job names (such as
        # "Tier 2 evidence"), that the jobs API does not list yet
        self.hidden_jobs = {}
        self.hidden_artifacts = {}  # run id -> artifact names not listed yet
        # (run id, attempt) -> that attempt as GitHub describes it, kept when
        # a later attempt replaces it in the run listing
        self.attempts = {}
        self.unserved_attempts = set()  # (run id, attempt) not described yet

    def add_run(
        self,
        run_id,
        path,
        *,
        tier="tier1",
        attempt=1,
        event="workflow_dispatch",
        conclusion="success",
        branch="main",
        results=None,
        created=None,
        aggregate="auto",
    ):
        run = {
            "id": run_id,
            "run_attempt": attempt,
            "path": path,
            "name": "run",
            "event": event,
            "status": "completed",
            "conclusion": conclusion,
            "head_branch": branch,
            "head_sha": SHA,
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
            "created_at": created or "2026-12-04T10:00:00Z",
            "updated_at": "2026-12-04T11:00:00Z",
            "repository": {"full_name": REPO},
        }
        self.runs.setdefault(path, []).append(run)
        self.attempts[(run_id, attempt)] = run
        # GitHub never gives two artifacts one id: those of a later attempt
        # get their own, and the bytes of the earlier ones stay served.
        first_id = run_id * 10 + (attempt - 1) * 10**12
        jobs, artifacts = [], []
        for target, (job_conclusion, data) in (results or {}).items():
            mode = TARGETS[target][1]
            jobs.append(
                {
                    "name": (
                        f"tier2 / {target} / {mode}"
                        if tier == "tier2"
                        else f"{target} / {mode}"
                    ),
                    "conclusion": job_conclusion,
                    "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/1",
                    "started_at": "2026-12-04T10:00:00Z",
                    "completed_at": "2026-12-04T10:30:00Z",
                    # As the jobs API reports the step: it fails when there
                    # is nothing to upload.
                    "steps": [
                        {
                            "name": collect.UPLOAD_STEPS["bundle"],
                            "conclusion": "failure" if data is None else "success",
                        }
                    ],
                }
            )
            if isinstance(data, dict) and isinstance(data.get("source"), dict):
                data = copy.deepcopy(data)
                data["source"].setdefault("event", event)
            if data is not None:
                aid = first_id + len(artifacts)
                artifacts.append(
                    {
                        "id": aid,
                        "name": f"{tier}-regression-{target}",
                        "expired": data == "expired",
                        "size_in_bytes": 10,
                        "digest": "sha256:" + "b" * 64,
                    }
                )
                if data != "expired":
                    self.blobs[aid] = data
        jobs.append({"name": "Plan Tier 2", "conclusion": "success"})
        if tier == "tier2" and aggregate is not None:
            if aggregate == "auto":
                green = conclusion == "success" and all(
                    c == "success" and isinstance(d, dict) and d["verdict"] == "pass"
                    for c, d in (results or {}).values()
                )
                # The plan of the run: the targets it has results for.
                aggregate = run_summary(
                    "pass" if green else "fail",
                    targets=tuple(results or {}),
                    run={"run_id": run_id, "run_attempt": attempt, "event": event},
                )
            aid = first_id + 9
            artifacts.append({"id": aid, "name": "tier2-run-summary", "expired": False})
            self.blobs[aid] = archive(aggregate, "tier2-run-summary.json")
        if tier == "tier2":
            jobs.append(
                {
                    "name": "tier2 / Tier 2 evidence",
                    "conclusion": "success",
                    "steps": [
                        {
                            "name": collect.UPLOAD_STEPS["run-summary"],
                            "conclusion": "skipped" if aggregate is None else "success",
                        }
                    ],
                }
            )
        self.jobs[(run_id, attempt)] = jobs
        self.artifacts[run_id] = artifacts

    def touch(self):
        """Runs that ended an hour ago: for the command line, which judges
        retention against the clock of the machine."""
        ended = datetime.now(timezone.utc) - timedelta(hours=1)
        for runs in self.runs.values():
            for run in runs:
                run["updated_at"] = ended.isoformat(timespec="seconds")

    def get(self, path, **params):
        if path.endswith("/runs") and "/workflows/" in path:
            name = path.split("/workflows/")[1].split("/")[0]
            if name in self.missing:
                raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
            if self.flaky_listing:
                self.flaky_listing -= 1
                raise collect.TransientError("HTTP Error 502: Bad Gateway")
            runs = [
                r for p, rs in self.runs.items() if Path(p).name == name for r in rs
            ]
            if "branch" in params:
                runs = [r for r in runs if r["head_branch"] == params["branch"]]
            return {"workflow_runs": runs}
        if path.split("/")[-2] == "attempts":
            # GET /repos/R/actions/runs/ID/attempts/N: one attempt of a run.
            key = (int(path.split("/")[-3]), int(path.split("/")[-1]))
            if key in self.unserved_attempts or key not in self.attempts:
                raise urllib.error.HTTPError(path, 502, "Bad Gateway", None, None)
            return copy.deepcopy(self.attempts[key])
        if "/attempts/" in path:
            parts = path.split("/")
            hidden = self.hidden_jobs.get(int(parts[-4]), ())
            return {
                "jobs": [
                    job
                    for job in self.jobs[(int(parts[-4]), int(parts[-2]))]
                    if not any(
                        f"{target} / " in job["name"] or job["name"].endswith(target)
                        for target in hidden
                    )
                ]
            }
        if path.endswith("/artifacts"):
            run_id = int(path.split("/")[-2])
            if run_id in self.unlisted:
                return {"total_count": 0, "artifacts": []}
            hidden = self.hidden_artifacts.get(run_id, ())
            return {
                "artifacts": [
                    a for a in self.artifacts[run_id] if a["name"] not in hidden
                ]
            }
        raise AssertionError(path)

    def download(self, path, _limit):
        self.downloads += 1
        if self.flaky_downloads:
            self.flaky_downloads -= 1
            raise collect.TransientError("RemoteDisconnected")
        aid = int(path.split("/")[-2])
        if aid in self.refuse:
            code = self.refuse[aid]
            raise urllib.error.HTTPError(path, code, "refused", None, None)
        blob = self.blobs[aid]
        if isinstance(blob, bytes):
            return blob
        return archive(blob)


def passing(tier="tier1", run_id=100, attempt=1, skip=()):
    return {
        target: ("success", summary(target, tier, run_id=run_id, attempt=attempt))
        for target in TARGETS
        if target not in skip
    }


class CollectTest(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)

    def tearDown(self):
        os.chdir(self._cwd)

    def history(self, gh, *sources, now=None):
        history = collect.empty_history(REPO, sources)
        collect.collect(gh, REPO, sources, history, now=now or NOW)
        return history

    def test_passing_run(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing())
        run = self.history(gh, f"tier1:{TIER1}@main")["runs"][0]
        self.assertEqual(run["status"], "pass")
        self.assertEqual(run["trigger"], "manual")
        self.assertEqual(run["matrix"], "full")
        self.assertEqual(run["dut_sha"], SHA)
        self.assertEqual([r["status"] for r in run["results"]], ["pass"] * 3)

    def test_recollection_adds_nothing(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing())
        source = f"tier1:{TIER1}@main"
        history = self.history(gh, source)
        before = json.dumps(history)
        downloads = gh.downloads
        self.assertEqual(
            collect.collect(gh, REPO, [source], history, now=NOW)["added"], 0
        )
        self.assertEqual(json.dumps(history), before)
        self.assertEqual(gh.downloads, downloads)

    def test_attempts_are_separate_records(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing())
        history = self.history(gh, f"tier1:{TIER1}@main")
        gh.runs[TIER1][0]["run_attempt"] = 2
        gh.jobs[(100, 2)] = gh.jobs[(100, 1)]
        for blob in gh.blobs.values():
            blob["source"]["run_attempt"] = 2
        collect.collect(gh, REPO, [f"tier1:{TIER1}@main"], history)
        self.assertEqual(
            sorted(r["key"] for r in history["runs"]),
            [f"{REPO}#100.1", f"{REPO}#100.2"],
        )

    def test_nothing_unproven_is_green(self):
        cases = {
            "cancelled": ("cancelled", summary("summit_titlis"), "cancelled"),
            "skipped": ("skipped", None, "skipped"),
            "no artifact": ("failure", None, "missing"),
            "expired": ("success", "expired", "expired"),
            "bad zip": ("success", b"not a zip", "invalid"),
            "failed gate": (
                "failure",
                summary("summit_titlis", verdict="fail"),
                "fail",
            ),
            "green job, failing summary": (
                "success",
                summary("summit_titlis", verdict="incomplete"),
                "incomplete",
            ),
            "red job, passing summary": ("failure", summary("summit_titlis"), "fail"),
            "other tier": (
                "success",
                summary("summit_titlis", tier="tier2"),
                "invalid",
            ),
            "other run": ("success", summary("summit_titlis", run_id=7), "invalid"),
        }
        for label, (conclusion, data, expected) in cases.items():
            with self.subTest(label):
                gh = FakeGitHub()
                results = passing()
                results["summit_titlis"] = (conclusion, data)
                gh.add_run(100, TIER1, results=results, conclusion="failure")
                run = self.history(gh, f"tier1:{TIER1}@main")["runs"][0]
                result = next(
                    r for r in run["results"] if r["target"] == "summit_titlis"
                )
                self.assertEqual(result["status"], expected)
                self.assertNotEqual(run["status"], "pass")

    def test_green_jobs_in_a_red_run_are_not_a_pass(self):
        gh = FakeGitHub()
        gh.add_run(
            100, TIER2, tier="tier2", conclusion="failure", results=passing("tier2")
        )
        run = self.history(gh, f"tier2:{TIER2}@main")["runs"][0]
        self.assertEqual(run["status"], "fail")

    def test_run_without_matrix_is_not_a_pass(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", conclusion="success", results={})
        # A successful run whose matrix jobs are not listed is read again
        # while its artifacts are kept; after that it is recorded as it is.
        self.assertEqual(self.history(gh, f"tier2:{TIER2}@main")["runs"], [])
        later = NOW + timedelta(days=collect.RETENTION_DAYS["bundle"])
        run = self.history(gh, f"tier2:{TIER2}@main", now=later)["runs"][0]
        self.assertEqual(run["status"], "fail")
        self.assertEqual(run["results"], [])

    def test_subset_and_nightly(self):
        "A run that chose two profiles is a subset; one that lists two of three is not."
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", event="schedule", results=passing("tier2"))
        gh.hidden_jobs[100] = {"summit_titlis"}
        gh.add_run(
            101,
            TIER2,
            tier="tier2",
            results=passing("tier2", run_id=101, skip=("summit_titlis",)),
        )
        with contextlib.redirect_stderr(io.StringIO()):
            runs = self.history(gh, f"tier2:{TIER2}@main")["runs"]
        self.assertEqual(
            [(r["run_id"], r["trigger"], r["matrix"], r["status"]) for r in runs],
            [(101, "manual", "subset", "pass")],
        )

    def test_tier2_needs_its_run_summary(self):
        cases = {
            "no run summary": (None, "incomplete", "no artifact tier2-run-summary"),
            "failed run summary": (
                run_summary("fail"),
                "incomplete",
                "run summary fail",
            ),
            "other commit": (
                run_summary(sha="c" * 40),
                "incomplete",
                "run summary names another commit",
            ),
        }
        for label, (aggregate, status, problem) in cases.items():
            with self.subTest(label):
                gh = FakeGitHub()
                gh.add_run(
                    100,
                    TIER2,
                    tier="tier2",
                    results=passing("tier2"),
                    aggregate=aggregate,
                )
                run = self.history(gh, f"tier2:{TIER2}@main")["runs"][0]
                self.assertEqual(run["status"], status)
                self.assertTrue(any(problem in p for p in run["problems"]), run)
                self.assertNotEqual(run["status"], "pass")

    def test_tier2_run_summary_is_kept(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER2, tier="tier2", results=passing("tier2"))
        run = self.history(gh, f"tier2:{TIER2}@main")["runs"][0]
        self.assertEqual(run["status"], "pass")
        self.assertEqual(run["aggregate"]["verdict"], "pass")
        self.assertEqual(run["dut_sha"], SHA)
        self.assertEqual(run["results"][0]["evidence_version"], SCHEMA_VERSION)
        # The launcher of the run is kept, apart from the tested commit.
        self.assertEqual(run["launcher"]["sha"], LAUNCHER)
        self.assertEqual(run["planned_sha"], SHA)

    def test_targets_on_different_commits_are_not_green(self):
        gh = FakeGitHub()
        results = passing()
        results["summit_titlis"][1]["source"]["dut_sha"] = "c" * 40
        results["summit_titlis"][1]["source"]["expected_sha"] = "c" * 40
        gh.add_run(100, TIER1, results=results)
        run = self.history(gh, f"tier1:{TIER1}@main")["runs"][0]
        self.assertEqual(run["status"], "incomplete")
        self.assertIsNone(run["dut_sha"])

    def test_other_branches_and_workflows_are_ignored(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing(), branch="topic")
        gh.add_run(
            101, ".github/workflows/legacy-tier1.yml", results=passing(run_id=101)
        )
        history = self.history(gh, f"tier1:{TIER1}@main")
        self.assertEqual(history["runs"], [])

    def test_unreadable_runs_are_left_for_later(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing())
        gh.flaky_downloads = 1
        source = f"tier1:{TIER1}@main"
        history = collect.empty_history(REPO, [source])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            found = collect.collect(gh, REPO, [source], history, now=NOW)
        self.assertEqual(found["added"], 0)
        self.assertEqual([r["key"] for r in found["deferred"]], [f"{REPO}#100.1"])
        self.assertIn("left for later", err.getvalue())
        self.assertEqual(history["runs"], [])
        self.assertEqual(
            collect.collect(gh, REPO, [source], history, now=NOW)["added"], 1
        )
        self.assertEqual(history["runs"][0]["status"], "pass")

    def test_missing_workflow_has_no_runs(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing())
        gh.missing.add("nightly.yml")
        sources = ["tier2:.github/workflows/nightly.yml@main", f"tier1:{TIER1}@main"]
        history = collect.empty_history(REPO, sources)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            found = collect.collect(gh, REPO, sources, history, now=NOW)
        self.assertEqual(
            found, {"added": 1, "deferred": [], "unlisted": [], "skipped": []}
        )
        self.assertIn("no workflow .github/workflows/nightly.yml", err.getvalue())

    def test_bad_sources_and_histories_are_rejected(self):
        for spec in (
            "tier3:" + TIER1,
            "tier1:../x.yml",
            "tier1:.github/workflows/a b.yml",
        ):
            with self.subTest(spec), self.assertRaises(ValueError):
                collect.parse_source(spec)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.json"
            other = collect.empty_history("other/repo", [])
            path.write_text(json.dumps(other))
            with self.assertRaises(ValueError):
                collect.load_history(path, REPO, [])
            dup = collect.empty_history(REPO, [])
            dup["runs"] = [{"key": f"{REPO}#1.1"}, {"key": f"{REPO}#1.1"}]
            path.write_text(json.dumps(dup))
            with self.assertRaises(ValueError):
                collect.load_history(path, REPO, [])
            self.assertEqual(
                collect.load_history(Path(tmp) / "none", REPO, [])["runs"], []
            )


class EvidenceDelayTest(unittest.TestCase):
    """Evidence GitHub does not serve yet is read again later, never frozen
    as missing; evidence that was never uploaded or is gone is recorded so."""

    SOURCE = f"tier2:{TIER2}@main"

    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def tearDown(self):
        os.chdir(self._cwd)

    def nightly(self, gh, conclusion="success", results=None, run_id=100):
        gh.add_run(
            run_id,
            TIER2,
            tier="tier2",
            event="schedule",
            conclusion=conclusion,
            results=results or passing("tier2", run_id=run_id),
        )

    def collect(self, gh, history, now=NOW):
        return collect.collect(gh, REPO, [self.SOURCE], history, now=now)

    def test_unlisted_artifacts_are_read_later_and_once(self):
        gh = FakeGitHub()
        self.nightly(gh)
        gh.unlisted.add(100)
        history = collect.empty_history(REPO, [self.SOURCE])
        first = self.collect(gh, history)
        self.assertEqual(first["added"], 0)
        self.assertEqual(
            [(r["key"], r["trigger"], r["conclusion"]) for r in first["deferred"]],
            [(f"{REPO}#100.1", "nightly", "success")],
        )
        self.assertIn("uploaded but is not listed yet", first["deferred"][0]["reason"])
        self.assertEqual(history["runs"], [])
        gh.unlisted.clear()
        self.assertEqual(self.collect(gh, history)["added"], 1)
        self.assertEqual(history["runs"][0]["status"], "pass")
        before = json.dumps(history)
        self.assertEqual(
            self.collect(gh, history),
            {"added": 0, "deferred": [], "unlisted": [], "skipped": []},
        )
        self.assertEqual(json.dumps(history), before)

    def test_missing_run_summary_is_read_later(self):
        gh = FakeGitHub()
        self.nightly(gh)
        gh.artifacts[100] = [
            a for a in gh.artifacts[100] if a["name"] != "tier2-run-summary"
        ]
        history = collect.empty_history(REPO, [self.SOURCE])
        self.assertEqual(len(self.collect(gh, history)["deferred"]), 1)
        later = NOW + timedelta(days=collect.RETENTION_DAYS["run-summary"])
        self.assertEqual(self.collect(gh, history, later)["added"], 1)
        run = history["runs"][0]
        self.assertEqual(run["status"], "incomplete")
        self.assertIn("after its 90-day retention", run["problems"][0])

    def test_listed_artifact_not_served_yet_is_read_later(self):
        gh = FakeGitHub()
        self.nightly(gh)
        gh.refuse[1000] = 404
        history = collect.empty_history(REPO, [self.SOURCE])
        self.assertEqual(len(self.collect(gh, history)["deferred"]), 1)
        del gh.refuse[1000]
        self.assertEqual(self.collect(gh, history)["added"], 1)
        self.assertEqual(history["runs"][0]["status"], "pass")

    def test_gone_after_retention_is_expired_not_blocking(self):
        later = NOW + timedelta(days=collect.RETENTION_DAYS["bundle"])
        for label, change, now in (
            ("listed as expired", lambda gh: None, NOW),
            ("410", lambda gh: gh.refuse.update({1000: 410}), NOW),
            ("404 after retention", lambda gh: gh.refuse.update({1000: 404}), later),
            (
                "unlisted after retention",
                lambda gh: gh.artifacts[100].pop(0),
                later,
            ),
        ):
            with self.subTest(label):
                gh = FakeGitHub()
                results = passing("tier2")
                if label == "listed as expired":
                    results["fpga_linux_cv32a6"] = ("success", "expired")
                self.nightly(gh, results=results)
                change(gh)
                history = collect.empty_history(REPO, [self.SOURCE])
                found = self.collect(gh, history, now)
                self.assertEqual((found["added"], found["deferred"]), (1, []))
                result = history["runs"][0]["results"][0]
                self.assertEqual(result["status"], "expired")
                self.assertNotEqual(history["runs"][0]["status"], "pass")

    def test_refused_read_stops_the_collection(self):
        for code in (401, 403):
            with self.subTest(code=code):
                gh = FakeGitHub()
                self.nightly(gh)
                gh.refuse[1001] = code
                history = collect.empty_history(REPO, [self.SOURCE])
                with self.assertRaises(collect.AccessError):
                    self.collect(gh, history)
                self.assertEqual(history["runs"], [])

    def test_unlisted_source_is_reported(self):
        gh = FakeGitHub()
        self.nightly(gh)
        gh.flaky_listing = 1
        history = collect.empty_history(REPO, [self.SOURCE])
        found = self.collect(gh, history)
        self.assertEqual(found["unlisted"], [self.SOURCE])
        self.assertEqual(history["runs"], [])

    def test_red_run_stopped_early_stays_red_without_invented_counts(self):
        gh = FakeGitHub()
        results = passing("tier2")
        results["summit_titlis"] = ("failure", None)  # no upload: job stopped
        self.nightly(gh, conclusion="failure", results=results)
        gh.unlisted.discard(100)
        history = collect.empty_history(REPO, [self.SOURCE])
        self.assertEqual(self.collect(gh, history)["added"], 1)
        run = history["runs"][0]
        self.assertEqual(run["status"], "fail")
        summit = next(r for r in run["results"] if r["target"] == "summit_titlis")
        self.assertEqual(summit["status"], "missing")
        self.assertIn("upload step failure", summit["reasons"][0])
        self.assertIsNone(summit["passed"])
        self.assertIsNone(summit["planned"])

    def test_cancelled_run_is_recorded_as_cancelled(self):
        gh = FakeGitHub()
        results = {
            target: ("cancelled", summary(target, "tier2")) for target in TARGETS
        }
        self.nightly(gh, conclusion="cancelled", results=results)
        gh.unlisted.add(100)  # uploaded, not listed: a cancelled job is not read
        history = collect.empty_history(REPO, [self.SOURCE])
        self.assertEqual(self.collect(gh, history)["added"], 1)
        self.assertEqual(history["runs"][0]["status"], "cancelled")

    def test_cli_does_not_write_when_a_source_cannot_be_listed(self):
        gh = FakeGitHub()
        self.nightly(gh)
        gh.touch()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "history.json"
            pending = Path(tmp) / "pending.json"
            args = ["collect", "--repository", REPO, "--source", self.SOURCE]
            args += ["--history", str(out), "--pending", str(pending)]
            with mock.patch.object(
                collect, "GitHub", return_value=gh
            ), contextlib.redirect_stdout(io.StringIO()) as text:
                gh.flaky_listing = 1
                self.assertEqual(dashboard.main(args), 1)
                self.assertFalse(out.exists())
                gh.refuse[1001] = 403
                self.assertEqual(dashboard.main(args), 1)
                self.assertFalse(out.exists())
                del gh.refuse[1001]
                gh.unlisted.add(100)
                self.assertEqual(dashboard.main(args), 0)
            self.assertIn("could not be listed", text.getvalue())
            self.assertEqual(json.loads(out.read_text())["runs"], [])
            self.assertEqual(
                [r["key"] for r in json.loads(pending.read_text())["runs"]],
                [f"{REPO}#100.1"],
            )

    def test_upload_steps_and_retention_are_the_workflows(self):
        for path in (TIER1, TIER2):
            jobs = yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))["jobs"]
            steps = {
                step.get("name"): step
                for job in jobs.values()
                for step in job.get("steps", [])
            }
            bundle = steps[collect.UPLOAD_STEPS["bundle"]]
            self.assertEqual(
                int(bundle["with"]["retention-days"]),
                collect.RETENTION_DAYS["bundle"],
            )
        jobs = yaml.safe_load((ROOT / TIER2).read_text(encoding="utf-8"))["jobs"]
        self.assertTrue(collect.EVIDENCE_JOB.search(jobs["aggregate"]["name"]))
        upload = next(
            step
            for step in jobs["aggregate"]["steps"]
            if step.get("name") == collect.UPLOAD_STEPS["run-summary"]
        )
        self.assertEqual(
            int(upload["with"]["retention-days"]),
            collect.RETENTION_DAYS["run-summary"],
        )
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        action = yaml.safe_load(
            (COOK / "upload-evidence" / "action.yml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            action["runs"]["steps"][0]["with"]["if-no-files-found"], "error"
        )


def thales_data(age_hours=10, sha=SHA, rows=None):
    started = int((NOW - timedelta(hours=age_hours)).timestamp())
    index = {
        "pipelines": [
            {
                "id": "5",
                "ref": "main",
                "sha": sha,
                "timestamp": started - 10,
                "pipeline_url": "https://gitlab.example/p/5",
                "status": "pass",
            },
            {
                "id": "6",
                "ref": "main",
                "sha": sha,
                "timestamp": started,
                "pipeline_url": "https://gitlab.example/p/6",
                "status": "fail",
                "author": "Someone <someone@example.com>",
                "title": "secret title",
            },
            {"id": "7", "ref": "feature", "sha": "b" * 40, "timestamp": started + 10},
        ]
    }
    pipeline = {
        "sha": sha,
        "author": "Someone <someone@example.com>",
        "jobs_pass": 9,
        "jobs_total": 10,
        "jobs": [
            {
                "recipe": "uvm-run-testlist",
                "status": "pass",
                "context": {
                    "target": "summit_titlis",
                    "simulator": "vcs",
                    "testlist": "verif/tests/base_rv32_p.yaml",
                },
                "metrics": [
                    {
                        "name": "Test results",
                        "data": rows
                        or [
                            {"test": "rv32ui-p-add_0", "status": "pass"},
                            {"test": "mcause_warl_0", "status": "fail"},
                        ],
                    }
                ],
            },
            {"recipe": "vcs-uvm-run", "context": {"target": "summit_titlis"}},
        ],
    }
    blobs = {
        "https://ref.example/data/index.json": json.dumps(index).encode(),
        "https://ref.example/data/p/6.json.gz": gzip.compress(
            json.dumps(pipeline).encode()
        ),
    }

    def read(url, _limit):
        if url not in blobs:
            raise OSError(f"404 {url}")
        return blobs[url]

    return read


class RetryTest(unittest.TestCase):
    def client(self):
        return collect.GitHub("", attempts=3, backoff=0)

    def test_transient_errors_are_retried(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise urllib.error.HTTPError("u", 502, "Bad Gateway", None, None)
            return "ok"

        self.assertEqual(self.client().retry(flaky), "ok")
        self.assertEqual(len(calls), 3)

    def test_persistent_transient_errors_give_up(self):
        def down():
            raise ConnectionResetError("reset")

        with self.assertRaises(collect.TransientError):
            self.client().retry(down)

    def test_permanent_errors_are_not_retried(self):
        calls = []

        def gone():
            calls.append(1)
            raise urllib.error.HTTPError("u", 404, "Not Found", None, None)

        with self.assertRaises(urllib.error.HTTPError):
            self.client().retry(gone)
        self.assertEqual(len(calls), 1)


class Answer(io.BytesIO):
    "An HTTP response body."


class Server:
    "Answers of the GitHub API by URL path, for the real client."

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def open(self, request, timeout=None):
        del timeout
        path = urllib.parse.urlsplit(request.full_url).path
        self.calls.append(path)
        answer = self.answers.get(path, 404)
        if isinstance(answer, list):  # successive answers
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "x", {}, None)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, bytes):
            return Answer(answer)
        return Answer(json.dumps(answer).encode())


DATA = "gh-pages-cook-data"
BRANCH = f"/repos/{REPO}/branches/{DATA}"
CONTENTS = f"/repos/{REPO}/contents/data/history.json"
BASE = "d" * 40


def stored(runs=2):
    "A history the data branch holds."
    history = collect.empty_history(REPO, [f"tier1:{TIER1}@main"])
    history["runs"] = [
        {
            "key": f"{REPO}#{100 + i}.1",
            "run_id": 100 + i,
            "attempt": 1,
            "status": "pass",
        }
        for i in range(runs)
    ]
    return history


class SeedTest(unittest.TestCase):
    "Only a branch that does not exist starts a new history."

    def seed(self, **answers):
        base = {f"/repos/{REPO}": {"full_name": REPO}}
        server = Server({**base, **answers})
        gh = collect.GitHub("", api="https://api.example", attempts=2, backoff=0)
        gh.opener = server
        return collect.seed(gh, REPO, DATA), server

    def test_first_publication(self):
        self.assertEqual(self.seed()[0], (None, None))

    def test_existing_history_is_read_at_its_commit(self):
        (history, sha), server = self.seed(
            **{
                BRANCH: {"commit": {"sha": BASE}},
                CONTENTS: json.dumps(stored()).encode(),
            }
        )
        self.assertEqual(sha, BASE)
        self.assertEqual(len(history["runs"]), 2)
        self.assertIn(CONTENTS, server.calls)

    def test_reads_that_fail_stop_the_publication(self):
        failures = {
            "repository refused": {f"/repos/{REPO}": 403},
            "repository not found": {f"/repos/{REPO}": 404},
            "branch refused": {BRANCH: 403},
            "rate limited": {BRANCH: 429},
            "server error": {BRANCH: 502},
            "connection reset": {BRANCH: ConnectionResetError("reset")},
            "history not readable": {BRANCH: {"commit": {"sha": BASE}}, CONTENTS: 503},
            "branch without history": {BRANCH: {"commit": {"sha": BASE}}},
            "corrupt history": {BRANCH: {"commit": {"sha": BASE}}, CONTENTS: b"{"},
            "not a history": {BRANCH: {"commit": {"sha": BASE}}, CONTENTS: b"[]"},
            "other schema": {
                BRANCH: {"commit": {"sha": BASE}},
                CONTENTS: json.dumps({**stored(), "schema": "x"}).encode(),
            },
            "duplicate records": {
                BRANCH: {"commit": {"sha": BASE}},
                CONTENTS: json.dumps(
                    {**stored(), "runs": stored()["runs"] + stored()["runs"][:1]}
                ).encode(),
            },
            "branch without commit": {BRANCH: {"commit": {}}},
        }
        for label, answers in failures.items():
            with self.subTest(label):
                with self.assertRaises(collect.HistoryError):
                    self.seed(**answers)

    def test_transient_errors_are_retried_before_giving_up(self):
        (history, _), server = self.seed(
            **{
                BRANCH: [502, {"commit": {"sha": BASE}}],
                CONTENTS: [
                    ConnectionResetError("reset"),
                    json.dumps(stored()).encode(),
                ],
            }
        )
        self.assertEqual(len(history["runs"]), 2)
        self.assertEqual(server.calls.count(BRANCH), 2)

    def test_plain_http_only_on_this_machine(self):
        collect.GitHub("", api="http://127.0.0.1:8080")
        with self.assertRaises(ValueError):
            collect.GitHub("", api="http://api.example")


class CheckHistoryTest(unittest.TestCase):
    "A new history keeps every earlier record and, when asked, the run it is for."

    def check(self, new, previous=None, **expect):
        return collect.check_history(
            stored() if previous is None else previous, new, REPO, **expect
        )

    def test_more_runs_pass(self):
        new = copy.deepcopy(stored())
        new["runs"].append({"key": f"{REPO}#200.1", "run_id": 200, "attempt": 1})
        self.assertIsNone(self.check(new))
        self.assertIsNone(self.check(new, previous={"runs": []}))

    def test_empty_history_is_not_published(self):
        empty = collect.empty_history(REPO, [])
        for previous in (None, {"runs": []}):
            with self.subTest(previous=previous):
                with self.assertRaisesRegex(collect.HistoryError, "nothing to publish"):
                    collect.check_history(previous, empty, REPO)
        manual_only = copy.deepcopy(stored())
        self.assertIsNone(collect.check_history(None, manual_only, REPO))

    def test_lost_changed_or_duplicate_records_are_refused(self):
        lost = copy.deepcopy(stored())
        lost["runs"].pop()
        changed = copy.deepcopy(stored())
        changed["runs"][0]["status"] = "fail"
        duplicate = copy.deepcopy(stored())
        duplicate["runs"].append(copy.deepcopy(duplicate["runs"][0]))
        empty = collect.empty_history(REPO, [])
        for label, new in (
            ("lost", lost),
            ("changed", changed),
            ("duplicate", duplicate),
            ("empty", empty),
        ):
            with self.subTest(label):
                with self.assertRaises(collect.HistoryError):
                    self.check(new)

    def nightly(self, status, conclusion, matrix="full"):
        new = copy.deepcopy(stored())
        new["runs"].append(
            {
                "key": f"{REPO}#300.1",
                "run_id": 300,
                "attempt": 1,
                "status": status,
                "conclusion": conclusion,
                "matrix": matrix,
            }
        )
        return new

    def test_expected_run_is_recorded_as_it_ended(self):
        for status, conclusion in (
            ("pass", "success"),
            ("fail", "failure"),
            ("cancelled", "cancelled"),
            ("missing", "failure"),
        ):
            with self.subTest(status=status):
                record = self.check(
                    self.nightly(status, conclusion),
                    expect_run="300.1",
                    expect_conclusion=conclusion,
                )
                self.assertEqual(record["status"], status)

    def test_expected_run_must_be_there_and_true(self):
        refused = {
            "absent": (stored(), "300.1", "failure"),
            "other attempt": (self.nightly("fail", "failure"), "300.2", "failure"),
            "other conclusion": (self.nightly("fail", "failure"), "300.1", "success"),
            "green failure": (self.nightly("pass", "failure"), "300.1", "failure"),
            "green subset": (
                self.nightly("pass", "success", "subset"),
                "300.1",
                "success",
            ),
            "bad run": (self.nightly("fail", "failure"), "300", "failure"),
            "bad conclusion": (self.nightly("fail", "failure"), "300.1", ""),
        }
        for label, (new, run, conclusion) in refused.items():
            with self.subTest(label):
                with self.assertRaises(collect.HistoryError):
                    self.check(new, expect_run=run, expect_conclusion=conclusion)

    def test_short_page_keeps_earlier_runs(self):
        gh = FakeGitHub()
        gh.add_run(
            300, TIER1, results=passing(run_id=300), created="2026-12-05T03:41:00Z"
        )
        previous = stored()
        history = copy.deepcopy(previous)
        collect.collect(gh, REPO, [f"tier1:{TIER1}@main"], history)
        record = collect.check_history(previous, history, REPO, "300.1", "success")
        self.assertEqual(record["status"], "pass")
        self.assertEqual(len(history["runs"]), 3)

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "old.json", Path(tmp) / "new.json"
            old.write_text(json.dumps(stored()))
            lost = stored()
            lost["runs"].pop()
            new.write_text(json.dumps(lost))
            args = ["check-history", "--repository", REPO, "--previous", str(old)]
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(dashboard.main([*args, "--new", str(old)]), 0)
                self.assertEqual(dashboard.main([*args, "--new", str(new)]), 1)
            self.assertIn("lost", out.getvalue())


class ThalesTest(unittest.TestCase):
    selected = {"summit_titlis": ["rv32ui-p-add_0", "mcause_warl_0", "rv32ui-p-sub_0"]}

    def ref(self, read):
        return thales.reference(
            ["summit_titlis"],
            self.selected,
            base="https://ref.example/data",
            now=NOW,
            read=read,
        )

    def test_available(self):
        data = self.ref(thales_data())
        self.assertEqual(data["status"], "available")
        self.assertEqual(data["pipeline"], data["pipeline"] | {"id": "6"})
        target = data["targets"]["summit_titlis"]
        self.assertEqual((target["passed"], target["total"]), (1, 2))
        self.assertEqual(
            [s["status"] for s in target["selected"]], ["pass", "fail", "absent"]
        )
        self.assertNotIn("someone", json.dumps(data))
        self.assertNotIn("secret title", json.dumps(data))
        # The public report of the pipeline, never the GitLab page (sign-in).
        self.assertEqual(data["pipeline"]["url"], "https://ref.example/#r=6")
        self.assertNotIn("gitlab", json.dumps(data))
        self.assertIsNone(thales.report_url("https://ref.example/other", "6"))

    def test_stale(self):
        self.assertEqual(self.ref(thales_data(age_hours=100))["status"], "stale")

    def test_unavailable_is_data_not_an_error(self):
        def down(url, _limit):
            raise OSError("connection refused")

        for read in (
            down,
            thales_data(sha="bad"),
            thales_data(rows=[{"test": "<script>", "status": "pass"}]),
        ):
            with self.subTest(read=read):
                data = self.ref(read)
                self.assertEqual(data["status"], "unavailable")
                self.assertTrue(data["reasons"])
                self.assertEqual(data["targets"], {})

    def test_decompression_limit(self):
        with self.assertRaises(ValueError):
            thales.gunzip(gzip.compress(b"x" * 1000), 100)

    def test_corrupt_archive_is_unavailable(self):
        good = thales_data()

        def corrupt(url, limit):
            if url.endswith(".json.gz"):
                # An invalid deflate block: zlib.error, not a gzip error.
                data = gzip.compress(b'{"jobs": []}' * 100)
                return data[:10] + b"\xff" + data[11:]
            return good(url, limit)

        self.assertEqual(self.ref(corrupt)["status"], "unavailable")

    def test_reference_never_stops_the_site(self):
        def broken(*_args, **_kwargs):
            raise RecursionError("anything at all")

        original = thales.reference
        thales.reference = broken
        try:
            data = dashboard.reference_or_unavailable(
                self.selected, "https://x", "main"
            )
        finally:
            thales.reference = original
        self.assertEqual(data["status"], "unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            for text in (None, "", "{", "[]"):
                path = Path(tmp) / "thales.json"
                if text is not None:
                    path.write_text(text)
                self.assertEqual(
                    dashboard.read_reference(path)["status"], "unavailable"
                )


if __name__ == "__main__":
    unittest.main()

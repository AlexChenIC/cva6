# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Dashboard collection, reference and rendering, without the network.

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
import re
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))
sys.path.insert(0, str(COOK / "dashboard"))

# pylint: disable=wrong-import-position
import collect
import dashboard
import render
import thales
from regression_summary import RUN_SCHEMA, SCHEMA

REPO = "example/cva6"
TIER1 = ".github/workflows/cook-tier-ci-regression.yml"
TIER2 = ".github/workflows/cook-tier2-regression.yml"
SHA = "a" * 40
NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
TARGETS = {
    "fpga_linux_cv32a6": ("rv32-scalar", "live Spike", True),
    "summit_titlis": ("rv32-superscalar", "live Spike", True),
    "profile_rva20s64": ("rv64", "self-check", False),
}


def summary(target, tier="tier1", verdict="pass", run_id=100, attempt=1):
    profile, mode, tandem = TARGETS[target]
    if tier == "tier2":
        profile = f"tier2-{profile}"
    case = {
        "suite": "basic",
        "test": "rv32ui-p-add_0",
        "march": "rv32imc_zicsr_zifencei",
        "verdict": "pass" if verdict == "pass" else "fail",
        "compared": 120 if tandem else None,
        "mismatches": 0 if tandem else None,
        "end": "SUCCESS" if tandem else None,
        "tohost": True,
        "seconds": 3,
    }
    return {
        "schema": SCHEMA,
        "schema_version": 1,
        "tier": tier,
        "profile": profile,
        "target": target,
        "mode": mode,
        "tandem": tandem,
        "source": {"run_id": run_id, "run_attempt": attempt, "dut_sha": SHA},
        "tools": {"gcc": "13.2.0", "verilator": "5.008"},
        "cook_jobs": {"passed": 3, "total": 3},
        "suites": [{"name": "basic", "basis": "thales-observed"}],
        "counts": {
            "planned": 1,
            "executed": 1,
            "passed": int(verdict == "pass"),
            "failed": int(verdict != "pass"),
            "missing": 0,
        },
        "totals": {"compared": 120, "mismatches": 0} if tandem else {},
        "cases": [case],
        "verdict": verdict,
        "reasons": [] if verdict == "pass" else ["a test failed"],
    }


def archive(data, name="ci-results/regression-summary.json"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(name, json.dumps(data))
        zf.writestr("build/x/testharness.log", "log")
    return out.getvalue()


def run_summary(verdict="pass", sha=SHA):
    "tier2-run-summary.json of an aggregate job."
    return {
        "schema": RUN_SCHEMA,
        "schema_version": 2,
        "execute_result": "success" if verdict == "pass" else "failure",
        "planned_sha": SHA,
        "dut_sha": sha if verdict == "pass" else None,
        "profiles": [],
        "verdict": verdict,
        "reasons": [] if verdict == "pass" else ["tier2-rv64: fail"],
    }


class FakeGitHub:
    "Serves runs, jobs and artifacts from memory; counts downloads."

    def __init__(self):
        self.runs, self.jobs, self.artifacts, self.blobs = {}, {}, {}, {}
        self.downloads = 0
        self.flaky_downloads = 0  # downloads that fail as transient first
        self.missing = set()  # workflow file names that do not exist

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
        self.runs.setdefault(path, []).append(
            {
                "id": run_id,
                "run_attempt": attempt,
                "path": path,
                "name": "run",
                "event": event,
                "conclusion": conclusion,
                "head_branch": branch,
                "head_sha": SHA,
                "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
                "created_at": created or "2026-12-04T10:00:00Z",
                "updated_at": "2026-12-04T11:00:00Z",
                "repository": {"full_name": REPO},
            }
        )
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
                }
            )
            if data is not None:
                aid = run_id * 10 + len(artifacts)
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
                aggregate = run_summary("pass" if green else "fail")
            aid = run_id * 10 + 9
            artifacts.append({"id": aid, "name": "tier2-run-summary", "expired": False})
            self.blobs[aid] = archive(aggregate, "tier2-run-summary.json")
        self.jobs[(run_id, attempt)] = jobs
        self.artifacts[run_id] = artifacts

    def get(self, path, **params):
        if path.endswith("/runs") and "/workflows/" in path:
            name = path.split("/workflows/")[1].split("/")[0]
            if name in self.missing:
                raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
            runs = [
                r for p, rs in self.runs.items() if Path(p).name == name for r in rs
            ]
            if "branch" in params:
                runs = [r for r in runs if r["head_branch"] == params["branch"]]
            return {"workflow_runs": runs}
        if "/attempts/" in path:
            parts = path.split("/")
            return {"jobs": self.jobs[(int(parts[-4]), int(parts[-2]))]}
        if path.endswith("/artifacts"):
            return {"artifacts": self.artifacts[int(path.split("/")[-2])]}
        raise AssertionError(path)

    def download(self, path, _limit):
        self.downloads += 1
        if self.flaky_downloads:
            self.flaky_downloads -= 1
            raise collect.TransientError("RemoteDisconnected")
        blob = self.blobs[int(path.split("/")[-2])]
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

    def history(self, gh, *sources):
        history = collect.empty_history(REPO, sources)
        collect.collect(gh, REPO, sources, history)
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
        before = copy.deepcopy(history["runs"])
        downloads = gh.downloads
        self.assertEqual(collect.collect(gh, REPO, [source], history), 0)
        self.assertEqual(history["runs"], before)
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
        run = self.history(gh, f"tier2:{TIER2}@main")["runs"][0]
        self.assertEqual(run["status"], "fail")
        self.assertEqual(run["results"], [])

    def test_subset_and_nightly(self):
        gh = FakeGitHub()
        gh.add_run(
            100,
            TIER2,
            tier="tier2",
            event="schedule",
            results=passing("tier2", skip=("summit_titlis",)),
        )
        run = self.history(gh, f"tier2:{TIER2}@main")["runs"][0]
        self.assertEqual(run["trigger"], "nightly")
        self.assertEqual(run["matrix"], "subset")
        self.assertEqual(run["status"], "pass")

    def test_tier2_needs_its_run_summary(self):
        cases = {
            "no run summary": (None, "incomplete", "no tier2-run-summary artifact"),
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
        self.assertEqual(run["results"][0]["evidence_version"], 1)

    def test_targets_on_different_commits_are_not_green(self):
        gh = FakeGitHub()
        results = passing()
        results["summit_titlis"][1]["source"]["dut_sha"] = "c" * 40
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
            self.assertEqual(collect.collect(gh, REPO, [source], history), 0)
        self.assertIn("left for later", err.getvalue())
        self.assertEqual(history["runs"], [])
        self.assertEqual(collect.collect(gh, REPO, [source], history), 1)
        self.assertEqual(history["runs"][0]["status"], "pass")

    def test_missing_workflow_has_no_runs(self):
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing())
        gh.missing.add("nightly.yml")
        sources = ["tier2:.github/workflows/nightly.yml@main", f"tier1:{TIER1}@main"]
        history = collect.empty_history(REPO, sources)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(collect.collect(gh, REPO, sources, history), 1)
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


class RenderTest(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with
        gh = FakeGitHub()
        gh.add_run(100, TIER1, results=passing())
        gh.add_run(
            200,
            TIER2,
            tier="tier2",
            event="schedule",
            results=passing("tier2", run_id=200),
            created="2026-12-04T03:41:00Z",
        )
        hostile = summary("profile_rva20s64", "tier2", run_id=201)
        hostile["cases"][0]["suite"] = "<script>alert(1)</script>"
        gh.add_run(
            201,
            TIER2,
            tier="tier2",
            results={"profile_rva20s64": ("success", hostile)},
            created="2026-12-04T05:00:00Z",
        )
        gh.runs[TIER2][-1]["html_url"] = "javascript:alert(1)"
        self.history = collect.empty_history(REPO, [])
        collect.collect(
            gh, REPO, [f"tier1:{TIER1}@main", f"tier2:{TIER2}@main"], self.history
        )
        self.thales = thales.reference(
            ["summit_titlis"],
            ThalesTest.selected,
            base="https://ref.example/data",
            now=NOW,
            read=thales_data(),
        )

    def tearDown(self):
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def site(self, reference=None):
        out = Path(self.tmp.name) / "site"
        render.render(self.history, reference or self.thales, out, generated_at=NOW)
        return out

    def test_sections_are_exactly_the_three_labels(self):
        page = (self.site() / "index.html").read_text()
        nav = page.split('<nav class="tabs"')[1].split("</nav>")[0]
        labels = re.findall(r'<a href="#[a-z0-9]+">([^<]*)</a>', nav)
        self.assertEqual(labels, ["Tier 1", "Tier 2", "Thales Reference"])
        for label in (
            "<h2>Tier 1</h2>",
            "<h2>Tier 2</h2>",
            "<h2>Thales Reference</h2>",
        ):
            self.assertEqual(page.count(label), 1)
        self.assertLess(page.index("<h2>Tier 1</h2>"), page.index("<h2>Tier 2</h2>"))
        self.assertLess(
            page.index("<h2>Tier 2</h2>"), page.index("<h2>Thales Reference</h2>")
        )

    def test_permalinks_and_data(self):
        out = self.site()
        for name in ("100-1", "200-1", "201-1"):
            self.assertTrue((out / "runs" / f"{name}.html").is_file())
            record = json.loads((out / "runs" / f"{name}.json").read_text())
            self.assertEqual(record["key"], f"{REPO}#{name.replace('-', '.')}")
        history = json.loads((out / "data" / "history.json").read_text())
        self.assertEqual(len(history["runs"]), 3)
        self.assertEqual(
            json.loads((out / "data" / "thales.json").read_text())["status"],
            "available",
        )
        self.assertIn('href="runs/200-1.html"', (out / "index.html").read_text())

    def test_values_are_escaped_and_links_are_https(self):
        out = self.site()
        run = (out / "runs" / "201-1.html").read_text()
        self.assertNotIn("<script>", run)
        self.assertIn("&lt;script&gt;", run)
        for page in (run, (out / "index.html").read_text()):
            self.assertNotIn("javascript:", page)
            self.assertNotIn("<script", page)

    def test_modes_and_states_are_shown_as_text(self):
        page = (self.site() / "index.html").read_text()
        self.assertIn("tandem N/A (self-check)", page)
        self.assertIn("1/1 tests passed (1 executed, 0 failed)", page)
        self.assertIn("instructions compared with Spike", page)
        self.assertIn('<span class="badge pass">pass</span>', page)
        self.assertNotIn("No nightly Tier 2 run collected yet.", page)

    def test_reference_and_exclusions_are_explained(self):
        page = (self.site() / "index.html").read_text()
        self.assertIn("Not passed there: mcause_warl_0 (fail)", page)
        self.assertIn("Not run there: rv32ui-p-sub_0", page)
        self.assertIn("<h3>Excluded</h3>", page)
        self.assertIn("mcause_warl on profile_rva20s64: test software", page)

    def test_unavailable_reference_still_renders(self):
        def down(url, _limit):
            raise OSError("connection refused")

        reference = thales.reference(["summit_titlis"], {}, now=NOW, read=down)
        page = (self.site(reference) / "index.html").read_text()
        self.assertIn('<span class="badge unavailable">unavailable</span>', page)
        self.assertIn(f'href="{thales.DEFAULT_BASE}/index.json"', page)
        self.assertIn("<h2>Thales Reference</h2>", page)

    def test_empty_history_renders(self):
        self.history = collect.empty_history(REPO, [])
        page = (self.site() / "index.html").read_text()
        self.assertIn("No completed Tier 1 run collected yet.", page)
        self.assertIn("No nightly Tier 2 run collected yet.", page)

    def test_old_nightly_is_flagged(self):
        page_now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        out = Path(self.tmp.name) / "late"
        render.render(self.history, self.thales, out, generated_at=page_now)
        self.assertIn(
            "The latest nightly run is older than", (out / "index.html").read_text()
        )


if __name__ == "__main__":
    unittest.main()

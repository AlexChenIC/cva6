# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""A run is recorded with its whole planned matrix, never a partial listing.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

# The fixtures of the collection tests; their test classes are not imported.
from test_dashboard import (  # pylint: disable=wrong-import-order
    NOW,
    REPO,
    ROOT,
    TARGETS,
    TIER1,
    TIER2,
    FakeGitHub,
    collect,
    dashboard,
    passing,
    run_summary,
    summary,
)


class CollectionCase(unittest.TestCase):
    "Collections and publications of one repository's Tier 1 and Tier 2 runs."

    SOURCES = (f"tier1:{TIER1}@main", f"tier2:{TIER2}@main")

    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def tearDown(self):
        os.chdir(self._cwd)

    def collect(self, gh, history, now=NOW):
        return collect.collect(gh, REPO, self.SOURCES, history, now=now)

    def publish(self, gh, published, work, expect=None):
        """One build of cook-ci-dashboard.yml: collect onto the published
        history, check it, and persist it only when the check passes."""
        new, pending = work / "history.json", work / "pending.json"
        if published.is_file():
            new.write_text(published.read_text())
        elif new.exists():
            new.unlink()
        gather = ["collect", "--repository", REPO, "--history", str(new)]
        gather += ["--pending", str(pending)]
        for source in self.SOURCES:
            gather += ["--source", source]
        check = ["check-history", "--repository", REPO, "--new", str(new)]
        if published.is_file():
            check += ["--previous", str(published)]
        if expect:
            check += ["--expect-run", expect, "--expect-conclusion", "success"]
        with mock.patch.object(
            collect, "GitHub", return_value=gh
        ), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dashboard.main(gather), 0)
            checked = dashboard.main(check) == 0
        if checked:
            published.write_text(new.read_text())
        return checked, [run["key"] for run in json.loads(pending.read_text())["runs"]]


class PlannedMatrixTest(CollectionCase):
    """A run is recorded once every matrix job of its plan is listed: the
    fixed matrix of Tier 1, or the profiles a Tier 2 run planned, which a
    manual run may choose. A partial listing is never kept as the run."""

    def test_seen_two_then_three_then_refreshed(self):
        for label, path, tier, event in (
            ("tier 1", TIER1, "tier1", "workflow_dispatch"),
            ("tier 2 nightly", TIER2, "tier2", "schedule"),
            ("tier 2 manual", TIER2, "tier2", "workflow_dispatch"),
        ):
            with self.subTest(label):
                gh = FakeGitHub()
                gh.add_run(100, path, tier=tier, event=event, results=passing(tier))
                gh.hidden_jobs[100] = {"summit_titlis"}
                history = collect.empty_history(REPO, self.SOURCES)
                first = self.collect(gh, history)
                self.assertEqual(first["added"], 0)
                self.assertEqual(
                    [r["key"] for r in first["deferred"]], [f"{REPO}#100.1"]
                )
                self.assertIn(
                    "not listed yet: summit_titlis", first["deferred"][0]["reason"]
                )
                self.assertEqual(history["runs"], [])
                del gh.hidden_jobs[100]
                self.assertEqual(self.collect(gh, history)["added"], 1)
                run = history["runs"][0]
                self.assertEqual((run["status"], run["matrix"]), ("pass", "full"))
                self.assertEqual(
                    sorted(r["target"] for r in run["results"]), sorted(TARGETS)
                )
                self.assertEqual(sorted(run["planned_targets"]), sorted(TARGETS))
                before = json.dumps(history)
                self.assertEqual(
                    self.collect(gh, history),
                    {"added": 0, "deferred": [], "unlisted": [], "skipped": []},
                )
                self.assertEqual(json.dumps(history), before)

    def test_a_chosen_subset_of_two_completes(self):
        gh = FakeGitHub()
        gh.add_run(
            100, TIER2, tier="tier2", results=passing("tier2", skip=("summit_titlis",))
        )
        history = collect.empty_history(REPO, self.SOURCES)
        self.assertEqual(
            self.collect(gh, history), {"added": 1, "deferred": [], "unlisted": [], "skipped": []}
        )
        run = history["runs"][0]
        self.assertEqual(
            (run["status"], run["matrix"], run["trigger"]), ("pass", "subset", "manual")
        )
        self.assertEqual(
            run["planned_targets"], ["fpga_linux_cv32a6", "profile_rva20s64"]
        )
        self.assertEqual(run["problems"], [])

    def test_never_listed_after_the_retention_is_missing_not_a_pass(self):
        later = NOW + timedelta(days=collect.RETENTION_DAYS["bundle"])
        for tier, path in (("tier1", TIER1), ("tier2", TIER2)):
            with self.subTest(tier):
                gh = FakeGitHub()
                gh.add_run(100, path, tier=tier, results=passing(tier))
                gh.hidden_jobs[100] = {"summit_titlis"}
                history = collect.empty_history(REPO, self.SOURCES)
                self.assertEqual(self.collect(gh, history, later)["added"], 1)
                run = history["runs"][0]
                self.assertEqual((run["status"], run["matrix"]), ("missing", "full"))
                self.assertTrue(
                    any("planned target(s) summit_titlis" in p for p in run["problems"])
                )
                summit = next(
                    r for r in run["results"] if r["target"] == "summit_titlis"
                )
                self.assertEqual(summit["status"], "missing")
                self.assertIsNone(summit["planned"])

    def test_cancelled_run_is_recorded_as_it_is(self):
        gh = FakeGitHub()
        results = {target: ("cancelled", summary(target)) for target in TARGETS}
        gh.add_run(100, TIER1, conclusion="cancelled", results=results)
        gh.hidden_jobs[100] = {"summit_titlis"}
        history = collect.empty_history(REPO, self.SOURCES)
        self.assertEqual(self.collect(gh, history)["added"], 1)
        self.assertEqual(history["runs"][0]["status"], "cancelled")

    def test_jobs_outside_the_plan_or_no_plan_are_not_a_pass(self):
        # A schema 4 run summary that passes must name its profiles: one
        # without them can only be a failing one.
        no_plan = run_summary("fail")
        no_plan["profiles"] = []
        for label, aggregate, problem in (
            (
                "job outside the plan",
                run_summary(targets=("fpga_linux_cv32a6", "profile_rva20s64")),
                "outside the plan: summit_titlis",
            ),
            ("no plan", no_plan, "names no planned target"),
        ):
            with self.subTest(label):
                gh = FakeGitHub()
                gh.add_run(
                    100,
                    TIER2,
                    tier="tier2",
                    results=passing("tier2"),
                    aggregate=aggregate,
                )
                history = collect.empty_history(REPO, self.SOURCES)
                self.collect(gh, history)
                run = history["runs"][0]
                self.assertEqual(run["status"], "incomplete")
                self.assertTrue(any(problem in p for p in run["problems"]), run)

    def test_refresh_and_nightly_publication_wait_for_the_whole_matrix(self):
        for label, expect in (("ordinary refresh", None), ("nightly", "100.1")):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                gh = FakeGitHub()
                gh.add_run(
                    100, TIER2, tier="tier2", event="schedule", results=passing("tier2")
                )
                # A manual run that chose two profiles, complete from the start.
                gh.add_run(
                    101,
                    TIER2,
                    tier="tier2",
                    results=passing("tier2", run_id=101, skip=("summit_titlis",)),
                    created="2026-12-04T09:00:00Z",
                )
                gh.add_run(102, TIER1, results=passing(run_id=102))
                gh.touch()
                gh.hidden_jobs[100] = {"summit_titlis"}
                published, work = Path(tmp) / "published.json", Path(tmp)
                checked, pending = self.publish(gh, published, work, expect)
                # A nightly publication waits for its run; a refresh
                # publishes the other runs and names it as pending.
                self.assertEqual(checked, expect is None)
                self.assertEqual(pending, [f"{REPO}#100.1"])
                if checked:
                    runs = json.loads(published.read_text())["runs"]
                    self.assertEqual(sorted(r["run_id"] for r in runs), [101, 102])
                del gh.hidden_jobs[100]
                self.assertEqual(self.publish(gh, published, work, expect), (True, []))
                runs = {
                    r["run_id"]: r for r in json.loads(published.read_text())["runs"]
                }
                self.assertEqual(sorted(runs), [100, 101, 102])
                self.assertEqual(
                    (runs[100]["status"], runs[100]["matrix"]), ("pass", "full")
                )
                self.assertEqual(
                    (runs[101]["status"], runs[101]["matrix"]), ("pass", "subset")
                )
                before = published.read_text()
                self.assertEqual(self.publish(gh, published, work, expect), (True, []))
                self.assertEqual(published.read_text(), before)


class RunSummaryListedLateTest(CollectionCase):
    """A successful Tier 2 run whose summary job and tier2-run-summary are
    both not listed yet waits, like a matrix job listed late: it is recorded
    once they are, never kept as incomplete. A failed run is shown failed."""

    def late(self, run_id=100, **run):
        gh = FakeGitHub()
        run.setdefault("results", passing("tier2", run_id=run_id))
        gh.add_run(run_id, TIER2, tier="tier2", event="schedule", **run)
        gh.hidden_jobs[run_id] = {"Tier 2 evidence"}
        gh.hidden_artifacts[run_id] = {"tier2-run-summary"}
        return gh

    def show(self, gh, run_id=100):
        del gh.hidden_jobs[run_id], gh.hidden_artifacts[run_id]

    def test_waits_then_is_recorded_once(self):
        gh = self.late()
        history = collect.empty_history(REPO, self.SOURCES)
        first = self.collect(gh, history)
        self.assertEqual(first["added"], 0)
        self.assertEqual([r["key"] for r in first["deferred"]], [f"{REPO}#100.1"])
        self.assertIn(
            "the run summary job and tier2-run-summary are not listed yet",
            first["deferred"][0]["reason"],
        )
        self.assertEqual(history["runs"], [])
        self.show(gh)
        self.assertEqual(self.collect(gh, history)["added"], 1)
        run = history["runs"][0]
        self.assertEqual(
            (run["status"], run["matrix"], run["trigger"]), ("pass", "full", "nightly")
        )
        self.assertEqual((run["aggregate"] or {}).get("verdict"), "pass")
        self.assertEqual(run["problems"], [])
        before = json.dumps(history)
        self.assertEqual(
            self.collect(gh, history), {"added": 0, "deferred": [], "unlisted": [], "skipped": []}
        )
        self.assertEqual(json.dumps(history), before)

    def test_refresh_and_nightly_publication_wait_for_the_summary(self):
        for label, expect in (("ordinary refresh", None), ("nightly", "100.1")):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                gh = self.late()
                gh.add_run(102, TIER1, results=passing(run_id=102))
                gh.touch()
                published, work = Path(tmp) / "published.json", Path(tmp)
                checked, pending = self.publish(gh, published, work, expect)
                self.assertEqual(checked, expect is None)
                self.assertEqual(pending, [f"{REPO}#100.1"])
                if checked:
                    runs = json.loads(published.read_text())["runs"]
                    self.assertEqual([r["run_id"] for r in runs], [102])
                self.show(gh)
                self.assertEqual(self.publish(gh, published, work, expect), (True, []))
                runs = {
                    r["run_id"]: r for r in json.loads(published.read_text())["runs"]
                }
                self.assertEqual(sorted(runs), [100, 102])
                self.assertEqual(runs[100]["status"], "pass")
                before = published.read_text()
                self.assertEqual(self.publish(gh, published, work, expect), (True, []))
                self.assertEqual(published.read_text(), before)

    def test_a_failed_run_is_failed_at_once(self):
        results = passing("tier2")
        results["summit_titlis"] = (
            "failure",
            summary("summit_titlis", "tier2", verdict="fail"),
        )
        gh = self.late(conclusion="failure", results=results)
        history = collect.empty_history(REPO, self.SOURCES)
        found = self.collect(gh, history)
        self.assertEqual((found["added"], found["deferred"]), (1, []))
        self.assertEqual(history["runs"][0]["status"], "fail")

    def test_after_the_retention_it_is_never_a_pass(self):
        later = NOW + timedelta(days=collect.RETENTION_DAYS["bundle"])
        gh = self.late()
        history = collect.empty_history(REPO, self.SOURCES)
        self.assertEqual(self.collect(gh, history, later)["added"], 1)
        run = history["runs"][0]
        self.assertNotEqual(run["status"], "pass")
        self.assertTrue(any("tier2-run-summary" in p for p in run["problems"]), run)

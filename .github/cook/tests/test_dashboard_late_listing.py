# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The dashboard on two more cases its collector got wrong, played through
the collector and its command line:

- a scheduled run that failed and was run again, collected while GitHub
  lists the artifacts of attempt 1 but not yet the run summary, or one
  target bundle, of attempt 2: attempt 1 is recorded once, attempt 2 is left
  for later, then recorded once from its own evidence. Evidence of another
  run or event, unreadable, without an event, doubled, or of an attempt the
  run does not have, is never taken for a late artifact;
- a run listing whose first page is read and whose second page answers
  HTTP 404: the collection fails, and the stored history and pending runs
  stay as they were; once the page is served, every run is collected once.

The runs are synthetic, built like D3 (test_dashboard_samples.py). None of
them happened on GitHub.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
import copy
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import unittest
import urllib.error
import zipfile
from unittest import mock

import test_dashboard as fx
import test_dashboard_samples as s
import test_dashboard_windows as w
from test_dashboard import FakeGitHub, collect, dashboard

import render  # pylint: disable=wrong-import-order,wrong-import-position

REPO, SOURCE, B1 = w.REPO, w.SOURCE, w.B1
# Index of an artifact of an attempt (w.artifact_id): the run summary, and
# the bundle of summit_titlis, the target attempt 1 fails.
SUMMARY, TARGET = 9, 1
RUN_SUMMARY = "tier2-run-summary.json"


class LateRerunEvidenceTest(w.Case):
    """Attempt 1 failed and attempt 2 passed, each uploading all its
    evidence; GitHub lists some of the artifacts of one attempt late, under
    the names the other attempt's artifacts are listed under."""

    RUN = 9300000500

    def scene(self, late, attempt=2):
        """The run, with the artifacts of `attempt` at the indexes `late` not
        listed yet. Returns the fake and the full list of artifacts."""
        gh = FakeGitHub()
        s.nightly(gh, self.RUN, failing=True)
        w.rerun(gh, self.RUN)
        full = gh.artifacts[self.RUN]
        hidden = {w.artifact_id(self.RUN, attempt, index) for index in late}
        gh.artifacts[self.RUN] = [a for a in full if a["id"] not in hidden]
        self.assertEqual(len(full) - len(gh.artifacts[self.RUN]), len(late))
        return gh, full

    def statuses(self, history):
        return sorted(
            (r["attempt"], r["status"]) for r in history["runs"]
            if r["run_id"] == self.RUN
        )

    def night(self, history, pending=()):
        "The view of `history`: one night for this run, beside B1's."
        view = render.view(
            history, s.unavailable_reference(), generated_at=s.STATIC_NOW,
            pending=list(pending),
        )
        nightly = next(x for x in view["trends"][1]["series"] if x["key"] == "nightly")
        self.assertEqual(nightly["count"], 2)
        return view

    def check_arrival(self, late):
        gh, full = self.scene(late)
        history = s.history_of(B1)
        before = copy.deepcopy(history)
        # T1: attempt 1 recorded, failing; attempt 2 left for later.
        found = self.collect(gh, history)
        self.assertEqual(found["added"], 1)
        self.assertEqual(
            [d["key"] for d in found["deferred"]], [f"{REPO}#{self.RUN}.2"]
        )
        self.assertIn("uploaded but is not listed yet", found["deferred"][0]["reason"])
        self.assertEqual(self.statuses(history), [(1, "fail")])
        collect.check_history(before, history, REPO)
        view = self.night(history, found["deferred"])
        self.assertEqual(w.selected(view), ((self.RUN, 1, "fail"),) * 2)
        first = copy.deepcopy(w.record(history, self.RUN, 1))
        # T2: the late artifact is listed; attempt 2 alone is added.
        gh.artifacts[self.RUN] = full
        before = copy.deepcopy(history)
        found = self.collect(gh, history)
        self.assertEqual((found["added"], found["deferred"]), (1, []))
        self.assertEqual(self.statuses(history), [(1, "fail"), (2, "pass")])
        self.assertEqual(w.record(history, self.RUN, 1), first)
        second = w.record(history, self.RUN, 2)
        self.assertEqual(
            {r["artifact"]["id"] for r in second["results"]},
            {w.artifact_id(self.RUN, 2, index) for index in range(3)},
        )
        self.assertTrue(second["aggregate"]["url"].endswith(
            f"/artifacts/{w.artifact_id(self.RUN, 2, SUMMARY)}"
        ))
        collect.check_history(before, history, REPO, f"{self.RUN}.2", "success")
        view = self.night(history)
        self.assertEqual(w.selected(view), ((self.RUN, 1, "fail"),) * 2)
        self.assertEqual(
            [(r["run"]["attempt"], r["run"]["status"]) for r in view["tier2"]["reruns"]],
            [(2, "pass")],
        )
        # The records a collection of every artifact at once makes.
        control = s.history_of(B1)
        self.collect(gh, control)
        self.assertEqual(history["runs"], control["runs"])
        # T3: nothing more.
        frozen = json.dumps(history, sort_keys=True)
        found = self.collect(gh, history)
        self.assertEqual((found["added"], found["deferred"]), (0, []))
        self.assertEqual(json.dumps(history, sort_keys=True), frozen)

    def test_a_late_run_summary_of_the_rerun(self):
        self.check_arrival((SUMMARY,))

    def test_a_late_target_bundle_of_the_rerun(self):
        self.check_arrival((TARGET,))

    def test_a_late_first_attempt_beside_the_listed_rerun(self):
        for late in ((SUMMARY,), (TARGET,)):
            with self.subTest(late=late):
                gh, full = self.scene(late, attempt=1)
                history = s.history_of(B1)
                found = self.collect(gh, history)
                self.assertEqual(
                    [d["key"] for d in found["deferred"]], [f"{REPO}#{self.RUN}.1"]
                )
                self.assertEqual(self.statuses(history), [(2, "pass")])
                self.assertEqual(found["deferred"][0]["conclusion"], "failure")
                # Meanwhile the night is attempt 1, not counted yet and red as
                # GitHub concluded it, never the rerun's pass.
                view = self.night(history, found["deferred"])
                self.assertEqual(w.selected(view), ((self.RUN, 1, "fail"),) * 2)
                self.assertTrue(view["tier2"]["card"]["run"]["pending"])
                gh.artifacts[self.RUN] = full
                found = self.collect(gh, history)
                self.assertEqual((found["added"], found["deferred"]), (1, []))
                self.assertEqual(self.statuses(history), [(1, "fail"), (2, "pass")])
                self.assertEqual(
                    [r["passed"] for r in w.record(history, self.RUN, 1)["results"]],
                    [12, 10, 11],
                )

    def test_evidence_that_never_comes_ends_as_it_did(self):
        "The retention rules of an artifact that is not listed, unchanged."
        for late, kept, gone in (((SUMMARY,), 89, 91), ((TARGET,), 13, 15)):
            with self.subTest(late=late):
                gh, _ = self.scene(late)
                history = s.history_of(B1)
                for days in (0, kept):
                    found = self.collect(gh, history, s.T1 + fx.timedelta(days=days))
                    self.assertEqual(
                        [d["key"] for d in found["deferred"]],
                        [f"{REPO}#{self.RUN}.2"], days,
                    )
                found = self.collect(gh, history, s.T1 + fx.timedelta(days=gone))
                self.assertEqual((found["added"], found["deferred"]), (1, []))
                second = w.record(history, self.RUN, 2)
                self.assertNotEqual(second["status"], "pass")
                reasons = second["problems"] + [
                    reason for r in second["results"] for reason in r["reasons"]
                ]
                self.assertTrue(any("retention" in r for r in reasons), reasons)
                if late == (TARGET,):
                    self.assertEqual(second["results"][1]["status"], "expired")
                else:
                    self.assertIsNone(second["aggregate"])
                frozen = json.dumps(history, sort_keys=True)
                found = self.collect(gh, history, s.T1 + fx.timedelta(days=gone + 1))
                self.assertEqual(found["added"], 0)
                self.assertEqual(json.dumps(history, sort_keys=True), frozen)

    def edit(self, gh, index, change):
        "Apply `change` to the evidence of attempt 1 at `index`."
        aid = w.artifact_id(self.RUN, 1, index)
        if index == SUMMARY:
            with zipfile.ZipFile(io.BytesIO(gh.blobs[aid])) as archive:
                data = json.loads(archive.read(RUN_SUMMARY))
            change(data["run"])
            gh.blobs[aid] = fx.archive(data, RUN_SUMMARY)
        else:
            gh.blobs[aid] = copy.deepcopy(gh.blobs[aid])
            change(gh.blobs[aid]["source"])

    def double(self, gh, index):
        "A second artifact of attempt 1 at `index`, with the same evidence."
        aid = w.artifact_id(self.RUN, 1, index)
        twin = dict(
            next(a for a in gh.artifacts[self.RUN] if a["id"] == aid),
            id=w.artifact_id(self.RUN, 1, 7),
        )
        gh.blobs[twin["id"]] = gh.blobs[aid]
        gh.artifacts[self.RUN].append(twin)

    def test_other_evidence_is_never_taken_for_a_late_artifact(self):
        """Only valid evidence of attempt 1, with the run and event of the
        run, stands for attempt 2's late artifact of its name."""
        changes = {
            "another run": lambda gh, i: self.edit(
                gh, i, lambda run: run.update(run_id=self.RUN + 1)
            ),
            "another event": lambda gh, i: self.edit(
                gh, i, lambda run: run.update(event="workflow_dispatch")
            ),
            "no event": lambda gh, i: self.edit(gh, i, lambda run: run.pop("event")),
            "an attempt the run does not have": lambda gh, i: self.edit(
                gh, i, lambda run: run.update(run_attempt=3)
            ),
            "a string attempt": lambda gh, i: self.edit(
                gh, i, lambda run: run.update(run_attempt="1")
            ),
            "unreadable": lambda gh, i: gh.blobs.__setitem__(
                w.artifact_id(self.RUN, 1, i), b"not a zip"
            ),
            "two of attempt 1": self.double,
        }
        for late in (SUMMARY, TARGET):
            for what, change in changes.items():
                with self.subTest(late=late, change=what):
                    gh, _ = self.scene((late,))
                    change(gh, late)
                    history = s.history_of(B1)
                    found = self.collect(gh, history)
                    self.assertEqual((found["added"], found["deferred"]), (2, []))
                    second = w.record(history, self.RUN, 2)
                    self.assertNotEqual(second["status"], "pass")
                    if late == SUMMARY:
                        self.assertIsNone(second["aggregate"])
                    else:
                        self.assertEqual(second["results"][1]["status"], "invalid")

    def test_an_attempt_that_uploaded_nothing_is_not_waited_for(self):
        for late in (SUMMARY, TARGET):
            with self.subTest(late=late):
                gh, _ = self.scene((late,))
                job = gh.jobs[(self.RUN, 2)][-1 if late == SUMMARY else late]
                job["steps"][0]["conclusion"] = "failure"
                history = s.history_of(B1)
                found = self.collect(gh, history)
                self.assertEqual((found["added"], found["deferred"]), (2, []))
                second = w.record(history, self.RUN, 2)
                self.assertNotEqual(second["status"], "pass")
                reasons = second["problems"] + second["results"][1]["reasons"]
                self.assertTrue(any("upload step failure" in r for r in reasons), reasons)


class MissingPages(w.PagedGitHub):
    "The paged listing, with HTTP errors for the pages in `missing_pages`."

    def __init__(self):
        super().__init__()
        self.missing_pages = {}  # page -> HTTP status

    def get(self, path, **params):
        code = self.missing_pages.get(params.get("page", 1))
        if code and "/actions/workflows/" in path:
            raise urllib.error.HTTPError(path, code, "refused", {}, None)
        return super().get(path, **params)

    def fresh(self):
        other = MissingPages()
        other.__dict__.update(
            {k: v for k, v in self.__dict__.items() if k != "listings"}
        )
        other.listings = 0
        return other


class LaterPageTest(w.Case):
    """A run listing read on its first page and refused on a later one:
    the runs of the source are not known, never taken for none."""

    RUN = 9300000600
    FILES = ("history.json", "pending.json")

    def runs(self, gh, count, first=0):
        for index in range(first, first + count):
            s.nightly(gh, self.RUN + index)

    def cli(self, gh, out):
        "(exit status, stdout, stderr, clients) of the collect command."
        args = ["collect", "--repository", REPO, "--source", SOURCE]
        args += ["--history", str(out / "history.json")]
        args += ["--pending", str(out / "pending.json")]
        clients = []

        def client(_token):
            clients.append(gh.fresh())
            return clients[-1]

        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            with mock.patch.object(collect, "GitHub", client):
                status = dashboard.main(args)
        return status, stdout.getvalue(), stderr.getvalue(), clients

    def files(self, out):
        return {name: (out / name).read_bytes() for name in self.FILES}

    @staticmethod
    def recent(gh):
        """Runs created and ended within the last hours, for the command
        line, which judges the tracking window against the clock."""
        gh.touch()
        created = datetime.now(timezone.utc) - timedelta(hours=2)
        for run in gh.runs[s.LAUNCHER]:
            run["created_at"] = created.isoformat(timespec="seconds")

    def test_a_second_page_answering_404_fails_and_changes_nothing(self):
        out = Path(self.tmp.name)
        (out / "history.json").write_text(json.dumps(s.history_of(B1)), "utf-8")
        gh = MissingPages()
        # A first collection leaves a run for later: its summary is late.
        self.runs(gh, 1)
        gh.hidden_artifacts[self.RUN] = {"tier2-run-summary"}
        self.recent(gh)
        status, *_ = self.cli(gh, out)
        self.assertEqual(status, 0)
        pending = json.loads((out / "pending.json").read_text())["runs"]
        self.assertEqual([p["run_id"] for p in pending], [self.RUN])
        # 30 newer runs: 31 in the window, the one left for later on page 2,
        # which answers HTTP 404 after page 1 was read.
        self.runs(gh, 30, first=1)
        gh.hidden_artifacts[self.RUN] = set()
        self.recent(gh)
        stored = self.files(out)
        gh.missing_pages = {2: 404}
        status, stdout, stderr, clients = self.cli(gh, out)
        self.assertNotEqual(status, 0)
        self.assertEqual(clients[-1].listings, 1)  # page 1 was read
        self.assertIn("could not be listed", stdout)
        self.assertIn("page 2 of the run listing not read: HTTP 404", stderr)
        self.assertNotIn("no workflow", stderr)
        self.assertEqual(self.files(out), stored)
        # Page 2 served again: all 31 runs, each once, nothing pending.
        gh.missing_pages = {}
        status, stdout, _, clients = self.cli(gh, out)
        self.assertEqual((status, clients[-1].listings), (0, 2))
        self.assertIn("31 new run(s), 32 in the history", stdout)
        history = json.loads((out / "history.json").read_text())
        keys = [r["key"] for r in history["runs"] if r["key"] != B1["key"]]
        self.assertEqual(
            sorted(keys), sorted(f"{REPO}#{self.RUN + i}.1" for i in range(31))
        )
        self.assertEqual(json.loads((out / "pending.json").read_text())["runs"], [])
        # Once more: nothing added, nothing rewritten.
        stored = self.files(out)
        status, stdout, *_ = self.cli(gh, out)
        self.assertEqual((status, self.files(out)), (0, stored))
        self.assertIn("0 new run(s), 32 in the history", stdout)

    def test_a_first_page_answering_404_is_still_no_workflow(self):
        gh = MissingPages()
        self.runs(gh, 31)
        gh.missing_pages = {1: 404}
        history = s.history_of(B1)
        before = copy.deepcopy(history)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            found = self.collect(gh, history)
        self.assertEqual((found["added"], found["unlisted"]), (0, []))
        self.assertIn("warning: no workflow", stderr.getvalue())
        self.assertEqual(history, before)

    def test_other_errors_of_a_later_page_stop_the_source(self):
        for code in (502, 500, 410):
            with self.subTest(code=code):
                gh = MissingPages()
                self.runs(gh, 31)
                gh.missing_pages = {2: code}
                history = s.history_of(B1)
                before = copy.deepcopy(history)
                with contextlib.redirect_stderr(io.StringIO()):
                    found = self.collect(gh, history)
                self.assertEqual(
                    (found["unlisted"], found["added"]), ([SOURCE], 0)
                )
                self.assertEqual(history, before)
        for code in (401, 403):
            with self.subTest(code=code):
                gh = MissingPages()
                self.runs(gh, 31)
                gh.missing_pages = {2: code}
                with self.assertRaises(collect.AccessError):
                    self.collect(gh, s.history_of(B1))


if __name__ == "__main__":
    unittest.main()

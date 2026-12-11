# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The dashboard on four cases its first version got wrong, played through
the collector, check-history and the rendered pages:

- a run summary of another run, attempt or event, beside target evidence
  that is right: it never makes the run pass;
- the first attempt of a scheduled run that failed and was run again before
  it was collected: GitHub lists the run at attempt 2 only, and attempt 1 is
  still found, read from its own evidence, and stays the night's result;
- a nightly whose plan failed: the card, the coverage matrix and their links
  show that run, with no count, never the passing nightly before it;
- a run left for later that newer runs push off the first page of the run
  listing: a fresh collection still finds it, records it once when its
  evidence comes, or as expired when it never does.

The runs are synthetic, built like D3 (tests/data/dashboard-samples.json and
test_dashboard_samples.py), with summaries in the format of
regression_summary.py. None of them happened on GitHub.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
import copy
import io
import json
from pathlib import Path
import unittest
from unittest import mock

import test_dashboard as fx
import test_dashboard_samples as s
from test_dashboard import FakeGitHub, collect, dashboard

import render  # pylint: disable=wrong-import-order,wrong-import-position

REPO, LAUNCHER, SOURCE = s.REPO, s.LAUNCHER, f"tier2:{s.LAUNCHER}@master"
B1 = s.SAMPLES["B1"]  # a real nightly that passed 34/34


def artifact_id(run_id, attempt, index):
    "Id FakeGitHub gives the `index`th artifact of an attempt (9: run summary)."
    return run_id * 10 + (attempt - 1) * 10**12 + index


def rerun(gh, run_id, *, failing=False):
    """Attempt 2 of a scheduled run added at attempt 1: GitHub then lists the
    run at attempt 2 only, and keeps the artifacts of both attempts under the
    same names."""
    first = gh.artifacts[run_id]
    gh.runs[LAUNCHER] = [r for r in gh.runs[LAUNCHER] if r["id"] != run_id]
    s.nightly(gh, run_id, attempt=2, failing=failing)
    gh.artifacts[run_id] = first + gh.artifacts[run_id]


def plan_failed(gh, run_id, created=s.CREATED):
    "A scheduled run whose plan job failed: no matrix job, no run summary."
    gh.add_run(
        run_id, LAUNCHER, tier="tier2", event="schedule", conclusion="failure",
        branch="master", results={}, created=created, aggregate=None,
    )
    s.ours(gh, run_id)
    gh.jobs[(run_id, 1)] = [
        {
            "name": "Plan Tier 2",
            "conclusion": "failure",
            "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/7",
        }
    ]


def record(history, run_id, attempt=1):
    found = [
        r for r in history["runs"] if r["run_id"] == run_id and r["attempt"] == attempt
    ]
    assert len(found) <= 1, found
    return found[0] if found else None


def selected(view):
    "(run, attempt, status) the Tier 2 card and the Tier 2 matrix show."

    def label(run):
        return (run["run_id"], run["attempt"], run["status"]) if run else None

    # The nightly card, or with no nightly the latest manual run it names.
    card = view["tier2"]["card"] or view["tier2"]["manual"]
    return label(card["run"] if card else None), label(view["matrices"][1]["run"])


class Case(s.SampleCase):
    def collect(self, gh, history, now=s.T1):
        return collect.collect(gh, REPO, [SOURCE], history, now=now)

    def panel(self, page):
        "The Tier 2 panel of the coverage matrix."
        return self.between(page, 'class="panel panel-tier2', "</section>")

    def card(self, page):
        return self.between(page, 'id="tier2"', 'id="thales"')


class RunSummaryOfThisAttemptTest(Case):
    """(1) The run summary must name the run, attempt and event being
    collected; the target evidence alone never makes a Tier 2 run pass."""

    RUN = 9300000100

    def summary(self, change=None, attempt=1):
        aggregate = s.run_summary(self.RUN, attempt, dict.fromkeys(s.D3, "pass"))
        if change:
            change(aggregate)
        return fx.archive(aggregate, "tier2-run-summary.json")

    def gh(self, change=None):
        "The nightly with every target bundle right, and the run summary changed."
        gh = FakeGitHub()
        s.nightly(gh, self.RUN)
        gh.blobs[artifact_id(self.RUN, 1, 9)] = self.summary(change)
        return gh

    def published(self, history):
        "check-history of the publication the nightly triggers."
        return collect.check_history(
            s.history_of(), history, REPO, f"{self.RUN}.1", "success"
        )

    def test_the_summary_of_this_attempt_passes(self):
        history = s.history_of()
        self.collect(self.gh(), history)
        self.assertEqual(self.published(history)["status"], "pass")

    def test_a_summary_of_another_run_attempt_or_event_never_passes(self):
        for field, value in (
            ("run_id", 9999),
            ("run_attempt", 2),
            ("event", "workflow_dispatch"),
        ):
            with self.subTest(field=field):
                history = s.history_of()
                self.collect(
                    self.gh(lambda a, f=field, v=value: a["run"].__setitem__(f, v)),
                    history,
                )
                run = record(history, self.RUN)
                self.assertNotEqual(run["status"], "pass")
                self.assertIsNone(run["aggregate"])
                self.assertTrue(
                    any(
                        "tier2-run-summary is of another run attempt" in p
                        and field in p
                        for p in run["problems"]
                    ),
                    run["problems"],
                )
                # The publication check holds it as it is: never as passing.
                self.assertEqual(self.published(history)["status"], "incomplete")
                card = self.card(self.site(history, name=field)[0])
                self.assertNotIn('<span class="badge pass">', card)

    def test_a_summary_that_names_no_run_never_passes(self):
        def no_run(aggregate):
            aggregate["run"] = None

        def no_event(aggregate):
            del aggregate["run"]["event"]

        def failed_without_run(aggregate):
            aggregate.update(verdict="fail", dut_sha=None, reasons=["x"], run=None)

        for change in (no_run, no_event, failed_without_run):
            with self.subTest(change.__name__):
                history = s.history_of()
                self.collect(self.gh(change), history)
                run = record(history, self.RUN)
                self.assertNotEqual(run["status"], "pass", run["problems"])
                self.assertIsNone(run["aggregate"])

    def test_only_a_summary_of_another_attempt_is_listed(self):
        gh = self.gh()
        gh.blobs[artifact_id(self.RUN, 1, 9)] = self.summary(attempt=2)
        history = s.history_of()
        self.collect(gh, history)
        self.assertEqual(record(history, self.RUN)["status"], "incomplete")

    def twins(self, gh, attempt):
        """Artifacts of another `attempt` of the run under the same names, with
        evidence of that attempt: as GitHub lists them after a rerun."""
        out = []
        for artifact in gh.artifacts[self.RUN]:
            twin = dict(artifact, id=artifact["id"] + 10**12)
            if artifact["name"] == "tier2-run-summary":
                gh.blobs[twin["id"]] = self.summary(attempt=attempt)
            else:
                target = artifact["name"].removeprefix("tier2-regression-")
                gh.blobs[twin["id"]] = s.profile_summary(target, self.RUN, attempt)
            out.append(twin)
        return out

    def test_the_choice_does_not_depend_on_the_listing_order(self):
        chosen = []
        for order in ("ours first", "theirs first"):
            with self.subTest(order):
                gh = self.gh()
                ours, theirs = gh.artifacts[self.RUN], self.twins(gh, 2)
                gh.artifacts[self.RUN] = (
                    ours + theirs if order == "ours first" else theirs + ours
                )
                history = s.history_of()
                self.collect(gh, history)
                run = record(history, self.RUN)
                self.assertEqual(run["status"], "pass", run["problems"])
                chosen.append(
                    sorted(r["artifact"]["id"] for r in run["results"])
                    + [run["aggregate"]["url"]]
                )
        self.assertEqual(chosen[0], chosen[1])
        self.assertEqual(
            chosen[0][:3], [artifact_id(self.RUN, 1, i) for i in range(3)]
        )

    def test_two_summaries_of_this_attempt_are_not_chosen_between(self):
        gh = self.gh()
        twin = dict(gh.artifacts[self.RUN][-1], id=artifact_id(self.RUN, 1, 8))
        gh.blobs[twin["id"]] = self.summary()
        gh.artifacts[self.RUN].append(twin)
        history = s.history_of()
        self.collect(gh, history)
        run = record(history, self.RUN)
        self.assertEqual(run["status"], "incomplete")
        self.assertIn(
            "2 artifacts tier2-run-summary name this run attempt: none is used",
            run["problems"],
        )

    def test_a_known_failure_stays_a_failure(self):
        # Tests that failed, with evidence of this attempt: FAIL.
        gh = FakeGitHub()
        s.nightly(gh, self.RUN, failing=True)
        history = s.history_of()
        self.collect(gh, history)
        self.assertEqual(record(history, self.RUN)["status"], "fail")
        # GitHub's red run with a summary of another attempt: still FAIL.
        gh = self.gh(lambda a: a["run"].__setitem__("run_attempt", 2))
        gh.runs[LAUNCHER][-1]["conclusion"] = "failure"
        history = s.history_of()
        self.collect(gh, history)
        self.assertEqual(record(history, self.RUN)["status"], "fail")


class FirstAttemptTest(Case):
    """(2) Attempt 1 failed and was run again before it was collected: the
    listing names attempt 2 only. Attempt 1 is found, from its own evidence,
    and stays the result of its night; attempt 2 is a rerun."""

    RUN = 9300000200

    def scenario(self):
        gh = FakeGitHub()
        s.nightly(gh, self.RUN, failing=True)
        rerun(gh, self.RUN)
        self.assertEqual(
            [r["run_attempt"] for r in gh.runs[LAUNCHER] if r["id"] == self.RUN], [2]
        )
        return gh

    def check_night(self, history, windows):
        view = render.view(history, s.unavailable_reference(), generated_at=s.STATIC_NOW)
        self.assertEqual(selected(view), ((self.RUN, 1, "fail"),) * 2)
        self.assertEqual(
            [(r["run"]["attempt"], r["run"]["status"]) for r in view["tier2"]["reruns"]],
            [(2, "pass")],
        )
        nightly = next(x for x in view["trends"][1]["series"] if x["key"] == "nightly")
        self.assertEqual(nightly["count"], windows)
        self.assertEqual(
            [(p["record"]["run_id"], p["record"]["attempt"]) for p in nightly["points"]][0],
            (self.RUN, 1),
        )
        page, _ = self.site(history, name=f"w{windows}")
        card = self.card(page)
        self.assertIn('<span class="badge fail">fail</span>', card)
        self.assertIn(f'href="runs/{self.RUN}-1.html">#{self.RUN}</a>', card)
        self.assertIn("Rerun of this nightly, attempt 2:", card)
        self.assertIn("stays that of attempt 1", card)
        self.assertIn(f"run {self.RUN}, attempt 1", self.panel(page))

    def test_the_first_attempt_is_found_with_or_without_an_earlier_night(self):
        for earlier, windows in (((), 1), ((B1,), 2)):
            with self.subTest(earlier=len(earlier)):
                gh, history = self.scenario(), s.history_of(*earlier)
                before = copy.deepcopy(history)
                found = self.collect(gh, history)
                self.assertEqual((found["added"], found["deferred"]), (2, []))
                first, second = record(history, self.RUN, 1), record(history, self.RUN, 2)
                self.assertEqual((first["status"], first["conclusion"]), ("fail", "failure"))
                self.assertEqual((second["status"], second["conclusion"]), ("pass", "success"))
                # Each attempt from its own evidence: 10/11 then 11/11.
                self.assertEqual(
                    [r["passed"] for r in first["results"]], [12, 10, 11]
                )
                self.assertEqual(
                    [r["passed"] for r in second["results"]], [12, 11, 11]
                )
                self.assertEqual(
                    {r["artifact"]["id"] for r in first["results"]},
                    {artifact_id(self.RUN, 1, i) for i in range(3)},
                )
                collect.check_history(before, history, REPO, f"{self.RUN}.2", "success")
                self.check_night(history, windows)
                # Collected again: nothing changes, no second night.
                again = json.dumps(history, sort_keys=True)
                found = self.collect(gh, history)
                self.assertEqual(found["added"], 0)
                self.assertEqual(json.dumps(history, sort_keys=True), again)

    def test_a_missing_first_attempt_is_found_after_the_rerun_was_recorded(self):
        gh = self.scenario()
        gh.unserved_attempts.add((self.RUN, 1))
        history = s.history_of(B1)
        found = self.collect(gh, history)
        self.assertEqual(found["added"], 1)
        self.assertEqual([d["key"] for d in found["deferred"]], [f"{REPO}#{self.RUN}.1"])
        self.assertIsNone(found["deferred"][0]["conclusion"])
        # Meanwhile the night is pending, not the rerun's pass nor B1's.
        view = render.view(
            history, s.unavailable_reference(), generated_at=s.STATIC_NOW,
            pending=found["deferred"],
        )
        self.assertEqual(selected(view), ((self.RUN, 1, "pending"),) * 2)
        before = copy.deepcopy(history)
        gh.unserved_attempts.clear()
        found = self.collect(gh, history)
        self.assertEqual((found["added"], found["deferred"]), (1, []))
        collect.check_history(before, history, REPO)
        self.assertEqual(record(history, self.RUN, 1)["status"], "fail")
        self.check_night(history, 2)

    def test_an_unreadable_first_attempt_is_pending_then_recorded_once(self):
        gh = self.scenario()
        # Attempt 1's run summary is listed but not served yet (HTTP 404).
        gh.refuse[artifact_id(self.RUN, 1, 9)] = 404
        history = s.history_of(B1)
        found = self.collect(gh, history)
        self.assertEqual(found["added"], 0)
        keys = sorted(d["key"] for d in found["deferred"])
        self.assertEqual(keys, [f"{REPO}#{self.RUN}.1", f"{REPO}#{self.RUN}.2"])
        first = next(d for d in found["deferred"] if d["attempt"] == 1)
        self.assertEqual(first["conclusion"], "failure")
        page, _ = self.site(history, found["deferred"], name="pending")
        card = self.card(page)
        # GitHub's failure is shown, the counts are not known yet.
        self.assertIn('<span class="badge fail">fail</span>', card)
        self.assertIn("GitHub concluded failure · evidence pending", card)
        self.assertIn("not counted yet: its evidence is not readable yet", card)
        self.assertIn("Latest recorded nightly, for reference only:", card)
        self.assertNotIn(f"runs/{self.RUN}-1.html", page)
        self.assertNotIn("34/34 passed", card)
        panel = self.panel(page)
        self.assertIn(f"run {self.RUN}, attempt 1", panel)
        self.assertIn(f'href="https://github.com/{REPO}/actions/runs/{self.RUN}"', panel)
        self.assertNotIn('<table class="overview">', panel)
        self.assertEqual(
            panel.count('<span class="gstate incomplete">evidence pending</span>'), 3
        )
        self.assertNotIn("no plan", panel)
        view = render.view(
            history, s.unavailable_reference(), generated_at=s.STATIC_NOW,
            pending=found["deferred"],
        )
        nightly = next(x for x in view["trends"][1]["series"] if x["key"] == "nightly")
        point = nightly["points"][0]
        self.assertEqual(
            (point["record"]["run_id"], point["rate"], point["planned"]), (self.RUN, None, None)
        )
        # Served: both attempts recorded once; a third collection changes nothing.
        del gh.refuse[artifact_id(self.RUN, 1, 9)]
        before = copy.deepcopy(history)
        found = self.collect(gh, history)
        self.assertEqual((found["added"], found["deferred"]), (2, []))
        collect.check_history(before, history, REPO, f"{self.RUN}.2", "success")
        self.check_night(history, 2)
        again = json.dumps(history, sort_keys=True)
        self.assertEqual(self.collect(gh, history)["added"], 0)
        self.assertEqual(json.dumps(history, sort_keys=True), again)


class PlanFailureTest(Case):
    """(3) The card, the matrix and their links show one run: a nightly whose
    plan failed is shown failed, with no count, never as the nightly before."""

    RUN = 9300000300

    def test_a_plan_failure_after_a_green_nightly(self):
        gh = FakeGitHub()
        plan_failed(gh, self.RUN)
        history = s.history_of(B1)
        before = copy.deepcopy(history)
        self.collect(gh, history)
        run = record(history, self.RUN)
        self.assertEqual(
            (run["status"], run["matrix"], run["planned_targets"], run["results"]),
            ("fail", "unknown", None, []),
        )
        collect.check_history(before, history, REPO, f"{self.RUN}.1", "failure")
        view = render.view(history, s.unavailable_reference(), generated_at=s.STATIC_NOW)
        self.assertEqual(selected(view), ((self.RUN, 1, "fail"),) * 2)
        page, out = self.site(history)
        card, panel = self.card(page), self.panel(page)
        link = f'href="runs/{self.RUN}-1.html"'
        self.assertIn('<span class="badge fail">fail</span>', card)
        self.assertIn(f"{link}>#{self.RUN}</a>", card)
        self.assertIn(f'<a class="btn" {link}>Run details</a>', card)
        self.assertIn("no verifiable denominator", card)
        self.assertIn(f"{link}>run {self.RUN}, attempt 1</a>", panel)
        self.assertIn("no artifact tier2-run-summary", panel)
        # No group is "not selected" either: without a plan, that is not known.
        self.assertEqual(panel.count('<span class="gstate incomplete">no plan</span>'), 3)
        self.assertNotIn("not selected", panel)
        self.assertNotIn('<table class="overview">', panel)
        self.assertNotIn('<table class="matrix">', panel)
        # B1 is named once, as a reference, and its count never stands here.
        self.assertEqual(panel.count("runs/47838686093-1.html"), 1)
        self.assertIn("for reference only, not this run's result", panel)
        for text in ("34/34", "0/34", "0/0"):
            self.assertNotIn(text, card)
            self.assertNotIn(text, panel)
        run_page = s.flat((out / "runs" / f"{self.RUN}-1.html").read_text())
        self.assertIn("no verifiable denominator", run_page)
        trend = self.between(page, 'name="trend-tier2"', "</section>")
        self.assertIn("Nightly (2)", trend)
        self.assertIn("none (no plan could be read)", trend)
        self.assertNotIn("0/34", trend)

    def test_the_card_and_the_matrix_show_one_run(self):  # pylint: disable=too-many-locals
        gh = FakeGitHub()
        s.nightly(gh, self.RUN + 1)
        green = s.history_of()
        self.collect(gh, green)
        gh = FakeGitHub()
        gh.add_run(
            self.RUN + 2, LAUNCHER, tier="tier2", event="schedule",
            conclusion="failure", branch="master", created=s.CREATED,
            results={
                t: ("failure", None) if t == "summit_titlis"
                else ("success", s.profile_summary(t, self.RUN + 2, 1))
                for t in s.D3
            },
            aggregate=s.run_summary(
                self.RUN + 2, 1, {"fpga_linux_cv32a6": "pass", "summit_titlis": "missing",
                                  "profile_rva20s64": "pass"}
            ),
        )
        s.ours(gh, self.RUN + 2)
        partial = s.history_of(B1)
        self.collect(gh, partial)
        cases = {
            "all green": (green, (self.RUN + 1, 1, "pass"), "34/34 passed"),
            "manual only": (
                s.history_of(s.SAMPLES["A1"]), (47695343297, 1, "pass"), "34/34 tests"
            ),
            "partly run": (
                partial, (self.RUN + 2, 1, "fail"), "23/23 passed (1 target without evidence)"
            ),
            "old N1": (
                s.history_of(s.SAMPLES["C1"]), (48360086907, 1, "fail"), "34/34 passed"
            ),
        }
        for label, (history, expected, count) in cases.items():
            with self.subTest(label):
                view = render.view(
                    history, s.unavailable_reference(), generated_at=s.STATIC_NOW
                )
                self.assertEqual(selected(view), (expected, expected))
                page, _ = self.site(history, name=label.replace(" ", "-"))
                card, panel = self.card(page), self.panel(page)
                link = f'href="runs/{expected[0]}-{expected[1]}.html"'
                self.assertIn(link, card)
                self.assertIn(link, panel)
                self.assertIn(count, card)
                self.assertIn('<table class="overview">', panel)
        page = self.site(s.history_of(s.SAMPLES["C1"]), name="n1")[0]
        groups = self.panel(page)
        self.assertIn('<span class="gstate pass">pass</span> 34/34 passed', groups)
        for label, planned in (("Native Hello", "24"), ("AXI24 Thales Port", "1 043")):
            line = self.between(groups, f"<strong>{label}</strong>", "</summary>")
            self.assertIn(f"0/{planned} executed · 0 passed · 0 failed after execution", line)


class PagedGitHub(FakeGitHub):
    """FakeGitHub whose run listing is paged as GitHub pages it: `per_page`
    runs a page, newest first. Counts the listing requests."""

    def __init__(self):
        super().__init__()
        self.listings = 0
        self.failing_pages = set()

    def get(self, path, **params):
        found = super().get(path, **params)
        if "workflow_runs" not in found:
            return found
        self.listings += 1
        size, page = params["per_page"], params.get("page", 1)
        if page in self.failing_pages:
            raise collect.TransientError("HTTP Error 502: Bad Gateway")
        runs = sorted(found["workflow_runs"], key=lambda r: r["id"], reverse=True)
        return {
            "total_count": len(runs),
            "workflow_runs": runs[(page - 1) * size : page * size],
        }

    def fresh(self):
        "Another client of the same GitHub: what a new runner would use."
        other = PagedGitHub()
        other.__dict__.update({k: v for k, v in self.__dict__.items() if k != "listings"})
        other.listings = 0
        return other


class PushedOffTheFirstPageTest(Case):
    """(4) A run left for later, then pushed to the second page of the run
    listing by 30 newer runs, is read by every new collection until it is
    recorded: once, passing or failing, or as expired after the retention."""

    RUN = 9300000400
    HIDDEN = {"tier2-regression-summit_titlis", "tier2-run-summary"}

    def refresh(self, gh, stored, days):
        """A collection on a new runner: a new client, the history as the data
        branch holds it, nothing else. Returns the stored history and what
        the collection left for later."""
        history = json.loads(stored)
        found = self.collect(gh.fresh(), history, s.T1 + fx.timedelta(days=days))
        collect.check_history(json.loads(stored), history, REPO)
        return json.dumps(history, indent=1), found

    def push_off(self, failing=False):
        gh = PagedGitHub()
        s.nightly(gh, self.RUN, failing=failing)
        gh.hidden_artifacts[self.RUN] = set(self.HIDDEN)
        # The data branch holds B1, a real nightly, as a publication needs one.
        stored, found = self.refresh(gh, json.dumps(s.history_of(B1)), 0)
        self.assertEqual([d["run_id"] for d in found["deferred"]], [self.RUN])
        for index in range(1, 31):
            s.nightly(gh, self.RUN + index)
        listing = gh.fresh().get(
            f"/repos/{REPO}/actions/workflows/x/runs", per_page=30, page=1
        )["workflow_runs"]
        self.assertNotIn(self.RUN, [r["id"] for r in listing])
        stored, found = self.refresh(gh, stored, 1)
        self.assertEqual(len(json.loads(stored)["runs"]), 31)
        self.assertEqual([d["run_id"] for d in found["deferred"]], [self.RUN])
        return gh, stored

    def arrives(self, failing):
        gh, stored = self.push_off(failing)
        gh.hidden_artifacts[self.RUN] = set()
        stored, found = self.refresh(gh, stored, 5)
        self.assertEqual((found["added"], found["deferred"]), (1, []))
        history = json.loads(stored)
        self.assertEqual(
            [r["key"] for r in history["runs"]].count(f"{REPO}#{self.RUN}.1"), 1
        )
        # The third collection changes nothing.
        again, found = self.refresh(gh, stored, 6)
        self.assertEqual((again, found["added"], found["deferred"]), (stored, 0, []))
        return record(history, self.RUN)

    def test_late_evidence_that_passes_is_recorded_once(self):
        run = self.arrives(failing=False)
        self.assertEqual(run["status"], "pass")
        self.assertEqual([r["passed"] for r in run["results"]], [12, 11, 11])

    def test_late_evidence_that_fails_is_recorded_once(self):
        run = self.arrives(failing=True)
        self.assertEqual(run["status"], "fail")
        self.assertEqual(run["results"][1]["failed"], 1)

    def test_evidence_that_never_comes_is_recorded_as_expired(self):
        gh, stored = self.push_off()
        key = f"{REPO}#{self.RUN}.1"
        # Past the 14-day retention of the bundles, within the 90 days of the
        # run summary: still left for later, never lost.
        for days in (13, 15, 89):
            stored, found = self.refresh(gh, stored, days)
            self.assertEqual([d["key"] for d in found["deferred"]], [key], days)
            self.assertIsNone(record(json.loads(stored), self.RUN))
        stored, found = self.refresh(gh, stored, 91)
        self.assertEqual((found["added"], found["deferred"]), (1, []))
        run = record(json.loads(stored), self.RUN)
        self.assertNotEqual(run["status"], "pass")
        self.assertEqual(run["results"][1]["status"], "expired")
        self.assertTrue(any("retention" in p for p in run["problems"]), run["problems"])
        again, found = self.refresh(gh, stored, 92)
        self.assertEqual((again, found["added"], found["deferred"]), (stored, 0, []))

    def test_the_listing_is_bounded_and_never_cut_short_silently(self):
        gh, stored = self.push_off()
        fresh = gh.fresh()
        self.collect(fresh, json.loads(stored), s.T1 + fx.timedelta(days=2))
        self.assertEqual(fresh.listings, 2)  # 31 runs, 30 a page
        # Older than the tracking window, beyond the first page: not read.
        cutoff = collect.TRACK_DAYS + 1
        found = self.collect(gh.fresh(), json.loads(stored), s.T1 + fx.timedelta(days=cutoff))
        self.assertEqual((found["added"], found["deferred"]), (0, []))
        # A page that cannot be read stops the collection of the source.
        broken = gh.fresh()
        broken.failing_pages = {2}
        found = self.collect(broken, json.loads(stored), s.T1 + fx.timedelta(days=2))
        self.assertEqual((found["unlisted"], found["added"]), ([SOURCE], 0))
        # So does a window of more pages than the collector reads.
        with mock.patch.object(collect, "MAX_PAGES", 1):
            found = self.collect(gh.fresh(), json.loads(stored), s.T1 + fx.timedelta(days=2))
        self.assertEqual(found["unlisted"], [SOURCE])

    def test_the_command_line_finds_it_from_the_stored_history_alone(self):
        "Two separate collect commands, sharing nothing but the history file."
        gh = PagedGitHub()
        s.nightly(gh, self.RUN)
        gh.hidden_artifacts[self.RUN] = set(self.HIDDEN)
        gh.touch()
        out = Path(self.tmp.name)
        args = ["collect", "--repository", REPO, "--source", SOURCE]
        args += ["--history", str(out / "history.json"), "--pending", str(out / "pending.json")]
        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(collect, "GitHub", lambda _token: gh.fresh()):
                self.assertEqual(dashboard.main(args), 0)
            pending = json.loads((out / "pending.json").read_text())["runs"]
            self.assertEqual([p["run_id"] for p in pending], [self.RUN])
            for index in range(1, 31):
                s.nightly(gh, self.RUN + index)
            gh.touch()
            gh.hidden_artifacts[self.RUN] = set()
            with mock.patch.object(collect, "GitHub", lambda _token: gh.fresh()):
                self.assertEqual(dashboard.main(args), 0)
        history = json.loads((out / "history.json").read_text())
        self.assertEqual(record(history, self.RUN)["status"], "pass")
        self.assertEqual(json.loads((out / "pending.json").read_text())["runs"], [])


if __name__ == "__main__":
    unittest.main()

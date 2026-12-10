# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The dashboard on recorded Stage 2 runs and on the cases they lack.

Records of real runs (tests/data/dashboard-samples.json, copied from the
fork's history) are rendered as they are: a nightly whose regression passed
while its native Hello and Thales port jobs never ran their tests (C1), a
manual run whose tests failed (C2), a passing nightly (B1) and a passing
manual run (A1). Evidence that arrives late, a rerun of a scheduled run and a
history that cannot be read are played through the collector, with
summaries in the format of regression_summary.py.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import copy
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

import test_dashboard as fx
from test_dashboard import (  # pylint: disable=wrong-import-order
    ROOT,
    TARGETS,
    TIER2,
    FakeGitHub,
    collect,
    dashboard,
    thales,
)

import render  # pylint: disable=wrong-import-order,wrong-import-position
from regression_summary import (  # pylint: disable=wrong-import-order,wrong-import-position
    RUN_SCHEMA,
    SCHEMA,
    SCHEMA_VERSION,
)

REPO = "AlexChenIC/cva6"
LAUNCHER = ".github/workflows/fork-only-cook-stage2-nightly.yml"
SAMPLES = json.loads(
    (Path(__file__).resolve().parent / "data" / "dashboard-samples.json").read_text(
        encoding="utf-8"
    )
)["records"]
DUT = "420ea9c7ec6df56a70c34bf677420be74ad9ad5f"
# D3: a nightly after the snapshot, its evidence as B1's (12/11/11 tests).
D3 = {
    "fpga_linux_cv32a6": {"planned": 12, "compared": 10760},
    "summit_titlis": {"planned": 11, "compared": 4488},
    "profile_rva20s64": {"planned": 11, "compared": None},
}
CREATED = "2026-12-10T14:10:18Z"
ENDED = "2026-12-10T15:00:00Z"
T1 = fx.datetime(2026, 12, 10, 15, 5, tzinfo=fx.timezone.utc)
STATIC_NOW = fx.datetime(2026, 12, 10, 16, tzinfo=fx.timezone.utc)


def flat(text):
    "The text with each run of white space made one space."
    return re.sub(r"\s+", " ", text)


def ours(gh, run_id, path=LAUNCHER, ended=ENDED):
    """The run added last to `gh`, as a run of this repository that ended at
    `ended` (FakeGitHub serves runs of another one)."""
    run = gh.runs[path][-1]
    assert run["id"] == run_id
    run["repository"] = {"full_name": REPO}
    run["html_url"] = f"https://github.com/{REPO}/actions/runs/{run_id}"
    run["updated_at"] = ended


def history_of(*records):
    "A history holding copies of `records`, newest first."
    history = collect.empty_history(REPO, [f"tier2:{LAUNCHER}@master"])
    history["runs"] = [copy.deepcopy(r) for r in records]
    history["runs"].sort(key=lambda r: (r["created_at"], r["key"]), reverse=True)
    return history


def baseline():
    "The real records, as the history held them."
    return history_of(*SAMPLES.values())


def profile_summary(  # pylint: disable=too-many-arguments,too-many-locals
    target, run_id, attempt, *, passed=None, failed=0, mismatches=0, event="schedule"
):
    """A Tier 2 summary in the format of regression_summary.py: `passed` of
    the planned tests pass, `failed` fail after they ran, with `mismatches`."""
    profile, mode, tandem = TARGETS[target]
    planned, compared = D3[target]["planned"], D3[target]["compared"]
    passed = planned - failed if passed is None else passed
    cases = []
    for index in range(planned):
        ok = index < passed
        case = {
            "suite": "base",
            "test": f"test{index}_0",
            "verdict": "pass" if ok else "fail",
            "cook": "pass" if ok else "fail",
            "batch": "pass" if ok else "fail",
            "tohost": True,
            "fail_kind": None if ok else "cook",
            "reasons": [] if ok else ["Cook reported fail"],
            "seconds": 3,
        }
        if tandem:
            share = compared // planned + (compared % planned if index == 0 else 0)
            case.update(
                compared=share,
                mismatches=0 if ok else mismatches,
                end="SUCCESS" if ok else "MISMATCH",
                native={
                    "instr_count": share,
                    "mismatches_count": 0 if ok else mismatches,
                    "exit_cause": "SUCCESS" if ok else "MISMATCH",
                },
            )
        cases.append(case)
    verdict = "pass" if passed == planned else "fail"
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "tier": "tier2",
        "profile": f"tier2-{profile}",
        "target": target,
        "mode": mode,
        "tandem": tandem,
        "source": {
            "run_id": run_id,
            "run_attempt": attempt,
            "event": event,
            "dut_sha": DUT,
            "expected_sha": DUT,
            "launcher": {"sha": fx.SHA, "workflow_ref": f"{REPO}/{LAUNCHER}@refs/heads/master"},
        },
        "regression_step": "success" if verdict == "pass" else "failure",
        "runner": {"status": verdict, "seconds": 600},
        "tools": {},
        "cook_jobs": {"passed": planned if verdict == "pass" else passed, "total": planned},
        "suites": [{"name": "base", "basis": "thales-observed", "planned": planned}],
        "counts": {
            "planned": planned,
            "executed": planned,
            "passed": passed,
            "failed": planned - passed,
            "unproven": 0,
            "missing": 0,
        },
        "totals": (
            {"compared": compared, "mismatches": 0 if verdict == "pass" else mismatches}
            if tandem
            else {}
        ),
        "cases": cases,
        "verdict": verdict,
        "reasons": [] if verdict == "pass" else [f"{planned - passed} test(s) failed"],
    }


def run_summary(run_id, attempt, statuses):
    "tier2-run-summary.json of the aggregate job, schema 4."
    verdict = "pass" if all(s == "pass" for s in statuses.values()) else "fail"
    return {
        "schema": RUN_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "tier": "tier2",
        "run": {"run_id": run_id, "run_attempt": attempt, "event": "schedule"},
        "launcher": {"sha": fx.SHA},
        "execute_result": "success" if verdict == "pass" else "failure",
        "planned_sha": DUT,
        "dut_sha": DUT if verdict == "pass" else None,
        "profiles": [
            {
                "profile": f"tier2-{TARGETS[t][0]}",
                "target": t,
                "mode": TARGETS[t][1],
                "artifact": f"tier2-regression-{t}",
                "status": status,
            }
            for t, status in statuses.items()
        ],
        "verdict": verdict,
        "reasons": [f"tier2-{TARGETS[t][0]}: {s}" for t, s in statuses.items() if s != "pass"],
    }


def nightly(gh, run_id, *, failing=False, attempt=1):
    "A scheduled run of the launcher, as D3 (or D3-fail) describes it."
    results, statuses = {}, {}
    for target in D3:
        bad = failing and target == "summit_titlis"
        data = profile_summary(
            target, run_id, attempt, passed=10 if bad else None, mismatches=5 if bad else 0
        )
        results[target] = ("failure" if bad else "success", data)
        statuses[target] = data["verdict"]
    gh.add_run(
        run_id,
        LAUNCHER,
        tier="tier2",
        attempt=attempt,
        event="schedule",
        conclusion="failure" if failing else "success",
        branch="master",
        results=results,
        created=CREATED,
        aggregate=run_summary(run_id, attempt, statuses),
    )
    ours(gh, run_id)


def unavailable_reference():
    return thales.unavailable("no reference in these tests")


class SampleCase(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(ROOT)
        self.tmp = tempfile.TemporaryDirectory()  # pylint: disable=consider-using-with

    def tearDown(self):
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def site(self, history, pending=(), name="site"):
        "The index of the site rendered from `history`, and its folder."
        out = Path(self.tmp.name) / name
        render.render(
            history,
            unavailable_reference(),
            out,
            generated_at=STATIC_NOW,
            pending=list(pending),
        )
        return flat((out / "index.html").read_text(encoding="utf-8")), out

    @staticmethod
    def between(page, start, end):
        return page[page.index(start) : page.index(end, page.index(start))]

    def collect(self, gh, history, now):
        return collect.collect(gh, REPO, [f"tier2:{LAUNCHER}@master"], history, now=now)


class RecordedRunsTest(SampleCase):
    def test_c1_nightly_fails_with_two_groups_never_run(self):
        """C1: the regression passed 34/34 but the native Hello and Thales
        port jobs ended before any test ran. The run fails; the two groups
        are not executed, and none of their 1067 items failed after running."""
        page, out = self.site(baseline())
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge fail">fail</span>', card)
        self.assertIn("#48360086907", card)
        self.assertIn("Base regression:</strong> 34/34 passed", card)
        self.assertIn('Native Hello:</strong> <span class="gstate not-run">not executed</span> 0/24 executed', card)
        self.assertIn('AXI24 Thales Port:</strong> <span class="gstate not-run">not executed</span> 0/1 043 executed', card)
        panel = page[page.index('class="panel panel-tier2'):]
        verdict = self.between(panel, 'class="verdict', '<details class="group"')
        self.assertIn('<span class="badge fail">fail</span>', verdict)
        self.assertIn("run 48360086907, attempt 1", verdict)
        self.assertIn("run summary fail", verdict)
        self.assertIn("nightly (schedule)", verdict)
        groups = panel[panel.index('<details class="group"'):]
        self.assertIn('<span class="gstate pass">pass</span> 34/34 passed', groups)
        for label, planned in (("Native Hello", "24"), ("AXI24 Thales Port", "1 043")):
            line = self.between(groups, f"<strong>{label}</strong>", "</summary>")
            self.assertIn(f"0/{planned} executed · 0 passed · 0 failed after execution", line)
            self.assertIn("the jobs failed before any test ran", line)
        # No result of those groups is shown as failed, and none as passed.
        hello_and_ports = groups[groups.index("<strong>Native Hello</strong>"):]
        hello_and_ports = hello_and_ports[: hello_and_ports.index("</section>")]
        self.assertNotIn("o-fail", hello_and_ports)
        self.assertNotIn("o-pass", hello_and_ports)
        # 24 rows in each group, plus the legend of each.
        self.assertEqual(hello_and_ports.count('</td><td><span class="badge o-not-run">'), 48)
        # The regression cells are the run's 34 tests: all green.
        self.assertIn("34/34 tests passed", groups)
        # The record is published as it was.
        published = json.loads((out / "runs" / "48360086907-1.json").read_text())
        self.assertEqual(published, SAMPLES["C1"])

    def test_c2_tests_that_failed_after_running(self):
        "C2: 37 tests ran on the three targets, 5 failed: a real failure."
        page, out = self.site(history_of(SAMPLES["C2"]))
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn("No nightly yet; latest manual:", card)
        self.assertIn('<span class="txt fail">fail</span>', card)
        self.assertIn("32/37 tests", card)
        run = flat((out / "runs" / "47369345467-1.html").read_text(encoding="utf-8"))
        groups = self.between(run, "<h2>Groups</h2>", "<h2>Targets</h2>")
        self.assertIn(
            '<span class="gstate fail">fail</span> 37/37 executed · 32 passed'
            " · 5 failed after execution",
            groups,
        )
        # It planned no native Hello and no Thales port: nothing to count.
        self.assertEqual(groups.count('<span class="gstate unselected">not selected</span>'), 2)
        self.assertNotIn("0/24", groups)

    def test_manual_success_is_not_a_nightly(self):
        "A1: a manual run that passed, and no nightly yet."
        page, _ = self.site(history_of(SAMPLES["A1"]))
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge no nightly">no nightly</span>', card)
        self.assertIn("No nightly yet; latest manual:", card)
        self.assertIn("#47695343297", card)
        trend = self.between(page, 'name="trend-tier2"', "</section>")
        self.assertIn("Nightly (0)", trend)
        self.assertIn('id="trend-tier2-manual" checked', trend)

    def test_a3_dispatch_in_the_cron_minute_is_manual(self):
        "A run dispatched at the minute of the cron is manual: its event says so."
        gh = FakeGitHub()
        results = {
            t: ("success", profile_summary(t, 9200000101, 1, event="workflow_dispatch"))
            for t in D3
        }
        statuses = {t: "pass" for t in D3}
        aggregate = run_summary(9200000101, 1, statuses)
        aggregate["run"]["event"] = "workflow_dispatch"
        gh.add_run(
            9200000101, LAUNCHER, tier="tier2", event="workflow_dispatch",
            branch="master", results=results, created="2026-12-10T03:41:30Z",
            aggregate=aggregate,
        )
        ours(gh, 9200000101)
        history = collect.empty_history(REPO, [])
        self.collect(gh, history, T1)
        self.assertEqual(history["runs"][0]["trigger"], "manual")
        self.assertEqual(history["runs"][0]["status"], "pass")

    def test_empty_history(self):
        page, _ = self.site(collect.empty_history(REPO, []))
        self.assertIn("No completed Tier 1 run collected yet.", page)
        self.assertIn("No Tier 2 run collected yet.", page)
        self.assertNotIn("Run verdict", page)

    def test_tier2_matrix_of_a_new_run_names_no_group_it_did_not_plan(self):
        "A run of the base regression only: the other groups are not selected."
        gh = FakeGitHub()
        nightly(gh, 9200000401)
        history = collect.empty_history(REPO, [])
        self.collect(gh, history, T1)
        page, _ = self.site(history)
        panel = page[page.index('class="panel panel-tier2'):]
        self.assertIn('<span class="gstate pass">pass</span> 34/34 passed', panel)
        for label in ("Native Hello", "AXI24 Thales Port"):
            line = self.between(panel, f"<strong>{label}</strong>", "</summary>")
            self.assertIn('<span class="gstate unselected">not selected</span>', line)
            self.assertNotIn("executed", line)
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertNotIn("Native Hello", card)
        self.assertNotIn("AXI24", card)


class LateEvidenceTest(SampleCase):
    """R1: D3, its evidence arriving late, through the collector: pending
    first, never passing early, written once, unchanged when collected again."""

    def observe(self, gh, run_id, hidden, history, now=T1):
        gh.hidden_artifacts[run_id] = set(hidden)
        before = json.dumps(history, sort_keys=True)
        found = self.collect(gh, history, now)
        return found, before

    def play(self, run_id, failing=False):
        gh = FakeGitHub()
        nightly(gh, run_id, failing=failing)
        history = baseline()
        key = f"{REPO}#{run_id}.1"
        # T1: two targets' evidence listed, not summit_titlis', nor the run summary.
        found, before = self.observe(
            gh, run_id, {"tier2-regression-summit_titlis", "tier2-run-summary"}, history
        )
        self.assertEqual(found["added"], 0)
        self.assertEqual([d["key"] for d in found["deferred"]], [key])
        self.assertEqual(json.dumps(history, sort_keys=True), before)
        page, _ = self.site(history, found["deferred"], "t1")
        card = self.between(page, 'id="tier2"', 'id="thales"')
        # The card still shows the latest recorded nightly, C1, and a note.
        self.assertIn("#48360086907", card)
        self.assertIn(f"https://github.com/{REPO}/actions/runs/{run_id}", card)
        self.assertIn("its evidence is not readable yet", card)
        self.assertNotIn(f"runs/{run_id}-1.html", page)
        # T2: everything listed: one record.
        found, _ = self.observe(gh, run_id, set(), history)
        self.assertEqual((found["added"], found["deferred"]), (1, []))
        records = [r for r in history["runs"] if r["key"] == key]
        self.assertEqual(len(records), 1)
        t2 = copy.deepcopy(history)
        # T3: collected again: nothing changes, byte for byte.
        found, before = self.observe(gh, run_id, set(), history)
        self.assertEqual((found["added"], found["deferred"]), (0, []))
        self.assertEqual(json.dumps(history, sort_keys=True), before)
        collect.check_history(t2, history, REPO, f"{run_id}.1", "failure" if failing else "success")
        self.assertEqual(len({r["key"] for r in history["runs"]}), len(history["runs"]))
        return records[0], history

    def test_d3_pending_then_recorded_once(self):
        record, history = self.play(9200000401)
        self.assertEqual(record["status"], "pass")
        self.assertEqual(record["trigger"], "nightly")
        self.assertEqual(record["dut_sha"], DUT)
        self.assertEqual(
            [(r["target"], r["passed"], r["planned"], r["compared"], r["mismatches"]) for r in record["results"]],
            [
                ("fpga_linux_cv32a6", 12, 12, 10760, 0),
                ("summit_titlis", 11, 11, 4488, 0),
                ("profile_rva20s64", 11, 11, None, None),
            ],
        )
        page, _ = self.site(history, name="t3")
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge pass">pass</span>', card)
        self.assertIn("#9200000401", card)
        self.assertIn("34/34 passed", card)

    def test_d3_fail_is_never_green_first(self):
        record, history = self.play(9200000402, failing=True)
        self.assertEqual(record["status"], "fail")
        summit = record["results"][1]
        self.assertEqual((summit["executed"], summit["passed"], summit["failed"], summit["mismatches"]), (11, 10, 1, 5))
        page, _ = self.site(history, name="t3")
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge fail">fail</span>', card)
        self.assertIn("#9200000402", card)

    def test_d3_never_waits_for_the_retention_then_is_recorded_once_not_passing(self):
        gh = FakeGitHub()
        nightly(gh, 9200000403)
        history = baseline()
        hidden = {"tier2-regression-summit_titlis", "tier2-run-summary"}
        key = f"{REPO}#9200000403.1"
        # Within the retention of the run summary (90 days): left for later.
        for days in (0, 15, 89):
            found, before = self.observe(
                gh, 9200000403, hidden, history, T1 + fx.timedelta(days=days)
            )
            self.assertEqual([d["key"] for d in found["deferred"]], [key], days)
            self.assertEqual(json.dumps(history, sort_keys=True), before)
        # After it: recorded once, not passing.
        found, _ = self.observe(gh, 9200000403, hidden, history, T1 + fx.timedelta(days=91))
        self.assertEqual(found["added"], 1)
        record = next(r for r in history["runs"] if r["key"] == key)
        self.assertNotEqual(record["status"], "pass")
        self.assertEqual(record["results"][1]["status"], "expired")
        found, _ = self.observe(gh, 9200000403, hidden, history, T1 + fx.timedelta(days=92))
        self.assertEqual(found["added"], 0)


class RerunTest(SampleCase):
    """R2: attempt 2 of a scheduled run is a rerun of the same window: the
    failure of attempt 1 stays, and is the natural result of that window."""

    def rerun_record(self):
        "A synthetic attempt 2 of C1's run that passed (fixture, not a real run)."
        record = copy.deepcopy(SAMPLES["B1"])
        c1 = SAMPLES["C1"]
        record.update(
            key=f"{REPO}#{c1['run_id']}.2",
            run_id=c1["run_id"],
            attempt=2,
            url=c1["url"],
            created_at=c1["created_at"],
            updated_at="2026-12-10T09:00:00Z",
        )
        return record

    def test_attempt_two_keeps_the_first_failure(self):
        before = baseline()
        after = history_of(*SAMPLES.values(), self.rerun_record())
        collect.check_history(before, after, REPO, f"{SAMPLES['C1']['run_id']}.2", "success")
        view = render.view(after, unavailable_reference(), generated_at=STATIC_NOW)
        card = view["tier2"]["card"]
        self.assertEqual((card["run"]["attempt"], card["run"]["status"]), (1, "fail"))
        self.assertEqual([(r["run"]["attempt"], r["run"]["status"]) for r in view["tier2"]["reruns"]], [(2, "pass")])
        nightly_series = next(s for s in view["trends"][1]["series"] if s["key"] == "nightly")
        # Two natural windows (B1, C1): the rerun is not a third.
        self.assertEqual(nightly_series["count"], 2)
        self.assertEqual(view["trends"][1]["reruns"], 1)
        tier2 = view["matrices"][1]
        self.assertEqual((tier2["run"]["attempt"], tier2["verdict"]["status"]), (1, "fail"))
        page, out = self.site(after)
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge fail">fail</span>', card)
        self.assertIn("Rerun of this nightly, attempt 2:", card)
        self.assertIn("stays that of attempt 1", card)
        history = page[page.index("Run History"):]
        self.assertIn("nightly (rerun)", history)
        rerun_page = flat((out / "runs" / f"{SAMPLES['C1']['run_id']}-2.html").read_text())
        self.assertIn("rerun: attempt 2 of a scheduled run", rerun_page)

    def test_collector_records_each_attempt_apart(self):
        gh = FakeGitHub()
        nightly(gh, 9200000501, failing=True)
        history = collect.empty_history(REPO, [])
        self.collect(gh, history, T1)
        first = copy.deepcopy(history["runs"][0])
        self.assertEqual((first["attempt"], first["status"]), (1, "fail"))
        # GitHub lists the run at its latest attempt; the artifacts of both
        # attempts stay listed, under the same names.
        old_artifacts = gh.artifacts[9200000501]
        gh.runs[LAUNCHER] = []
        nightly(gh, 9200000501, attempt=2)
        for artifact in gh.artifacts[9200000501]:
            gh.blobs[artifact["id"] + 1000] = gh.blobs.pop(artifact["id"])
            artifact["id"] += 1000
        gh.artifacts[9200000501] = old_artifacts + gh.artifacts[9200000501]
        found = self.collect(gh, history, T1)
        self.assertEqual(found["added"], 1)
        keys = [r["key"] for r in history["runs"]]
        self.assertEqual(sorted(keys), [f"{REPO}#9200000501.1", f"{REPO}#9200000501.2"])
        second = next(r for r in history["runs"] if r["attempt"] == 2)
        self.assertEqual(second["status"], "pass", second["problems"])
        self.assertEqual(next(r for r in history["runs"] if r["attempt"] == 1), first)


class HistoryReadTest(SampleCase):
    "A history branch that exists but cannot be read is never an empty history."

    def test_unreadable_history_stops_the_publication(self):
        class Refusing:
            def get(self, path, **_params):
                if path.endswith("/branches/gh-pages-cook-stage2-data"):
                    return {"commit": {"sha": "b" * 40}}
                return {}

            def raw(self, path, _limit, **_params):
                raise urllib.error.HTTPError(path, 502, "Bad Gateway", None, None)

        with self.assertRaises(collect.HistoryError):
            collect.seed(Refusing(), REPO, "gh-pages-cook-stage2-data")
        out = Path(self.tmp.name)
        with mock.patch.object(collect, "GitHub", lambda _token: Refusing()):
            code = dashboard.main(
                [
                    "seed", "--repository", REPO, "--branch", "gh-pages-cook-stage2-data",
                    "--output", str(out / "seed.json"), "--base-file", str(out / "base"),
                ]
            )
        self.assertEqual(code, 1)
        self.assertFalse((out / "seed.json").exists())
        self.assertFalse((out / "base").exists())

    def test_missing_branch_alone_starts_a_history(self):
        class NoBranch:
            def get(self, path, **_params):
                if "/branches/" in path:
                    raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
                return {}

        self.assertEqual(collect.seed(NoBranch(), REPO, "gh-pages-cook-stage2-data"), (None, None))

    def test_earlier_implementation_runs_are_skipped_not_recorded(self):
        "A run whose evidence has an older schema is left alone, never recorded."
        gh = FakeGitHub()
        nightly(gh, 9200000601)
        for blob in gh.blobs.values():
            if isinstance(blob, dict) and blob.get("schema") == SCHEMA:
                blob["schema_version"] = 3
        history = collect.empty_history(REPO, [])
        found = self.collect(gh, history, T1)
        self.assertEqual(found["added"], 0)
        self.assertEqual([s["key"] for s in found["skipped"]], [f"{REPO}#9200000601.1"])
        self.assertEqual(history["runs"], [])


if __name__ == "__main__":
    unittest.main()

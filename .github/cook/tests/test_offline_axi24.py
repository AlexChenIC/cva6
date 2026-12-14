# SPDX-License-Identifier: Apache-2.0
"""Static preview tests. Synthetic windows never go into the real preview."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_dashboard_windows as w
import test_dashboard_samples as s
import offline
import render


def selected(state, attempt):
    row = dict(target="t", hello=[], ports=[dict(id="t/s/test/0", state=state, ran=True)])
    return dict(meta=dict(created="2026-01-01", key=f"42.{attempt}"), rows=[row])


class OfflineTest(unittest.TestCase):
    def test_last_attempt_is_independent_of_import_order(self):
        older, newer = selected("pass", 1), selected("fail", 2)
        for items in ([older, newer], [newer, older], [older, newer, newer]):
            stats = offline.rollup(offline.latest_rows(items))["ports"]
            self.assertEqual((stats["planned"], stats["passed"], stats["failed"]), (1, 0, 1))

    def test_missing_plan_is_not_counted(self):
        cases = offline.missing(["placeholder"], "unknown")
        self.assertIsNone(offline.totals(cases)["planned"])
        self.assertEqual(offline.cell(cases), ("missing", "Plan unknown"))

    def test_incompatible_cases_never_combined(self):
        a, b = selected("pass", 1), selected("fail", 2)
        b["rows"][0]["ports"][0]["id"] = "alien"
        with self.assertRaises(ValueError):
            offline.latest_rows([a, b])

    def test_distinct_evidence_states(self):
        states = ["not-run", "no-evidence", "unproven", "cancelled", "fail", "pass"]
        results = [offline.cell(offline.missing(["test"], state)) for state in states]
        self.assertEqual(len(set(results + [offline.cell([])])), len(states) + 1)
        self.assertNotIn("pass", [color for color, _ in results[:-1]])

    def page(self, history):
        preview = dict(repo="unused", runs=[dict(meta=dict(file="example.html"))],
                       coverage=dict(rows=[]), inventory={})
        history["updated_at"] = s.STATIC_NOW.isoformat()
        with tempfile.TemporaryDirectory() as out, patch.object(offline, "build", return_value=preview):
            def official(data, model):
                tier2 = data["matrices"][1]
                yield "tier2.html", dict(tab="official", names={}, rows=offline.official(
                    "unused", tier2), rest=[], single=None, cell=offline.cell, **model)
            with patch.object(offline, "pages", side_effect=official):
                render.render(history, s.unavailable_reference(), out, preview="fixture")
            page = (Path(out) / "tier2.html").read_text()
            return s.flat(page.split('class="panel panel-tier2')[1].split('</section>')[0])

    def test_plan_failure_has_no_denominator(self):
        gh = w.FakeGitHub()
        w.plan_failed(gh, 9300000300)
        history = s.history_of(w.B1)
        w.Case().collect(gh, history)
        panel = self.page(history)
        self.assertIn("No verifiable denominator", panel)
        self.assertIn("badge fail", panel)
        for invalid in ("34/34", "0/0", "target-row", "not selected"):
            self.assertNotIn(invalid, panel)

    def test_failed_first_window_survives_green_rerun(self):
        case = w.FirstAttemptTest()
        history = s.history_of()
        case.collect(case.scenario(), history)
        panel = self.page(history)
        self.assertIn("badge fail", panel)
        self.assertIn(f"#{case.RUN}.1", panel)
        self.assertIn(f"#{case.RUN}.2", panel)
        self.assertIn("first attempt retained", panel)

    def test_n1_base_pass_extensions_not_executed(self):
        panel = self.page(s.history_of(s.SAMPLES["C1"]))
        self.assertIn("badge fail", panel)
        self.assertIn("34/34 passed", panel)
        self.assertIn("0/24 executed", panel)
        self.assertIn("0/1 043 executed", panel)
        self.assertIn("not executed", panel)


    def test_multi_batch_registry_order_and_overlaps(self):
        registry = {t: dict(batch=b, hello="enabled")
                    for t, b in [("one", "A0"), ("two", "A1"), ("three", "A1")]}
        self.assertEqual(offline.selection(registry, "A1,one, A0,two,A1"), list(registry))
        self.assertEqual(offline.selection(registry, "three,one"), ["one", "three"])
        registry["three"]["hello"] = "pending"
        for value in ("A1", "unknown", "three", "  , "):
            with self.assertRaises(ValueError):
                offline.selection(registry, value)

    def test_missing_new_evidence_masks_older_pass(self):
        a, b = selected("pass", 1), selected("pass", 2)
        b["rows"][0]["ports"] = offline.missing(["t/s/test/0"], "no-evidence")
        totals = offline.rollup(offline.latest_rows([b, a]))["ports"]
        self.assertEqual((totals["ran"], totals["passed"], totals["missing"]), (0, 0, 1))

    def test_order_by_absolute_time(self):
        a, b = selected("pass", 1), selected("fail", 2)
        a["meta"]["created"] = "2026-01-01T10:00:00+02:00"
        b["meta"]["created"] = "2026-01-01T09:00:00Z"
        self.assertEqual(offline.latest_rows([b, a]), b["rows"])

    def test_diagnostics_do_not_waive_failures(self):
        cases = [dict(id=str(n), suite="suite", state="fail", ran=True,
                      evidence=dict(kind="exit", code=code, writes=3, reads=1))
                 for n, code in enumerate([1337, 7, 1337])]
        rows = [dict(ports=cases)]
        baseline = {k: dict(category="memory-map", mechanism="s0") for k in ("0", "1")}
        offline.annotate(rows, baseline)
        self.assertEqual(rows[0]["failures"], dict(known=1, changed=1, new=1))
        self.assertEqual([x["classification"] for x in cases], ["known", "changed", "new"])
        self.assertEqual(offline.totals(cases)["failed"], 3)
        self.assertEqual(len({x["anchor"] for x in cases}), 3)

    def test_diagnostic_manifest_integrity(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "baseline.tsv"
            line = "t/s/test/0\tt\ts\ttest\t0\tmemory-map\ts0\n"
            head = "id\ttarget\tsuite\ttest\titeration\trev2_category\tmechanism\n"
            cases = {"t": {"t/s/test/0": {"pilot_group": "memory-map"}}}
            for body in (head, head+line*2, head+line.replace("memory-map", "other"),
                         head+line.replace("t/s/test/0", "t/s/alien/0")):
                file.write_text(body)
                spec = dict(diagnostics=file, diagnostics_sha256=offline.digest(file.read_bytes()))
                with self.assertRaises(ValueError):
                    offline.diagnostics(spec, cases)
            file.write_text(head+line)
            with self.assertRaises(ValueError):
                offline.diagnostics(spec, cases)

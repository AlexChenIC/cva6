# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Rendering of the dashboard site, from fake runs, without the network.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest

# The fixtures of the collection tests; their test classes are not imported.
import test_dashboard as fx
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
    summary,
    thales,
    thales_data,
)

import render  # pylint: disable=wrong-import-order,wrong-import-position
from prepare_testlists import (  # pylint: disable=wrong-import-order,wrong-import-position
    TIER2_EXCLUSIONS,
)


class RenderCase(unittest.TestCase):
    "Renders a site from a history collected from fake runs."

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
            fx.ThalesTest.selected,
            base="https://ref.example/data",
            now=NOW,
            read=thales_data(),
        )

    def tearDown(self):
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def site(self, reference=None, logo=None):
        out = Path(self.tmp.name) / "site"
        shutil.rmtree(out, ignore_errors=True)
        render.render(
            self.history, reference or self.thales, out, generated_at=NOW, logo=logo
        )
        return out

    def page(self, name="index.html", **kwargs):
        return (self.site(**kwargs) / name).read_text()

    def record(self, run_id, base=200, **changes):
        "A copy of the record of run `base` as run `run_id`, with `changes`."
        found = next(r for r in self.history["runs"] if r["run_id"] == base)
        record = copy.deepcopy(found)
        record.update(run_id=run_id, attempt=1, key=f"{REPO}#{run_id}.1", **changes)
        return record

    def with_runs(self, *records):
        self.history = collect.empty_history(REPO, [])
        self.history["runs"] = list(records)

    @staticmethod
    def between(page, start, end):
        return page[page.index(start) : page.index(end, page.index(start))]


class IndexTest(RenderCase):
    "The index page: cards, matrix, trends and history."

    def test_first_screen_is_three_cards_in_order(self):
        page = self.page()
        cards = self.between(page, '<div class="cards">', "</section>")
        self.assertEqual(
            re.findall(r'<h3 class="card-title">([^<]*)</h3>', cards),
            ["Tier 1", "Tier 2", "Thales Reference"],
        )
        order = [
            "Latest Run Status",
            "Test Coverage Matrix",
            "Recent Trends",
            "Run History",
        ]
        self.assertEqual(sorted(order, key=page.index), order)
        # One status badge per card, as on the earlier dashboard; no
        # uppercase mini-labels or nested sections.
        for card in ("tier1", "tier2", "thales"):
            with self.subTest(card=card):
                body = self.between(page, f'id="{card}"', "</article>")
                self.assertEqual(body.count('class="badge'), 1)
                self.assertNotIn('class="label"', body)
                self.assertNotIn('class="sub"', body)

    def test_tier2_card_separates_nightly_and_manual(self):
        card = self.between(self.page(), 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge pass">pass</span>', card)
        facts = self.between(card, "<strong>Run:</strong>", "</div>")
        self.assertIn('href="runs/200-1.html"', facts)
        self.assertIn("nightly", facts)
        # The newer manual run is one line, apart from the nightly.
        manual = card[card.index("Newer manual run") :]
        self.assertIn('href="runs/201-1.html"', manual)
        self.assertNotIn("runs/201-1.html", card[: card.index("Newer manual run")])

    def test_no_nightly_is_said(self):
        self.with_runs(
            self.record(
                300,
                trigger="manual",
                event="workflow_dispatch",
                created_at="2026-12-04T06:00:00Z",
            ),
            self.record(201, base=201),
        )
        page = self.page()
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge no nightly">no nightly</span>', card)
        self.assertIn("No nightly yet; latest manual:", card)
        self.assertIn('href="runs/300-1.html"', card)
        self.assertEqual(card.count('class="badge'), 1)
        panel = self.between(page, "panel panel-tier2", "</section>")
        self.assertIn("no nightly yet: the latest manual run", panel)
        self.assertIn('href="runs/300-1.html"', panel)
        trend = self.between(page, 'name="trend-tier2"', "</section>")
        self.assertIn('id="trend-tier2-manual" checked', trend)
        self.assertIn("Nightly (0)", trend)
        self.assertIn("No nightly run of the full Tier 2 matrix yet.", trend)

    def test_thales_card_keeps_data_and_pipeline_apart(self):
        page = self.page()
        card = self.between(page, 'id="thales"', "Test Coverage Matrix")
        # The external pipeline failed: its badge says so, not hidden.
        self.assertIn('<span class="badge fail">fail</span>', card)
        # Its pipeline is linked through the public report, which needs no
        # account; never the GitLab pipeline itself.
        self.assertIn(f'href="{render.THALES_REPORT}6"', card)
        self.assertNotIn("gitlab.example", card)
        # Whether its data could be read is said apart.
        data = self.between(card, "<strong>Data:</strong>", "</div>")
        self.assertIn('<span class="txt available">available</span>', data)
        self.assertIn('href="https://ref.example/data/index.json"', data)
        self.assertIn("never part of a GitHub status", card)
        # No GitHub figure in the reference card.
        self.assertNotIn("runs/", card)
        self.assertNotIn("github.com", card)

    def test_matrix_shows_every_state(self):
        nightly = self.record(200)
        fpga, titlis, rv64 = (
            next(r for r in nightly["results"] if r["target"] == t) for t in TARGETS
        )
        fpga.update(status="fail", passed=0, failed=1)
        fpga["cases"][0].update(verdict="fail", reasons=["5 mismatches"])
        titlis.update(status="incomplete", passed=0, unproven=1)
        titlis["cases"][0].update(verdict="unproven")
        rv64.update(status="missing", cases=None, planned=None, passed=None)
        nightly["status"] = "fail"
        self.with_runs(nightly)
        panel = self.between(self.page(), "panel panel-tier2", "</section>")
        for title in (
            "fpga_linux_cv32a6 / rv32ui-p-add: failed. 5 mismatches",
            "summit_titlis / rv32ui-p-add: ran, evidence incomplete.",
            "profile_rva20s64 / alu_chain_test: selected, no evidence.",
            "profile_rva20s64 / mcause_warl: excluded, see the reason.",
            "fpga_linux_cv32a6 / rv64ua-p-amomax_d: not applicable to this target.",
            "fpga_linux_cv32a6 / alu_chain_test: not selected.",
        ):
            self.assertIn(f'title="{title}', panel.replace("&#39;", "'"))
        self.assertIn(
            'class="cell fail" href="runs/200-1.html#t-fpga_linux_cv32a6"', panel
        )

    def test_matrix_excludes_per_target(self):
        "Without cases the matrix shows the selection of the registry."
        nightly = self.record(200)
        for result in nightly["results"]:
            result.update(status="missing", cases=None, planned=None, passed=None)
        self.with_runs(nightly)
        page = self.page()
        panel = self.between(page, "panel panel-tier2", "</section>")
        for title, state in (
            ("fpga_linux_cv32a6 / rv32mi-p-ma_fetch", "excluded"),
            ("summit_titlis / rv32mi-p-ma_fetch", "selected, no evidence"),
            ("summit_titlis / rv32ua-p-amomax_w", "not applicable"),
            ("fpga_linux_cv32a6 / rv32ua-p-amomax_w", "selected, no evidence"),
            ("summit_titlis / mcause_warl", "excluded"),
        ):
            self.assertIn(f'title="{title}: {state}', panel)
        self.assertIn("Excluded from Tier 2", panel)
        tier1 = self.between(page, "panel panel-tier1", "panel panel-tier2")
        self.assertNotIn("Excluded from Tier 2", tier1)
        self.assertNotIn('class="cell excluded"', tier1)

    def test_a_test_in_two_suites_has_one_row(self):
        "Runs of an earlier registry may name a test in two suites."
        nightly = self.record(200)
        fpga, _, rv64 = nightly["results"]
        fpga["cases"][0].update(suite="csr", test="mcause_warl_0", verdict="fail")
        rv64["cases"][0].update(
            suite="base-extra", test="mcause_warl_0", verdict="fail"
        )
        self.with_runs(nightly)
        panel = self.between(self.page(), "panel panel-tier2", "</section>")
        self.assertEqual(panel.count('<td class="test">mcause_warl</td>'), 1)
        self.assertIn('title="profile_rva20s64 / mcause_warl: failed.', panel)
        self.assertIn('title="profile_rva20s64 / rv32ui-p-add: not applicable', panel)

    def test_trends_need_two_runs(self):
        page = self.page()
        trends = self.between(page, "Recent Trends", "Run History")
        self.assertEqual(trends.count("Not enough runs for a trend: 1 run so far"), 2)
        self.assertNotIn("<polyline", trends)

    def test_trends_keep_nightly_and_manual_apart(self):
        runs = [
            self.record(
                300 + i,
                trigger="nightly" if i % 2 else "manual",
                status="fail" if i == 3 else "pass",
                created_at=f"2026-12-0{i + 1}T03:00:00Z",
            )
            for i in range(4)
        ]
        tier1 = [
            self.record(400 + i, base=100, created_at=f"2026-11-{i + 1:02d}T03:00:00Z")
            for i in range(25)
        ]
        self.with_runs(*runs, self.record(201, base=201), *tier1)
        page = self.page()
        tier2 = self.between(page, "Tier 2 · full-matrix runs", "</section>")
        self.assertIn("1 subset run not shown", tier2)
        nightly = self.between(tier2, "panel panel-nightly", "panel panel-manual")
        manual = tier2[tier2.index("panel panel-manual") :]
        self.assertEqual(
            re.findall(r'href="runs/(\d+)-1.html"', nightly)[:2], ["301", "303"]
        )
        self.assertNotIn("runs/300-1.html", nightly)
        self.assertNotIn("runs/303-1.html", manual)
        for panel in (nightly, manual):
            self.assertIn('<polyline class="rate-line"', panel)
            self.assertIn('<polyline class="wall-line"', panel)
        self.assertIn('class="mark fail"', nightly)
        values = self.between(manual, "Runs (2)", "</table>")
        self.assertEqual(
            re.findall(r'href="runs/(\d+)-1.html"', values), ["302", "300"]
        )
        tier1_card = self.between(page, "Tier 1 · full-matrix runs", "Tier 2 · full")
        wide = self.between(tier1_card, "chart chart-wide", "</svg>")
        self.assertEqual(wide.count('class="mark pass"'), 20)
        self.assertIn("passed / planned test instances", page)

    def test_red_nightly_stays_red(self):
        self.with_runs(self.record(300, trigger="nightly", status="fail"))
        page = self.page()
        self.assertIn('<article class="card status-card fail" id="tier2">', page)
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn('<span class="badge fail">fail</span>', card)
        history = page[page.index("Run History") :]
        self.assertIn('<span class="badge fail">fail</span>', history)

    def test_history_expands_to_targets_and_links(self):
        page = self.page()
        history = page[page.index("Run History") :]
        self.assertEqual(history.count('<details class="card tier-history"'), 2)
        self.assertEqual(history.count('<details class="run">'), 3)
        self.assertIn('href="runs/200-1.html#t-summit_titlis"', history)
        self.assertIn(f'href="https://github.com/{REPO}/actions/runs/200"', history)

    def test_reference_and_exclusions_are_data_not_on_the_index(self):
        """The index does not show the Thales details and the exclusions; the
        site still publishes them, and an excluded cell keeps its reason."""
        out = Path(self.tmp.name) / "site"
        render.render(self.history, self.thales, out, generated_at=NOW)
        page = (out / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("Reference and Exclusions", page)
        self.assertNotIn('id="thales-details"', page)
        self.assertNotIn('href="#exclusions"', page)
        self.assertNotIn('href="#thales-details"', page)
        self.assertIn('href="data/exclusions.json"', page)
        self.assertIn('href="data/thales.json"', page)
        self.assertIn(
            'title="profile_rva20s64 / mcause_warl: excluded, see the reason.'
            " test software: ",
            page,
        )
        published = json.loads((out / "data" / "exclusions.json").read_text())
        self.assertEqual(
            {(e["test"], tuple(e["targets"])) for e in published["tier2"]},
            {(e["test"], tuple(e["targets"])) for e in TIER2_EXCLUSIONS},
        )
        reference = json.loads((out / "data" / "thales.json").read_text())
        self.assertEqual(reference["status"], self.thales["status"])

    def test_unavailable_reference_still_renders(self):
        def down(url, _limit):
            raise OSError("connection refused")

        reference = thales.reference(["summit_titlis"], {}, now=NOW, read=down)
        page = self.page(reference=reference)
        card = self.between(page, 'id="thales"', "Test Coverage Matrix")
        self.assertIn('<h3 class="card-title">Thales Reference</h3>', card)
        self.assertIn('<span class="badge unknown">unknown</span>', card)
        self.assertIn('<span class="txt unavailable">unavailable</span>', card)
        self.assertIn(f'href="{thales.DEFAULT_BASE}/index.json"', card)
        self.assertIn("<strong>Pipeline:</strong> not known", card)
        self.assertIn('id="tier2"', page)

    def test_empty_history_renders(self):
        self.history = collect.empty_history(REPO, [])
        page = self.page()
        for text in (
            "No completed Tier 1 run collected yet.",
            "No Tier 2 run collected yet.",
            "No run of the full Tier 1 matrix collected yet",
            "No run of the full Tier 2 matrix collected yet",
            "No  run of the full Tier 1 matrix yet.",
        ):
            self.assertIn(text, page)
        self.assertEqual(page.count("No completed run collected yet."), 2)
        self.assertNotIn("<polyline", page)

    def test_old_nightly_is_flagged(self):
        page_now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        out = Path(self.tmp.name) / "late"
        render.render(self.history, self.thales, out, generated_at=page_now)
        self.assertIn(
            "The latest nightly run is older than", (out / "index.html").read_text()
        )


class OverviewAndTrendTest(RenderCase):
    "What the redesign must keep true: nothing hidden, nothing drawn that is not."

    def cancelled(self, run_id, created):
        record = self.record(run_id, status="cancelled", created_at=created)
        for result in record["results"]:
            result.update(
                status="cancelled", passed=0, executed=0, missing=result["planned"]
            )
        return record

    def test_card_names_the_targets_that_did_not_pass(self):
        nightly = self.record(300, trigger="nightly", status="fail")
        titlis = nightly["results"][1]
        titlis.update(status="fail", passed=0, failed=1, reasons=["1 test(s) failed"])
        self.with_runs(nightly)
        card = self.between(self.page(), 'id="tier2"', 'id="thales"')
        self.assertIn(
            '<li><span class="txt fail">fail</span> summit_titlis 0/1: 1 test(s) failed</li>',
            card,
        )
        self.assertEqual(card.count("<li>"), 1)

    def test_one_failure_is_not_hidden_by_its_group(self):
        nightly = self.record(300, trigger="nightly", status="fail")
        fpga = nightly["results"][0]
        extra = dict(fpga["cases"][0], test="rv32ui-p-sub_0", verdict="fail")
        fpga["cases"] = [fpga["cases"][0], extra]
        fpga.update(planned=2, executed=2, passed=1, failed=1, status="fail")
        self.with_runs(nightly)
        panel = self.between(self.page(), "panel panel-tier2", "</section>")
        overview = self.between(panel, '<table class="overview">', "</table>")
        self.assertIn(
            '<a class="mcell fail" href="runs/300-1.html#t-fpga_linux_cv32a6"'
            ' title="fpga_linux_cv32a6 / basic: 1 of 2 passed; not passing:'
            ' rv32ui-p-sub (fail)">✗ 1/2</a>',
            overview,
        )
        self.assertIn('<span class="badge fail">fail</span>', overview)
        self.assertIn("Per-test results", panel)

    def test_missing_evidence_is_not_a_count(self):
        nightly = self.record(300, trigger="nightly", status="missing")
        nightly["results"][2].update(status="missing", cases=None, planned=None)
        self.with_runs(nightly)
        panel = self.between(self.page(), "panel panel-tier2", "</section>")
        self.assertIn(
            "profile_rva20s64 / basic: - of 2 passed; missing, no test evidence",
            panel,
        )
        self.assertIn("? -/2", panel)

    def test_cancelled_run_is_a_gap_not_zero(self):
        runs = [
            self.record(301, base=100, created_at="2026-12-01T03:00:00Z"),
            self.cancelled(302, "2026-12-02T03:00:00Z"),
            self.record(303, base=100, created_at="2026-12-03T03:00:00Z"),
        ]
        runs[1].update(tier="tier1", trigger="manual", matrix="full")
        self.with_runs(*runs)
        page = self.page()
        card = self.between(page, "Tier 1 · full-matrix runs", "Tier 2 · full")
        wide = self.between(card, "chart chart-wide", "</svg>")
        # Two runs with a rate, apart: no line joins them across the gap.
        self.assertEqual(wide.count('class="mark pass"'), 2)
        self.assertEqual(wide.count('class="gap-mark"'), 1)
        self.assertNotIn("<polyline", wide)
        bottom = re.search(r'<line class="axis"[^>]*y1="([\d.]+)"', wide).group(1)
        self.assertNotIn(f'cy="{bottom}"', wide)  # nothing drawn at 0%
        self.assertIn("no rate: cancelled", wide)
        self.assertIn("none (cancelled)", card)

    def test_complete_zero_keeps_its_zero(self):
        "A run that gave every test a verdict and passed none is at 0%."
        runs = []
        for i, passed in enumerate((1, 0)):
            record = self.record(
                310 + i,
                base=100,
                status="pass" if passed else "fail",
                created_at=f"2026-12-0{i + 1}T03:00:00Z",
                updated_at=f"2026-12-0{i + 1}T03:20:00Z",
            )
            for result in record["results"]:
                result.update(
                    passed=passed,
                    failed=1 - passed,
                    status="pass" if passed else "fail",
                )
            runs.append(record)
        self.with_runs(*runs)
        card = self.between(self.page(), "Tier 1 · full-matrix runs", "Tier 2 · full")
        wide = self.between(card, "chart chart-wide", "</svg>")
        bottom = re.search(r'<line class="axis"[^>]*y1="([\d.]+)"', wide).group(1)
        self.assertIn('class="mark pass" cx="44.0" cy="12.0"', wide)
        self.assertIn(f'class="mark fail" cx="588.0" cy="{float(bottom)}"', wide)
        self.assertIn(
            '<polyline class="rate-line" points="44.0,12.0 588.0,186.0 ">', wide
        )
        self.assertIn("0/3 passed · 0.0%", wide)

    def test_points_link_and_both_sizes_hold_the_same_runs(self):
        self.with_runs(
            *[
                self.record(320 + i, base=100, created_at=f"2026-12-0{i + 1}T03:00:00Z")
                for i in range(3)
            ]
        )
        card = self.between(self.page(), "Tier 1 · full-matrix runs", "Tier 2 · full")
        wide = self.between(card, "chart chart-wide", "</svg>")
        narrow = self.between(card, "chart chart-narrow", "</svg>")
        for svg in (wide, narrow):
            self.assertEqual(
                re.findall(r'<a class="p\d+" href="runs/(\d+)-1.html"', svg),
                ["320", "321", "322"],
            )
            self.assertEqual(svg.count('<g class="tip'), 3)
            self.assertIn("#322.1 · PASS", svg)
        self.assertIn('viewBox="0 0 640 220"', wide)
        self.assertIn('viewBox="0 0 360 240"', narrow)

    def test_history_is_one_line_per_run(self):
        self.with_runs(self.cancelled(330, "2026-12-04T09:00:00Z"))
        history = self.page()[self.page().index("Run History") :]
        line = self.between(history, '<details class="run">', "</summary>")
        self.assertIn("#330.1", line)
        self.assertIn("0/3 tests (0 ran)", line)
        self.assertNotIn("<table", line)

    def test_pending_run_is_a_note_not_a_record(self):
        pending = [
            {
                "key": f"{REPO}#400.1",
                "tier": "tier2",
                "run_id": 400,
                "attempt": 1,
                "trigger": "nightly",
                "conclusion": "success",
                "url": f"https://github.com/{REPO}/actions/runs/400",
                "reason": "uploaded but not listed yet",
            }
        ]
        out = Path(self.tmp.name) / "pending"
        render.render(self.history, self.thales, out, generated_at=NOW, pending=pending)
        page = (out / "index.html").read_text()
        card = self.between(page, 'id="tier2"', 'id="thales"')
        self.assertIn(
            "(nightly, success) finished; its evidence is not readable yet", card
        )
        self.assertFalse((out / "runs" / "400-1.html").exists())
        self.assertNotIn("400-1", page)


class LegendTest(RenderCase):
    """Each table of the coverage matrix explains the states it shows, and
    only those; the states keep their meaning."""

    def samples(self):
        "All green, a failure, missing evidence and no history at all."
        green = list(self.history["runs"])
        failed = self.record(200)
        failed["results"][0]["cases"][0].update(verdict="fail", reasons=["boom"])
        failed["results"][0].update(status="fail", passed=0, failed=1)
        failed["status"] = "fail"
        missing = self.record(200)
        _, titlis, rv64 = missing["results"]
        titlis.update(status="incomplete", passed=0, unproven=1)
        titlis["cases"][0].update(verdict="unproven")
        rv64.update(status="missing", cases=None, planned=None, passed=None)
        missing["status"] = "missing"
        return {
            "all green": green,
            "failure": [failed],
            "missing evidence": [missing],
            "empty history": [],
        }

    def tables(self, page):
        "(tier, table, legend states, cell states) of the coverage matrix."
        for tier, end in (("tier1", "panel panel-tier2"), ("tier2", "</section>")):
            panel = self.between(page, f"panel panel-{tier}", end)
            details = self.between(panel, '<details class="more">', "</details>")
            yield (
                tier,
                "overview",
                re.findall(
                    r'class="cell (\w+)"',
                    self.between(panel, "<span>Legend:</span>", "</div>"),
                ),
                re.findall(
                    r'class="mcell (\w+)"',
                    self.between(panel, '<table class="overview">', "</table>"),
                ),
            )
            yield (
                tier,
                "per test",
                re.findall(
                    r'class="cell (\w+)"',
                    self.between(details, '<div class="legend">', "</div>"),
                ),
                re.findall(
                    r'class="cell (\w+)"',
                    self.between(details, '<table class="matrix">', "</table>"),
                ),
            )

    def legends(self, runs):
        self.with_runs(*runs)
        page = self.page()
        found = {}
        for tier, table, legend, cells in self.tables(page):
            with self.subTest(tier=tier, table=table):
                self.assertEqual(
                    legend, [s for s in render.CELLS if s in set(cells)], cells
                )
                for state in legend:  # each state keeps its meaning
                    self.assertIn(f"</span>{render.CELLS[state][1]}</span>", page)
            found[(tier, table)] = legend
        return found

    def test_each_legend_is_the_states_its_table_shows(self):
        for label, runs in self.samples().items():
            with self.subTest(sample=label):
                self.legends(runs)

    def test_samples(self):
        samples = self.samples()
        green = self.legends(samples["all green"])
        self.assertEqual(green[("tier1", "overview")], ["pass"])
        self.assertEqual(green[("tier2", "overview")], ["pass"])
        for legend in green.values():
            self.assertFalse({"fail", "unproven", "missing"} & set(legend))
        self.assertIn("excluded", green[("tier2", "per test")])
        failure = self.legends(samples["failure"])
        self.assertEqual(failure[("tier2", "overview")], ["pass", "fail"])
        self.assertIn("fail", failure[("tier2", "per test")])
        missing = self.legends(samples["missing evidence"])
        self.assertEqual(
            missing[("tier2", "overview")],
            ["pass", "unproven", "missing", "unselected"],
        )
        empty = self.legends(samples["empty history"])
        self.assertEqual(empty[("tier1", "overview")], ["missing", "unselected"])
        self.assertTrue(
            {"missing", "excluded", "na"} <= set(empty[("tier2", "per test")])
        )
        self.assertNotIn("excluded", empty[("tier1", "per test")])

    def test_every_group_shown_has_a_selected_test_and_the_counts_hold(self):
        for label, runs in self.samples().items():
            with self.subTest(sample=label):
                self.with_runs(*runs)
                for m in render.view(self.history, self.thales, generated_at=NOW)[
                    "matrices"
                ]:
                    o = m["overview"]
                    for column, suite in enumerate(o["suites"]):
                        self.assertTrue(
                            any(
                                row["cells"][column]["state"] != "unselected"
                                for row in o["rows"]
                            ),
                            suite,
                        )
                    counted = render.card(m["run"]) if m["run"] else None
                    self.assertEqual(
                        (o["passed"], o["planned"]),
                        (
                            (counted["passed"], counted["planned"])
                            if counted
                            else (0, 0)
                        ),
                    )


class SiteTest(RenderCase):
    "Run pages, data files and what the pages may load."

    def test_nothing_is_loaded_from_elsewhere(self):
        out = self.site()
        for page in [out / "index.html", *sorted((out / "runs").glob("*.html"))]:
            text = page.read_text()
            with self.subTest(page=page.name):
                self.assertNotIn("<script", text)
                self.assertNotIn("<link", text)
                self.assertNotIn("url(", text)
                self.assertNotIn("@import", text)
                for src in re.findall(r'src="([^"]*)"', text):
                    self.assertNotIn(":", src)
                for href in re.findall(r'href="([^"]*)"', text):
                    self.assertTrue(
                        href.startswith(("https://", "#")) or ":" not in href, href
                    )

    def test_records_of_an_earlier_collector_render(self):
        "Records written before the run summary and the unproven count."
        record = self.record(200)
        for key in ("problems", "aggregate"):
            del record[key]
        for result in record["results"]:
            del result["unproven"], result["evidence_version"]
            for case in result["cases"]:
                case.pop("reasons", None)
        self.with_runs(copy.deepcopy(record))
        out = self.site()
        run = (out / "runs" / "200-1.html").read_text()
        self.assertIn("checked by evidence gate v1", run)
        self.assertEqual(json.loads((out / "runs" / "200-1.json").read_text()), record)

    def test_logo_is_the_repository_one(self):
        out = self.site(logo=dashboard.LOGO)
        self.assertEqual(
            (out / "assets" / "openhw-landscape.svg").read_bytes(),
            dashboard.LOGO.read_bytes(),
        )
        self.assertIn(
            'src="assets/openhw-landscape.svg"', (out / "index.html").read_text()
        )
        self.assertIn(
            'src="../assets/openhw-landscape.svg"',
            (out / "runs" / "200-1.html").read_text(),
        )

    def test_run_tables_scroll_and_keep_reasons(self):
        nightly = self.record(200)
        nightly["results"][0]["reasons"] = ["1 test(s) failed"]
        nightly["results"][0]["cases"][0].update(
            verdict="fail", reasons=["5 mismatches in the native tandem YAML"]
        )
        self.with_runs(nightly)
        run = self.page("runs/200-1.html")
        self.assertEqual(
            run.count('<div class="scroll"><table class="wide">'),
            1 + len(nightly["results"]),
        )
        self.assertEqual(
            run.count("<th>Why not PASS</th>"), 1 + len(nightly["results"])
        )
        self.assertIn('<td class="why">1 test(s) failed</td>', run)
        self.assertIn(
            '<td class="why">5 mismatches in the native tandem YAML</td>', run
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

    def test_one_title_on_every_page(self):
        "The home page, its header and footer and the browser title agree."
        name = "CVA6 Github Action Tier CI Dashboard"
        out = self.site()
        index = (out / "index.html").read_text()
        self.assertIn(f"<title>{name}</title>", index)
        for page in [index] + [p.read_text() for p in (out / "runs").glob("*.html")]:
            header = self.between(page, '<header class="navbar">', "</header>")
            footer = self.between(page, "<footer>", "</footer>")
            self.assertIn(f"<span>{name}</span>", header)
            self.assertIn(f"<span>{name} · built by", footer)
            self.assertNotIn("Cook CI", page)
        # A run page keeps its run number in the browser title.
        run = (out / "runs" / "200-1.html").read_text()
        self.assertIn(f"<title>Tier 2 run 200.1 · {name}</title>", run)
        self.assertIn("<h2>Tier 2 run 200, attempt 1</h2>", run)

    def test_modes_and_states_are_shown_as_text(self):
        run = self.page("runs/200-1.html")
        self.assertIn("tandem N/A (self-check)", run)
        self.assertIn("1/1 tests passed (1 executed, 0 failed)", run)
        self.assertIn("instructions compared with Spike", run)
        self.assertIn('<span class="badge pass">pass</span>', run)
        self.assertNotIn("No nightly run collected yet", self.page())


if __name__ == "__main__":
    unittest.main()

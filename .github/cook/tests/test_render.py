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
            re.findall(r"<h3>([^<]*)</h3>", cards),
            ["Tier 1", "Tier 2", "Thales Reference"],
        )
        order = ["Latest Evidence", "Coverage Matrix", "Recent Trends", "Run History"]
        self.assertEqual(sorted(order, key=page.index), order)

    def test_tier2_card_separates_nightly_and_manual(self):
        card = self.between(self.page(), 'id="tier2"', 'id="thales"')
        nightly = self.between(card, "Latest nightly", "Latest manual")
        manual = card[card.index("Latest manual") :]
        self.assertIn('href="runs/200-1.html"', nightly)
        self.assertNotIn("runs/201-1.html", nightly)
        self.assertIn('href="runs/201-1.html"', manual)
        self.assertIn("(subset of the matrix)", manual)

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
        self.assertIn("No nightly run collected yet; the manual run below", card)
        self.assertIn('href="runs/300-1.html"', card)
        panel = self.between(page, "panel panel-tier2", "</section>")
        self.assertIn(
            "No nightly run of the full matrix yet: this is the latest manual one.",
            panel,
        )
        self.assertIn('href="runs/300-1.html"', panel)

    def test_thales_card_keeps_data_and_pipeline_apart(self):
        page = self.page()
        card = self.between(page, 'id="thales"', "Coverage Matrix")
        data = self.between(card, "Reference data", "Latest main pipeline")
        self.assertIn('<span class="badge available">available</span>', data)
        self.assertIn('href="https://ref.example/data/index.json"', data)
        pipeline = card[card.index("Latest main pipeline") :]
        self.assertIn('<span class="badge fail">fail</span>', pipeline)
        self.assertIn('href="https://gitlab.example/p/6"', pipeline)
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
        self.assertEqual(
            page.count("Not enough data for a trend: 1 run of the full matrix"), 2
        )
        self.assertNotIn("<polyline", page)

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
        tier2 = self.between(page, "Tier 2 · 4 runs", "</section>")
        self.assertIn("1 subset run left out", tier2)
        self.assertIn('<polyline class="series-nightly"', tier2)
        self.assertIn('<polyline class="series-manual"', tier2)
        self.assertIn("pass rate, nightly runs", tier2)
        self.assertIn("pass rate, manual runs", tier2)
        self.assertIn('class="fail"><title>pass rate, nightly runs', tier2)
        self.assertIn('<polyline class="series-runner"', tier2)
        self.assertIn('<polyline class="series-wall"', tier2)
        self.assertIn("tests passed / tests planned", tier2)
        values = self.between(tier2, "Values (4 runs)", "</table>")
        self.assertEqual(
            re.findall(r'href="runs/(\d+)-1.html"', values),
            ["303", "302", "301", "300"],
        )
        self.assertIn(
            '<td>nightly</td><td><span class="badge fail">fail</span>', values
        )
        tier1_card = self.between(page, "Tier 1 · 20 runs", "Tier 2 · 4 runs")
        rate = self.between(tier1_card, "pass rate", "</svg>")
        self.assertEqual(rate.count("<circle"), 20)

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

    def test_reference_and_exclusions_are_explained(self):
        page = self.page()
        details = self.between(page, 'id="thales-details"', 'id="exclusions"')
        self.assertIn("Our tier tests not passing there: mcause_warl_0 (fail)", details)
        self.assertIn(
            "Not observed in this reference pipeline for this target: rv32ui-p-sub_0",
            details,
        )
        self.assertNotIn("Not run there", page)
        exclusions = page[page.index('id="exclusions"') :]
        self.assertIn("<td>mcause_warl</td><td>profile_rva20s64</td>", exclusions)
        self.assertIn("<td>test software</td><td>pending confirmation</td>", exclusions)
        self.assertIn(
            "<td>rv32mi-p-ma_fetch</td><td>fpga_linux_cv32a6</td>", exclusions
        )

    def test_unavailable_reference_still_renders(self):
        def down(url, _limit):
            raise OSError("connection refused")

        reference = thales.reference(["summit_titlis"], {}, now=NOW, read=down)
        page = self.page(reference=reference)
        card = self.between(page, 'id="thales"', "Coverage Matrix")
        self.assertIn("<h3>Thales Reference</h3>", card)
        self.assertIn('<span class="badge unavailable">unavailable</span>', card)
        self.assertIn(f'href="{thales.DEFAULT_BASE}/index.json"', card)
        self.assertIn("Not known: the reference data could not be read.", card)
        self.assertIn('id="tier2"', page)

    def test_empty_history_renders(self):
        self.history = collect.empty_history(REPO, [])
        page = self.page()
        for text in (
            "No completed Tier 1 run collected yet.",
            "No nightly run collected yet.</div>",
            "No manual run collected yet.",
            "No run of the full Tier 1 matrix collected yet",
            "No run of the full Tier 2 matrix collected yet",
        ):
            self.assertIn(text, page)
        self.assertEqual(page.count("Not enough data for a trend: 0 runs"), 2)
        self.assertEqual(page.count("No completed run collected yet."), 2)

    def test_old_nightly_is_flagged(self):
        page_now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        out = Path(self.tmp.name) / "late"
        render.render(self.history, self.thales, out, generated_at=page_now)
        self.assertIn(
            "The latest nightly run is older than", (out / "index.html").read_text()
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

    def test_modes_and_states_are_shown_as_text(self):
        run = self.page("runs/200-1.html")
        self.assertIn("<title>Tier 2 run 200.1 · CVA6 Cook CI</title>", run)
        self.assertIn("tandem N/A (self-check)", run)
        self.assertIn("1/1 tests passed (1 executed, 0 failed)", run)
        self.assertIn("instructions compared with Spike", run)
        self.assertIn('<span class="badge pass">pass</span>', run)
        self.assertNotIn("No nightly run collected yet", self.page())


if __name__ == "__main__":
    unittest.main()

# SPDX-License-Identifier: Apache-2.0
"""Boundary cases for the local display experiment."""
from pathlib import Path
import tempfile
import unittest

import test_dashboard_samples as s
import axi24_archive
import display_review
import offline
import json


class DisplayTest(unittest.TestCase):
    def job(self):
        names = ["Record source", "Prepare tools", "Run the native Hello",
                 "Run the selected Thales cases on this model"]
        statuses = ["success", "failure", "skipped", "skipped"]
        return dict(id=27, html_url="run/job/27", conclusion="failure",
                    steps=[dict(name=k, conclusion=v) for k, v in zip(names, statuses)])

    def test_setup_requires_both_skips_and_recorded_source(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / "run"
            result = axi24_archive.preparation(self.job(), "run", base)
            self.assertEqual(result["job"], 27)
            self.assertNotIn("403", result["reason"])
            for index in range(4):
                job = self.job()
                job["steps"][index]["conclusion"] = "cancelled"
                with self.assertRaises(ValueError):
                    axi24_archive.preparation(job, "run", base)

    def test_missing_steps_are_not_skips(self):
        job = self.job()
        job["steps"].pop()
        with self.assertRaises(KeyError):
            axi24_archive.preparation(job, "run", Path("."))

    def test_pinned_sample_isolated_from_new_matrix(self):
        runs = [dict(meta=dict(key=str(i), full=i == 2)) for i in range(3)]
        self.assertEqual(offline.sample_runs(runs, ["0", "1"]), runs[:2])
        for bad in [None, [], ["0", "2"], ["0", "0"], ["77"]]:
            with self.assertRaises(ValueError):
                offline.sample_runs(runs, bad)

    def test_not_run_and_missing_are_disjoint(self):
        cases = [dict(state=k, ran=k in ("pass", "fail")) for k in
                 ("pass", "fail", "not-run", "no-evidence", "unproven", "cancelled")]
        stats = offline.totals(cases)
        self.assertEqual([stats[k] for k in ("planned", "ran", "passed", "failed",
                                              "not_run", "missing", "pending")],
                         [6, 2, 1, 1, 1, 1, 1])

    def test_tamper_and_unsafe_input(self):
        with self.assertRaises(ValueError):
            display_review.unpack(b"{}", "0" * 64)
        for text in ("/Users/secret", "https://invalid.invalid/",
                     "javascript:alert(1)", "../a", "file:///x", "a@b.c"):
            with self.assertRaises(ValueError):
                display_review.inspect(dict(url=text))

    def test_release_floor_and_pin(self):
        h = json.dumps(s.history_of(s.SAMPLES["C1"])).encode()
        display_review.history_guard(h, h, display_review.sha(h), 1)
        for digest, floor in ((display_review.sha(h), 30), ("0"*64, 1)):
            with self.assertRaises(ValueError):
                display_review.history_guard(h, h, digest, floor)

    def test_missing_config_is_not_guessed(self):
        meta = axi24_archive.config({}, "a"*40, "target")
        self.assertFalse(meta["url"])
        self.assertIn("unavailable", meta["name"])

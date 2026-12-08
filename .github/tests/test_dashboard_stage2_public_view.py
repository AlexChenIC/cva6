# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from dashboard_stage2_public_view import public_view


class Stage2PublicViewTest(unittest.TestCase):
    def test_only_the_requested_homepage_elements_change(self):
        private = "https://gitlab.thales-invia.fr/riscv-ci/cva6-github/-/pipelines/12345"
        public = "https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/#r=12345"
        details = '<a class="btn" href="#thales-details">Details</a>'
        bottom = ('<section aria-label="Reference and exclusions"><h2>Reference and Exclusions</h2>'
                  '<details id="thales-details">Thales Reference details</details>'
                  '<section><details id="exclusions">Tier 2 exclusions</details></section></section>')
        card = (f'<article id="thales"><a href="{private}">#12345</a>\n'
                f'<a href="data/index.json">source</a>{details}'
                f'<a class="btn" href="{private}">View pipeline &rarr;</a></article>')
        rest = ('<section><details>Per-test exclusions</details>'
                '<svg viewBox="0 0 42 13"><a href="run.html">point</a></svg></section>')
        source = '<!doctype html>\n' + card + rest + bottom + '<footer>footer</footer>'
        expected = '<!doctype html>\n' + card.replace(private, public).replace(details, '') + rest + '<footer>footer</footer>'
        self.assertEqual(public_view(source), expected)
        self.assertEqual(public_view(expected), expected)

    def test_unavailable_reference_has_no_fabricated_pipeline(self):
        source = '<article id="thales">Data unavailable<a href="#thales-details">Details</a></article>'
        self.assertEqual(public_view(source), '<article id="thales">Data unavailable</article>')

    def test_links_outside_the_card_are_untouched(self):
        source = '<article><a href="https://gitlab.thales-invia.fr/riscv-ci/cva6-github/-/pipelines/8">Job</a></article>'
        self.assertEqual(public_view(source), source)

    def test_matrix_keeps_excluded_glyph_and_reason_without_a_dead_link(self):
        source = '<td><a class="cell excluded" href="#exclusions" title="A &amp; B excluded">&#8856;</a></td>'
        expected = '<td><span class="cell excluded" title="A &amp; B excluded">&#8856;</span></td>'
        self.assertEqual(public_view(source), expected)

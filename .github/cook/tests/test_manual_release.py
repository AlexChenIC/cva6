# SPDX-License-Identifier: Apache-2.0
"""Manual display integrity independent of the private ZIP archives."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import manual_display as manual
import public_gate


class ManualRelease(unittest.TestCase):
    def setUp(self):
        self.raw = manual.FILE.read_bytes()

    def test_pinned_projection(self):
        self.assertEqual(manual.digest(self.raw), manual.SNAPSHOT)
        view = manual.decode(self.raw, {})
        full = view["runs"][5]
        self.assertEqual(full["meta"]["key"], "49323565525.1")
        self.assertEqual(full["started"], 23)
        self.assertEqual(full["setup"][0]["target"], "fpga_linux_cv32a6")
        self.assertEqual(full["ports"]["counts"], {"pass": 963, "fail": 36, "not-run": 82})
        self.assertEqual(full["failures"]["known"], 36)
        self.assertEqual(view["coverage"]["ports"]["counts"], {"pass": 1043, "fail": 38})
        self.assertNotIn(full["meta"]["key"], view["coverage"]["contributors"])

    def test_two_full_dispatches_are_independent(self):
        view = manual.decode(self.raw, {})
        first, current = view["runs"][5:]
        self.assertEqual(current["meta"]["key"], "49386004271.1")
        self.assertEqual(current["meta"]["sha"], "12a9aeaf78a0fed077862faf6b1aadd7a7b6bd14")
        self.assertEqual(current["meta"]["sha"], first["meta"]["sha"])
        self.assertEqual(current["started"], 24)
        self.assertEqual(current["state"], "fail")
        self.assertEqual(current["hello"]["counts"], {"pass": 24})
        self.assertEqual(current["ports"]["counts"], {"pass": 1043, "fail": 38})
        self.assertEqual(current["failures"], {"known": 38, "new": 0, "changed": 0})
        self.assertFalse(current["setup"])
        self.assertEqual(view["coverage"]["contributors"], [r["meta"]["key"] for r in view["runs"][:5]])

        def by_id(run):
            return {c["id"]: c for row in run["rows"] for c in row["ports"]}

        before, after, sample = map(by_id, (first, current, view["coverage"]))
        self.assertEqual(len(after), 1081)
        self.assertEqual(before.keys(), after.keys())
        self.assertEqual(after.keys(), sample.keys())
        for key, case in after.items():
            self.assertTrue(case["ran"])
            self.assertTrue(case["url"].startswith(current["meta"]["url"] + "/artifacts/"))
            self.assertNotEqual(case["url"], sample[key]["url"])
            self.assertNotEqual(case["url"], before[key]["url"])
            if case["state"] == "fail":
                self.assertEqual(case["classification"], "known")
                self.assertTrue(case["note"])

    def test_reviewed_ids_and_dispatches_are_immutable(self):
        for mutation in ("omit-first", "omit-last", "wrong-attempt", "move-artifact", "rename"):
            d = json.loads(self.raw)
            last = d["runs"][-1]
            if mutation == "omit-first":
                del d["runs"][5]
            elif mutation == "omit-last":
                d["runs"].pop()
            elif mutation == "wrong-attempt":
                last["key"] = "49386004271.2"
            elif mutation == "move-artifact":
                last["rows"]["fpga_linux_cv32a6"]["ports"] = 9999
            else:
                d["targets"]["fpga_linux_cv32a6"]["plan"][0][0] = "base/changed/0"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                manual.decode(json.dumps(d).encode(), {})

    def test_pinned_bytes_required_before_decode(self):
        with patch.object(manual, "FILE") as f:
            f.read_bytes.return_value = self.raw + b" "
            with self.assertRaisesRegex(ValueError, "unreviewed"):
                manual.load({})

    def test_dispatch_must_not_appear_in_official_history(self):
        with self.assertRaisesRegex(ValueError, "dispatch identity"):
            manual.decode(self.raw, {"AlexChenIC/cva6#49323565525.1"})

    def test_schema_even_with_recomputed_digest(self):
        for k, v in (("schema", True), ("event", "schedule"), ("workflow", "../fake.yml"),
                     ("repository", "owner/fork"), ("private", "debug"), ("reference", 0)):
            data = json.loads(self.raw)
            data[k] = v
            with self.subTest(field=k), self.assertRaises(ValueError):
                manual.decode(json.dumps(data).encode(), {})
        with self.assertRaisesRegex(ValueError, "duplicate JSON"):
            manual.decode(b'{"schema":1,' + self.raw[1:], {})

    def test_no_backfill_or_arbitrary_diagnostics(self):
        for change in ("setup", "result", "diagnostic", "status", "link", "missing", "pin", "config"):
            d = json.loads(self.raw)
            r = d["runs"][5]
            row = r["rows"]["fpga_linux_cv32a6"]
            if change == "setup":
                row["hello_result"] = "pass"
            elif change == "result":
                row["results"] = "P" * len(row["results"])
            elif change == "diagnostic":
                fail = next(x["failures"] for x in r["rows"].values() if x["failures"])
                next(iter(fail.values()))[1] = "https://example.invalid"
            elif change == "status":
                r["conclusion"] = "success"
            elif change == "link":
                row["ports"] = "123/../../secret"
            elif change == "missing":
                del r["rows"]["fpga_linux_cv32a6"]
            elif change == "pin":
                r["sha"] = r["sha"][:8]
            else:
                next(iter(d["configurations"][r["sha"]].values()))[0] = "<b>unsafe</b>"
            with self.subTest(change=change), self.assertRaises(ValueError):
                manual.decode(json.dumps(d).encode(), {})

    def test_public_page(self):
        for text in ('<img src="//unknown">', '<script>', '<img onerror="x">',
                     '<a href="javascript:1">', '<a href="file:///private/x">',
                     '<a href="https://github.com/elsewhere/cva6/actions/runs/1">',
                     '<div id="a"><span id="a">', '<iframe>', '<a ping="track">'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                public_gate.Page().feed(text)
        for text in ('/Users/example', 'github_pat_test', 'user@example.invalid', '@import x'):
            with self.assertRaises(ValueError):
                public_gate.safe(text)

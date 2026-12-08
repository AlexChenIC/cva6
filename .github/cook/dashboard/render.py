# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Render the tier history and the Thales reference as a static site.

The index follows the earlier tier dashboard: three summary cards (Tier 1,
Tier 2, Thales Reference), then the coverage matrix of the tests, the recent
trends and the run history. Statuses are the ones the history holds, judged
by regression_summary.py: the site adds no judgement of its own, and GitHub
results and the Thales reference are never combined.

The native Hello smokes of a Tier 2 run (the original hello-world on a
target's TestHarness, RTL only, never a Spike comparison) are shown in their
own table: pass rates, trends, the coverage matrix and the test counts of the
cards are about the regressions only.

The Thales ports of a Tier 2 run (the tests Thales pipeline 66508 passed on a
target, frozen in thales_port.json, run on that target's TestHarness) are
shown in a 24-row coverage table of their own, with their own trend series
("AXI24 port"); diagnostic items are listed apart. A Thales result is only a
reference beside the fork's: it is never counted as a fork PASS, and the
regression rates keep their denominator.

The site has no script and loads nothing from elsewhere. Every value from the
history or the reference is escaped, and only https links are emitted.
"""

# pylint: disable=too-many-lines
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import shutil
import sys

import jinja2
import markupsafe
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# pylint: disable=wrong-import-position
from prepare_testlists import (
    DIAG_MODE,
    NATIVE_HELLO,
    NATIVE_HELLO_MODE,
    PK_STAGE,
    PORT_MODE,
    REGRESSION_CONFIG,
    THALES_PORT,
    TIER2_EXCLUSIONS,
)
from regression_summary import planned_tests

TEMPLATES = Path(__file__).resolve().parent / "templates"
# What Thales ran on each AXI target and what the ports do not reproduce, by
# category: a reference, generated from the inventory the ports were frozen
# from, never a verdict.
COVERAGE = json.loads(
    (Path(__file__).resolve().parents[1] / "thales_coverage.json").read_text(
        encoding="utf-8"
    )
)
# The public report of a Thales pipeline, where the published pages link: the
# pipeline itself is on Thales's own GitLab, which readers of the fork's pages
# cannot open. The frozen data keep the pipeline URL they were taken from.
THALES_PUBLIC_REPORT = "https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/#r="
PORT_SOURCE = {
    **COVERAGE["source"],
    "report_url": f"{THALES_PUBLIC_REPORT}{COVERAGE['source']['pipeline']}",
}
PORT_MODES = (PORT_MODE, DIAG_MODE)
LOGO_NAME = "openhw-landscape.svg"
SECTIONS = (("tier1", "Tier 1"), ("tier2", "Tier 2"), ("thales", "Thales Reference"))
GOOD = {"pass", "available"}
NIGHTLY_STALE_HOURS = 48
REPOSITORY = re.compile(r"[\w.-]+/[\w.-]+")
TREND_RUNS = 20
HISTORY_RUNS = 20
TRIGGERS = {"nightly": "nightly", "manual": "manual", "push": "push"}
TRIGGERS["pull_request"] = "pull request"
# riscv-tests names give the XLEN and, for user tests, the extension: rv32ua-...
RISCV_TEST = re.compile(r"rv(?P<xlen>32|64)(?:[ums](?P<ext>[a-z]))?-")
# Cells of the coverage matrix, in the order of its legend.
CELLS = {
    "pass": ("✓", "passed"),
    "fail": ("✗", "failed"),
    "unproven": ("!", "ran, evidence incomplete"),
    "missing": ("?", "selected, no evidence"),
    "excluded": ("⊘", "excluded, see the reason"),
    "na": ("·", "not applicable to this target"),
    "unselected": ("–", "not selected"),
}


def https(url):
    "`url` if it is an https URL, else an inert link."
    if isinstance(url, str) and re.fullmatch(r"https://[^\s\"'<>]+", url):
        return url
    return "#"


def short(sha):
    return (
        sha[:8] if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) else "-"
    )


def moment(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def when(value):
    "UTC date and time of an ISO 8601 timestamp."
    found = moment(value)
    return (
        found.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if found else "-"
    )


def duration(seconds):
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0:
        return "-"
    whole, rest = divmod(seconds, 60)
    return f"{whole} min {rest:02d} s" if whole else f"{rest} s"


def minutes(seconds):
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
        return "-"
    return f"{seconds / 60:.0f} min"


def number(value):
    if not isinstance(value, int) or isinstance(value, bool):
        return "-"
    return f"{value:,}".replace(",", " ")


def wall_seconds(record):
    "Wall clock of a run: from its creation to its last update."
    start, end = moment(record.get("created_at")), moment(record.get("updated_at"))
    if start is None or end is None or end < start:
        return None
    return int((end - start).total_seconds())


def commit_url(record, field="dut_sha"):
    """Link to the commit the run tested, never to another one: the commit of
    a scheduled launcher (head_sha) is not the tested commit."""
    repo = record.get("repository")
    sha = record.get(field)
    if isinstance(repo, str) and REPOSITORY.fullmatch(repo) and short(sha) != "-":
        return f"https://github.com/{repo}/commit/{sha}"
    return "#"


def permalink(record):
    "Relative path of a run page; run and attempt are integers only."
    run, attempt = record.get("run_id"), record.get("attempt")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (run, attempt)):
        raise ValueError("history record without integer run and attempt")
    return f"runs/{run}-{attempt}"


def anchor(target):
    return "t-" + re.sub(r"[^A-Za-z0-9_-]", "-", str(target))


def base_name(test):
    "A test instance without its iteration suffix: rv32ui-p-add_0 -> rv32ui-p-add."
    return re.sub(r"_\d+$", "", str(test))


def target_isa(target):
    "Base ISA letters and XLEN of a target, from config/target/TARGET/isa.yml."
    try:
        march = yaml.safe_load(
            (Path("config") / "target" / target / "isa.yml").read_text(encoding="utf-8")
        )["march"]
    except (OSError, TypeError, KeyError, yaml.YAMLError):
        return None
    found = re.match(r"rv(32|64)([a-z]+)", str(march))
    return (found.group(1), set(found.group(2))) if found else None


def applicable(test, isa):
    "False only when a riscv-tests name shows that `isa` cannot run the test."
    found = RISCV_TEST.match(base_name(test))
    if isa is None or found is None:
        return True
    xlen, letters = isa
    return found.group("xlen") == xlen and (found.group("ext") or "i") in letters


def targets():
    "Tier targets in Tier 1 order, with their planned tests per tier."
    profiles = REGRESSION_CONFIG["profiles"]
    order = [profiles[p]["target"] for p in REGRESSION_CONFIG["tiers"]["tier1"]]
    out = {target: {"target": target} for target in order}
    for tier, names in REGRESSION_CONFIG["tiers"].items():
        for profile in names:
            config = profiles[profile]
            out[config["target"]][tier] = {
                "profile": profile,
                "mode": "live Spike" if config["tandem_enabled"] else "self-check",
                "planned": sum(s["enabled"] for s in config["suites"].values()),
                "suites": list(config["suites"]),
            }
    return list(out.values())


def shown(record):
    """A copy of a history record with the fields an earlier collector did not
    write: no problems, no run summary, no unproven count, no case reasons.
    Results without an evidence version were checked by evidence gate v1."""
    record = copy.deepcopy(record)
    record.setdefault("problems", [])
    record.setdefault("aggregate", None)
    record.setdefault("hello", None)
    record.setdefault("ports", None)
    # Native Hello smokes and Thales ports apart: `results` are the
    # regressions, as before.
    results = record.get("results") or []
    record["hello_results"] = [r for r in results if r.get("mode") == NATIVE_HELLO_MODE]
    record["port_results"] = [r for r in results if r.get("mode") in PORT_MODES]
    record["results"] = [
        r for r in results if r.get("mode") not in (NATIVE_HELLO_MODE, *PORT_MODES)
    ]
    for result in record.get("results") or []:
        result.setdefault("unproven", 0 if result.get("planned") is not None else None)
        result.setdefault("evidence_version", 1 if result.get("cases") else None)
        for case in result.get("cases") or []:
            case.setdefault("reasons", [])
    return record


def latest(runs, **match):
    return next(
        (r for r in runs if all(r.get(key) == value for key, value in match.items())),
        None,
    )


def exclusion_for(target, test):
    return next(
        (
            e
            for e in TIER2_EXCLUSIONS
            if target in e["targets"] and e["test"] == base_name(test)
        ),
        None,
    )


def matrix(tier, label, run, columns):
    """Coverage of one tier, from one run: a row per test, a cell per target."""
    profiles = REGRESSION_CONFIG["profiles"]
    rows, groups = {}, {}
    cells = {}
    heads = []
    for target in columns:
        profile = next(
            p
            for p in REGRESSION_CONFIG["tiers"][tier]
            if profiles[p]["target"] == target
        )
        result = next(
            (r for r in (run or {}).get("results") or [] if r.get("target") == target),
            None,
        )
        cases = (result or {}).get("cases")
        if cases:
            planned = [(c.get("suite"), c.get("test"), c) for c in cases]
        else:
            planned = [
                (suite, test, None)
                for suite, tests in planned_tests(profile).items()
                for test in tests
            ]
        for suite, test, case in planned:
            key = base_name(test)
            if key not in rows:  # one row per test, in the first suite naming it
                rows[key] = suite
                groups.setdefault(suite, []).append(key)
            if case is not None:
                state = (
                    case.get("verdict")
                    if case.get("verdict") in ("pass", "fail", "unproven", "missing")
                    else "missing"
                )
                detail = "; ".join(case.get("reasons") or []) or CELLS[state][1]
            else:
                state = "missing"
                detail = (
                    f"selected; {result['status']}, no test evidence"
                    if result
                    else "selected; no run of this target"
                )
            cells[(key, target)] = (state, detail)
        heads.append(
            {
                "target": target,
                "mode": (
                    "live Spike"
                    if profiles[profile]["tandem_enabled"]
                    else "self-check"
                ),
                "result": result,
                "planned": len(planned),
            }
        )
    excluded = "Excluded from Tier 2"
    if tier == "tier2":
        for exclusion in TIER2_EXCLUSIONS:
            if exclusion["test"] not in rows:
                rows[exclusion["test"]] = excluded
                groups.setdefault(excluded, []).append(exclusion["test"])
    body = []
    for suite, names in groups.items():
        lines = []
        for name in names:
            line = []
            for target in columns:
                state, detail = cells.get((name, target), (None, None))
                exclusion = exclusion_for(target, name) if tier == "tier2" else None
                if state is None and exclusion:
                    state, detail = (
                        "excluded",
                        f"{exclusion['cause']}: {exclusion['reason']}",
                    )
                elif state is None and not applicable(name, target_isa(target)):
                    state, detail = "na", "the target's ISA cannot run this test"
                elif state is None:
                    state, detail = "unselected", "not selected for this tier"
                glyph, meaning = CELLS[state]
                line.append(
                    {
                        "state": state,
                        "glyph": glyph,
                        "title": f"{target} / {name}: {meaning}. {detail}",
                        "link": (
                            f"{permalink(run)}.html#{anchor(target)}"
                            if run and state in ("pass", "fail", "unproven", "missing")
                            else ("#exclusions" if state == "excluded" else None)
                        ),
                    }
                )
            lines.append({"test": name, "cells": line})
        body.append({"suite": suite, "rows": lines})
    return {
        "tier": tier,
        "label": label,
        "run": run,
        "columns": heads,
        "groups": body,
        "legend": legend(
            cell for group in body for line in group["rows"] for cell in line["cells"]
        ),
    }


def legend(cells):
    "The states of the cells a table shows, in the order of CELLS."
    shown_states = {cell["state"] for cell in cells}
    return [state for state in CELLS if state in shown_states]


def trend_point(record, planned_by_target):
    """Pass rate and times of one run of the full matrix.

    The rate is passed / planned test instances over every target, and only
    for a run whose targets all ended with a verdict on every planned test:
    a cancelled run, a target without evidence or tests that did not run
    have no rate (`why` says why), never a rate of 0%. A run that ran every
    test and passed none keeps its 0%.
    """
    planned = passed = 0
    why = (
        record.get("status")
        if record.get("status") in ("cancelled", "skipped")
        else None
    )
    results = record.get("results") or []
    for target, count in planned_by_target.items():
        result = next((r for r in results if r.get("target") == target), None)
        tests = (result or {}).get("planned")
        if not isinstance(tests, int) or isinstance(tests, bool):
            planned += count
            why = why or (
                f"{target}: {result.get('status')}, no test evidence"
                if result
                else f"{target} did not run"
            )
            continue
        planned += tests
        passed += result.get("passed") or 0
        if result.get("status") not in ("pass", "fail"):
            why = why or f"{target}: {result.get('status')}"
        elif (
            result.get("executed"),
            result.get("unproven") or 0,
            result.get("missing") or 0,
        ) != (tests, 0, 0):
            why = (
                why
                or f"{target}: {result.get('executed')}/{tests} tests with a verdict"
            )
    rated = why is None and planned > 0
    wall = wall_seconds(record)
    return {
        "record": record,
        "trigger": record.get("trigger"),
        "status": record.get("status"),
        "planned": planned,
        "passed": passed,
        "rate": 100.0 * passed / planned if rated else None,
        "wall": wall / 60 if rated and wall else None,
        "runner": record.get("runner_seconds"),
        "why": why,
    }


def scale(values, top):
    "A round upper bound of a chart axis."
    high = max([v for v in values if v is not None] + [top])
    for step in (10, 20, 30, 60, 90, 120, 180, 240, 360):
        if high <= step:
            return step
    return int(high / 60 + 1) * 60


def segments(coords):
    "Runs of consecutive coordinates without a gap (None)."
    out, line = [], []
    for point in coords:
        if point is None:
            if line:
                out.append(line)
            line = []
        else:
            line.append(point)
    if line:
        out.append(line)
    return out


# Geometry of the two renderings of a trend chart: wide for desktops, narrow
# for phones, so that its text keeps about 11 px without zooming.
CHART_SIZES = {
    "wide": {"width": 640, "height": 220, "left": 44, "right": 52, "top": 12},
    "narrow": {"width": 360, "height": 240, "left": 38, "right": 44, "top": 12},
}
TIP = {"width": 196, "height": 66}


def chart_ends(points):
    "The x-axis end labels: dates, or times of day when both ends share a date."
    if not points:
        return "", ""
    first, last = (when(p["record"].get("created_at")) for p in (points[0], points[-1]))
    if first[:10] == last[:10] != "-":
        return first[:16], last[11:16] + " UTC"
    return first[:10], last[:10]


def trend_chart(points, size):
    """One chart of a series: pass rate (left axis, 0-100 %, solid line and
    fill) and wall clock (right axis, minutes, dashed line). Lines break at
    runs without a rate; those get a marker under the axis instead."""
    box = CHART_SIZES[size]
    width, height = box["width"], box["height"]
    left, right, top = box["left"], width - box["right"], box["top"]
    bottom = height - 34
    inner_w, inner_h = right - left, bottom - top
    wall_top = scale([p["wall"] for p in points], 10)
    step = inner_w / max(len(points) - 1, 1)

    def x_of(index):
        return round(left + (index * step if len(points) > 1 else inner_w / 2), 1)

    def y_of(value, top_value):
        return round(top + inner_h * (1 - value / top_value), 1)

    marks = []
    for index, point in enumerate(points):
        x = x_of(index)
        rate_y = y_of(point["rate"], 100) if point["rate"] is not None else None
        wall_y = y_of(point["wall"], wall_top) if point["wall"] is not None else None
        anchor_y = rate_y if rate_y is not None else bottom + 9
        tip_x = x - 10 - TIP["width"] if x - 10 - TIP["width"] >= 2 else x + 10
        tip_y = min(max(anchor_y - TIP["height"] / 2, 2), height - TIP["height"] - 2)
        marks.append(
            {
                "point": point,
                "x": x,
                "rate_y": rate_y,
                "wall_y": wall_y,
                "gap_y": bottom + 9,
                "tip_x": round(tip_x, 1),
                "tip_y": round(tip_y, 1),
            }
        )
    rate = segments(
        [(m["x"], m["rate_y"]) if m["rate_y"] is not None else None for m in marks]
    )
    wall = segments(
        [(m["x"], m["wall_y"]) if m["wall_y"] is not None else None for m in marks]
    )
    ends = chart_ends(points)
    return {
        "size": size,
        "width": width,
        "height": height,
        "left": left,
        "right": right,
        "top": top,
        "bottom": bottom,
        "rate_ticks": [(y_of(v, 100), v) for v in (0, 25, 50, 75, 100)],
        "wall_ticks": [(y_of(v, wall_top), v) for v in (0, wall_top / 2, wall_top)],
        "rate_lines": [line for line in rate if len(line) > 1],
        "wall_lines": [line for line in wall if len(line) > 1],
        "fills": [
            line + [(line[-1][0], bottom), (line[0][0], bottom)]
            for line in rate
            if len(line) > 1
        ],
        "marks": marks,
        "first": ends[0],
        "last": ends[1],
    }


def trends(tier, label, runs):
    """Pass rate and wall clock of the latest runs of the full matrix, oldest
    first; for Tier 2 the nightly and manual runs are separate series, never
    joined by a line."""
    profiles = REGRESSION_CONFIG["profiles"]
    planned = {
        profiles[p]["target"]: sum(s["enabled"] for s in profiles[p]["suites"].values())
        for p in REGRESSION_CONFIG["tiers"][tier]
    }
    full = [r for r in runs if r.get("matrix") == "full"]
    if tier == "tier2":
        groups = [
            ("nightly", "Nightly", [r for r in full if r.get("trigger") == "nightly"]),
            ("manual", "Manual", [r for r in full if r.get("trigger") == "manual"]),
        ]
    else:
        groups = [("all", "All triggers", full)]
    series = []
    for key, name, records in groups:
        points = [trend_point(r, planned) for r in reversed(records[:TREND_RUNS])]
        series.append(
            {
                "key": key,
                "name": name,
                "count": len(points),
                "rated": sum(p["rate"] is not None for p in points),
                "charts": [trend_chart(points, size) for size in CHART_SIZES],
                "points": list(reversed(points)),
            }
        )
    shown_series = next((s for s in series if s["count"]), series[0])
    return {
        "tier": tier,
        "label": label,
        "scope": "full-matrix runs",
        "series": series,
        "default": shown_series["key"],
        "subsets": sum(1 for r in runs[: TREND_RUNS * 2] if r.get("matrix") != "full"),
    }


# Severity of test states, worst first: the state a group of tests shows.
WORST = ("fail", "unproven", "missing", "pass")


def overview(tier, run, columns):
    """Targets x suite groups of one run, as the earlier dashboard showed
    configurations x test suites: each cell the worst state of its tests and
    how many passed, so that one failing test is never hidden by others."""
    profiles = REGRESSION_CONFIG["profiles"]
    names = REGRESSION_CONFIG["tiers"][tier]
    suites = []
    for profile in names:
        suites += [s for s in profiles[profile]["suites"] if s not in suites]
    rows = []
    for target in columns:
        profile = next(p for p in names if profiles[p]["target"] == target)
        result = next(
            (r for r in (run or {}).get("results") or [] if r.get("target") == target),
            None,
        )
        cases = (result or {}).get("cases")
        if cases:
            plan = {}
            for case in cases:
                plan.setdefault(case.get("suite"), []).append(case)
            suites += [s for s in plan if s not in suites]
        else:
            plan = {s: [None] * len(t) for s, t in planned_tests(profile).items()}
        cells = {}
        for suite, tests in plan.items():
            known = [c for c in tests if c is not None]
            passed = sum(c.get("verdict") == "pass" for c in known)
            proven = result is not None and result.get("status") in (
                "pass",
                "fail",
                "incomplete",
            )
            if not known or not proven:
                state = "missing"
                why = (
                    f"{result['status']}, no test evidence"
                    if result
                    else "no run of this target"
                )
            else:
                state = next(
                    s
                    for s in WORST
                    if s == "pass" or any(c.get("verdict") == s for c in known)
                )
                bad = [c for c in known if c.get("verdict") != "pass"]
                why = (
                    "not passing: "
                    + ", ".join(
                        f"{base_name(c.get('test'))} ({c.get('verdict')})"
                        for c in bad[:8]
                    )
                    + (f" and {len(bad) - 8} more" if len(bad) > 8 else "")
                    if bad
                    else "all passed"
                )
            cells[suite] = {
                "state": state,
                "glyph": CELLS[state][0],
                "count": f"{passed if known and proven else '-'}/{len(tests)}",
                "title": f"{target} / {suite}: {passed if known and proven else '-'}"
                f" of {len(tests)} passed; {why}",
                "link": f"{permalink(run)}.html#{anchor(target)}" if run else None,
            }
        rows.append(
            {
                "target": target,
                "mode": (
                    "live Spike"
                    if profiles[profile]["tandem_enabled"]
                    else "self-check"
                ),
                "result": result,
                "cells": cells,
            }
        )
    # A test group is shown when a target selects a test of it in this run.
    suites = [s for s in suites if any(s in row["cells"] for row in rows)]
    for row in rows:
        row["cells"] = [
            row["cells"].get(suite)
            or {
                "state": "unselected",
                "glyph": CELLS["unselected"][0],
                "count": "",
                "title": f"{row['target']} / {suite}: not selected for this tier",
                "link": None,
            }
            for suite in suites
        ]
    counted = card(run) if run else {"passed": 0, "planned": 0}
    return {
        "suites": suites,
        "rows": rows,
        "legend": legend(cell for row in rows for cell in row["cells"]),
        "passed": counted["passed"],
        "planned": counted["planned"],
    }


def hello_counts(run):
    """The native Hello smokes of a run: how many of its planned targets
    passed, of how many, and whether the plan was all of them."""
    hello = run.get("hello") or {}
    results = run.get("hello_results") or []
    if not hello and not results:
        return None
    planned = hello.get("planned")
    return {
        "passed": sum(r.get("status") == "pass" for r in results),
        "planned": len(planned) if isinstance(planned, list) else len(results),
        "scope": hello.get("scope") or "subset",
        "of": hello.get("of") or len(NATIVE_HELLO),
        "runner_seconds": hello.get("runner_seconds"),
        "bad": [
            {
                "target": r.get("target"),
                "status": r.get("status"),
                "reason": next(iter(r.get("reasons") or []), None),
            }
            for r in results
            if r.get("status") != "pass"
        ],
    }


def hello_table(run):
    """The 24 native Hello targets in batch order, with the result of `run`
    for those it planned; the others are shown as not selected."""
    if run is None:
        return None
    results = {r.get("target"): r for r in run.get("hello_results") or []}
    planned = (run.get("hello") or {}).get("planned")
    planned = set(planned) if isinstance(planned, list) else set(results)
    rows = [
        (
            hello_row(results[target])
            if target in results
            else {
                "target": target,
                "spec": spec,
                "selected": target in planned,
                "result": None,
                "hello": hello_facts(None),
            }
        )
        for target, spec in NATIVE_HELLO.items()
    ]
    return {"run": run, "rows": rows, "counts": hello_counts(run)}


# What the collector keeps of a native Hello case (collect.light_hello).
HELLO_FIELDS = ("batch", "compiler", "march", "mabi", "elf_class", "elf_rvc")
HELLO_FIELDS += ("elf_float_abi", "elf_sha256", "testharness_sha256", "cycles")


def hello_facts(result):
    "The native Hello facts of a result, every field present."
    case = next(iter((result or {}).get("cases") or []), None) or {}
    found = case.get("hello") if isinstance(case.get("hello"), dict) else {}
    return {field: found.get(field) for field in HELLO_FIELDS}


def hello_row(result):
    "A native Hello result as a row of the hello table."
    target = result.get("target")
    return {
        "target": target,
        "spec": NATIVE_HELLO.get(target) or {"batch": "-", "march": "-", "mabi": "-"},
        "selected": True,
        "result": result,
        "hello": hello_facts(result),
    }


def required_counts(target):
    """The frozen required set of a target: tests and pk items, by stage and
    by mode, and the items freeze revisions removed."""
    spec = THALES_PORT["targets"].get(target)
    if spec is None:
        return None
    stages, modes = {}, {}
    for suite in spec["suites"].values():
        count = len(suite["tests"])
        stages[suite["stage"]] = stages.get(suite["stage"], 0) + count
        modes[suite["mode"]] = modes.get(suite["mode"], 0) + count
    if spec.get("pk"):
        stages[PK_STAGE] = stages.get(PK_STAGE, 0) + 1
        modes["native"] = modes.get("native", 0) + 1
    return {
        "total": sum(stages.values()),
        "stages": stages,
        "modes": modes,
        "removed": [
            removed_item(r)
            for r in THALES_PORT.get("removed") or []
            if r.get("target") == target
        ],
    }


def removed_item(removed):
    """An item a freeze revision removed, as the dashboard shows it: the test,
    why it is blocked, and the failing run and artifact that showed it."""
    item = removed.get("item") or {}
    test = f"{removed.get('suite')}/{item.get('test')}"
    if item.get("iteration"):
        test += f" (iteration {item['iteration']})"
    return {
        "revision": removed.get("revision"),
        "test": test,
        "category": removed.get("category"),
        "diagnosis": removed.get("diagnosis"),
        "run": removed.get("run"),
        "artifact": removed.get("artifact"),
    }


def port_counts(run):
    """The Thales ports of a run, counted apart from its tests: required
    tests that passed, of those planned, the targets, and whether the plan
    was the full required set. Diagnostic items are never counted."""
    ports = run.get("ports") or {}
    results = [r for r in run.get("port_results") or [] if r.get("mode") == PORT_MODE]
    if not ports and not results:
        return None
    planned = ports.get("planned")
    counted = [r for r in results if isinstance(r.get("planned"), int)]
    return {
        "passed": sum(r.get("passed") or 0 for r in counted),
        "planned": sum(r["planned"] for r in counted),
        "targets": len(planned) if isinstance(planned, list) else len(results),
        "targets_passed": sum(r.get("status") == "pass" for r in results),
        "uncounted": len(results) - len(counted),
        "scope": ports.get("scope") or "subset",
        "stages": ports.get("stages") or [],
        "of": ports.get("of") or len(THALES_PORT["targets"]),
        "runner_seconds": ports.get("runner_seconds"),
        "diagnostic": [
            r for r in run.get("port_results") or [] if r.get("mode") == DIAG_MODE
        ],
        "bad": [
            {
                "target": r.get("target"),
                "status": r.get("status"),
                "reason": next(iter(r.get("reasons") or []), None),
            }
            for r in results
            if r.get("status") != "pass"
        ],
    }


def target_info(run, target):
    "The name the evidence of `run` gives `target`, or None (old records)."
    for result in (
        (run or {}).get("port_results", [])
        + (run or {}).get("hello_results", [])
        + (run or {}).get("results", [])
    ):
        if result.get("target") == target and isinstance(
            result.get("target_info"), dict
        ):
            return result["target_info"]
    return None


def port_table(run):
    """The 24 AXI targets in batch order: per target the native Hello, the
    original regression, the Thales port of `run` against its frozen
    required set, the Thales reference and what is not reproduced."""
    if run is None:
        return None
    by_kind = {}
    for result in run.get("port_results") or []:
        by_kind[(result.get("mode"), result.get("target"))] = result
    hello = {r.get("target"): r for r in run.get("hello_results") or []}
    regression = {r.get("target"): r for r in run.get("results") or []}
    planned = (run.get("ports") or {}).get("planned")
    planned = set(planned) if isinstance(planned, list) else None
    rows = []
    for target, spec in NATIVE_HELLO.items():
        port = by_kind.get((PORT_MODE, target))
        required = required_counts(target)
        reference = COVERAGE["targets"].get(target) or {}
        ran = port.get("planned") if port else 0
        rows.append(
            {
                "target": target,
                "batch": spec["batch"],
                "info": target_info(run, target),
                "hello": hello.get(target),
                "regression": regression.get(target),
                "port": port,
                "diagnostic": by_kind.get((DIAG_MODE, target)),
                "selected": port is not None
                or (planned is not None and target in planned),
                "required": required,
                # Required items this run did not plan (another stage);
                # None for a port without evidence, whose plan is unknown.
                "pending": (
                    required["total"] - ran
                    if required and isinstance(ran, int)
                    else None
                ),
                "thales": reference.get("thales") or {},
                "tier2": reference.get("tier2") or [],
                "gaps": reference.get("gaps") or {},
                "hello_cross_reference": reference.get("hello_cross_reference", 0),
            }
        )
    return {
        "run": run,
        "rows": rows,
        "counts": port_counts(run),
        "source": PORT_SOURCE,
        "categories": COVERAGE["categories"],
        "revision": THALES_PORT["revision"],
        "required_sha256": THALES_PORT["required_sha256"],
        "required": sum(r["required"]["total"] for r in rows if r["required"]),
    }


def port_point(record):
    """Pass rate and times of one run of the full required port set, as
    trend_point: only when every port target gave every planned test a
    verdict; diagnostic items are never counted."""
    results = [
        r for r in record.get("port_results") or [] if r.get("mode") == PORT_MODE
    ]
    planned = passed = 0
    why = (
        record.get("status")
        if record.get("status") in ("cancelled", "skipped")
        else None
    )
    seen = {r.get("target") for r in results}
    for target in THALES_PORT["targets"]:
        if target not in seen:
            why = why or f"{target} did not run its port"
    for result in results:
        tests = result.get("planned")
        if not isinstance(tests, int) or isinstance(tests, bool):
            why = (
                why
                or f"{result.get('target')}: {result.get('status')}, no test evidence"
            )
            continue
        planned += tests
        passed += result.get("passed") or 0
        if result.get("status") not in ("pass", "fail"):
            why = why or f"{result.get('target')}: {result.get('status')}"
        elif (
            result.get("executed"),
            result.get("unproven") or 0,
            result.get("missing") or 0,
        ) != (tests, 0, 0):
            why = (
                why
                or f"{result.get('target')}: {result.get('executed')}/{tests} tests with a verdict"
            )
    rated = why is None and planned > 0
    wall = wall_seconds(record)
    return {
        "record": record,
        "trigger": record.get("trigger"),
        "status": record.get("status"),
        "planned": planned,
        "passed": passed,
        "rate": 100.0 * passed / planned if rated else None,
        "wall": wall / 60 if rated and wall else None,
        "runner": (record.get("ports") or {}).get("runner_seconds"),
        "why": why,
    }


def port_trends(runs):
    """The "AXI24 port" series: Tier 2 runs of the full required port set,
    nightly and manual apart, from the first such run on. None before."""
    with_ports = [r for r in runs if r.get("ports")]
    if not with_ports:
        return None
    full = [r for r in with_ports if (r.get("ports") or {}).get("scope") == "all"]
    since = min((str(r.get("created_at") or "") for r in with_ports), default="")
    series = []
    for key, name, records in (
        ("nightly", "Nightly", [r for r in full if r.get("trigger") == "nightly"]),
        ("manual", "Manual", [r for r in full if r.get("trigger") == "manual"]),
    ):
        points = [port_point(r) for r in reversed(records[:TREND_RUNS])]
        series.append(
            {
                "key": key,
                "name": name,
                "count": len(points),
                "rated": sum(p["rate"] is not None for p in points),
                "charts": [trend_chart(points, size) for size in CHART_SIZES],
                "points": list(reversed(points)),
            }
        )
    return {
        "tier": "ports",
        "label": f"AXI24 port (since {when(since)[:10]})",
        "scope": "runs of the full required port set",
        "series": series,
        "default": next((s for s in series if s["count"]), series[0])["key"],
        "subsets": sum(
            1
            for r in with_ports[: TREND_RUNS * 2]
            if (r.get("ports") or {}).get("scope") != "all"
        ),
    }


def card(run):
    """What a summary card shows of a run: its test totals, and the targets
    that did not pass with their first reason."""
    if run is None:
        return None
    results = run.get("results") or []
    counted = [r for r in results if isinstance(r.get("planned"), int)]
    return {
        "run": run,
        "hello": hello_counts(run),
        "ports": port_counts(run),
        "planned": sum(r["planned"] for r in counted),
        "passed": sum(r.get("passed") or 0 for r in counted),
        "executed": sum(r.get("executed") or 0 for r in counted),
        "uncounted": len(results) - len(counted),
        "targets": len(results),
        "bad": [
            {
                "target": r.get("target"),
                "status": r.get("status"),
                "count": (
                    f"{r.get('passed')}/{r['planned']}"
                    if isinstance(r.get("planned"), int)
                    else None
                ),
                "reason": next(iter(r.get("reasons") or []), None),
            }
            for r in results
            if r.get("status") != "pass"
        ],
    }


def view(history, thales, *, generated_at=None, limit=HISTORY_RUNS, pending=()):
    "Values the templates show."
    now = generated_at or datetime.now(timezone.utc)
    runs = [shown(r) for r in history.get("runs", []) if isinstance(r, dict)]
    for record in runs:
        permalink(record)  # every record must name an integer run and attempt
    # Newest first, as the collector stores them.
    runs.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("key"))))
    runs.reverse()
    tier1 = [r for r in runs if r.get("tier") == "tier1"]
    tier2 = [r for r in runs if r.get("tier") == "tier2"]
    nightly = latest(tier2, trigger="nightly")
    manual = latest(tier2, trigger="manual")
    stale = None
    if nightly is not None:
        started = moment(nightly.get("created_at"))
        if started is None or now - started > timedelta(hours=NIGHTLY_STALE_HOURS):
            stale = f"The latest nightly run is older than {NIGHTLY_STALE_HOURS} h."
    columns = [t["target"] for t in targets()]
    full1 = latest(tier1, matrix="full")
    source2 = latest(tier2, trigger="nightly", matrix="full") or latest(
        tier2, trigger="manual", matrix="full"
    )
    # The latest native Hello smokes: of a nightly run, else of a manual one.
    with_hello = [r for r in tier2 if r.get("hello_results")]
    hello_source = latest(with_hello, trigger="nightly") or (
        with_hello[0] if with_hello else None
    )
    # The latest Thales ports, as the native Hello: nightly first.
    with_ports = [r for r in tier2 if r.get("port_results")]
    port_source = latest(with_ports, trigger="nightly") or (
        with_ports[0] if with_ports else None
    )
    selected = [
        s
        for ref in (thales.get("targets") or {}).values()
        if isinstance(ref, dict)
        for s in ref.get("selected") or []
        if isinstance(s, dict)
    ]
    return {
        "sections": SECTIONS,
        "generated_at": now.isoformat(timespec="seconds"),
        "repository": (history.get("source") or {}).get("repository"),
        "targets": targets(),
        "cells": CELLS,
        "tier1": {
            "card": card(tier1[0] if tier1 else None),
            "history": tier1[:limit],
            "pending": [p for p in pending if p.get("tier") == "tier1"],
        },
        "tier2": {
            "card": card(nightly),
            # The latest manual run, when there is no nightly or it is newer.
            "manual": card(
                manual
                if manual is not None
                and (
                    nightly is None
                    or str(manual.get("created_at")) > str(nightly.get("created_at"))
                )
                else None
            ),
            "stale": stale,
            "history": tier2[:limit],
            "pending": [p for p in pending if p.get("tier") == "tier2"],
            "exclusions": TIER2_EXCLUSIONS,
            "hello": hello_table(hello_source),
            "ports": port_table(port_source),
        },
        "matrices": [
            dict(
                matrix("tier1", "Tier 1", full1, columns),
                overview=overview("tier1", full1, columns),
            ),
            dict(
                matrix("tier2", "Tier 2", source2, columns),
                overview=overview("tier2", source2, columns),
            ),
        ],
        "trends": [
            t
            for t in (
                trends("tier1", "Tier 1", tier1),
                trends("tier2", "Tier 2", tier2),
                port_trends(tier2),
            )
            if t
        ],
        "thales": thales,
        "thales_selected": {
            "passed": sum(s.get("status") == "pass" for s in selected),
            "total": len(selected),
        },
        "runs": runs,
    }


def breakable(name):
    "An identifier that may wrap after its underscores, escaped."
    return markupsafe.Markup("_<wbr>").join(
        markupsafe.escape(part) for part in str(name).split("_")
    )


def environment():
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters.update(
        https=https,
        short=short,
        when=when,
        duration=duration,
        minutes=minutes,
        number=number,
        commit_url=commit_url,
        permalink=permalink,
        anchor=anchor,
        wall_seconds=wall_seconds,
        trigger=lambda value: TRIGGERS.get(value, value or "unknown"),
        totals=card,
        hello_row=hello_row,
        port_table=port_table,
        target_info=target_info,
        breakable=breakable,
    )
    env.tests["good"] = lambda status: status in GOOD
    env.globals.update(tip=TIP, trend_runs=TREND_RUNS, port_source=PORT_SOURCE)
    return env


def render(
    history, thales, output, *, generated_at=None, logo=None, pending=()
):  # pylint: disable=too-many-arguments
    """Write the site to `output`: index, run pages and the data they show.
    `logo`, the OpenHW logo of the repository, is copied to the name the
    pages use; without it the header shows its alternative text. `pending`
    are runs whose evidence could not be read yet: a note, never a record."""
    data = view(history, thales, generated_at=generated_at, pending=pending)
    env = environment()
    output = Path(output)
    for folder in ("runs", "data", "assets"):
        (output / folder).mkdir(parents=True, exist_ok=True)
    if logo is not None and Path(logo).is_file():
        shutil.copyfile(logo, output / "assets" / LOGO_NAME)
    (output / "index.html").write_text(
        env.get_template("index.html.j2").render(**data), encoding="utf-8"
    )
    page = env.get_template("run.html.j2")
    stored = {permalink(r): r for r in history.get("runs", []) if isinstance(r, dict)}
    for record in data["runs"]:
        original = stored[permalink(record)]
        target = output / f"{permalink(record)}.html"
        target.write_text(
            page.render(run=record, generated_at=data["generated_at"]), encoding="utf-8"
        )
        target.with_suffix(".json").write_text(
            json.dumps(original, indent=1) + "\n", encoding="utf-8"
        )
    (output / "data" / "history.json").write_text(
        json.dumps(history, indent=1) + "\n", encoding="utf-8"
    )
    (output / "data" / "thales.json").write_text(
        json.dumps(thales, indent=1) + "\n", encoding="utf-8"
    )
    return output

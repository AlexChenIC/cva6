# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Render the tier history and the Thales reference as a static site.

The index follows the earlier tier dashboard: three summary cards (Tier 1,
Tier 2, Thales Reference), then the coverage matrix of the tests, the recent
trends and the run history. Statuses are the ones the history holds, judged
by regression_summary.py: the site adds no judgement of its own, and GitHub
results and the Thales reference are never combined.

Under the Tier 2 matrix, the verdict of the run it shows comes first, with
its reasons, then three groups of what that run planned: the base
regression, the native Hello smokes and the AXI24 Thales ports. Each group
counts against its own plan only; a group the run did not plan is shown as
not selected, with no count. The native Hello smokes and the Thales ports
come from records of an earlier implementation, which this collector does
not write: they are shown as recorded, never rewritten. A result counts as
failed only when tests failed after they ran; jobs that ended before any
test ran are "not executed", and a result without readable evidence is
"no evidence", never a failure of its tests.

A scheduled run that was run again keeps one record per attempt: the first
attempt is the natural nightly of its window; a later one is a rerun,
shown as such and never counted as another window.

The card of a tier, its coverage matrix, the verdict above that matrix and
their links all show one run attempt: for Tier 2 the natural nightly of the
latest window, else the latest manual run. That run is never replaced by an
earlier one that passed: a run whose plan cannot be read shows its failure
and its reasons, and no count, since it has no denominator to count against.
A first attempt of a scheduled run whose evidence is not readable yet (left
for later by the collector) is still the latest window: it is shown as
pending, with the conclusion GitHub gave it and no count, until a later
build records it. An earlier full run is named only as a reference.

The Thales reference links only to its public, anonymous report. The
exclusions and the reference details are kept in the published data
(data/exclusions.json, data/thales.json), not on the index.

The site has no script and loads nothing from elsewhere. Every value from the
history or the reference is escaped, and only https links are emitted.
"""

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
from prepare_testlists import REGRESSION_CONFIG, TIER2_EXCLUSIONS
from regression_summary import planned_tests

TEMPLATES = Path(__file__).resolve().parent / "templates"
# The public report of the Thales CI, readable without an account; its
# pipelines are on a GitLab that asks for one, so the site never links there.
THALES_PUBLIC = "https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/"
THALES_REPORT = THALES_PUBLIC + "#r="
# Modes of the results of an earlier implementation, kept apart from the
# regressions: native Hello smokes, and Thales ports with diagnostic items.
HELLO_MODE = "native Hello"
PORT_MODE = "Thales port"
DIAG_MODE = "Thales diagnostic"
# What became of a planned result, in the order of a legend.
OUTCOMES = {
    "pass": "passed",
    "fail": "failed",
    "unproven": "ran, evidence incomplete",
    "not-run": "not executed",
    "no-evidence": "no readable evidence",
    "cancelled": "cancelled",
    "unselected": "not selected",
}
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


def run_href(record):
    """Where a run is shown: its run page, or, for a run left for later that
    has no page yet, its GitHub Actions run."""
    if record.get("pending"):
        return https(record.get("url"))
    return f"{permalink(record)}.html"


# GitHub conclusions that make a run red, whatever its evidence.
RED = ("failure", "timed_out", "startup_failure")


def waiting(entry):
    """A run the collector left for later, as the card, the matrix and the
    trend show it: GitHub's conclusion and no count. Never a history record,
    never written as a run page."""
    conclusion = entry.get("conclusion")
    return shown(
        {
            "pending": True,
            "key": entry.get("key"),
            "run_id": entry.get("run_id"),
            "attempt": entry.get("attempt") or 1,
            "tier": entry.get("tier"),
            "trigger": entry.get("trigger"),
            "event": {"nightly": "schedule", "manual": "workflow_dispatch"}.get(
                entry.get("trigger")
            ),
            # Red when GitHub said so; else pending, never passing.
            "status": "fail" if conclusion in RED else "pending",
            "conclusion": conclusion,
            "created_at": entry.get("created_at"),
            "updated_at": None,
            "url": entry.get("url"),
            "results": [],
            "planned_targets": None,
            "matrix": "unknown",
            "problems": [
                f"GitHub concluded {conclusion or 'unknown'}; its evidence is not"
                f" readable yet ({entry.get('reason')}): its tests are not counted"
                " until a later build reads it"
            ],
            "dut_sha": None,
            "workflow": None,
            "branch": None,
        }
    )


def no_plan(run):
    """Whether `run` is a Tier 2 run that left neither a plan that can be read
    nor a matrix job: it has no denominator to count its tests against."""
    return (
        run is not None
        and run.get("tier") == "tier2"
        and run.get("planned_targets") is None
        and not run.get("results")
    )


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
    record.setdefault("pending", False)  # only runs left for later, never a record
    record.setdefault("problems", [])
    record.setdefault("aggregate", None)
    record.setdefault("hello", None)
    record.setdefault("ports", None)
    record.setdefault("planned_sha", (record.get("aggregate") or {}).get("planned_sha"))
    record.setdefault("launcher", None)
    # A later attempt of a scheduled run is a rerun of its window.
    record["rerun"] = record.get("trigger") == "nightly" and record.get("attempt", 1) > 1
    # Native Hello smokes and Thales ports of an earlier implementation, apart:
    # `results` are the regressions.
    results = record.get("results") or []
    record["hello_results"] = [r for r in results if r.get("mode") == HELLO_MODE]
    record["port_results"] = [
        r for r in results if r.get("mode") in (PORT_MODE, DIAG_MODE)
    ]
    record["results"] = [
        r for r in results if r.get("mode") not in (HELLO_MODE, PORT_MODE, DIAG_MODE)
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
                "mode": (result or {}).get("mode")
                or ("live Spike" if profiles[profile]["tandem_enabled"] else "self-check"),
                # The profile the evidence names (checked against the
                # target by the evidence gate), else the registry's.
                "profile": (result or {}).get("profile") or profile,
                "verified": bool((result or {}).get("profile")),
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
                            if run
                            and not run.get("pending")
                            and state in ("pass", "fail", "unproven", "missing")
                            else None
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
    if no_plan(record):
        # No plan to count against: no planned or passed count, never 0/N.
        return {
            "record": record,
            "trigger": record.get("trigger"),
            "status": record.get("status"),
            "planned": None,
            "passed": None,
            "rate": None,
            "wall": None,
            "runner": record.get("runner_seconds"),
            "why": (
                "evidence not readable yet"
                if record.get("pending")
                else "no plan could be read"
            ),
        }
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


def natural(record):
    "Whether `record` is the natural nightly of a window: not a rerun."
    return record.get("trigger") == "nightly" and not record["rerun"]


def newest_first(records):
    return sorted(
        records,
        key=lambda r: (str(r.get("created_at") or ""), str(r.get("key"))),
        reverse=True,
    )


def trends(tier, label, runs, waits=()):
    """Pass rate and wall clock of the latest runs, oldest first. For Tier 2
    the nightly and manual runs are separate series, never joined by a line:
    one point per nightly window, whatever became of it (a window whose plan
    failed, or whose evidence is not readable yet, is a gap, never left out),
    and the manual runs of the full matrix. Tier 1: its full-matrix runs."""
    profiles = REGRESSION_CONFIG["profiles"]
    planned = {
        profiles[p]["target"]: sum(s["enabled"] for s in profiles[p]["suites"].values())
        for p in REGRESSION_CONFIG["tiers"][tier]
    }
    full = [r for r in runs if r.get("matrix") == "full"]
    if tier == "tier2":
        # One point per natural window: reruns are in the run history.
        windows = newest_first([r for r in [*runs, *waits] if natural(r)])
        groups = [
            ("nightly", "Nightly", windows),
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
        "series": series,
        "default": shown_series["key"],
        # Runs of part of the matrix not shown: every nightly window is.
        "subsets": sum(
            1
            for r in runs[: TREND_RUNS * 2]
            if r.get("matrix") != "full" and not (tier == "tier2" and natural(r))
        ),
        "reruns": sum(1 for r in runs[: TREND_RUNS * 2] if r.get("rerun")),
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
                "link": (
                    f"{permalink(run)}.html#{anchor(target)}"
                    if run and not run.get("pending")
                    else None
                ),
            }
        rows.append(
            {
                "target": target,
                "mode": (result or {}).get("mode")
                or ("live Spike" if profiles[profile]["tandem_enabled"] else "self-check"),
                "profile": (result or {}).get("profile") or profile,
                "verified": bool((result or {}).get("profile")),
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


def card(run):
    """What a summary card shows of a run: its test totals, and the targets
    that did not pass with their first reason. `counted` is False when no
    target has a test count: the totals are then not shown, only why."""
    if run is None:
        return None
    results = run.get("results") or []
    counted = [r for r in results if isinstance(r.get("planned"), int)]
    if run.get("pending"):
        why = "not counted yet: its evidence is not readable yet"
    elif no_plan(run):
        why = "no verifiable denominator: the run left no plan that can be read"
    else:
        why = "no test count: no target left readable evidence"
    return {
        "run": run,
        "counted": bool(counted),
        "uncounted_why": why,
        "groups": run_groups(run),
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


def counted(value):
    "`value` if it is a count, else None."
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def outcome(result):
    """What became of one planned result: passed, failed (tests failed after
    they ran, or the evidence check failed them), unproven, not executed (no
    test of it ran), no readable evidence, or cancelled."""
    status = result.get("status")
    if status == "pass":
        return "pass"
    if status in ("cancelled", "skipped"):
        return "cancelled"
    planned, executed = counted(result.get("planned")), counted(result.get("executed"))
    if planned is None or executed is None:
        return "no-evidence"
    if counted(result.get("failed")):
        return "fail"
    if executed == 0:
        return "not-run"
    if status == "fail":
        return "fail"
    return "unproven"


def not_run_cause(results):
    """Why the results of a group ran no test, from what their records hold,
    or None. Only facts of the records: the job's conclusion, and whether the
    job recorded the commit it checked out, which it does first."""
    if not results or any(outcome(r) != "not-run" for r in results):
        return None
    failed = all(r.get("job_conclusion") == "failure" for r in results)
    unchecked = all(
        any("no checked-out commit recorded" in str(x) for x in r.get("reasons") or [])
        for r in results
    )
    if failed and unchecked:
        return (
            "the jobs failed before any test ran: none recorded the commit it"
            " checked out, the first step of its preparation"
        )
    if failed:
        return "the jobs failed before any test ran"
    return None


def group(key, label, results, plan):  # pylint: disable=too-many-locals
    """One group of a run (base regression, native Hello or Thales port): its
    results against its own plan. `plan` lists the targets the run planned,
    None when the record names none (an earlier record), [] for none."""
    if not results and not plan:
        return {
            "key": key,
            "label": label,
            "state": "unselected",
            "selected": False,
            "rows": [],
            "legend": [],
            "diagnostic": [],
        }
    rows = []
    for result in results:
        info = result.get("target_info") if isinstance(result.get("target_info"), dict) else {}
        rows.append(
            {
                "result": result,
                "outcome": outcome(result),
                "name": info.get("name"),
                # A name the earlier implementation generated from the
                # target's configuration files, not a name of the evidence.
                "derived": bool(info.get("generated")),
            }
        )
    seen = {r.get("target") for r in results}
    unlisted = [t for t in plan or [] if t not in seen]
    tests = [r for r in results if counted(r.get("planned")) is not None]
    totals = {
        field: sum(counted(r.get(field)) or 0 for r in tests)
        for field in ("planned", "executed", "passed", "failed", "unproven", "missing")
    }
    outcomes = [row["outcome"] for row in rows]
    if outcomes and all(o == "pass" for o in outcomes) and not unlisted:
        state = "pass"
    elif "fail" in outcomes:
        state = "fail"
    elif outcomes and all(o == "cancelled" for o in outcomes):
        state = "cancelled"
    elif outcomes and all(o == "not-run" for o in outcomes) and not unlisted:
        state = "not-run"
    else:
        state = "incomplete"
    return {
        "key": key,
        "label": label,
        "state": state,
        "selected": True,
        "rows": rows,
        "targets": len(plan) if isinstance(plan, list) else len(results),
        "plan_known": isinstance(plan, list),
        "unlisted": unlisted,
        # Targets whose evidence names no plan: their tests are not counted.
        "uncounted": len(results) - len(tests),
        "cause": not_run_cause(results),
        "outcomes": {o: outcomes.count(o) for o in OUTCOMES if o in outcomes},
        "legend": [o for o in OUTCOMES if o in outcomes],
        "diagnostic": [],
        **totals,
    }


def run_groups(run):
    """The groups of a Tier 2 run, each against its own plan; for a Tier 1 run
    only its regression."""
    if run is None:
        return []
    # Why a run without a readable plan counts nothing: it left none, or its
    # evidence is not readable yet.
    why = (
        ("evidence pending", "not counted yet: its evidence is not readable yet")
        if run.get("pending")
        else ("no plan", "no verifiable denominator: nothing is counted")
    )
    if no_plan(run):
        # Neither a plan nor a matrix job: not "not selected", and no count.
        base = group("base", "Base regression", [], [])
        base.update(state="unknown", selected=True, plan_known=False, targets=0, why=why)
    else:
        base = group(
            "base", "Base regression", run.get("results") or [], run.get("planned_targets")
        )
    groups = [base]
    if run.get("tier") != "tier2":
        return groups
    hello, ports = run.get("hello") or {}, run.get("ports") or {}
    port_results = [r for r in run.get("port_results") or [] if r.get("mode") == PORT_MODE]
    groups.append(
        group("hello", "Native Hello", run.get("hello_results") or [], hello.get("planned"))
    )
    groups.append(
        group("ports", "AXI24 Thales Port", port_results, ports.get("planned"))
    )
    groups[-1]["diagnostic"] = [
        r for r in run.get("port_results") or [] if r.get("mode") == DIAG_MODE
    ]
    if no_plan(run):
        # Without a plan, a group with no job is not known to be unselected.
        for other in groups[1:]:
            if not other["selected"]:
                other.update(state="unknown", why=why)
    return groups


def run_verdict(run):
    """The verdict of a run and its reasons, as the history holds them: the
    problems the collector found, then the reasons of the run summary."""
    if run is None:
        return None
    reasons = []
    for reason in list(run.get("problems") or []) + list(
        (run.get("aggregate") or {}).get("reasons") or []
    ):
        if reason not in reasons:
            reasons.append(str(reason))
    return {"status": run.get("status"), "reasons": reasons}


def reruns_of(runs, record):
    "Later attempts of the scheduled run of `record`, newest first."
    if record is None:
        return []
    return [
        r
        for r in runs
        if r["rerun"] and r.get("run_id") == record.get("run_id") and r is not record
    ]


def reference(runs, current):
    """The latest earlier run of the full matrix and of the same trigger, to
    name beside a `current` run that is not one: never in its place."""
    if current is None or current.get("matrix") == "full":
        return None
    return next(
        (
            r
            for r in runs
            if r is not current
            and r.get("matrix") == "full"
            and not r["rerun"]
            and r.get("trigger") == current.get("trigger")
            and str(r.get("created_at")) <= str(current.get("created_at"))
        ),
        None,
    )


def thales_url(pipeline):
    """The public report of a Thales pipeline, readable without an account;
    the public dashboard when the pipeline is not known."""
    pid = str((pipeline or {}).get("id") or "")
    return THALES_REPORT + pid if re.fullmatch(r"\d{1,12}", pid) else THALES_PUBLIC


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
    keys = {r.get("key") for r in runs}
    pending = [p for p in pending if isinstance(p, dict)]
    # Runs left for later that are not in the history: a first attempt of a
    # scheduled run among them is still the window of its night.
    waits = [
        waiting(p)
        for p in pending
        if p.get("tier") == "tier2" and p.get("key") not in keys
    ]
    # The natural nightly of the latest window, recorded or left for later:
    # a rerun never stands for it, nor an earlier window.
    recorded = latest([r for r in tier2 if natural(r)])
    windows = newest_first([r for r in [*tier2, *waits] if natural(r)])
    nightly = windows[0] if windows else None
    manual = latest(tier2, trigger="manual")
    stale = None
    if nightly is not None:
        started = moment(nightly.get("created_at"))
        if started is None or now - started > timedelta(hours=NIGHTLY_STALE_HOURS):
            stale = f"The latest nightly run is older than {NIGHTLY_STALE_HOURS} h."
    columns = [t["target"] for t in targets()]
    # The coverage matrix shows the run of the card: Tier 1's latest run; for
    # Tier 2 the latest nightly window, else the latest manual run.
    source1 = tier1[0] if tier1 else None
    source2 = nightly or manual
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
            "card": card(source1),
            "history": tier1[:limit],
            "pending": [p for p in pending if p.get("tier") == "tier1"],
        },
        "tier2": {
            "card": card(nightly),
            # The latest recorded nightly, when the card shows a window whose
            # evidence is not readable yet: for reference only.
            "recorded": card(recorded) if nightly is not recorded else None,
            "reruns": [card(r) for r in reruns_of(tier2, nightly)],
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
        },
        "matrices": [
            dict(
                matrix("tier1", "Tier 1", source1, columns),
                overview=overview("tier1", source1, columns),
                no_plan=False,
                reference=reference(tier1, source1),
            ),
            dict(
                matrix("tier2", "Tier 2", source2, columns),
                overview=overview("tier2", source2, columns),
                verdict=run_verdict(source2),
                groups_of_run=run_groups(source2),
                reruns=[card(r) for r in reruns_of(tier2, source2)],
                no_plan=no_plan(source2),
                reference=reference(tier2, source2),
            ),
        ],
        "trends": [
            trends("tier1", "Tier 1", tier1),
            trends("tier2", "Tier 2", tier2, waits),
        ],
        "thales": thales,
        "thales_url": thales_url(thales.get("pipeline")),
        "thales_public": THALES_PUBLIC,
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
        run_href=run_href,
        anchor=anchor,
        wall_seconds=wall_seconds,
        trigger=lambda value: TRIGGERS.get(value, value or "unknown"),
        totals=card,
        groups=run_groups,
        verdict=run_verdict,
        breakable=breakable,
    )
    env.tests["good"] = lambda status: status in GOOD
    env.globals.update(offline=None, snapshot=False, manual=False, tip=TIP, trend_runs=TREND_RUNS, outcomes=OUTCOMES)
    return env


def render(
    history, thales, output, *, generated_at=None, logo=None, pending=(), preview=None,
    review_model=None, manual=False
):  # pylint: disable=too-many-arguments
    """Write the site to `output`: index, run pages and the data they show.
    `logo`, the OpenHW logo of the repository, is copied to the name the
    pages use; without it the header shows its alternative text. `pending`
    are runs whose evidence could not be read yet: a note, never a record."""
    if preview and review_model is not None:
        raise ValueError("two review inputs")
    review = bool(preview) or review_model is not None
    if manual and review:
        raise ValueError("review and public inputs cannot mix")
    if manual or review:
        import offline
        if manual:
            import manual_display
            if Path(output).exists():
                raise ValueError("public build needs a fresh output directory")
            model, projection = manual_display.load(history)
        else:
            model = offline.build(preview) if preview else review_model
            generated_at = moment(history["updated_at"])
    data = view(history, thales, generated_at=generated_at, pending=pending)
    env = environment()
    output = Path(output)
    for folder in ("runs", "data", "assets"):
        (output / folder).mkdir(parents=True, exist_ok=True)
    if logo is not None and Path(logo).is_file():
        shutil.copyfile(logo, output / "assets" / LOGO_NAME)
    env.globals.update(snapshot=review, manual=manual)
    index = env.get_template("index.html.j2")
    if review or manual:
        if review and "snapshot_selected" in thales:
            data["thales_selected"] = thales["snapshot_selected"]
        for filename, context in offline.pages(data, model):
            (output / filename).write_text(index.render(offline=context, **data), encoding="utf-8")
        if manual:
            (output / "data" / "axi24.json").write_bytes(projection)
        else:
            public = {k: v for k, v in model.items() if k != "repo"}
            (output / "data" / "axi24.json").write_text(
                json.dumps(public, indent=1) + "\n", encoding="utf-8")
    else:
        (output / "index.html").write_text(index.render(**data), encoding="utf-8")
    # Official detail pages always use the C3 style, independent of the candidate.
    env.globals.update(manual=False)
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
    # Not on the index: the exclusions are published as data.
    (output / "data" / "exclusions.json").write_text(
        json.dumps({"tier2": list(TIER2_EXCLUSIONS)}, indent=1) + "\n",
        encoding="utf-8",
    )
    return output

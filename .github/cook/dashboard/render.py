# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Render the tier history and the Thales reference as a static site.

The index follows the earlier tier dashboard: three summary cards (Tier 1,
Tier 2, Thales Reference), then the coverage matrix of the tests, the recent
trends and the run history. Statuses are the ones the history holds, judged
by regression_summary.py: the site adds no judgement of its own, and GitHub
results and the Thales reference are never combined.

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
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# pylint: disable=wrong-import-position
from prepare_testlists import REGRESSION_CONFIG, TIER2_EXCLUSIONS
from regression_summary import planned_tests

TEMPLATES = Path(__file__).resolve().parent / "templates"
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
    legend = [state for state in CELLS if tier == "tier2" or state != "excluded"]
    return {
        "tier": tier,
        "label": label,
        "run": run,
        "columns": heads,
        "groups": body,
        "legend": legend,
    }


def trend_point(record, planned_by_target):
    "Pass rate and times of one run of the full matrix."
    planned = passed = 0
    for target, count in planned_by_target.items():
        result = next(
            (r for r in record.get("results") or [] if r.get("target") == target), {}
        )
        planned += (
            result.get("planned") if isinstance(result.get("planned"), int) else count
        )
        passed += result.get("passed") if isinstance(result.get("passed"), int) else 0
    return {
        "record": record,
        "trigger": record.get("trigger"),
        "status": record.get("status"),
        "planned": planned,
        "passed": passed,
        "rate": 100.0 * passed / planned if planned else 0.0,
        "runner": (record.get("runner_seconds") or 0) / 60 or None,
        "wall": (wall_seconds(record) or 0) / 60 or None,
    }


def scale(values, top):
    "A round upper bound of a chart axis."
    high = max([v for v in values if v is not None] + [top])
    for step in (10, 20, 30, 60, 90, 120, 180, 240, 360):
        if high <= step:
            return step
    return int(high / 60 + 1) * 60


def chart(points, series, top, width=640, height=150):
    "Coordinates of a line chart: one polyline per series, a marker per point."
    left, right, upper, lower = 40, 10, 10, 22
    inner_w, inner_h = width - left - right, height - upper - lower
    step = inner_w / max(len(points) - 1, 1)

    def y(value):
        return round(upper + inner_h * (1 - value / top), 1)

    lines = []
    for name, key, match, style in series:
        coords = [
            (round(left + i * step, 1), y(p[key]), p)
            for i, p in enumerate(points)
            if p[key] is not None and (match is None or p["trigger"] == match)
        ]
        if coords:
            lines.append({"name": name, "key": key, "style": style, "points": coords})
    return {
        "width": width,
        "height": height,
        "left": left,
        "bottom": upper + inner_h,
        "right": width - right,
        "ticks": [(y(v), v) for v in (0, top / 2, top)],
        "lines": lines,
        "first": when(points[0]["record"].get("created_at"))[:10] if points else "",
        "last": when(points[-1]["record"].get("created_at"))[:10] if points else "",
    }


def trends(tier, label, runs):
    "Pass rate and time of the latest runs of the full matrix, oldest first."
    profiles = REGRESSION_CONFIG["profiles"]
    planned = {
        profiles[p]["target"]: sum(s["enabled"] for s in profiles[p]["suites"].values())
        for p in REGRESSION_CONFIG["tiers"][tier]
    }
    full = [r for r in runs if r.get("matrix") == "full"][:TREND_RUNS]
    points = [trend_point(r, planned) for r in reversed(full)]
    triggers = sorted({p["trigger"] for p in points}, key=str)
    if tier == "tier2":
        rate_series = [
            (f"pass rate, {TRIGGERS.get(t, t)} runs", "rate", t, t) for t in triggers
        ]
    else:
        rate_series = [("pass rate", "rate", None, "all")]
    time_series = [
        ("runner minutes", "runner", None, "runner"),
        ("wall clock minutes", "wall", None, "wall"),
    ]
    times = [p["runner"] for p in points] + [p["wall"] for p in points]
    return {
        "tier": tier,
        "label": label,
        "count": len(points),
        "subsets": sum(1 for r in runs[: TREND_RUNS * 2] if r.get("matrix") != "full"),
        "triggers": [TRIGGERS.get(t, t) for t in triggers],
        "rate": chart(points, rate_series, 100),
        "time": chart(points, time_series, scale(times, 10)),
        "points": list(reversed(points)),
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
    notes = {"tier1": [], "tier2": []}
    if not tier1:
        notes["tier1"].append("No completed Tier 1 run collected yet.")
    if nightly is not None:
        started = moment(nightly.get("created_at"))
        if started is None or now - started > timedelta(hours=NIGHTLY_STALE_HOURS):
            notes["tier2"].append(
                f"The latest nightly run is older than {NIGHTLY_STALE_HOURS} h."
            )
    columns = [t["target"] for t in targets()]
    full1 = latest(tier1, matrix="full")
    source2 = latest(tier2, trigger="nightly", matrix="full") or latest(
        tier2, trigger="manual", matrix="full"
    )
    return {
        "sections": SECTIONS,
        "generated_at": now.isoformat(timespec="seconds"),
        "repository": (history.get("source") or {}).get("repository"),
        "targets": targets(),
        "cells": CELLS,
        "tier1": {
            "latest": tier1[0] if tier1 else None,
            "history": tier1[:limit],
            "notes": notes["tier1"],
            "pending": [p for p in pending if p.get("tier") == "tier1"],
        },
        "tier2": {
            "nightly": nightly,
            "manual": manual,
            "history": tier2[:limit],
            "notes": notes["tier2"],
            "pending": [p for p in pending if p.get("tier") == "tier2"],
            "exclusions": TIER2_EXCLUSIONS,
        },
        "matrices": [
            matrix("tier1", "Tier 1", full1, columns),
            matrix("tier2", "Tier 2", source2, columns),
        ],
        "trends": [trends("tier1", "Tier 1", tier1), trends("tier2", "Tier 2", tier2)],
        "thales": thales,
        "runs": runs,
    }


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
    )
    env.tests["good"] = lambda status: status in GOOD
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

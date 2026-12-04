# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Render the tier history and the Thales reference as a static site.

The site has no script and loads nothing from elsewhere. Every value from the
history or the reference is escaped, and only https links are emitted.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys

import jinja2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# pylint: disable=wrong-import-position
from prepare_testlists import REGRESSION_CONFIG, TIER2_EXCLUSIONS

TEMPLATES = Path(__file__).resolve().parent / "templates"
SECTIONS = (("tier1", "Tier 1"), ("tier2", "Tier 2"), ("thales", "Thales Reference"))
GOOD = {"pass", "available"}
NIGHTLY_STALE_HOURS = 48
REPOSITORY = re.compile(r"[\w.-]+/[\w.-]+")


def https(url):
    "`url` if it is an https URL, else an inert link."
    if isinstance(url, str) and re.fullmatch(r"https://[^\s\"'<>]+", url):
        return url
    return "#"


def short(sha):
    return (
        sha[:8] if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) else "-"
    )


def when(value):
    "UTC date and time of an ISO 8601 timestamp."
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return "-"
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def duration(seconds):
    if not isinstance(seconds, int) or isinstance(seconds, bool) or seconds < 0:
        return "-"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min {rest:02d} s" if minutes else f"{rest} s"


def number(value):
    if not isinstance(value, int) or isinstance(value, bool):
        return "-"
    return f"{value:,}".replace(",", " ")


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


def latest(runs, **match):
    return next(
        (r for r in runs if all(r.get(key) == value for key, value in match.items())),
        None,
    )


def view(history, thales, *, generated_at=None, limit=30):
    "Values the templates show."
    now = generated_at or datetime.now(timezone.utc)
    runs = [r for r in history.get("runs", []) if isinstance(r, dict)]
    for record in runs:
        permalink(record)  # every record must name an integer run and attempt
    tier1 = [r for r in runs if r.get("tier") == "tier1"]
    tier2 = [r for r in runs if r.get("tier") == "tier2"]
    nightly = latest(tier2, trigger="nightly")
    notes = {"tier1": [], "tier2": []}
    if not tier1:
        notes["tier1"].append("No completed Tier 1 run collected yet.")
    if nightly is None:
        notes["tier2"].append("No nightly Tier 2 run collected yet.")
    else:
        started = datetime.fromisoformat(
            str(nightly["created_at"]).replace("Z", "+00:00")
        )
        if now - started > timedelta(hours=NIGHTLY_STALE_HOURS):
            notes["tier2"].append(
                f"The latest nightly run is older than {NIGHTLY_STALE_HOURS} h."
            )
    return {
        "sections": SECTIONS,
        "generated_at": now.isoformat(timespec="seconds"),
        "repository": (history.get("source") or {}).get("repository"),
        "targets": targets(),
        "tier1": {
            "latest": tier1[0] if tier1 else None,
            "history": tier1[:limit],
            "notes": notes["tier1"],
        },
        "tier2": {
            "nightly": nightly,
            "manual": latest(tier2, trigger="manual"),
            "history": tier2[:limit],
            "notes": notes["tier2"],
            "exclusions": TIER2_EXCLUSIONS,
        },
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
        number=number,
        commit_url=commit_url,
        permalink=permalink,
    )
    env.tests["good"] = lambda status: status in GOOD
    return env


def render(history, thales, output, *, generated_at=None):
    "Write the site to `output`: index, run pages and the data they show."
    data = view(history, thales, generated_at=generated_at)
    env = environment()
    output = Path(output)
    (output / "runs").mkdir(parents=True, exist_ok=True)
    (output / "data").mkdir(parents=True, exist_ok=True)
    (output / "index.html").write_text(
        env.get_template("index.html.j2").render(**data), encoding="utf-8"
    )
    page = env.get_template("run.html.j2")
    for record in data["runs"]:
        target = output / f"{permalink(record)}.html"
        target.write_text(
            page.render(run=record, generated_at=data["generated_at"]), encoding="utf-8"
        )
        target.with_suffix(".json").write_text(
            json.dumps(record, indent=1) + "\n", encoding="utf-8"
        )
    (output / "data" / "history.json").write_text(
        json.dumps(history, indent=1) + "\n", encoding="utf-8"
    )
    (output / "data" / "thales.json").write_text(
        json.dumps(thales, indent=1) + "\n", encoding="utf-8"
    )
    return output

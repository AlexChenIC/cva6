#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Build the Cook CI dashboard: collect runs, read the reference, render.

Run from the repository root:
    GITHUB_TOKEN=... python3 .github/cook/dashboard/dashboard.py collect \\
        --repository OWNER/REPO --history history.json \\
        --source tier1:.github/workflows/cook-tier-ci-regression.yml@main \\
        --source tier2:.github/workflows/cook-tier2-regression.yml@main
    python3 .github/cook/dashboard/dashboard.py thales --output thales.json
    python3 .github/cook/dashboard/dashboard.py render --history history.json \\
        --thales thales.json --output site

A publisher that keeps the history on a branch first reads it, and checks
the collected history before it publishes it:
    GITHUB_TOKEN=... python3 .github/cook/dashboard/dashboard.py seed \\
        --repository OWNER/REPO --branch DATA_BRANCH \\
        --output seed/history.json --base-file seed/base
    python3 .github/cook/dashboard/dashboard.py check-history \\
        --repository OWNER/REPO --previous seed/history.json \\
        --new history.json [--expect-run RUN_ID.ATTEMPT --expect-conclusion C]
seed and check-history exit non-zero when nothing may be published.
"""

import argparse
import json
import os
import shutil
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
# pylint: disable=wrong-import-position
import collect
import render
import thales
from prepare_testlists import REGRESSION_CONFIG
from regression_summary import planned_tests


def selected_tests():
    "Test instances the tiers run, per target, in registry order."
    out = {}
    for profiles in REGRESSION_CONFIG["tiers"].values():
        for profile in profiles:
            target = REGRESSION_CONFIG["profiles"][profile]["target"]
            tests = out.setdefault(target, [])
            for names in planned_tests(profile).values():
                tests += [name for name in names if name not in tests]
    return out


LOGO = HERE.parents[2] / "docs" / "_static" / "openhw-landscape.svg"


def reference_or_unavailable(selected, base, branch):
    "The Thales reference; whatever goes wrong, an unavailable one."
    try:
        return thales.reference(list(selected), selected, base=base, branch=branch)
    except Exception as error:  # the reference must never stop the site
        return thales.unavailable(
            f"reference data unavailable: {error!r}", base, branch
        )


def read_reference(path):
    "The Thales reference file, or an unavailable reference when it is unusable."
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict) or "status" not in data:
            raise ValueError("not a reference")
        return data
    except (OSError, ValueError) as error:
        return thales.unavailable(f"reference file unusable: {error}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    gather = sub.add_parser("collect", help="add completed runs to a history")
    gather.add_argument("--repository", required=True)
    gather.add_argument(
        "--source",
        action="append",
        required=True,
        help="tier1|tier2:.github/workflows/FILE.yml[@BRANCH], repeatable",
    )
    gather.add_argument("--history", type=Path, required=True)
    gather.add_argument("--since", help="ignore runs created before this date")
    gather.add_argument("--max-runs", type=int, default=30)
    ref = sub.add_parser("thales", help="read the Thales reference")
    ref.add_argument("--output", type=Path, required=True)
    ref.add_argument("--base", default=thales.DEFAULT_BASE)
    ref.add_argument("--branch", default="main")
    site = sub.add_parser("render", help="render the static site")
    site.add_argument("--history", type=Path, required=True)
    site.add_argument("--thales", type=Path, required=True)
    site.add_argument("--output", type=Path, required=True)
    site.add_argument("--logo", type=Path, default=LOGO)
    old = sub.add_parser("seed", help="read the history a branch holds")
    old.add_argument("--repository", required=True)
    old.add_argument("--branch", required=True)
    old.add_argument("--output", type=Path, required=True)
    old.add_argument("--base-file", type=Path, required=True)
    check = sub.add_parser("check-history", help="check a history to publish")
    check.add_argument("--repository", required=True)
    check.add_argument("--previous", type=Path)
    check.add_argument("--new", type=Path, required=True)
    check.add_argument("--expect-run", help="RUN_ID.ATTEMPT the history must hold")
    check.add_argument("--expect-conclusion", help="GitHub conclusion of that run")
    args = parser.parse_args(argv)

    if args.command == "seed":
        gh = collect.GitHub(os.environ.get("GITHUB_TOKEN", ""))
        try:
            history, sha = collect.seed(gh, args.repository, args.branch)
        except collect.HistoryError as error:
            print(f"::error::Not publishing: {error}")
            return 1
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.base_file.parent.mkdir(parents=True, exist_ok=True)
        if history is None:
            print(f"No branch {args.branch}: the first publication starts a history")
            args.base_file.write_text("none\n", encoding="utf-8")
        else:
            args.output.write_text(json.dumps(history, indent=1) + "\n", "utf-8")
            args.base_file.write_text(sha + "\n", encoding="utf-8")
            print(f"{len(history['runs'])} run(s) read from {args.branch} at {sha}")
        return 0
    if args.command == "check-history":
        try:
            previous = None
            if args.previous and args.previous.is_file():
                previous = collect.load_history(args.previous, args.repository, [])
            new = json.loads(args.new.read_text(encoding="utf-8"))
            record = collect.check_history(
                previous,
                new,
                args.repository,
                args.expect_run,
                args.expect_conclusion,
            )
        except (OSError, ValueError, collect.HistoryError) as error:
            print(f"::error::Not publishing: {error}")
            return 1
        kept = len((previous or {}).get("runs", []))
        print(f"{kept} earlier record(s) kept, {len(new['runs'])} in all")
        if record:
            print(f"{record['key']}: {record['status']} ({record['conclusion']})")
        return 0

    if args.command == "collect":
        for spec in args.source:
            collect.parse_source(spec)
        history = collect.load_history(args.history, args.repository, args.source)
        gh = collect.GitHub(os.environ.get("GITHUB_TOKEN", ""))
        added = collect.collect(
            gh,
            args.repository,
            args.source,
            history,
            since=args.since,
            max_runs=args.max_runs,
        )
        args.history.parent.mkdir(parents=True, exist_ok=True)
        args.history.write_text(json.dumps(history, indent=1) + "\n", encoding="utf-8")
        print(f"{added} new run(s), {len(history['runs'])} in the history")
    elif args.command == "thales":
        data = reference_or_unavailable(selected_tests(), args.base, args.branch)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        print(f"Thales reference: {data['status']} {' '.join(data['reasons'])}")
    else:
        history = json.loads(args.history.read_text(encoding="utf-8"))
        render.render(history, read_reference(args.thales), args.output)
        if args.logo and args.logo.is_file():
            (args.output / "assets").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(args.logo, args.output / "assets" / args.logo.name)
        print(f"Site written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

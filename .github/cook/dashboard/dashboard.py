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
"""

import argparse
import json
import os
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
    args = parser.parse_args(argv)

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
        selected = selected_tests()
        data = thales.reference(
            list(selected), selected, base=args.base, branch=args.branch
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        print(f"Thales reference: {data['status']} {' '.join(data['reasons'])}")
    else:
        history = json.loads(args.history.read_text(encoding="utf-8"))
        reference = json.loads(args.thales.read_text(encoding="utf-8"))
        render.render(history, reference, args.output)
        print(f"Site written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

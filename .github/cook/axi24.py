#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The AXI24 targets: their registry, checked against this tree, and the plan
of their native Hello smoke.

.github/cook/axi24_targets.json lists the 24 targets of config/target whose
testbench_cfg.yml says `hier: axi`, with the ISA, XLEN and RVH each one is
configured with, and whether its native Hello may be planned (`enabled`) or
is only registered (`pending`). This module never changes what Tier 1 or
Tier 2 run: their registry is prepare_testlists.REGRESSION_CONFIG.

check   Exit non-zero unless the registry is the AXI targets of this tree,
        each with the march/mabi of its isa.yml and the XLEN and RVH of its
        rtl_cfg_pkg.sv. A target added, removed or reconfigured upstream is
        reported, never silently followed.
matrix  The GitHub Actions matrix of the native Hello targets a selection
        names: comma-separated target or batch names, enabled targets only.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

import yaml

REGISTRY = Path(__file__).resolve().with_name("axi24_targets.json")
SCHEMA = "cva6-cook-axi24-targets"
SCHEMA_VERSION = 1
HELLO_STATES = ("enabled", "pending")
TARGET_FIELDS = ("batch", "xlen", "rvh", "march", "mabi", "hello")
ARTIFACT_PREFIX = "axi24-hello-"
TARGET_NAME = re.compile(r"[a-z0-9_]{1,64}")


def load(path=REGISTRY):
    "The registry, after a check of its own structure; ValueError otherwise."
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"unreadable AXI24 registry {path}: {error}") from error
    if not isinstance(data, dict) or (
        data.get("schema"),
        data.get("schema_version"),
    ) != (SCHEMA, SCHEMA_VERSION):
        raise ValueError("not an AXI24 registry of a known schema")
    batches, hello, targets = (
        data.get("batches"),
        data.get("hello"),
        data.get("targets"),
    )
    if (
        not isinstance(batches, list)
        or not batches
        or len(set(batches)) != len(batches)
    ):
        raise ValueError("the registry needs distinct batches")
    if not isinstance(hello, dict) or not isinstance(targets, dict) or not targets:
        raise ValueError("the registry needs hello and targets mappings")
    for target, spec in targets.items():
        if not TARGET_NAME.fullmatch(target):
            raise ValueError(f"bad target name {target!r}")
        if not isinstance(spec, dict) or sorted(spec) != sorted(TARGET_FIELDS):
            raise ValueError(f"{target}: fields must be {', '.join(TARGET_FIELDS)}")
        if spec["batch"] not in batches:
            raise ValueError(f"{target}: unknown batch {spec['batch']!r}")
        if spec["xlen"] not in (32, 64) or not isinstance(spec["rvh"], bool):
            raise ValueError(f"{target}: bad xlen or rvh")
        if not isinstance(spec["march"], str) or not spec["march"].startswith(
            f"rv{spec['xlen']}"
        ):
            raise ValueError(f"{target}: march of another XLEN")
        if not isinstance(spec["mabi"], str) or spec["hello"] not in HELLO_STATES:
            raise ValueError(f"{target}: bad mabi or hello state")
    names = "".join(f"{target}\n" for target in sorted(targets))
    if hashlib.sha256(names.encode()).hexdigest() != hello.get("targets_sha256"):
        raise ValueError("the target list is not the one its sources selected")
    return data


def _read_yaml(path):
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def tree_target(root, target):
    """What config/target/TARGET of the tree at `root` configures: hier,
    march, mabi, xlen and rvh, None where a file does not say."""
    directory = Path(root) / "config" / "target" / target
    bench = _read_yaml(directory / "testbench_cfg.yml") or {}
    isa = _read_yaml(directory / "isa.yml") or {}
    try:
        package = (directory / "rtl_cfg_pkg.sv").read_text(encoding="utf-8")
    except OSError:
        package = ""
    xlen = re.search(r"localparam\s+CVA6ConfigXlen\s*=\s*(\d+)\s*;", package)
    rvh = re.findall(r"\bRVH\s*:\s*bit'\(([01])\)", package)
    return {
        "hier": bench.get("hier"),
        "march": isa.get("march"),
        "mabi": isa.get("mabi"),
        "xlen": int(xlen.group(1)) if xlen else None,
        # One RVH field per configuration package: anything else is unknown.
        "rvh": rvh[0] == "1" if len(rvh) == 1 else None,
    }


def tree_axi_targets(root):
    "Names of the targets of the tree at `root` that the TestHarness runs."
    base = Path(root) / "config" / "target"
    return sorted(
        path.name
        for path in base.iterdir()
        if path.is_dir()
        and (_read_yaml(path / "testbench_cfg.yml") or {}).get("hier") == "axi"
    )


def check(registry, root):
    "Why the registry is not the AXI targets of the tree at `root`, if it is not."
    targets = registry["targets"]
    problems = []
    found = tree_axi_targets(root)
    for target in sorted(set(found) - set(targets)):
        problems.append(f"{target}: an AXI target of the tree, not registered")
    for target in sorted(set(targets) - set(found)):
        problems.append(f"{target}: registered, not an AXI target of the tree")
    for target in sorted(set(targets) & set(found)):
        spec, tree = targets[target], tree_target(root, target)
        for field in ("march", "mabi", "xlen", "rvh"):
            if tree[field] != spec[field]:
                problems.append(
                    f"{target}: {field} {spec[field]!r} registered,"
                    f" {tree[field]!r} in config/target"
                )
    return problems


def hello_targets(registry, selection):
    """The enabled targets that `selection` names, in registry order: target
    or batch names, comma-separated. A pending, unknown or empty selection is
    refused: nothing is planned by default or silently skipped."""
    targets = registry["targets"]
    wanted = [item.strip() for item in (selection or "").split(",") if item.strip()]
    if not wanted:
        raise ValueError("no native Hello target selected")
    chosen = set()
    for item in wanted:
        if item in registry["batches"]:
            names = [t for t, spec in targets.items() if spec["batch"] == item]
        elif item in targets:
            names = [item]
        else:
            raise ValueError(f"not an AXI24 target or batch: {item}")
        pending = [t for t in names if targets[t]["hello"] != "enabled"]
        if pending:
            raise ValueError(
                f"native Hello not enabled for {', '.join(pending)} (selected by {item})"
            )
        chosen.update(names)
    return [target for target in targets if target in chosen]


def matrix_entry(registry, target):
    "The matrix entry of the native Hello of `target`."
    return {
        "target": target,
        "batch": registry["targets"][target]["batch"],
        "mode": registry["hello"]["mode"],
        "artifact": f"{ARTIFACT_PREFIX}{target}",
    }


def matrix(registry, selection):
    "GitHub Actions matrix of the native Hello targets `selection` names."
    return {
        "include": [
            matrix_entry(registry, target)
            for target in hello_targets(registry, selection)
        ]
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--registry", type=Path, default=REGISTRY)
    commands = parser.add_subparsers(dest="command", required=True)
    tree = commands.add_parser("check", help="check the registry against a tree")
    tree.add_argument("--root", type=Path, default=Path.cwd())
    plan = commands.add_parser("matrix", help="print the native Hello matrix")
    plan.add_argument("--hello", required=True, help="enabled targets or batches")
    args = parser.parse_args(argv)
    try:
        registry = load(args.registry)
        if args.command == "check":
            problems = check(registry, args.root)
            for problem in problems:
                print(f"::error::{problem}")
            if problems:
                return 1
            enabled = [
                t for t, s in registry["targets"].items() if s["hello"] == "enabled"
            ]
            print(
                f"{len(registry['targets'])} AXI targets registered, as configured"
                f" in config/target; native Hello enabled: {', '.join(enabled)}"
            )
            return 0
        print(json.dumps(matrix(registry, args.hello), separators=(",", ":")))
        return 0
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

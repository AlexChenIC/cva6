# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Select upstream tests without replacing their startup or compiler options.

REGRESSION_CONFIG is the only place that says which tier runs which profile,
on which target, in which mode and with which tests. The workflows read their
matrix from it (`matrix` command) or are checked against it by the unit tests.

Each suite records its `basis`, the evidence it was selected on:
  thales-observed  the same test passed on the same target in a public
                   Thales pipeline (VCS/UVM, self-checking, no Spike tandem);
  target-mapped    the testlist is mapped to the target in
                   flows/macros/full_regression.py, no per-test result seen;
  project-added    added for this CI only.
"""

import argparse
import copy
import json
from pathlib import Path
import sys

import yaml

BASES = ("thales-observed", "target-mapped", "project-added")

# Reuse upstream definitions and startup; only bound the software ISA/selection.
_RV32_PROFILE = {
    "tandem_enabled": True,
    "target": "fpga_linux_cv32a6",
    "march": "rv32imc_zicsr_zifencei",
    "mabi": "ilp32",
    "environment": "upstream-riscv-tests-p",
    "suites": {
        "basic": {
            "source": "verif/tests/base_rv32_p.yaml",
            "tests": [
                "rv32ui-p-add",
                "rv32ui-p-lw",
                "rv32ui-p-sw",
                "rv32ui-p-beq",
                "rv32ui-p-jal",
            ],
            "enabled": 5,
            "basis": "thales-observed",
        },
        "integer-extra": {
            "source": "verif/tests/testlist_riscv-tests-cv32a60x-p.yaml",
            "tests": ["rv32ui-p-sub", "rv32ui-p-xor", "rv32ui-p-sll"],
            "enabled": 3,
            "basis": "project-added",
        },
    },
}

_RV64_PROFILE = {
    **_RV32_PROFILE,
    "tandem_enabled": False,
    "target": "profile_rva20s64",
    "march": "rv64imc_zicsr_zifencei",
    "mabi": "lp64",
    "environment": "upstream-custom-crt",
    "suites": {
        "basic": {
            "source": "verif/tests/base_rv64_p.yaml",
            "tests": ["alu_chain_test", "fence_i_smc"],
            "enabled": 2,
            "basis": "thales-observed",
        },
    },
}

REGRESSION_CONFIG = {
    "schema_version": 2,
    "tiers": {
        "tier1": ["rv32-scalar", "rv32-superscalar", "rv64"],
    },
    "profiles": {
        "rv32-scalar": _RV32_PROFILE,
        "rv32-superscalar": {**_RV32_PROFILE, "target": "summit_titlis"},
        "rv64": _RV64_PROFILE,
    },
}


def mode(profile):
    "Validation mode of a profile, as the workflows and reports name it."
    config = REGRESSION_CONFIG["profiles"][profile]
    return "live Spike" if config["tandem_enabled"] else "self-check"


def tier_of(profile):
    "The tier that runs `profile`."
    for tier, profiles in REGRESSION_CONFIG["tiers"].items():
        if profile in profiles:
            return tier
    raise ValueError(f"Profile in no tier: {profile}")


def names(data):
    if not isinstance(data, dict) or not isinstance(data.get("testlist"), list):
        raise ValueError("Expected a testlist sequence")
    result = []
    for entry in data["testlist"]:
        name = entry.get("test") if isinstance(entry, dict) else None
        if (
            not isinstance(name, str)
            or name in ("", ".", "..")
            or Path(name).name != name
        ):
            raise ValueError("Invalid test name")
        iterations = entry.get("iterations", 1)
        if type(iterations) is not int or iterations < 0:
            raise ValueError("Invalid iterations")
        result.extend(f"{name}_{i}" for i in range(iterations))
    if not result or len(set(result)) != len(result):
        raise ValueError("Empty or duplicate testlist")
    return result


def materialize(profile, output):
    config = copy.deepcopy(REGRESSION_CONFIG["profiles"][profile])
    output.mkdir(parents=True, exist_ok=True)
    lists, seen = {}, set()
    for suite, spec in config["suites"].items():
        path = Path(spec["source"])
        entries = yaml.safe_load(path.read_text())["testlist"]
        if "tests" in spec:
            selected = []
            for name in spec["tests"]:
                matches = [entry for entry in entries if entry.get("test") == name]
                if len(matches) != 1:
                    raise ValueError(f"Missing or duplicate source test: {name}")
                selected.append(matches[0])
            entries = selected
        data = {"testlist": copy.deepcopy(entries)}
        for entry in data["testlist"]:
            entry.setdefault("march", spec.get("march", config["march"]))
            entry.setdefault("mabi", config["mabi"])
        planned = names(data)
        if len(planned) != spec["enabled"] or seen.intersection(planned):
            raise ValueError("Reviewed count changed or cross-suite ELF names collide")
        seen.update(planned)
        destination = output / f"{profile}-{suite}.yaml"
        destination.write_text(yaml.safe_dump(data, sort_keys=False))
        lists[suite] = str(destination)
    (output / "provenance.yml").write_text(
        yaml.safe_dump(
            dict(
                profile=profile,
                config=config,
                lists=lists,
            ),
            sort_keys=False,
        )
    )
    return config, lists


def check_config():
    "Raise on an inconsistent REGRESSION_CONFIG."
    profiles = REGRESSION_CONFIG["profiles"]
    listed = [p for tier in REGRESSION_CONFIG["tiers"].values() for p in tier]
    if sorted(listed) != sorted(profiles) or len(set(listed)) != len(listed):
        raise ValueError("Every profile must belong to exactly one tier")
    for profile, config in profiles.items():
        for suite, spec in config["suites"].items():
            if spec.get("basis") not in BASES:
                raise ValueError(f"{profile}/{suite}: unknown basis")
            if len(spec["tests"]) != spec["enabled"]:
                raise ValueError(f"{profile}/{suite}: enabled differs from tests")
    for tier, members in REGRESSION_CONFIG["tiers"].items():
        targets = [profiles[p]["target"] for p in members]
        if len(set(targets)) != len(targets):
            raise ValueError(f"{tier}: one profile per target, artifacts by target")


def matrix(tier, selected=""):
    "GitHub Actions matrix of a tier, optionally restricted to some profiles."
    check_config()
    if tier not in REGRESSION_CONFIG["tiers"]:
        raise ValueError(f"Unknown tier: {tier}")
    members = REGRESSION_CONFIG["tiers"][tier]
    wanted = [p.strip() for p in selected.split(",") if p.strip()]
    unknown = [p for p in wanted if p not in members]
    if unknown:
        raise ValueError(f"Not {tier} profiles: {', '.join(unknown)}")
    include = []
    for profile in wanted or members:
        target = REGRESSION_CONFIG["profiles"][profile]["target"]
        include.append(
            {
                "profile": profile,
                "core": target,
                "mode": mode(profile),
                # One profile per target in a tier: named like Tier 1's.
                "artifact": f"{tier}-regression-{target}",
            }
        )
    return {"include": include}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("matrix", help="print the matrix of a tier as JSON")
    plan.add_argument("--tier", required=True)
    plan.add_argument("--profiles", default="", help="comma-separated subset")
    describe = commands.add_parser("describe", help="print a profile as JSON")
    describe.add_argument("--profile", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "matrix":
            print(json.dumps(matrix(args.tier, args.profiles), separators=(",", ":")))
        else:
            config = REGRESSION_CONFIG["profiles"].get(args.profile)
            if config is None:
                raise ValueError(f"Unknown profile: {args.profile}")
            print(
                json.dumps(
                    {
                        "profile": args.profile,
                        "tier": tier_of(args.profile),
                        "mode": mode(args.profile),
                        **config,
                    }
                )
            )
    except ValueError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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

# Tier 2 adds tests to the Tier 1 suites of each target. Same target, same
# mode, same TestHarness build: the extra suites run next to the Tier 1 ones.
# Every extra test passed on its target in Thales pipeline 66508 (main,
# c6ef9a6b) and keeps its upstream sources, startup and options.
_RV32_EXTRA_SUITES = {
    "endianness": {
        "source": "verif/tests/base_le.yaml",
        "tests": ["mbe_ro_zero"],
        "enabled": 1,
        "basis": "thales-observed",
    },
    "load-store": {
        "source": "verif/tests/base_rv32_p.yaml",
        "tests": ["false_4k_alias"],
        "enabled": 1,
        "basis": "thales-observed",
    },
}

_RV32_SCALAR_ONLY_SUITES = {
    # fpga_linux_cv32a6 implements A: compile for it, not for the Tier 1
    # ISA without A, so that the atomics are really executed.
    "atomics": {
        "source": "verif/tests/base_rv32_amo_p.yaml",
        "tests": ["rv32ua-p-amomax_w", "rv32ua-p-lrsc"],
        "enabled": 2,
        "march": "rv32imac_zicsr_zifencei",
        "basis": "thales-observed",
    },
}

_RV32_SUPERSCALAR_ONLY_SUITES = {
    "misaligned-fetch": {
        "source": "verif/tests/base_rv32_ma_fetch.yaml",
        "tests": ["rv32mi-p-ma_fetch"],
        "enabled": 1,
        "basis": "thales-observed",
    },
}

_RV64_EXTRA_SUITES = {
    "base-extra": {
        "source": "verif/tests/base_rv64_p.yaml",
        "tests": [
            "rv64ui-p-add",
            "rv64ui-p-lw",
            "rv64ui-p-sw",
            "rv64ui-p-beq",
            "rv64ui-p-jal",
        ],
        "enabled": 5,
        "basis": "thales-observed",
    },
    "misaligned-fetch": {
        "source": "verif/tests/base_rv64_ma_fetch.yaml",
        "tests": ["rv64mi-p-ma_fetch"],
        "enabled": 1,
        "basis": "thales-observed",
    },
    "endianness": {
        "source": "verif/tests/base_le.yaml",
        "tests": ["mbe_ro_zero"],
        "enabled": 1,
        "basis": "thales-observed",
    },
    # profile_rva20s64 implements A, like the RV32 atomics above.
    "atomics": {
        "source": "verif/tests/base_rv64_amo_p.yaml",
        "tests": ["rv64ua-p-amomax_d", "rv64ua-p-lrsc"],
        "enabled": 2,
        "march": "rv64imac_zicsr_zifencei",
        "basis": "thales-observed",
    },
}

# Tests that pass on these targets in the Thales CI, which runs them on the
# UVM testbench without live Spike, but not in this flow. They stay out of
# Tier 2 until the cause is fixed where it lies; they are never weakened here.
# Each one is excluded on the targets it names only, with what was observed,
# whether the cause is confirmed or still pending, and when to try it again.
TIER2_EXCLUSIONS = (
    {
        "targets": ["fpga_linux_cv32a6"],
        "source": "verif/tests/base_rv32_ma_fetch.yaml",
        "test": "rv32mi-p-ma_fetch",
        "cause": "reference model configuration",
        "reason": "Machine-mode riscv-tests set mstatus.MPP to M (csrs mstatus"
        " with 0x1800) before mret. The Spike configuration of this target does"
        " not let MPP be written (config/target/fpga_linux_cv32a6/spike.yaml:"
        " mstatus_write_mask 0x88, mstatus_override_mask 0x1800, no override"
        " value), so Spike's mret enters U-mode while the core, which writes"
        " MPP, stays in M-mode. summit_titlis has the same masks but only"
        " M-mode, so mret stays in M-mode there and the test passes.",
        "evidence": "Live Spike reports 5 mismatches from the csrs mstatus: Spike"
        " reads mstatus as 0 after it (tandem.log), and from the mret on the"
        " core runs in M-mode and Spike in U-mode.",
        "root_cause": "pending",
        "retry_when": "The Spike configuration of fpga_linux_cv32a6 keeps"
        " mstatus.MPP as the core does, or a run with that change passes.",
    },
    {
        "targets": ["fpga_linux_cv32a6"],
        "source": "verif/tests/base_rv32_hpm.yaml",
        "test": "rv32-hpm-shadow-read",
        "cause": "reference model configuration",
        "reason": "Same startup divergence on mstatus.MPP as rv32mi-p-ma_fetch:"
        " after the mret, Spike runs the test in U-mode.",
        "evidence": "Live Spike reports 5 mismatches from the csrs mstatus of"
        " the startup code; Spike, in U-mode, traps on the csrw mcountinhibit"
        " that the core executes in M-mode.",
        "root_cause": "pending",
        "retry_when": "With rv32mi-p-ma_fetch on this target.",
    },
    {
        "targets": ["fpga_linux_cv32a6", "summit_titlis"],
        "source": "verif/tests/base_rv32_p.yaml",
        "test": "mcause_warl",
        "cause": "reference model",
        "reason": "The core legalizes mcause writes, as the test expects (all"
        " ones read back as 0x8000001f), but the vendored Spike keeps every bit,"
        " so live Spike stops at the first csrw mcause.",
        "evidence": "Live Spike reports 5 mismatches from the first csrw mcause"
        " on both targets: after writing all ones the core reads 0x8000001f,"
        " the value the test expects, and Spike 0xffffffff.",
        "root_cause": "pending",
        "retry_when": "The vendored Spike models the legal values of mcause"
        " for these targets.",
    },
    {
        "targets": ["profile_rva20s64"],
        "source": "verif/tests/base_rv64_p.yaml",
        "test": "mcause_warl",
        "cause": "test software",
        "reason": "main overwrites the callee-saved s0 and does not restore it."
        " After main returns, the startup code, built without optimization,"
        " gets AXI error responses on the TestHarness and ends in the trap"
        " handler (tohost 1337); the UVM memory model answers any address.",
        "evidence": "The program ends with tohost 1337 after 2585 cycles; the"
        " TestHarness reports AXI B and R error responses just before.",
        "root_cause": "pending",
        "retry_when": "The test keeps s0 across main, or its startup no longer"
        " depends on it.",
    },
)


def _extend(profile, *extra):
    "Copy of `profile` with more suites after its own."
    suites = dict(profile["suites"])
    for more in extra:
        suites.update(more)
    return {**profile, "environment": "upstream-testlists", "suites": suites}


REGRESSION_CONFIG = {
    "schema_version": 2,
    "tiers": {
        "tier1": ["rv32-scalar", "rv32-superscalar", "rv64"],
        "tier2": ["tier2-rv32-scalar", "tier2-rv32-superscalar", "tier2-rv64"],
    },
    "profiles": {
        "rv32-scalar": _RV32_PROFILE,
        "rv32-superscalar": {**_RV32_PROFILE, "target": "summit_titlis"},
        "rv64": _RV64_PROFILE,
        "tier2-rv32-scalar": _extend(
            _RV32_PROFILE, _RV32_EXTRA_SUITES, _RV32_SCALAR_ONLY_SUITES
        ),
        "tier2-rv32-superscalar": _extend(
            {**_RV32_PROFILE, "target": "summit_titlis"},
            _RV32_EXTRA_SUITES,
            _RV32_SUPERSCALAR_ONLY_SUITES,
        ),
        "tier2-rv64": _extend(_RV64_PROFILE, _RV64_EXTRA_SUITES),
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

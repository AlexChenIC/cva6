# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Evidence of the Thales port cases, read by regression_summary.py.

Each case of a Thales port profile is judged by the rules frozen in
thales_port.json before any run (`judging`): a Cook pass alone is not
enough. A self-check case also needs the program's own end in the log (one
`*** SUCCESS *** (tohost = 0) after N cycles` line of its own ELF, N > 0, no
failure marker) and the digests of its ELF and of the TestHarness model the
runner recorded. A live Spike case adds the comparison checks of the tier
regressions. pk also needs its own build (pk-build pass, riscv-pk commit, pk
and SimDTM library digests) and its program's compilation.

Each case carries the Thales result of the same test on the same target
(pipeline, status, cycles) for reference only: a Thales PASS never makes a
fork case pass, and no result is taken from another target.
"""

import re

from prepare_testlists import (
    DIAG_KIND,
    PK_SUITE,
    PK_TEST,
    THALES_PORT,
    REGRESSION_CONFIG,
    suite_mode,
)

# The harness prints the path of the ELF it loaded, then its end. The
# program's own output may precede it on the same line, without a newline
# (pk-hello-world prints "Hello World !"): the ELF is read from the first
# "/" of the line, and loaded() checks the end of that path.
SUCCESS = re.compile(
    r"(?P<elf>/\S*) \*\*\* SUCCESS \*\*\* \(tohost = 0\)"
    r" after (?P<cycles>\d+) cycles"
)
FAILURE_MARKERS = (
    "*** FAILED ***",
    "SIMULATION FAILED",
    "[FAILED]",
    "UVM_ERROR",
    "UVM_FATAL",
)
INSTANCE = re.compile(r"^(?P<test>.+)_(?P<iteration>\d+)$")


def reference(profile, suite, test):
    """Thales result of a planned case on the profile's target: pipeline,
    status and cycles, or None."""
    config = REGRESSION_CONFIG["profiles"][profile]
    target = config["target"]
    pipeline = THALES_PORT["source"]["pipeline"]
    if suite == PK_SUITE:
        pk = THALES_PORT["targets"][target]["pk"] or {}
        thales = pk.get("thales") or {}
        return {
            "pipeline": pipeline,
            "status": thales.get("status"),
            "cycles": thales.get("cycles"),
            "simulator": thales.get("simulator"),
            "class": pk.get("class"),
        }
    match = INSTANCE.match(test)
    if not match:
        return None
    name, iteration = match.group("test"), int(match.group("iteration"))
    if config.get("kind") == DIAG_KIND:
        items = [
            item
            for item in THALES_PORT["diagnostic"]
            if item["target"] == target
            and item["source"] == config["suites"].get(suite, {}).get("source")
        ]
    else:
        spec = THALES_PORT["targets"][target]["suites"].get(suite) or {}
        items = spec.get("tests") or []
    for item in items:
        if item["test"] == name and item["iteration"] == iteration:
            thales = item["thales"]
            return {
                "pipeline": pipeline,
                "status": thales["status"],
                "cycles": thales["cycles"],
            }
    return None


def case_mode(profile, suite):
    "Mode of one case of a Thales port profile, as frozen."
    config = REGRESSION_CONFIG["profiles"][profile]
    if suite == PK_SUITE:
        return "native"
    return suite_mode(config, config["suites"][suite])


def loaded(elf, target, test):
    """Whether the harness loaded the program of `test`: its ELF, or for pk
    the pk this job built for the target (the program is pk's argument)."""
    if test == PK_TEST:
        return f"/build/{target}/pk/install/" in elf and elf.endswith("/bin/pk")
    return elf.endswith(f"/build/{target}/compile/{test}/{test}.elf")


def check_log_end(text, target, test, failures, gaps):
    """The program's own end in the simulation log: its ELF, a positive cycle
    count, no failure marker. Returns the cycles, or None."""
    markers = [marker for marker in FAILURE_MARKERS if marker in text]
    if markers:
        failures.append(
            f"failure marker(s) in the simulation log: {', '.join(markers)}"
        )
    ends = [m for m in map(SUCCESS.search, text.splitlines()) if m]
    if len(ends) != 1:
        gaps.append(f"{len(ends)} tohost success lines with a cycle count")
        return None
    if not loaded(ends[0].group("elf"), target, test):
        failures.append(
            f"the run loaded {ends[0].group('elf')}, not the program of {test}"
        )
    cycles = int(ends[0].group("cycles"))
    if cycles <= 0:
        failures.append("the run ended after no cycle")
    return cycles


def check_pk(root, target, identity, read_yaml, failures, gaps):
    "The independent pk build and its program; extends failures and gaps."
    build = root / "build" / target
    built = read_yaml(build / "pk" / "cook_report.yml")
    compiled = read_yaml(build / "compile" / PK_TEST / "cook_report.yml")
    if built is None:
        gaps.append("no pk-build report")
    elif built.get("status") != "pass":
        failures.append(f"pk-build {built.get('status')!r}")
    if compiled is None:
        gaps.append("no pk-hello-world compile report")
    elif compiled.get("status") != "pass":
        failures.append(f"pk-hello-world compilation {compiled.get('status')!r}")
    pk = identity.get("pk") or {}
    missing = [
        field
        for field in ("riscv_pk", "pk_sha256", "dtm_lib_sha256", "march", "mabi")
        if not pk.get(field)
    ]
    if missing:
        gaps.append(f"pk build without {', '.join(missing)}")
    return {
        "build": (built or {}).get("status", "missing"),
        "compile": (compiled or {}).get("status", "missing"),
        **{
            key: pk.get(key)
            for key in ("riscv_pk", "pk_sha256", "dtm_lib_sha256", "march", "mabi")
        },
    }


def check_case(
    root, profile, suite, test, run_dir, identity, read_yaml, failures, gaps
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Port-specific evidence of one case: its mode, digests, end of log and
    Thales reference; pk also its build. Extends `failures` and `gaps`."""
    config = REGRESSION_CONFIG["profiles"][profile]
    target = config["target"]
    mode = case_mode(profile, suite)
    elfs = identity.get("elf_sha256") or {}
    models = identity.get("models") or {}
    result = {
        "mode": mode,
        "stage": "generic" if suite == PK_SUITE else config["suites"][suite]["stage"],
        "elf_sha256": elfs.get(test),
        "model_sha256": models.get("tandem" if mode == "live Spike" else "notrace"),
        "cycles": None,
        "thales": reference(profile, suite, test),
    }
    if not result["elf_sha256"]:
        gaps.append("no ELF digest recorded")
    if not result["model_sha256"]:
        gaps.append("no TestHarness model digest recorded")
    if result["thales"] is None:
        gaps.append("no Thales reference for this case")
    try:
        text = (run_dir / "testharness.log").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        text = None
    if text is not None:
        result["cycles"] = check_log_end(text, target, test, failures, gaps)
    if suite == PK_SUITE:
        result["pk"] = check_pk(root, target, identity, read_yaml, failures, gaps)
    return result

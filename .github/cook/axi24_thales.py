#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Plan and reconcile the native TestHarness port of Thales pipeline 66508."""

import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import sys

import axi24
import regression_summary as rs

CASES = Path(__file__).with_name("axi24_thales_cases.tsv")
CASES_SHA256 = "f4462dd422022c8eae4864e507ba91f45c24fecb9d86a7b850dc5749513707e0"
ANCHOR = {
    "pipeline": 66508,
    "commit": "c6ef9a6b53272c1e708ef2ba85229a57eb4a4f4f",
    "data_sha256": "48e3a8886ea9f70d559d76f190d0da526044390da081e3dfe42802a8927a1e4a",
}
PREFIX = "axi24-thales-"


def records():
    contents = CASES.read_bytes()
    if hashlib.sha256(contents).hexdigest() != CASES_SHA256:
        raise ValueError("the reviewed 66508 case list changed")
    rows = list(csv.DictReader(contents.decode().splitlines(), delimiter="\t"))
    for row in rows:
        row["id"] = "/".join(row[k] for k in ("target", "suite", "test", "iteration"))
        row["iteration"] = int(row["iteration"])
        row["source_cycles"] = int(row["source_cycles"])
    return rows


def dependencies(cases):
    requested = []
    if any(c["program"].startswith("verif/tests/riscv-tests/") for c in cases):
        requested.append("riscv-tests")
    if any(c["mode"] == "native" for c in cases):
        requested.append("riscv-pk")
    return requested


def target_cases(target, registry, rows):
    if (
        target not in registry["targets"]
        or registry["targets"][target]["hello"] != "enabled"
    ):
        raise ValueError(f"{target}: AXI24 target is not enabled")
    cases = [row for row in rows if row["target"] == target]
    if not cases:
        raise ValueError(f"{target}: no frozen Thales cases")
    return cases


def source_matches(source, expected, actual_run, launcher):
    return (
        source["expected_sha"] == source["dut_sha"] == expected
        and source["launcher"] == launcher
        and launcher["sha"] == launcher["workflow_sha"] == expected
        and source["repository"] == actual_run["repository"]
        and source["dut_ref"] == actual_run["ref"]
        and all(source[k] == actual_run[k] for k in ("event", "run_id", "run_attempt"))
    )


def check_archive(root, case, result, package):
    """Re-read the per-test raw evidence from the downloaded target package."""
    from native_hello import elf_header, sha256

    target = case["target"]
    test = (
        case["test"]
        if case["mode"] == "native"
        else f"{case['test']}_{case['iteration']}"
    )
    tandem = case["mode"] == "live Spike"
    base = root / "build" / target
    mode = "sim_rtl_verilator_testharness" + ("_tandem" if tandem else "")
    report = rs.read_yaml(base / "simulation" / mode / test / "cook_report.yml") or {}
    compile_report = rs.read_yaml(base / "compile" / test / "cook_report.yml") or {}
    out = root / "ci-results" / ("thales-" + target)
    elf = out / "elf" / (test + ".elf")
    ctx = compile_report.get("context", {})
    run = report.get("context", {})
    if (
        compile_report.get("recipe") != "sw-compile"
        or compile_report.get("status") != "pass"
        or report.get("recipe") != "verilator-testharness-run"
        or report.get("status") != "pass"
        or ctx.get("target") != target
        or run.get("target") != target
        or ctx.get("test_name") != test
        or run.get("test_name") != test
        or run.get("tandem_enabled") is not tandem
        or ctx.get("march") != case["march"]
        or ctx.get("mabi") != case["mabi"]
        or ctx.get("compiler_version") != result["compiler"]
        or sha256(elf) != result["elf_sha256"]
        or elf_header(elf) != result["header"]
    ):
        raise ValueError(
            f"{case['id']}: archived compile, ELF or simulation identity mismatch"
        )
    if not any(str(n).endswith(case["program"]) for n in ctx.get("src_files", [])):
        raise ValueError(f"{case['id']}: archived compiler input differs")
    input_digest = sha256(out / "inputs" / (test + Path(case["program"]).suffix))
    if (
        input_digest != result["program_sha256"]
        or (input_digest == case["source_program_sha256"])
        != result["source_program_match"]
    ):
        raise ValueError(
            f"{case['id']}: archived program digest or source comparison differs"
        )
    model = package["models"]["tandem" if tandem else "notrace"]
    manifest = rs.read_yaml(base / "elab" / mode / "cook_manifest.yml") or {}
    if model["sha256"] != result["model_sha256"] or manifest.get("options") != {
        "target": target,
        "comp_mode": "rtl",
        "trace_mode": "notrace",
        "tandem_enabled": tandem,
    }:
        raise ValueError(f"{case['id']}: archived model identity mismatch")
    log = (base / "simulation" / mode / test / "testharness.log").read_text(
        errors="replace"
    )
    exits = re.findall(
        r"(/\S*) \*\*\* SUCCESS \*\*\* \(tohost = 0\) after (\d+) cycles", log
    )
    if (
        len(exits) != 1
        or log.count("*** SUCCESS ***") != 1
        or rs.LOG_FAILURE_MARKER.search(log)
        or re.search(r"(?m)^%Error|terminate called|Assertion failed", log)
        or int(exits[0][1]) != result["cycles"]
    ):
        raise ValueError(f"{case['id']}: conflicting or missing raw simulation exit")
    if case["mode"] == "native":
        pk = result["pk"]
        pk_report = rs.read_yaml(base / "pk" / "cook_report.yml") or {}
        opts = (rs.read_yaml(base / "pk" / "cook_manifest.yml") or {}).get(
            "options", {}
        )
        if (
            exits[0][0] != pk["loaded"]
            or pk["loaded"] != opts.get("pk")
            or pk_report.get("status") != "pass"
            or pk_report.get("recipe") != "pk-build"
            or opts.get("target") != target
            or opts.get("march") != case["march"]
            or opts.get("mabi") != case["mabi"]
            or sha256(out / "pk" / "pk") != pk["pk_sha256"]
            or sha256(out / "pk" / "libpk_dtm.so") != pk["dtm_sha256"]
            or pk["riscv_pk"] != package["dependency_commits"]["riscv-pk"]
        ):
            raise ValueError(f"{case['id']}: proxy kernel evidence mismatch")
    else:
        if not exits[0][0].endswith(f"/build/{target}/compile/{test}/{test}.elf"):
            raise ValueError(f"{case['id']}: the harness loaded another executable")
        # Individual Cook reports must also agree with the parent testlist rows.
        stem = case["suite"] + (
            "-reference" if case["pilot_group"] == "accepted" else "-diagnostic"
        )
        for path, table in (
            (base / "compile" / stem, "Compilation results"),
            (
                base
                / "simulation"
                / ("testharness_verilator_" + stem + ("_tandem" if tandem else "")),
                "Test results",
            ),
        ):
            batch = rs.read_yaml(path / "cook_report.yml")
            tables = list(rs.metric_tables(batch, table))
            matching = [r for t in tables for r in t if r.get("test") == test]
            if (
                len(tables) != 1
                or len(matching) != 1
                or matching[0].get("status") != "pass"
            ):
                raise ValueError(
                    f"{case['id']}: raw {table} disagrees with case verdict"
                )
        if tandem:
            again = rs.check_case(
                root, target, case["suite"], test, True, {test: "pass"}
            )
            if again["verdict"] != "pass" or again["native"] != result["native"]:
                raise ValueError(f"{case['id']}: raw live Spike evidence disagrees")


def evaluate(package, target, cases, expected, actual_run, launcher, root):
    """The uploaded target must account for each frozen ID exactly once."""
    if (
        package["target"] != target
        or package["anchor"] != ANCHOR
        or package["case_list_sha256"] != CASES_SHA256
    ):
        raise ValueError(f"{target}: package is for another target or plan")
    if not source_matches(package["source"], expected, actual_run, launcher):
        raise ValueError(f"{target}: run, checkout or launcher mismatch")
    if package["plan"] != [c["id"] for c in cases]:
        raise ValueError(f"{target}: the executed plan differs from the frozen list")
    if (root / "ci-results/source-revision.txt").read_text().strip() != expected:
        raise ValueError(f"{target}: actual checkout record differs")
    results = package["cases"]
    if [r["id"] for r in results] != package["plan"]:
        raise ValueError(f"{target}: missing, extra or duplicate case evidence")
    counts = Counter()
    for case, result in zip(cases, results):
        if result["reference"] != case:
            raise ValueError(f"{case['id']}: reference mismatch")
        if result["status"] == "pass":
            for k in ("elf_sha256", "model_sha256", "program_sha256"):
                if not _digest(result.get(k)):
                    raise ValueError(f"{case['id']}: missing {k}")
            if (
                result.get("errors")
                or result.get("cycles", 0) <= 0
                or not result.get("executed")
                or result.get("tohost") != 0
                or result.get("compiler") != "riscv-none-elf-gcc (GCC) 15.2.0"
                or result.get("march") != case["march"]
                or result.get("mabi") != case["mabi"]
            ):
                raise ValueError(
                    f"{case['id']}: pass is inconsistent with its execution"
                )
            if case["mode"] == "live Spike":
                native = result.get("native") or {}
                if (
                    native.get("instr_count", 0) <= 0
                    or native.get("mismatches_count") != 0
                    or native.get("exit_cause") != "SUCCESS"
                ):
                    raise ValueError(f"{case['id']}: missing live Spike agreement")
            if case["mode"] == "native":
                pk = result.get("pk") or {}
                if not all(_digest(pk.get(k)) for k in ("pk_sha256", "dtm_sha256")):
                    raise ValueError(f"{case['id']}: missing proxy kernel identity")
            check_archive(root, case, result, package)
        elif result["status"] not in ("failed", "unproven", "not_run"):
            raise ValueError(f"{case['id']}: unknown verdict")
        counts[result["status"]] += 1
        counts["executed"] += int(result.get("executed") is True)
    return dict(counts)


def _digest(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def aggregate(root, matrix, expected, registry):
    import os

    rows = records()
    planned = [e["target"] for e in matrix["include"]]
    if (
        not planned
        or len(set(planned)) != len(planned)
        or any(
            entry != axi24.matrix_entry(registry, entry["target"])
            for entry in matrix["include"]
        )
    ):
        raise ValueError("empty, duplicate or unrecognized planned target")
    raw_run = rs.run_identity(os.environ)
    raw_run.update(
        repository=os.environ["GITHUB_REPOSITORY"], ref=os.environ["GITHUB_REF_NAME"]
    )
    launcher = rs.launcher_block(os.environ)
    result = dict(
        anchor=ANCHOR,
        case_list_sha256=CASES_SHA256,
        planned_sha=expected,
        run=raw_run,
        launcher=launcher,
        planned=planned,
        targets={},
        errors=[],
    )
    received = {p.name for p in root.iterdir() if p.is_dir()}
    if received != {PREFIX + t for t in planned}:
        result["errors"].append(f"received target packages: {sorted(received)}")
    for target in planned:
        try:
            cases = target_cases(target, registry, rows)
            path = (
                root
                / (PREFIX + target)
                / "ci-results"
                / ("thales-" + target)
                / "result.json"
            )
            pack = json.loads(path.read_text())
            counts = evaluate(
                pack,
                target,
                cases,
                expected,
                raw_run,
                launcher,
                root / (PREFIX + target),
            )
            result["targets"][target] = {
                "counts": counts,
                "planned": len(cases),
                "cases": [
                    {"id": c["id"], "status": c["status"], "executed": c["executed"]}
                    for c in pack["cases"]
                ],
                "setup_errors": pack["errors"],
            }
            if pack["errors"] or counts.get("pass", 0) != len(cases):
                result["errors"].append(f"{target}: {counts}; see individual cases")
        except (OSError, KeyError, TypeError, ValueError) as error:
            result["errors"].append(f"{target}: {error}")
    result["verdict"] = "fail" if result["errors"] else "pass"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("dependencies", "run"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--target", required=True)
        if name == "run":
            cmd.add_argument("--expect-sha", required=True)
    cmd = commands.add_parser("aggregate")
    cmd.add_argument("--matrix", required=True)
    cmd.add_argument("--expect-sha", required=True)
    cmd.add_argument("--artifacts", type=Path, required=True)
    cmd.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    registry = axi24.load()
    if args.command == "aggregate":
        result = aggregate(
            args.artifacts, json.loads(args.matrix), args.expect_sha, registry
        )
        args.output.parent.mkdir(exist_ok=True, parents=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        return int(result["verdict"] != "pass")
    cases = target_cases(args.target, registry, records())
    if args.command == "dependencies":
        print(",".join(dependencies(cases)) or "none")
        return 0
    from axi24_thales_run import execute

    return execute(Path.cwd(), args.target, cases, args.expect_sha)


if __name__ == "__main__":
    sys.exit(main())

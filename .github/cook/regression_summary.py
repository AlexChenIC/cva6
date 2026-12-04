#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Summarize and check the evidence of the Cook tier regressions.

summarize  After the runner of one profile, read the Cook reports it left and
           write ci-results/regression-summary.json, also when it failed.
gate       Write the GitHub step summary of that profile, and exit non-zero
           unless its evidence is complete and passing.
aggregate  Check the summaries of every planned profile of a workflow run.

The verdict of a test is Cook's (cook_report.yml). The native tandem YAML and
the simulation log only confirm it: they never turn a test into a pass.
A profile passes only when every planned test ran and passed with the
evidence of its mode: a positive Spike comparison count and no mismatch in
live Spike, the program's own tohost result in self-check.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
# pylint: disable-next=wrong-import-position
from prepare_testlists import REGRESSION_CONFIG, materialize, mode, names, tier_of

SCHEMA = "cva6-cook-regression-summary"
RUN_SCHEMA = "cva6-cook-run-summary"
SCHEMA_VERSION = 1
SUMMARY_PATH = Path("ci-results") / "regression-summary.json"
TOHOST_SUCCESS = "*** SUCCESS *** (tohost = 0)"
VERDICTS = ("pass", "fail", "incomplete")


def read_yaml(path):
    "A YAML mapping, or None when the file is missing or not a mapping."
    try:
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def metric(report, name):
    "Data of the metric `name` of a Cook report, or None."
    for table in (report or {}).get("metrics") or []:
        if isinstance(table, dict) and table.get("name") == name:
            return table.get("data")
    return None


def as_count(value):
    "A non-negative int from a report field, also from hex text; else None."
    if isinstance(value, str) and re.fullmatch(r"0[xX] *[0-9a-fA-F]+", value.strip()):
        value = int(value.strip().replace(" ", ""), 16)
    if type(value) is int and value >= 0:  # pylint: disable=unidiomatic-typecheck
        return value
    return None


def seconds(report):
    "Wall clock of a Cook recipe, from its report."
    start, end = (report or {}).get("job_started_at"), (report or {}).get("job_end_at")
    if as_count(start) is not None and as_count(end) is not None and end >= start:
        return end - start
    return None


def planned_tests(profile):
    "Suites and test instances the registry plans for `profile`."
    with tempfile.TemporaryDirectory() as scratch:
        _, lists = materialize(profile, Path(scratch))
        return {suite: names(read_yaml(Path(path))) for suite, path in lists.items()}


def submodules(path):
    "Submodule SHAs from `git submodule status --recursive`."
    result = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return result
    for line in lines:
        fields = line[1:].split() if line else []
        if len(fields) >= 2 and re.fullmatch(r"[0-9a-f]{40}", fields[0]):
            result[fields[1]] = fields[0]
    return result


def read_text(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def source_block(root):
    "What ran: the DUT checkout and the GitHub run, without author data."
    env = os.environ

    def number(name):
        value = env.get(name, "")
        return int(value) if value.isdigit() else None

    subs = submodules(root / "ci-results" / "submodules-after.txt")
    return {
        "repository": env.get("GITHUB_REPOSITORY"),
        "server_url": env.get("GITHUB_SERVER_URL", "https://github.com"),
        "run_id": number("GITHUB_RUN_ID"),
        "run_attempt": number("GITHUB_RUN_ATTEMPT"),
        "event": env.get("GITHUB_EVENT_NAME"),
        "trigger": env.get("TIER_TRIGGER") or env.get("GITHUB_EVENT_NAME"),
        "workflow_ref": env.get("GITHUB_WORKFLOW_REF"),
        "workflow_sha": env.get("GITHUB_WORKFLOW_SHA"),
        "dut_ref": env.get("DUT_REF") or env.get("GITHUB_REF_NAME"),
        "dut_sha": read_text(root / "ci-results" / "source-revision.txt"),
        "core_v_verif": subs.get("verif/core-v-verif"),
        "submodules": subs,
    }


def tools_block(root):
    environment = read_yaml(root / "ci-results" / "cook-config" / "environment.yml")
    if not environment:
        return {}
    toolchains = environment.get("toolchains") or {}
    gcc = next(iter(toolchains.values()), {}) if toolchains else {}
    verilator = (environment.get("simulation_tools") or {}).get("verilator") or {}
    return {
        "gcc": gcc.get("version"),
        "verilator": verilator.get("version"),
        "validation_mode": environment.get("validation_mode"),
        "reference_model": environment.get("reference_model"),
    }


def check_case(root, target, suite, test, tandem, batch_rows):
    "Evidence and verdict of one planned test instance."
    suffix = "_tandem" if tandem else ""
    run_dir = (
        root
        / "build"
        / target
        / "simulation"
        / f"sim_rtl_verilator_testharness{suffix}"
    ) / test
    report = read_yaml(run_dir / "cook_report.yml")
    compiled = read_yaml(root / "build" / target / "compile" / test / "cook_report.yml")
    case = {
        "suite": suite,
        "test": test,
        "march": ((compiled or {}).get("context") or {}).get("march"),
        "mabi": ((compiled or {}).get("context") or {}).get("mabi"),
        "cook": (report or {}).get("status", "missing"),
        "fail_kind": (report or {}).get("fail_kind"),
        "label": (report or {}).get("label"),
        "seconds": seconds(report),
        "batch": batch_rows.get(test, "missing"),
        "tohost": False,
        "compared": None,
        "mismatches": None,
        "csrs_matched": None,
        "end": None,
        "verdict": "fail",
        "reasons": [],
    }
    reasons = case["reasons"]
    if report is None:
        case["verdict"] = "missing"
        reasons.append("no Cook run report")
        return case
    context = report.get("context") or {}
    if report.get("recipe") != "verilator-testharness-run":
        reasons.append(f"unexpected recipe {report.get('recipe')!r}")
    if context.get("target") != target or context.get("test_name") != test:
        reasons.append("run report is for another target or test")
    if context.get("tandem_enabled") is not tandem:
        reasons.append(f"run used tandem_enabled={context.get('tandem_enabled')!r}")
    if case["cook"] != "pass":
        reasons.append(f"Cook status {case['cook']!r} ({case['fail_kind']})")
    if case["batch"] != "pass":
        reasons.append(f"testlist row {case['batch']!r}")
    log = read_text(run_dir / "testharness.log") or ""
    case["tohost"] = TOHOST_SUCCESS in log
    if not case["tohost"]:
        reasons.append("no successful tohost result in the simulation log")
    if tandem:
        native = metric(report, "Tandem report") or {}
        if not isinstance(native, dict):
            native = {}
        case["compared"] = as_count(native.get("instr_count"))
        case["mismatches"] = as_count(native.get("mismatches_count"))
        case["csrs_matched"] = as_count(native.get("csrs_match_count"))
        case["end"] = native.get("exit_cause")
        if not case["compared"]:
            reasons.append("live Spike compared no instruction")
        if case["mismatches"] is None or case["mismatches"] > 0:
            reasons.append(f"Spike mismatches: {native.get('mismatches_count')!r}")
        if case["end"] != "SUCCESS":
            reasons.append(f"tandem exit cause {case['end']!r}")
    if not reasons:
        case["verdict"] = "pass"
    return case


def summarize(root, profile, *, regression_outcome, expect_target=None):
    "Summary of the evidence a profile left under `root`."
    config = REGRESSION_CONFIG["profiles"][profile]
    target, tandem = config["target"], config["tandem_enabled"]
    suffix = "_tandem" if tandem else ""
    reasons = []
    plan = planned_tests(profile)
    runner = read_yaml(root / "build" / "tier-regression" / profile / "cook_report.yml")
    if runner is None:
        reasons.append("no runner report")
    else:
        selected = metric(runner, "Selected tests")
        if selected is not None and selected != plan:
            reasons.append("the runner selected other tests than the registry plans")
        if runner.get("status") != "pass":
            reasons.append(f"runner status {runner.get('status')!r}")
    if expect_target and expect_target != target:
        reasons.append(f"matrix target {expect_target} is not {target}")
    if regression_outcome != "success":
        reasons.append(f"regression step {regression_outcome or 'not run'}")

    cases, suites = [], []
    for suite, tests in plan.items():
        spec = config["suites"][suite]
        batch = read_yaml(
            root
            / "build"
            / target
            / "simulation"
            / f"testharness_verilator_{profile}-{suite}{suffix}"
            / "cook_report.yml"
        )
        rows = {
            row.get("test"): row.get("status")
            for row in metric(batch, "Test results") or []
            if isinstance(row, dict)
        }
        suites.append(
            {
                "name": suite,
                "source": spec["source"],
                "basis": spec["basis"],
                "planned": len(tests),
                "batch": (batch or {}).get("label", "missing"),
            }
        )
        for test in tests:
            case = check_case(root, target, suite, test, tandem, rows)
            case["basis"] = spec["basis"]
            cases.append(case)

    counts = {
        "planned": len(cases),
        "executed": sum(case["verdict"] != "missing" for case in cases),
        "passed": sum(case["verdict"] == "pass" for case in cases),
    }
    counts["failed"] = counts["executed"] - counts["passed"]
    counts["missing"] = counts["planned"] - counts["executed"]
    pipeline = read_yaml(root / "artifacts" / "reports" / "pipeline_report.yml") or {}
    cook_jobs = None
    if as_count(pipeline.get("jobs_total")) is not None:
        cook_jobs = {
            "passed": as_count(pipeline.get("jobs_pass")),
            "total": as_count(pipeline.get("jobs_total")),
        }

    if counts["failed"]:
        reasons.append(f"{counts['failed']} test(s) failed")
    if counts["missing"]:
        reasons.append(f"{counts['missing']} test(s) without a run report")
    if not reasons:
        verdict = "pass"
    elif counts["failed"] or (runner or {}).get("status") == "fail":
        verdict = "fail"
    else:
        verdict = "incomplete"

    totals = {}
    if tandem:
        for field in ("compared", "mismatches"):
            values = [case[field] for case in cases]
            totals[field] = sum(values) if all(v is not None for v in values) else None
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tier": tier_of(profile),
        "profile": profile,
        "target": target,
        "mode": mode(profile),
        "tandem": tandem,
        "source": source_block(root),
        "tools": tools_block(root),
        "regression_step": regression_outcome or "not run",
        "runner": {
            "status": (runner or {}).get("status", "missing"),
            "seconds": seconds(runner),
        },
        "cook_jobs": cook_jobs,
        "suites": suites,
        "counts": counts,
        "totals": totals,
        "cases": cases,
        "verdict": verdict,
        "reasons": reasons,
    }


def validate(summary):
    "Raise ValueError unless `summary` is a well-formed profile summary."
    if not isinstance(summary, dict):
        raise ValueError("summary is not a mapping")
    if summary.get("schema") != SCHEMA or summary.get("schema_version") != 1:
        raise ValueError("unknown summary schema")
    if summary.get("verdict") not in VERDICTS:
        raise ValueError("unknown verdict")
    for field in ("tier", "profile", "target", "mode"):
        if not isinstance(summary.get(field), str) or not re.fullmatch(
            r"[A-Za-z0-9_. -]{1,64}", summary[field]
        ):
            raise ValueError(f"bad {field}")
    counts = summary.get("counts")
    if not isinstance(counts, dict) or any(
        as_count(counts.get(k)) is None
        for k in ("planned", "executed", "passed", "failed", "missing")
    ):
        raise ValueError("bad counts")
    cases = summary.get("cases")
    if not isinstance(cases, list) or len(cases) != counts["planned"]:
        raise ValueError("cases do not match the planned count")
    for case in cases:
        if not isinstance(case, dict) or case.get("verdict") not in (
            "pass",
            "fail",
            "missing",
        ):
            raise ValueError("bad case")
        if (
            not isinstance(case.get("test"), str)
            or Path(case["test"]).name != case["test"]
        ):
            raise ValueError("bad test name")
    passed = sum(case["verdict"] == "pass" for case in cases)
    if passed != counts["passed"]:
        raise ValueError("passed count disagrees with the cases")
    if summary["verdict"] == "pass" and (
        passed != counts["planned"] or counts["planned"] == 0
    ):
        raise ValueError("a pass verdict needs every planned test passed")
    sha = (summary.get("source") or {}).get("dut_sha")
    if sha is not None and not re.fullmatch(r"[0-9a-f]{40}", str(sha)):
        raise ValueError("bad DUT SHA")
    return summary


def markdown(summary, artifact_name=None, artifact_url=None):
    "Step summary text of one profile."
    counts, totals = summary["counts"], summary.get("totals") or {}
    jobs = summary.get("cook_jobs")
    lines = [
        f"### {summary['target']} / {summary['mode']} ({summary['profile']})",
        "",
        f"Evidence gate: **{summary['verdict'].upper()}**",
        "",
    ]
    header = "| Mode | Regression | Tests passed | Cook jobs |"
    rule = "|---|---|---|---|"
    row = (
        f"| {summary['mode']} | {summary['regression_step']} | "
        f"{counts['passed']}/{counts['planned']} | "
        + (f"{jobs['passed']}/{jobs['total']} |" if jobs else "unavailable |")
    )
    if summary["tandem"]:
        header += " Spike comparisons | Mismatches |"
        rule += "---:|---:|"
        row += f" {totals.get('compared', '—')} | {totals.get('mismatches', '—')} |"
    else:
        header += " Spike tandem |"
        rule += "---|"
        row += " N/A (self-check) |"
    lines += [header, rule, row, ""]
    lines.append(
        "Tests are program executions; Cook jobs also count compilations and"
        " reports."
    )
    lines.append("")
    if artifact_url:
        lines.append(f"[Download artifact: {artifact_name}]({artifact_url})")
    else:
        lines.append("Artifact unavailable; see the upload step.")
    lines.append("")
    if summary["reasons"]:
        lines += ["Why not PASS:", ""]
        lines += [f"- {reason}" for reason in summary["reasons"]]
        lines.append("")
    lines += [
        f"<details>\n<summary>Tests ({counts['planned']})</summary>\n",
        "| Suite | Test | Verdict | Cook | Compared | Mismatches | End | Detail |",
        "|---|---|---|---|---:|---:|---|---|",
    ]
    for case in summary["cases"]:
        lines.append(
            f"| {case['suite']} | {case['test']} | {case['verdict']} | {case['cook']}"
            f" | {'—' if case['compared'] is None else case['compared']}"
            f" | {'—' if case['mismatches'] is None else case['mismatches']}"
            f" | {case['end'] or ('tohost' if case['tohost'] else '—')}"
            f" | {'; '.join(case['reasons'])} |"
        )
    lines += ["", "</details>", ""]
    return "\n".join(lines)


def aggregate(plan, artifacts_dir, execute_result):
    "Run-level check: one passing summary for every planned matrix entry."
    profiles, reasons = [], []
    for entry in plan.get("include", []):
        path = artifacts_dir / entry["artifact"] / SUMMARY_PATH
        record = {
            "profile": entry["profile"],
            "target": entry["core"],
            "mode": entry["mode"],
            "artifact": entry["artifact"],
        }
        try:
            summary = validate(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            record.update(status="missing", detail=str(error))
            reasons.append(f"{entry['profile']}: no valid summary ({error})")
            profiles.append(record)
            continue
        if summary["profile"] != entry["profile"] or summary["target"] != entry["core"]:
            record.update(status="fail", detail="summary of another profile")
            reasons.append(f"{entry['profile']}: summary of another profile")
        else:
            record.update(status=summary["verdict"], summary=summary)
            if summary["verdict"] != "pass":
                reasons.append(f"{entry['profile']}: {summary['verdict']}")
        profiles.append(record)
    if not profiles:
        reasons.append("empty plan")
    if execute_result != "success":
        reasons.append(f"matrix jobs result: {execute_result}")
    shas = {p["summary"]["source"].get("dut_sha") for p in profiles if p.get("summary")}
    if len(shas) > 1:
        reasons.append("profiles ran on different DUT SHAs")
    verdict = "pass" if not reasons else "fail"
    if verdict == "fail" and all(p["status"] in ("pass", "missing") for p in profiles):
        verdict = "incomplete"
    return {
        "schema": RUN_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "execute_result": execute_result,
        "dut_sha": next(iter(shas)) if len(shas) == 1 else None,
        "profiles": profiles,
        "verdict": verdict,
        "reasons": reasons,
    }


def append_step_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(text + "\n")
    else:
        print(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("summarize")
    one.add_argument("--profile", required=True)
    one.add_argument("--expect-target")
    one.add_argument("--regression-outcome", default="")
    one.add_argument("--output", type=Path, default=SUMMARY_PATH)
    gate = commands.add_parser("gate")
    gate.add_argument("--summary", type=Path, default=SUMMARY_PATH)
    gate.add_argument("--artifact-name")
    gate.add_argument("--artifact-url")
    run = commands.add_parser("aggregate")
    run.add_argument("--plan", required=True, help="matrix JSON of the plan job")
    run.add_argument("--artifacts", required=True, type=Path)
    run.add_argument("--execute-result", required=True)
    run.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.command == "summarize":
        if args.profile not in REGRESSION_CONFIG["profiles"]:
            parser.error(f"Unknown profile: {args.profile}")
        summary = summarize(
            Path.cwd(),
            args.profile,
            regression_outcome=args.regression_outcome,
            expect_target=args.expect_target,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"{args.profile}: {summary['verdict']} {summary['counts']}")
        return 0

    if args.command == "gate":
        try:
            summary = validate(json.loads(args.summary.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            append_step_summary(f"Evidence gate: **FAIL**, no valid summary: {error}")
            print(f"::error::No valid regression summary: {error}")
            return 1
        append_step_summary(markdown(summary, args.artifact_name, args.artifact_url))
        if summary["verdict"] != "pass":
            for reason in summary["reasons"] or ["verdict is not pass"]:
                print(f"::error::{summary['profile']}: {reason}")
            return 1
        return 0

    plan = json.loads(args.plan)
    result = aggregate(plan, args.artifacts, args.execute_result)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    lines = [
        f"## Tier run evidence: **{result['verdict'].upper()}**",
        "",
        f"DUT SHA: `{result['dut_sha'] or 'unavailable'}`",
        "",
        "| Target | Mode | Profile | Result | Tests passed |",
        "|---|---|---|---|---|",
    ]
    for profile in result["profiles"]:
        counts = (profile.get("summary") or {}).get("counts")
        passed = f"{counts['passed']}/{counts['planned']}" if counts else "—"
        lines.append(
            f"| {profile['target']} | {profile['mode']} | {profile['profile']}"
            f" | {profile['status']} | {passed} |"
        )
    if result["reasons"]:
        lines += ["", *[f"- {reason}" for reason in result["reasons"]]]
    append_step_summary("\n".join(lines) + "\n")
    if result["verdict"] != "pass":
        for reason in result["reasons"]:
            print(f"::error::{reason}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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

A test fails when any source shows a failure: Cook, the testlist row, the
log, Cook's tandem metric or the native tandem YAML. A test without a failure
but without complete, consistent evidence is "unproven": a missing log or
YAML, or a YAML that disagrees with Cook. Neither is ever a pass.
Cook's unified report of the profile (pipeline_report.yml) has to agree with
the reports it merged and name the tested commit: a failure it shows fails the
profile, and a missing, unreadable or contradictory one leaves it incomplete.
A run of Tier 2 also has to have tested the commit its plan froze.

A Thales port profile is judged case by case with the rules frozen in
thales_port.json (port_evidence.py), each case in its own mode. When it runs
in the job of a native Hello, each is summarized from its own reports only:
the workflow sets the Hello's evidence aside before the port runs, so neither
can turn the other's verdict.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
# pylint: disable-next=wrong-import-position
import native_hello  # pylint: disable=wrong-import-position
import port_evidence  # pylint: disable=wrong-import-position
from prepare_testlists import (  # pylint: disable=wrong-import-position
    DIAG_KIND,
    DIAG_MODE,
    NATIVE_HELLO_KIND,
    NATIVE_HELLO_MODE,
    NATIVE_HELLO_TEST,
    PK_SUITE,
    PK_TEST,
    PORT_KIND,
    PORT_KINDS,
    PORT_MODE,
    REGRESSION_CONFIG,
    THALES_PORT,
    kind,
    materialize,
    mode,
    names,
    planned_profiles,
    suite_tandem,
    tier_of,
)

SCHEMA = "cva6-cook-regression-summary"
RUN_SCHEMA = "cva6-cook-run-summary"
# 2: native tandem YAML cross-check, "unproven" tests, required reports and SHA.
# 3: the unified Cook report is checked against the reports it merged.
# 4: the profile's kind, and the native Hello smoke with its identity checks.
# 5: Thales port profiles, a mode per case and the Thales reference; written
#    only for them and for the run summaries that plan one.
SCHEMA_VERSION = 4
PORT_SCHEMA_VERSION = 5
SCHEMA_VERSIONS = (1, 2, 3, 4, 5)
KINDS = ("regression", NATIVE_HELLO_KIND, PORT_KIND, DIAG_KIND)
PORT_MODES = {PORT_KIND: PORT_MODE, DIAG_KIND: DIAG_MODE}
CASE_MODES = ("self-check", "live Spike", "native")
SUMMARY_PATH = Path("ci-results") / "regression-summary.json"
TOHOST_SUCCESS = "*** SUCCESS *** (tohost = 0)"
VERDICTS = ("pass", "fail", "incomplete")
CASE_VERDICTS = {
    1: ("pass", "fail", "missing"),
    2: ("pass", "fail", "unproven", "missing"),
    3: ("pass", "fail", "unproven", "missing"),
    4: ("pass", "fail", "unproven", "missing"),
    5: ("pass", "fail", "unproven", "missing"),
}
COMMIT = re.compile(r"[0-9a-f]{40}")
NATIVE_YAML = "testharness.log.yaml"
# Unified Cook reports every profile artifact delivers.
PIPELINE_HTML = Path("artifacts") / "reports" / "pipeline_report.html"
PIPELINE = Path("artifacts") / "reports" / "pipeline_report.yml"
REPORTS = (PIPELINE_HTML, PIPELINE)
NATIVE_FIELDS = ("instr_count", "mismatches_count", "exit_cause")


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


def planned_tests(profile, stage=None):
    """Suites and test instances the registry plans for `profile` (of one
    stage of a Thales port, if given)."""
    if kind(profile) == NATIVE_HELLO_KIND:
        return {
            suite: list(spec["tests"])
            for suite, spec in REGRESSION_CONFIG["profiles"][profile]["suites"].items()
        }
    with tempfile.TemporaryDirectory() as scratch:
        _, lists = materialize(profile, Path(scratch), stage)
        plan = {suite: names(read_yaml(Path(path))) for suite, path in lists.items()}
    config = REGRESSION_CONFIG["profiles"][profile]
    if config.get("pk") and stage in (None, "generic"):
        plan[PK_SUITE] = [PK_TEST]
    return plan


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
    hello = native_hello.toolchain_entry(environment)
    return {
        "gcc": gcc.get("version"),
        **({"hello_gcc": hello.get("version")} if hello else {}),
        "verilator": verilator.get("version"),
        "validation_mode": environment.get("validation_mode"),
        "reference_model": environment.get("reference_model"),
    }


def target_info(root, target):
    """What a target is, from config/target/TARGET of the tested checkout:
    the `matrix.description` of its doc.yml, or else a name generated from
    fields that exist (the board its role names, the base ISA of isa.yml, the
    MMU its role names, AXI if rtl_cfg_pkg.sv sets AXI widths), marked
    `generated`; None when neither exists. Never an earlier name."""
    base = root / "config" / "target" / target
    doc = read_yaml(base / "doc.yml")
    doc = doc if isinstance(doc, dict) else {}
    matrix_doc = doc.get("matrix") if isinstance(doc.get("matrix"), dict) else {}
    description = matrix_doc.get("description")
    if isinstance(description, str) and description.strip():
        return {
            "id": target,
            "name": description.strip(),
            "generated": False,
            "source": f"config/target/{target}/doc.yml matrix.description",
        }
    role = doc.get("role") if isinstance(doc.get("role"), str) else ""
    isa = read_yaml(base / "isa.yml")
    march = isa.get("march") if isinstance(isa, dict) else None
    parts = []
    board = re.search(r"\bon the (.+?) board", role)
    if board:
        parts.append(board.group(1))
    if isinstance(march, str) and re.match(r"rv(32|64)[a-z]+", march):
        parts.append(march.split("_")[0].upper())
    mmu = re.search(r"\b(Sv\d\d)\b", role)
    if mmu:
        parts.append(mmu.group(1))
    if "CVA6ConfigAxi" in (read_text(base / "rtl_cfg_pkg.sv") or ""):
        parts.append("AXI")
    if not parts:
        return None
    return {
        "id": target,
        "name": " · ".join(parts),
        "generated": True,
        "source": f"config/target/{target}: doc.yml role, isa.yml, rtl_cfg_pkg.sv",
    }


def non_empty(path):
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def tandem_values(data):
    "Comparison count, mismatch count and end cause of tandem data."
    data = data if isinstance(data, dict) else {}
    return {
        "instr_count": as_count(data.get("instr_count")),
        "mismatches_count": as_count(data.get("mismatches_count")),
        "exit_cause": (
            data.get("exit_cause") if isinstance(data.get("exit_cause"), str) else None
        ),
    }


def check_native(run_dir, cook, failures, gaps):
    """Cross-check the native tandem YAML of a live test with Cook's metric.

    A failure the YAML shows fails the test; a missing, unreadable or
    disagreeing YAML leaves it unproven. Returns the YAML values, or None.
    """
    path = run_dir / NATIVE_YAML
    if not path.is_file():
        gaps.append(f"no native tandem YAML ({NATIVE_YAML})")
        return None
    data = read_yaml(path)
    if data is None:
        gaps.append(f"unreadable native tandem YAML ({NATIVE_YAML})")
        return None
    native = tandem_values(data)
    if native["instr_count"] == 0:
        failures.append("native tandem YAML: no instruction compared")
    if native["mismatches_count"]:
        failures.append(
            f"native tandem YAML: {native['mismatches_count']} mismatch(es)"
        )
    if native["exit_cause"] not in (None, "SUCCESS"):
        failures.append(f"native tandem YAML: exit cause {native['exit_cause']!r}")
    missing = [field for field in NATIVE_FIELDS if native[field] is None]
    if missing:
        gaps.append(f"native tandem YAML without {', '.join(missing)}")
    for field in NATIVE_FIELDS:
        if None not in (native[field], cook[field]) and native[field] != cook[field]:
            gaps.append(
                f"native tandem YAML and Cook disagree on {field}"
                f" ({native[field]!r} vs {cook[field]!r})"
            )
    return native


def check_case(
    root, target, suite, test, tandem, batch_rows, hello=False, port=None, identity=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """Evidence and verdict of one planned test instance. `batch_rows` is
    None for a test no testlist batch runs (the native Hello, pk). `port`
    names the Thales port profile of the case, whose own checks also apply."""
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
        "batch": None if batch_rows is None else batch_rows.get(test, "missing"),
        "tohost": False,
        "compared": None,
        "mismatches": None,
        "csrs_matched": None,
        "end": None,
        "native": None,
        "verdict": "fail",
        "reasons": [],
    }
    if port:
        # Mode, stage and Thales reference are known before any evidence.
        case["mode"] = port_evidence.case_mode(port, suite)
        case["thales"] = port_evidence.reference(port, suite, test)
    if report is None:
        case["verdict"] = "missing"
        case["reasons"].append("no Cook run report")
        return case
    # Failures: a source shows that the test or the flow did not pass.
    # Gaps: no source shows a failure, but the evidence is not complete.
    failures, gaps = [], []
    context = report.get("context") or {}
    if report.get("recipe") != "verilator-testharness-run":
        gaps.append(f"unexpected recipe {report.get('recipe')!r}")
    if context.get("target") != target or context.get("test_name") != test:
        gaps.append("run report is for another target or test")
    if context.get("tandem_enabled") is not tandem:
        failures.append(f"run used tandem_enabled={context.get('tandem_enabled')!r}")
    if case["cook"] != "pass":
        failures.append(f"Cook status {case['cook']!r} ({case['fail_kind']})")
    if batch_rows is not None and case["batch"] != "pass":
        failures.append(f"testlist row {case['batch']!r}")
    log_path = run_dir / "testharness.log"
    if not non_empty(log_path):
        gaps.append("no simulation log")
    else:
        case["tohost"] = TOHOST_SUCCESS in (read_text(log_path) or "")
        if not case["tohost"]:
            failures.append("no successful tohost result in the simulation log")
    if tandem:
        raw = metric(report, "Tandem report")
        cook = tandem_values(raw)
        case["compared"] = cook["instr_count"]
        case["mismatches"] = cook["mismatches_count"]
        if isinstance(raw, dict):
            case["csrs_matched"] = as_count(raw.get("csrs_match_count"))
        case["end"] = cook["exit_cause"]
        if not case["compared"]:
            failures.append("live Spike compared no instruction")
        if case["mismatches"] is None or case["mismatches"] > 0:
            failures.append(f"Spike mismatches: {case['mismatches']!r}")
        if case["end"] != "SUCCESS":
            failures.append(f"tandem exit cause {case['end']!r}")
        case["native"] = check_native(run_dir, cook, failures, gaps)
    if hello:
        case["hello"] = native_hello.check_case(
            root, target, run_dir, report, failures, gaps
        )
    if port:
        case.update(
            port_evidence.check_case(
                root,
                port,
                suite,
                test,
                run_dir,
                identity or {},
                read_yaml,
                failures,
                gaps,
            )
        )
    case["reasons"] = failures + gaps
    if failures:
        case["verdict"] = "fail"
    elif gaps:
        case["verdict"] = "unproven"
    else:
        case["verdict"] = "pass"
    return case


def merged_reports(jobs):
    """Reports a unified Cook report lists, as {build path: status}, and what
    is wrong with the list. Cook lists each report it merged once, as a job
    (`report_path`) or as a child of one (`children`, keyed by path)."""
    listed, wrong = {}, []

    def visit(path, entry):
        if not isinstance(path, str) or not isinstance(entry, dict):
            wrong.append(f"malformed entry {path!r}")
            return
        if path in listed:
            wrong.append(f"{path} listed twice")
        listed[path] = entry.get("status")
        children = entry.get("children") or {}
        if not isinstance(children, dict):
            wrong.append(f"malformed children of {path}")
            return
        for child, report in children.items():
            visit(child, report)

    for job in jobs:
        visit(job.get("report_path") if isinstance(job, dict) else None, job)
    return listed, wrong


def check_pipeline(root, dut_sha):
    """Cook's unified report of a profile, checked against what it merged.

    Returns (jobs, failures, problems). `jobs` is {"passed", "total"} of a
    report that holds together; `failures` are the failures it shows, which
    fail the profile; `problems` say why it proves nothing: missing,
    unreadable, inconsistent, of another commit or not covering every
    build/**/cook_report.yml of the profile.
    """
    if not non_empty(root / PIPELINE):
        return None, [], [f"no unified Cook report {PIPELINE.as_posix()}"]
    report = read_yaml(root / PIPELINE)
    if report is None:
        return None, [], [f"unreadable unified Cook report {PIPELINE.as_posix()}"]
    failures, problems = [], []
    jobs = report.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        return None, [], ["the unified Cook report lists no job"]
    status = report.get("status")
    passed, total = as_count(report.get("jobs_pass")), as_count(
        report.get("jobs_total")
    )
    statuses = [job.get("status") if isinstance(job, dict) else None for job in jobs]
    if status == "fail" or "fail" in statuses:
        failures.append(
            f"Cook's unified report: {status!r}, {passed!r}/{total!r} jobs passed"
        )
    elif status != "pass":
        problems.append(f"the unified Cook report has status {status!r}")
    if total != len(jobs):
        problems.append(
            f"the unified Cook report counts {total!r} jobs and lists {len(jobs)}"
        )
    if passed != statuses.count("pass"):
        problems.append(
            f"the unified Cook report counts {passed!r} passing jobs"
            f" and lists {statuses.count('pass')}"
        )
    if status in ("pass", "fail") and (status == "pass") != (
        statuses.count("pass") == len(jobs)
    ):
        problems.append("the unified Cook report status disagrees with its jobs")
    commits = {"sha": report.get("sha")}
    env = report.get("env")
    if env is not None:
        # Any type may be read from the YAML: a mapping is required to name a
        # commit, and anything else proves nothing.
        cva6 = env.get("cva6") if isinstance(env, dict) else None
        if not isinstance(env, dict):
            problems.append(
                f"the unified Cook report env is not a mapping ({type(env).__name__})"
            )
        elif cva6 is not None and not isinstance(cva6, dict):
            problems.append(
                "the unified Cook report env.cva6 is not a mapping"
                f" ({type(cva6).__name__})"
            )
        else:
            commits["env.cva6.sha"] = (cva6 or {}).get("sha")
    for field, value in commits.items():
        if dut_sha and value != dut_sha:
            problems.append(
                f"the unified Cook report {field} is {value!r}, not the tested {dut_sha}"
            )
    listed, wrong = merged_reports(jobs)
    if wrong:
        problems.append(f"the unified Cook report jobs: {'; '.join(wrong[:3])}")
    present = {
        path.relative_to(root).as_posix()
        for path in (root / "build").glob("**/cook_report.yml")
    }
    unlisted, absent = sorted(present - set(listed)), sorted(set(listed) - present)
    if unlisted:
        problems.append(
            f"{len(unlisted)} Cook report(s) missing from the unified report,"
            f" such as {unlisted[0]}"
        )
    if absent:
        problems.append(
            f"the unified Cook report lists {len(absent)} report(s) not delivered,"
            f" such as {absent[0]}"
        )
    disagree = sorted(
        path
        for path in set(listed) & present
        if (read_yaml(root / path) or {}).get("status") != listed[path]
    )
    if disagree:
        problems.append(
            f"the unified Cook report disagrees with {len(disagree)} report(s)"
            f" on their status, such as {disagree[0]}"
        )
    if problems:
        return None, failures, problems
    return {"passed": passed, "total": total}, failures, []


def summarize(
    root,
    profile,
    *,
    regression_outcome,
    expect_target=None,
    expect_sha=None,
    stage=None,
):  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches,too-many-statements
    """Summary of the evidence a profile left under `root`.

    `expect_sha` is the commit the run had to test, for example the one the
    plan of a Tier 2 run froze; without it the checked-out commit is recorded.
    `stage` limits a Thales port to the suites of one stage.
    """
    config = REGRESSION_CONFIG["profiles"][profile]
    target, tandem = config["target"], config["tandem_enabled"]
    hello = kind(profile) == NATIVE_HELLO_KIND
    port = kind(profile) in PORT_KINDS
    identity = (
        read_yaml(root / "ci-results" / profile / "identity.yml") or {} if port else {}
    )
    reasons = []
    source = source_block(root)
    if not COMMIT.fullmatch(str(source["dut_sha"])):
        reasons.append(
            "no checked-out commit recorded (ci-results/source-revision.txt)"
        )
        source["dut_sha"] = None
    elif expect_sha and source["dut_sha"] != expect_sha:
        reasons.append(f"tested {source['dut_sha']}, not the planned {expect_sha}")
    if not non_empty(root / PIPELINE_HTML):
        reasons.append(f"no unified Cook report {PIPELINE_HTML.as_posix()}")
    cook_jobs, cook_failures, cook_problems = check_pipeline(root, source["dut_sha"])
    reasons += cook_failures + cook_problems
    plan = planned_tests(profile, stage)
    runner = read_yaml(root / "build" / "tier-regression" / profile / "cook_report.yml")
    if runner is None:
        reasons.append("no runner report")
    else:
        selected = metric(runner, "Selected tests")
        if selected is not None and selected != plan:
            reasons.append("the runner selected other tests than the registry plans")
        if runner.get("status") != "pass":
            reasons.append(f"runner status {runner.get('status')!r}")
        if port and ((runner.get("context") or {}).get("stage") or None) != stage:
            reasons.append("the runner ran another stage than the plan")
    if expect_target and expect_target != target:
        reasons.append(f"matrix target {expect_target} is not {target}")
    if regression_outcome != "success":
        reasons.append(f"regression step {regression_outcome or 'not run'}")

    cases, suites = [], []
    for suite, tests in plan.items():
        # pk runs on its own, without a testlist, like the native Hello.
        single = hello or suite == PK_SUITE
        spec = (
            config["suites"][suite]
            if suite != PK_SUITE
            else {
                "source": "flows/patterns/pk_hello_world.py",
                "basis": "thales-observed",
            }
        )
        suite_live = suite != PK_SUITE and suite_tandem(config, spec)
        suffix = "_tandem" if suite_live else ""
        batch = (
            None
            if single
            else read_yaml(
                root
                / "build"
                / target
                / "simulation"
                / f"testharness_verilator_{profile}-{suite}{suffix}"
                / "cook_report.yml"
            )
        )
        rows = (
            None
            if single
            else {
                row.get("test"): row.get("status")
                for row in metric(batch, "Test results") or []
                if isinstance(row, dict)
            }
        )
        record = {
            "name": suite,
            "source": spec["source"],
            "basis": spec["basis"],
            "planned": len(tests),
            "batch": None if single else (batch or {}).get("label", "missing"),
        }
        if port:
            record["mode"] = port_evidence.case_mode(profile, suite)
            record["stage"] = "generic" if suite == PK_SUITE else spec["stage"]
        suites.append(record)
        for test in tests:
            case = check_case(
                root,
                target,
                suite,
                test,
                suite_live,
                rows,
                hello=hello,
                port=profile if port else None,
                identity=identity,
            )
            case["basis"] = spec["basis"]
            cases.append(case)

    if port:
        unplanned = unplanned_runs(root, target, plan)
        if unplanned:
            reasons.append(
                f"{len(unplanned)} unplanned run(s) in the evidence,"
                f" such as {unplanned[0]}"
            )
    counts = {
        "planned": len(cases),
        "executed": sum(case["verdict"] != "missing" for case in cases),
        "passed": sum(case["verdict"] == "pass" for case in cases),
        "failed": sum(case["verdict"] == "fail" for case in cases),
        "unproven": sum(case["verdict"] == "unproven" for case in cases),
    }
    counts["missing"] = counts["planned"] - counts["executed"]

    if counts["failed"]:
        reasons.append(f"{counts['failed']} test(s) failed")
    if counts["unproven"]:
        reasons.append(f"{counts['unproven']} test(s) without complete evidence")
    if counts["missing"]:
        reasons.append(f"{counts['missing']} test(s) without a run report")
    if not reasons:
        verdict = "pass"
    elif counts["failed"] or cook_failures or (runner or {}).get("status") == "fail":
        verdict = "fail"
    else:
        verdict = "incomplete"

    totals = {}
    live_cases = (
        [case for case in cases if case.get("mode") == "live Spike"] if port else cases
    )
    if tandem or (port and live_cases):
        for field in ("compared", "mismatches"):
            values = [case[field] for case in live_cases]
            totals[field] = sum(values) if all(v is not None for v in values) else None
    extra = {}
    if port:
        extra = {
            "stage": stage or "all",
            "batch": config["batch"],
            "thales": {
                "pipeline": THALES_PORT["source"]["pipeline"],
                "data_sha256": THALES_PORT["source"]["data_sha256"],
                "cva6": THALES_PORT["source"]["cva6"],
                "revision": THALES_PORT["revision"],
                "required_sha256": THALES_PORT["required_sha256"],
            },
            "identity": {
                "models": identity.get("models") or {},
                "pk": identity.get("pk"),
            },
            "by_mode": {
                case_mode: {
                    "planned": sum(c["mode"] == case_mode for c in cases),
                    "passed": sum(
                        c["mode"] == case_mode and c["verdict"] == "pass" for c in cases
                    ),
                }
                for case_mode in CASE_MODES
                if any(c["mode"] == case_mode for c in cases)
            },
        }
    return {
        "schema": SCHEMA,
        "schema_version": PORT_SCHEMA_VERSION if port else SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tier": tier_of(profile),
        "kind": kind(profile),
        "profile": profile,
        "target": target,
        "target_info": target_info(root, target),
        "mode": mode(profile),
        "tandem": tandem,
        "source": source,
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
        **extra,
    }


def unplanned_runs(root, target, plan):
    """Runs of the target the plan does not list: a run directory with a
    report, or a testlist row, of another test. Each makes a Thales port
    incomplete, as evidence it cannot account for."""
    planned = {test for tests in plan.values() for test in tests}
    simulation = root / "build" / target / "simulation"
    found = set()
    for report in simulation.glob("sim_rtl_verilator_testharness*/*/cook_report.yml"):
        found.add(report.parent.name)
    for report in simulation.glob("testharness_verilator_*/cook_report.yml"):
        for row in metric(read_yaml(report), "Test results") or []:
            if isinstance(row, dict) and isinstance(row.get("test"), str):
                found.add(row["test"])
    return sorted(found - planned)


def hello_paths(profile):
    """What only the native Hello `profile` leaves in its job: set aside
    once its evidence is uploaded, before a Thales port runs in the same job,
    so that the port's unified report and summary never see it. The
    TestHarness model they share stays, with its report."""
    target = REGRESSION_CONFIG["profiles"][profile]["target"]
    build = Path("build")
    return [
        build / target / "compile" / NATIVE_HELLO_TEST,
        build
        / target
        / "simulation"
        / "sim_rtl_verilator_testharness"
        / NATIVE_HELLO_TEST,
        build / "tier-regression" / profile,
        Path("ci-results") / profile,
        SUMMARY_PATH,
        *REPORTS,
    ]


def set_aside(root, profile, destination):
    "Move the paths of hello_paths under `destination`; the ones moved."
    if kind(profile) != NATIVE_HELLO_KIND:
        raise ValueError(f"{profile} is not a native Hello profile")
    moved = []
    for relative in hello_paths(profile):
        source = root / relative
        if source.exists() or source.is_symlink():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            moved.append(relative.as_posix())
    return moved


def summary_kind(summary):
    "Kind of a profile summary: summaries before schema 4 are regressions."
    return summary.get("kind") or "regression"


def validate(summary):
    "Raise ValueError unless `summary` is a well-formed profile summary."
    if not isinstance(summary, dict):
        raise ValueError("summary is not a mapping")
    version = summary.get("schema_version")
    if summary.get("schema") != SCHEMA or version not in SCHEMA_VERSIONS:
        raise ValueError("unknown summary schema")
    if isinstance(version, bool):
        raise ValueError("unknown summary schema")
    if summary.get("verdict") not in VERDICTS:
        raise ValueError("unknown verdict")
    for field in ("tier", "profile", "target", "mode"):
        if not isinstance(summary.get(field), str) or not re.fullmatch(
            r"[A-Za-z0-9_. -]{1,64}", summary[field]
        ):
            raise ValueError(f"bad {field}")
    if version >= 4 and summary.get("kind") not in KINDS:
        raise ValueError("bad kind")
    if summary_kind(summary) == NATIVE_HELLO_KIND and (
        summary["mode"] != NATIVE_HELLO_MODE or summary.get("tandem") is not False
    ):
        raise ValueError("a native Hello summary is neither tandem nor another mode")
    if summary_kind(summary) in PORT_KINDS:
        if version < 5 or summary["mode"] != PORT_MODES[summary_kind(summary)]:
            raise ValueError("a Thales port summary of another mode or schema")
        if any(
            not isinstance(case, dict) or case.get("mode") not in CASE_MODES
            for case in summary.get("cases") or []
        ):
            raise ValueError("a Thales port case without a known mode")
    fields = ("planned", "executed", "passed", "failed", "missing")
    if version >= 2:
        fields += ("unproven",)
    counts = summary.get("counts")
    if not isinstance(counts, dict) or any(
        as_count(counts.get(k)) is None for k in fields
    ):
        raise ValueError("bad counts")
    cases = summary.get("cases")
    if not isinstance(cases, list) or len(cases) != counts["planned"]:
        raise ValueError("cases do not match the planned count")
    for case in cases:
        if (
            not isinstance(case, dict)
            or case.get("verdict") not in CASE_VERDICTS[version]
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
    if version >= 2 and any(
        sum(case["verdict"] == verdict for case in cases) != counts[field]
        for verdict, field in (("fail", "failed"), ("unproven", "unproven"))
    ):
        raise ValueError("failed or unproven count disagrees with the cases")
    sha = (summary.get("source") or {}).get("dut_sha")
    if sha is not None and not COMMIT.fullmatch(str(sha)):
        raise ValueError("bad DUT SHA")
    if summary["verdict"] == "pass" and (
        passed != counts["planned"] or counts["planned"] == 0
    ):
        raise ValueError("a pass verdict needs every planned test passed")
    if summary["verdict"] == "pass" and version >= 2 and sha is None:
        raise ValueError("a pass verdict needs the tested commit")
    jobs = summary.get("cook_jobs")
    if (
        summary["verdict"] == "pass"
        and version >= 3
        and not (
            isinstance(jobs, dict)
            and as_count(jobs.get("total"))
            and jobs.get("passed") == jobs.get("total")
        )
    ):
        raise ValueError("a pass verdict needs a passing unified Cook report")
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
        f"{counts['passed']}/{counts['planned']}"
        f" ({counts['failed']} failed, {counts.get('unproven', 0)} unproven) | "
        + (f"{jobs['passed']}/{jobs['total']} |" if jobs else "unavailable |")
    )
    if summary["tandem"]:
        header += " Spike comparisons | Mismatches |"
        rule += "---:|---:|"
        row += f" {totals.get('compared', '—')} | {totals.get('mismatches', '—')} |"
    else:
        header += " Spike tandem |"
        rule += "---|"
        hello = summary_kind(summary) == NATIVE_HELLO_KIND
        if hello:
            row += " N/A (native Hello, RTL only) |"
        elif summary_kind(summary) in PORT_KINDS:
            row += " per case |"
        else:
            row += " N/A (self-check) |"
    lines += [header, rule, row, ""]
    for case in summary["cases"]:
        if case.get("hello"):
            lines += [hello_line(case["hello"]), ""]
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
    port = summary_kind(summary) in PORT_KINDS
    if port:
        thales = summary.get("thales") or {}
        lines += [
            f"Thales port of pipeline {thales.get('pipeline')} (required set revision"
            f" {thales.get('revision')}, `{str(thales.get('required_sha256'))[:12]}`),"
            f" stage {summary.get('stage')}: "
            + ", ".join(
                f"{name} {value['passed']}/{value['planned']}"
                for name, value in (summary.get("by_mode") or {}).items()
            )
            + ". Thales results are references, never fork results.",
            "",
        ]
    lines += [
        f"<details>\n<summary>Tests ({counts['planned']})</summary>\n",
        "| Suite | Test | Verdict | Cook | Compared | Mismatches | End | Detail |",
        "|---|---|---|---|---:|---:|---|---|",
    ]
    for case in summary["cases"]:
        lines.append(
            f"| {case['suite']}{' (' + case['mode'] + ')' if port else ''}"
            f" | {case['test']} | {case['verdict']} | {case['cook']}"
            f" | {'—' if case['compared'] is None else case['compared']}"
            f" | {'—' if case['mismatches'] is None else case['mismatches']}"
            f" | {case['end'] or ('tohost' if case['tohost'] else '—')}"
            f" | {'; '.join(case['reasons'])} |"
        )
    lines += ["", "</details>", ""]
    return "\n".join(lines)


def hello_line(hello):
    "One line on what a native Hello case compiled, built and ran."
    compiled, elf = hello.get("compile") or {}, hello.get("elf") or {}
    ran = hello.get("run") or {}
    return (
        f"Native Hello ({hello.get('batch')}): {compiled.get('compiler') or '—'},"
        f" `{compiled.get('march') or '—'}` / {compiled.get('mabi') or '—'};"
        + (
            f" ELF{elf['class']} {'C' if elf['rvc'] else 'no C'}"
            f" {elf['float_abi']} float ABI;"
            if elf
            else " no ELF;"
        )
        + f" {ran.get('cycles', '—')} cycles. No Spike comparison."
    )


def profile_status(job_conclusion, verdict, problem=None):
    """Status of one matrix job: PASS only for a successful job whose summary
    passed. `problem` names evidence that could not be used (missing, expired,
    invalid); `verdict` is the summary's verdict."""
    if job_conclusion in ("cancelled", "skipped"):
        return job_conclusion
    if problem:
        return problem
    if verdict != "pass":
        return verdict
    return "pass" if job_conclusion == "success" else "fail"


def combine(statuses, problems=()):
    """One status for a set of profile statuses and run-level problems.

    PASS needs at least one profile, every profile passing and no problem.
    A failing profile fails the run; otherwise the first other status, such
    as cancelled or missing, is the run's; problems alone leave it incomplete.
    """
    statuses = list(statuses)
    if statuses and not problems and all(s == "pass" for s in statuses):
        return "pass"
    if "fail" in statuses:
        return "fail"
    return next((s for s in statuses if s != "pass"), "incomplete")


def run_status(conclusion, statuses, problems=()):
    "Status of a completed workflow run, from GitHub's conclusion and the evidence."
    conclusion = conclusion or "unknown"
    if not statuses:
        # No matrix job ran: whatever the run concluded, nothing was proven.
        return "fail" if conclusion in ("success", "failure") else conclusion
    if conclusion in ("failure", "timed_out", "startup_failure"):
        # GitHub's red stays red, whatever evidence the run could not leave.
        return "fail"
    if conclusion != "success":
        problems = [*problems, f"run concluded {conclusion}"]
    status = combine(statuses, problems)
    if status == "incomplete" and conclusion in ("cancelled", "skipped"):
        return conclusion
    return status


def aggregate(plan, artifacts_dir, execute_result, expect_sha, run=None):
    """Run-level check: one passing summary for every planned matrix entry,
    each of the commit the plan froze (`expect_sha`) and, when `run` is
    given as (run_id, attempt), of this run."""
    profiles, reasons = [], []
    if not COMMIT.fullmatch(str(expect_sha or "")):
        reasons.append(f"the plan froze no commit SHA ({expect_sha!r})")
    planned = [
        (entry, *item)
        for entry in plan.get("include", [])
        for item in planned_profiles(entry)
    ]
    for entry, profile, profile_kind, profile_mode, artifact, stage in planned:
        path = artifacts_dir / artifact / SUMMARY_PATH
        record = {
            "profile": profile,
            "kind": profile_kind,
            "target": entry["core"],
            "mode": profile_mode,
            "artifact": artifact,
        }
        if profile_kind in PORT_KINDS:
            record["stage"] = stage or "all"
        try:
            summary = validate(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            record.update(status="missing", detail=str(error))
            reasons.append(f"{profile}: no valid summary ({error})")
            profiles.append(record)
            continue
        source = summary.get("source") or {}
        wrong = []
        if summary["profile"] != profile or summary["target"] != entry["core"]:
            wrong.append("summary of another profile")
        if summary_kind(summary) != record["kind"]:
            wrong.append(f"summary of a {summary_kind(summary)} profile")
        if summary["mode"] != profile_mode or summary["tier"] != tier_of(profile):
            wrong.append(f"summary of {summary['tier']} / {summary['mode']}")
        if profile_kind in PORT_KINDS and summary.get("stage") != record["stage"]:
            wrong.append(f"summary of stage {summary.get('stage')!r}")
        if source.get("dut_sha") != expect_sha:
            wrong.append(
                f"tested {source.get('dut_sha') or 'an unrecorded commit'},"
                f" not the planned {expect_sha}"
            )
        if run and (source.get("run_id"), source.get("run_attempt")) != tuple(run):
            wrong.append("summary of another run or attempt")
        if wrong:
            record.update(status="fail", detail="; ".join(wrong), summary=summary)
            reasons += [f"{profile}: {text}" for text in wrong]
        else:
            record.update(status=summary["verdict"], summary=summary)
            if summary["verdict"] != "pass":
                reasons.append(f"{profile}: {summary['verdict']}")
        profiles.append(record)
    if not profiles:
        reasons.append("empty plan")
    if execute_result != "success":
        reasons.append(f"matrix jobs result: {execute_result}")
    verdict = combine((p["status"] for p in profiles), reasons)
    if verdict not in VERDICTS:
        verdict = "incomplete"
    # Regressions and native Hello smokes are counted apart.
    counts = {}
    for record in profiles:
        count = counts.setdefault(
            record["kind"],
            {
                "profiles": 0,
                "passed_profiles": 0,
                "tests_planned": 0,
                "tests_passed": 0,
            },
        )
        count["profiles"] += 1
        count["passed_profiles"] += record["status"] == "pass"
        found = (record.get("summary") or {}).get("counts") or {}
        count["tests_planned"] += found.get("planned", 0)
        count["tests_passed"] += found.get("passed", 0)
    ported = any(record["kind"] in PORT_KINDS for record in profiles)
    return {
        "schema": RUN_SCHEMA,
        "schema_version": PORT_SCHEMA_VERSION if ported else SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "execute_result": execute_result,
        "planned_sha": expect_sha,
        "dut_sha": expect_sha if verdict == "pass" else None,
        "counts": counts,
        "profiles": profiles,
        "verdict": verdict,
        "reasons": reasons,
    }


def validate_run(result):
    "Raise ValueError unless `result` is a well-formed run summary of aggregate."
    if not isinstance(result, dict) or result.get("schema") != RUN_SCHEMA:
        raise ValueError("not a run summary")
    if result.get("schema_version") not in SCHEMA_VERSIONS or isinstance(
        result.get("schema_version"), bool
    ):
        raise ValueError("unknown run summary schema")
    if result.get("verdict") not in VERDICTS:
        raise ValueError("unknown run verdict")
    sha = result.get("dut_sha")
    if sha is not None and not COMMIT.fullmatch(str(sha)):
        raise ValueError("bad run DUT SHA")
    if result["verdict"] == "pass" and sha is None:
        raise ValueError("a passing run summary needs its commit")
    reasons = result.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
        raise ValueError("bad run summary reasons")
    return result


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
    one.add_argument("--expect-sha", help="commit the run had to test")
    one.add_argument("--stage", default="", help="Thales port: the stage it ran")
    one.add_argument("--output", type=Path, default=SUMMARY_PATH)
    gate = commands.add_parser("gate")
    gate.add_argument("--summary", type=Path, default=SUMMARY_PATH)
    gate.add_argument("--artifact-name")
    gate.add_argument("--artifact-url")
    aside = commands.add_parser("set-aside")
    aside.add_argument("--profile", required=True, help="the native Hello profile")
    aside.add_argument("--to", required=True, type=Path)
    run = commands.add_parser("aggregate")
    run.add_argument("--plan", required=True, help="matrix JSON of the plan job")
    run.add_argument("--artifacts", required=True, type=Path)
    run.add_argument("--execute-result", required=True)
    run.add_argument("--expect-sha", required=True, help="commit the plan froze")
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
            expect_sha=args.expect_sha,
            stage=args.stage or None,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"{args.profile}: {summary['verdict']} {summary['counts']}")
        return 0

    if args.command == "set-aside":
        for path in set_aside(Path.cwd(), args.profile, args.to):
            print(f"set aside: {path}")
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
    run = None
    if os.environ.get("GITHUB_RUN_ID", "").isdigit():
        run = (
            int(os.environ["GITHUB_RUN_ID"]),
            int(os.environ.get("GITHUB_RUN_ATTEMPT", "1") or 1),
        )
    result = aggregate(plan, args.artifacts, args.execute_result, args.expect_sha, run)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    lines = [
        f"## Tier run evidence: **{result['verdict'].upper()}**",
        "",
        f"Planned DUT SHA: `{result['planned_sha'] or 'unavailable'}`",
        "",
        f"Tested DUT SHA: `{result['dut_sha'] or 'not proven'}`",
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
    lines.append("")
    for name, count in result["counts"].items():
        lines.append(
            f"- {name}: {count['passed_profiles']}/{count['profiles']} profiles,"
            f" {count['tests_passed']}/{count['tests_planned']} executions passed"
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

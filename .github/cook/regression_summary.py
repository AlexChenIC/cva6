#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Summarize and check the evidence of the Cook tier regressions.

summarize  After the runner of one profile, read the Cook reports it left and
           write ci-results/regression-summary.json, also when it failed.
gate       Write the GitHub step summary of that profile, and exit non-zero
           unless its evidence is complete, passing and of this run.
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

The tested commit is the one the job checked out, recorded by the job itself
(ci-results/source-revision.txt) before it prepares anything. It must be the
commit the job had to test (--expect-sha): the merge commit GitHub made for a
pull request, the pushed or dispatched commit, or the commit a Tier 2 plan
froze. The launcher, the commit and ref of the event and of the workflow, is
recorded apart and never stands for the tested commit. Each summary names its
GitHub run, attempt and event: a summary of another run, attempt or event, or
of another tier, target, mode or test selection than the registry plans, is
never a pass.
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
from prepare_testlists import (
    REGRESSION_CONFIG,
    materialize,
    matrix,
    mode,
    names,
    tier_of,
)

SCHEMA = "cva6-cook-regression-summary"
RUN_SCHEMA = "cva6-cook-run-summary"
# 4: the run identity, the expected and the tested commit, the launcher apart.
# Earlier versions belong to unpublished prototypes and are not read.
SCHEMA_VERSION = 4
SUMMARY_PATH = Path("ci-results") / "regression-summary.json"
TOHOST_SUCCESS = "*** SUCCESS *** (tohost = 0)"
# Verdict markers from flows/recipes/verilator_testharness_run.py. Match whole
# words so an ordinary counter name such as UVM_ERROR_COUNT is not a verdict.
LOG_FAILURE_MARKER = re.compile(
    r"\*\*\* FAILED \*\*\*(?: \(tohost = \d+\))?|\[FAILED\]"
    r"|\b(?:SIMULATION FAILED|UVM_ERROR|UVM_FATAL)\b"
)
VERDICTS = ("pass", "fail", "incomplete")
CASE_VERDICTS = ("pass", "fail", "unproven", "missing")
COUNTS = ("planned", "executed", "passed", "failed", "unproven", "missing")
RUN_KEYS = ("run_id", "run_attempt", "event")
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
    except (OSError, ValueError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def metric_tables(report, name):
    "Yield the data of each matching metric in report order."
    tables = (report or {}).get("metrics")
    if not isinstance(tables, list):
        return
    for table in tables:
        if isinstance(table, dict) and table.get("name") == name:
            yield table.get("data")


def metric(report, name):
    "Data of the metric `name` of a Cook report, or None."
    return next(metric_tables(report, name), None)


def as_count(value):
    "A non-negative int from a report field, also from hex text; else None."
    if isinstance(value, str) and re.fullmatch(r"0[xX] *[0-9a-fA-F]+", value.strip()):
        value = int(value.strip().replace(" ", ""), 16)
    if type(value) is int and value >= 0:  # pylint: disable=unidiomatic-typecheck
        return value
    return None


def is_commit(value):
    "Whether `value` is a full lowercase commit SHA."
    return isinstance(value, str) and COMMIT.fullmatch(value) is not None


def seconds(report):
    "Wall clock of a Cook recipe, from its report."
    start = as_count((report or {}).get("job_started_at"))
    end = as_count((report or {}).get("job_end_at"))
    if start is not None and end is not None and end >= start:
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
    except (OSError, UnicodeError):
        return result
    for line in lines:
        fields = line[1:].split() if line else []
        if len(fields) >= 2 and re.fullmatch(r"[0-9a-f]{40}", fields[0]):
            result[fields[1]] = fields[0]
    return result


def read_text(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None


def run_identity(env=None):
    "This GitHub run as {run_id, run_attempt, event}, None where unknown."
    env = os.environ if env is None else env

    def number(name):
        value = env.get(name, "")
        return int(value) if value.isdigit() and int(value) > 0 else None

    return {
        "run_id": number("GITHUB_RUN_ID"),
        "run_attempt": number("GITHUB_RUN_ATTEMPT"),
        "event": env.get("GITHUB_EVENT_NAME") or None,
    }


def identity_problem(run):
    "Why `run` does not name one GitHub run attempt, or None."
    run = run if isinstance(run, dict) else {}
    missing = []
    for key in RUN_KEYS:
        value = run.get(key)
        if key == "event":
            known = isinstance(value, str) and value != ""
        else:
            # bool is an int subclass: True is no run number.
            # pylint: disable-next=unidiomatic-typecheck
            known = type(value) is int and value > 0
        if not known:
            missing.append(key)
    if missing:
        return f"no GitHub run identity ({', '.join(missing)})"
    return None


def binding_problems(summary, run):
    "Why `summary` is not of the run attempt and event `run`."
    problem = identity_problem(run)
    if problem:
        return [f"cannot bind the summary to this run: {problem}"]
    source = summary.get("source") or {}
    wrong = [
        f"{key} {source.get(key)!r}, not {run[key]!r}"
        for key in RUN_KEYS
        if source.get(key) != run[key]
    ]
    return [f"summary of another run: {', '.join(wrong)}"] if wrong else []


def expectation_problems(summary, profile, target, sha):
    """Compare the artifact with the profile, target and DUT its caller requested."""
    problems = []
    for key, expected in (("profile", profile), ("target", target)):
        if summary[key] != expected:
            problems.append(f"summary {key} {summary[key]!r}, expected {expected!r}")
    source = summary["source"]
    if not is_commit(sha):
        problems.append(f"no full planned DUT SHA ({sha!r})")
    elif source.get("dut_sha") != sha:
        problems.append(f"tested {source.get('dut_sha')}, not the planned {sha}")
    elif source.get("expected_sha") != sha:
        problems.append(f"expected {source.get('expected_sha')}, not {sha}")
    return problems


def launcher_block(env=None):
    "What launched the run: the event's commit and ref and the workflow file."
    env = os.environ if env is None else env
    return {
        "sha": env.get("GITHUB_SHA") or None,
        "ref": env.get("GITHUB_REF") or None,
        "workflow_ref": env.get("GITHUB_WORKFLOW_REF") or None,
        "workflow_sha": env.get("GITHUB_WORKFLOW_SHA") or None,
    }


def pull_request_block(env=None):
    "Base and head of the pull request whose merge commit was tested, if any."
    env = os.environ if env is None else env
    number = env.get("PR_NUMBER", "")
    if not number:
        return None
    base, head = env.get("PR_BASE_SHA"), env.get("PR_HEAD_SHA")
    return {
        "number": int(number) if number.isdigit() else None,
        "base_sha": base if is_commit(base) else None,
        "head_sha": head if is_commit(head) else None,
    }


def source_block(root, expect_sha):
    "What ran: the DUT checkout, the GitHub run and its launcher, no author data."
    env = os.environ
    subs = submodules(root / "ci-results" / "submodules-after.txt")
    return {
        "repository": env.get("GITHUB_REPOSITORY"),
        "server_url": env.get("GITHUB_SERVER_URL", "https://github.com"),
        **run_identity(env),
        "trigger": env.get("TIER_TRIGGER") or env.get("GITHUB_EVENT_NAME"),
        "launcher": launcher_block(env),
        "pull_request": pull_request_block(env),
        # The DUT: the commit the job had to test and the one it checked out.
        "dut_ref": env.get("DUT_REF") or env.get("GITHUB_REF_NAME"),
        "expected_sha": expect_sha,
        "dut_sha": read_text(root / "ci-results" / "source-revision.txt"),
        "core_v_verif": subs.get("verif/core-v-verif"),
        "submodules": subs,
    }


def tools_block(root, problems):
    path = root / "ci-results" / "cook-config" / "environment.yml"
    if not path.is_file():
        return {}
    environment = read_yaml(path)
    if environment is None:
        problems.append("unreadable Cook environment")
        return {}
    toolchains = environment.get("toolchains", {})
    simulators = environment.get("simulation_tools", {})
    if not isinstance(toolchains, dict) or not isinstance(simulators, dict):
        problems.append(
            "Cook environment toolchains and simulation_tools must be mappings"
        )
        return {}
    gcc = next(iter(toolchains.values()), {})
    verilator = simulators.get("verilator", {})
    if not isinstance(gcc, dict) or not isinstance(verilator, dict):
        problems.append("malformed Cook environment tool version entry")
        return {}
    values = {
        "gcc": gcc.get("version"),
        "verilator": verilator.get("version"),
        "validation_mode": environment.get("validation_mode"),
        "reference_model": environment.get("reference_model"),
    }
    for key, value in values.items():
        if value is not None and not isinstance(value, str):
            problems.append(f"malformed Cook environment {key}")
            values[key] = None
    return values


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


def check_exit_code(data, label, failures, gaps):
    """Some Cook/native reports include a numeric exit code alongside the cause."""
    if isinstance(data, dict) and "exit_code" in data:
        code = as_count(data["exit_code"])
        if code is None:
            gaps.append(f"{label}: malformed exit code {data['exit_code']!r}")
        elif code != 0:
            failures.append(f"{label}: exit code {code}")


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
    check_exit_code(data, "native tandem YAML", failures, gaps)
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


def batch_results(batch, suite, tests):
    """Reconcile the raw testlist rows before selecting a status for any test."""
    grouped, failures, problems = {}, [], []
    tables = list(metric_tables(batch, "Test results"))
    unknown_identity = not tables or any(not isinstance(t, list) for t in tables)
    if unknown_identity:
        problems.append(f"{suite}: missing or malformed Test results list")
    if len(tables) > 1:
        problems.append(f"{suite}: multiple Test results tables")
    raw = [row for table in tables if isinstance(table, list) for row in table]
    for index, row in enumerate(raw, 1):
        name = row.get("test") if isinstance(row, dict) else None
        status = row.get("status") if isinstance(row, dict) else None
        if status == "fail":
            failures.append(f"{suite}: testlist row {index} ({name!r}) reports fail")
        if not isinstance(name, str) or not name.strip():
            unknown_identity = True
            problems.append(f"{suite}: testlist row {index} has no valid test identity")
            continue
        grouped.setdefault(name, []).append(status)
        if status not in ("pass", "fail"):
            problems.append(f"{suite}/{name}: invalid testlist row status {status!r}")

    results = {}
    for name, statuses in grouped.items():
        if name not in tests:
            problems.append(f"{suite}: unplanned testlist row for {name!r}")
        if len(statuses) > 1:
            problems.append(
                f"{suite}/{name}: duplicate testlist rows ({len(statuses)})"
            )
        if "fail" in statuses:
            results[name] = "fail"
        elif statuses == ["pass"]:
            results[name] = "pass"
        else:
            results[name] = "unproven"
    for name in tests:
        if name not in grouped:
            problems.append(f"{suite}/{name}: no matching testlist row")
            results[name] = "unproven" if unknown_identity else "missing"
    return results, failures, problems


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
    failures, gaps = [], []
    compile_context = (compiled or {}).get("context")
    if not isinstance(compile_context, dict):
        gaps.append("missing or malformed compile context")
        compile_context = {}
    else:
        for field in ("march", "mabi"):
            value = compile_context.get(field)
            if not isinstance(value, str) or not value:
                gaps.append(f"missing or malformed compile context {field}")
                compile_context[field] = None
    status = (report or {}).get("status")
    case = {
        "suite": suite,
        "test": test,
        "march": compile_context.get("march"),
        "mabi": compile_context.get("mabi"),
        "cook": status if isinstance(status, str) else "missing",
        "fail_kind": None,
        "label": None,
        "seconds": seconds(report),
        "batch": batch_rows.get(test, "missing"),
        "tohost": False,
        "compared": None,
        "mismatches": None,
        "csrs_matched": None,
        "end": None,
        "native": None,
        "verdict": "fail",
        "reasons": [],
    }
    if report is None:
        gaps.append("no readable Cook run report")
    else:
        for field in ("fail_kind", "label"):
            value = report.get(field)
            if value is None or isinstance(value, str):
                case[field] = value
            else:
                gaps.append(f"malformed run report {field}")
        if status == "fail":
            failures.append(f"Cook status {status!r} ({case['fail_kind']})")
        elif status != "pass":
            gaps.append(f"missing or unknown Cook status {status!r}")
        if report.get("recipe") != "verilator-testharness-run":
            gaps.append(f"unexpected recipe {report.get('recipe')!r}")
        context = report.get("context")
        if not isinstance(context, dict):
            gaps.append("missing or malformed run context")
        else:
            if context.get("target") != target or context.get("test_name") != test:
                gaps.append("run report is for another target or test")
            used = context.get("tandem_enabled")
            if not isinstance(used, bool):
                gaps.append("missing or malformed run context tandem_enabled")
            elif used != tandem:
                failures.append(f"run used tandem_enabled={used!r}")
    log_path = run_dir / "testharness.log"
    has_log = non_empty(log_path)
    log = read_text(log_path) if has_log else None
    if log is None:
        gaps.append("unreadable simulation log" if has_log else "no simulation log")
    else:
        marker = LOG_FAILURE_MARKER.search(log)
        if marker:
            failures.append(f"simulation log failure marker: {marker.group()}")
        elif TOHOST_SUCCESS in log:
            case["tohost"] = True
        else:
            failures.append("no successful tohost result in the simulation log")
    if tandem:
        raw = metric(report, "Tandem report")
        check_exit_code(raw, "Cook Tandem report", failures, gaps)
        cook = tandem_values(raw)
        case["compared"] = cook["instr_count"]
        case["mismatches"] = cook["mismatches_count"]
        if isinstance(raw, dict):
            case["csrs_matched"] = as_count(raw.get("csrs_match_count"))
        case["end"] = cook["exit_cause"]
        missing = [field for field in NATIVE_FIELDS if cook[field] is None]
        if missing:
            gaps.append(
                f"Cook Tandem report metrics missing or invalid: {', '.join(missing)}"
            )
        if case["compared"] == 0:
            failures.append("live Spike compared no instruction")
        if case["mismatches"]:
            failures.append(f"Spike mismatches: {case['mismatches']!r}")
        if case["end"] not in (None, "SUCCESS"):
            failures.append(f"tandem exit cause {case['end']!r}")
        case["native"] = check_native(run_dir, cook, failures, gaps)
    if case["batch"] == "unproven":
        gaps.append("no unambiguous testlist row")
    elif (
        case["batch"] == "missing"
        and report is None
        and not log
        and (case["native"] or {}).get("instr_count") is None
    ):
        # A missing row alone cannot establish that the test ran and failed.
        gaps.append("no matching testlist row")
    elif case["batch"] != "pass":
        failures.append(f"testlist row {case['batch']!r}")
    case["reasons"] = failures + gaps
    if failures:
        case["verdict"] = "fail"
    elif report is None:
        case["verdict"] = "missing"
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
            return
        listed[path] = entry.get("status")
        children = entry.get("children", {})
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
    # A bad merge must not hide a failure in a delivered recipe, including
    # compilation or elaboration jobs outside the individual simulations.
    present = {
        path.relative_to(root).as_posix(): (read_yaml(path) or {}).get("status")
        for path in (root / "build").glob("**/cook_report.yml")
    }
    failures = [
        f"Cook report {path} reports fail"
        for path, status in sorted(present.items())
        if status == "fail"
    ]
    if not non_empty(root / PIPELINE):
        return None, failures, [f"no unified Cook report {PIPELINE.as_posix()}"]
    report = read_yaml(root / PIPELINE)
    if report is None:
        return None, failures, [f"unreadable unified Cook report {PIPELINE.as_posix()}"]
    problems = []
    status = report.get("status")
    jobs = report.get("jobs")
    if not isinstance(jobs, list) or not jobs:
        if status == "fail":
            failures.append("Cook's unified report: 'fail'")
        return None, failures, ["the unified Cook report lists no job"]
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
    if "fail" in listed.values() and not failures:
        failures.append("a job in the unified Cook report reports fail")
    unlisted, absent = sorted(present.keys() - listed), sorted(listed.keys() - present)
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
        path for path in listed.keys() & present if present[path] != listed[path]
    )
    if disagree:
        problems.append(
            f"the unified Cook report disagrees with {len(disagree)} report(s)"
            f" on their status, such as {disagree[0]}"
        )
    if problems:
        return None, failures, problems
    return {"passed": passed, "total": total}, failures, []


def summarize(root, profile, *, regression_outcome, expect_sha, expect_target=None):
    """Summary of the evidence a profile left under `root`.

    `expect_sha` is the commit the job had to test: the merge commit of a pull
    request, the pushed or dispatched commit, or the one a Tier 2 plan froze.
    """
    config = REGRESSION_CONFIG["profiles"][profile]
    target, tandem = config["target"], config["tandem_enabled"]
    suffix = "_tandem" if tandem else ""
    reasons = []
    source = source_block(root, expect_sha)
    if not is_commit(expect_sha):
        reasons.append(f"no full commit SHA to expect ({expect_sha!r})")
        source["expected_sha"] = None
    if not is_commit(source["dut_sha"]):
        reasons.append(
            "no checked-out commit recorded (ci-results/source-revision.txt)"
        )
        source["dut_sha"] = None
    elif source["expected_sha"] and source["dut_sha"] != source["expected_sha"]:
        reasons.append(
            f"tested {source['dut_sha']}, not the expected {source['expected_sha']}"
        )
    problem = identity_problem(source)
    if problem:
        reasons.append(problem)
    if not non_empty(root / PIPELINE_HTML):
        reasons.append(f"no unified Cook report {PIPELINE_HTML.as_posix()}")
    cook_jobs, cook_failures, cook_problems = check_pipeline(root, source["dut_sha"])
    reasons += cook_failures + cook_problems
    plan = planned_tests(profile)
    runner = read_yaml(root / "build" / "tier-regression" / profile / "cook_report.yml")
    runner_status = (runner or {}).get("status")
    if runner is None:
        reasons.append("no runner report")
    else:
        selected = metric(runner, "Selected tests")
        if not isinstance(selected, dict):
            reasons.append("runner metrics lack a valid Selected tests mapping")
        elif selected != plan:
            reasons.append("the runner selected other tests than the registry plans")
        if runner_status != "pass":
            reasons.append(f"runner status {runner_status!r}")
    if expect_target and expect_target != target:
        reasons.append(f"matrix target {expect_target} is not {target}")
    if regression_outcome != "success":
        reasons.append(f"regression step {regression_outcome or 'not run'}")

    cases, suites, batch_failures = [], [], []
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
        rows, failures, problems = batch_results(batch, suite, tests)
        batch_failures.extend(failures)
        reasons.extend(failures + problems)
        label = (batch or {}).get("label", "missing")
        if not isinstance(label, str):
            reasons.append(f"{suite}: invalid batch label {label!r}")
            label = "missing"
        suites.append(
            {
                "name": suite,
                "source": spec["source"],
                "basis": spec["basis"],
                "planned": len(tests),
                "batch": label,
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
        "failed": sum(case["verdict"] == "fail" for case in cases),
        "unproven": sum(case["verdict"] == "unproven" for case in cases),
    }
    counts["missing"] = counts["planned"] - counts["executed"]

    if counts["failed"]:
        reasons.append(f"{counts['failed']} test(s) failed")
    if counts["unproven"]:
        reasons.append(f"{counts['unproven']} test(s) without complete evidence")
    if counts["missing"]:
        reasons.append(f"{counts['missing']} test(s) without confirmed execution")
    tools = tools_block(root, reasons)
    if not reasons:
        verdict = "pass"
    elif (
        counts["failed"]
        or batch_failures
        or cook_failures
        or runner_status == "fail"
        # A runner that exited non-zero is a known failure, not a gap.
        or regression_outcome == "failure"
    ):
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
        "source": source,
        "tools": tools,
        "regression_step": regression_outcome or "not run",
        "runner": {
            "status": runner_status if isinstance(runner_status, str) else "missing",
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


def is_summary_count(value):
    "Counts written in a schema 4 JSON summary are non-negative integers."
    return type(value) is int and value >= 0  # pylint: disable=unidiomatic-typecheck


def passing_comparisons(case, tandem):
    "Validate the software and native evidence behind a pass and return its count."
    name = f"{case['suite']}/{case['test']}"
    if (
        case.get("cook") != "pass"
        or case.get("batch") != "pass"
        or case.get("tohost") is not True
        or case.get("fail_kind") is not None
        or case.get("reasons") != []
    ):
        raise ValueError(
            f"{name}: passing case lacks a clean Cook, batch or tohost result"
        )
    if not tandem:
        if any(
            case.get(k) is not None
            for k in ("native", "compared", "mismatches", "end", "csrs_matched")
        ):
            raise ValueError(f"{name}: self-check case carries tandem results")
        return 0
    compared, mismatches = case.get("compared"), case.get("mismatches")
    if (
        not is_summary_count(compared)
        or compared == 0
        or not is_summary_count(mismatches)
        or mismatches != 0
        or case.get("end") != "SUCCESS"
    ):
        raise ValueError(
            f"{name}: passing live case needs comparisons, zero mismatches and SUCCESS"
        )
    native = case.get("native")
    if (
        not isinstance(native, dict)
        or not is_summary_count(native.get("instr_count"))
        or native["instr_count"] != compared
        or not is_summary_count(native.get("mismatches_count"))
        or native["mismatches_count"] != mismatches
        or native.get("exit_cause") != case["end"]
        or ("exit_code" in native and as_count(native["exit_code"]) != 0)
    ):
        raise ValueError(
            f"{name}: native tandem evidence is missing or disagrees with Cook"
        )
    return compared


def validate_pass_evidence(summary):
    "Check the profile's PASS against the step, runner, cases and comparison totals."
    runner = summary.get("runner")
    if (
        summary.get("regression_step") != "success"
        or not isinstance(runner, dict)
        or runner.get("status") != "pass"
        or summary.get("reasons") != []
    ):
        raise ValueError(
            "a pass needs a successful regression step and runner and no problems"
        )
    tandem = summary.get("tandem")
    if not isinstance(tandem, bool) or summary["mode"] != (
        "live Spike" if tandem else "self-check"
    ):
        raise ValueError("mode and tandem flag disagree")
    compared = sum(passing_comparisons(case, tandem) for case in summary["cases"])
    totals = summary.get("totals")
    if tandem:
        if (
            not isinstance(totals, dict)
            or not is_summary_count(totals.get("compared"))
            or totals["compared"] != compared
            or not is_summary_count(totals.get("mismatches"))
            or totals["mismatches"] != 0
        ):
            raise ValueError(
                "tandem totals are missing or disagree with the passing cases"
            )
    elif totals not in ({}, None):
        raise ValueError("self-check summary carries tandem totals")


def validate(summary):
    "Raise ValueError unless `summary` is a well-formed profile summary."
    if not isinstance(summary, dict):
        raise ValueError("summary is not a mapping")
    version = summary.get("schema_version")
    if (
        summary.get("schema") != SCHEMA
        or type(version) is not int  # pylint: disable=unidiomatic-typecheck
        or version != SCHEMA_VERSION
    ):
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
        not is_summary_count(counts.get(k)) for k in COUNTS
    ):
        raise ValueError("bad counts")
    cases = summary.get("cases")
    if not isinstance(cases, list) or len(cases) != counts["planned"]:
        raise ValueError("cases do not match the planned count")
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or case.get("verdict") not in CASE_VERDICTS:
            raise ValueError("bad case")
        if (
            not isinstance(case.get("test"), str)
            or not isinstance(case.get("suite"), str)
            or Path(case["test"]).name != case["test"]
        ):
            raise ValueError("bad test name")
        if (case["suite"], case["test"]) in seen:
            raise ValueError(f"case listed twice: {case['suite']}/{case['test']}")
        seen.add((case["suite"], case["test"]))
    for verdict, field in (
        ("pass", "passed"),
        ("fail", "failed"),
        ("unproven", "unproven"),
        ("missing", "missing"),
    ):
        if sum(case["verdict"] == verdict for case in cases) != counts[field]:
            raise ValueError(f"{field} count disagrees with the cases")
    if counts["executed"] != counts["planned"] - counts["missing"]:
        raise ValueError("executed count disagrees with the cases")
    source = summary.get("source")
    if not isinstance(source, dict):
        raise ValueError("no source block")
    for field in ("dut_sha", "expected_sha"):
        if source.get(field) is not None and not is_commit(source[field]):
            raise ValueError(f"bad {field}")
    if summary["verdict"] == "pass":
        if counts["passed"] != counts["planned"] or counts["planned"] == 0:
            raise ValueError("a pass verdict needs every planned test passed")
        if source.get("dut_sha") is None or source["dut_sha"] != source.get(
            "expected_sha"
        ):
            raise ValueError("a pass verdict needs the tested commit, as expected")
        if identity_problem(source):
            raise ValueError("a pass verdict needs the run that produced it")
        jobs = summary.get("cook_jobs")
        if not (
            isinstance(jobs, dict)
            and is_summary_count(jobs.get("total"))
            and jobs["total"] > 0
            and is_summary_count(jobs.get("passed"))
            and jobs.get("passed") == jobs.get("total")
        ):
            raise ValueError("a pass verdict needs a passing unified Cook report")
        validate_pass_evidence(summary)
    return summary


def plan_problems(summary):
    """How a valid `summary` differs from what the registry plans for its
    profile: tier, target, mode and the exact test instances, in order."""
    profile = summary["profile"]
    config = REGRESSION_CONFIG["profiles"].get(profile)
    if config is None:
        return [f"summary of no known profile {profile!r}"]
    problems = []
    expected = {
        "tier": tier_of(profile),
        "target": config["target"],
        "mode": mode(profile),
        "tandem": config["tandem_enabled"],
    }
    for key, value in expected.items():
        if summary.get(key) != value:
            problems.append(f"{key} {summary.get(key)!r}, not {value!r}")
    try:
        plan = planned_tests(profile)
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        return problems + [f"cannot derive the plan of {profile}: {error}"]
    planned = [(suite, test) for suite, tests in plan.items() for test in tests]
    if summary["verdict"] == "pass":
        suites = summary.get("suites")
        if (
            not isinstance(suites, list)
            or any(
                not isinstance(s, dict) or not is_summary_count(s.get("planned"))
                for s in suites
            )
            or [(s.get("name"), s["planned"]) for s in suites]
            != [(name, len(tests)) for name, tests in plan.items()]
        ):
            problems.append("suite counts disagree with the planned tests")
    listed = [(case["suite"], case["test"]) for case in summary["cases"]]
    if listed != planned:
        missing = [f"{s}/{t}" for s, t in planned if (s, t) not in listed]
        extra = [f"{s}/{t}" for s, t in listed if (s, t) not in planned]
        detail = []
        if missing:
            detail.append(
                f"{len(missing)} planned test(s) not reported, such as {missing[0]}"
            )
        if extra:
            detail.append(f"{len(extra)} unplanned test(s), such as {extra[0]}")
        problems.append(
            "the tests are not the planned ones: "
            + ("; ".join(detail) or "another order")
        )
    return problems


def markdown(summary, artifact_name=None, artifact_url=None, problems=()):
    "Step summary text of one profile."
    counts, totals = summary["counts"], summary.get("totals") or {}
    jobs = summary.get("cook_jobs")
    source = summary.get("source") or {}
    launcher = source.get("launcher") or {}
    verdict = summary["verdict"] if not problems else "fail"
    lines = [
        f"### {summary['target']} / {summary['mode']} ({summary['profile']})",
        "",
        f"Evidence gate: **{verdict.upper()}**",
        "",
        f"Tested commit: `{source.get('dut_sha') or 'not recorded'}`"
        f" (expected `{source.get('expected_sha') or 'none'}`)",
        "",
        f"Run {source.get('run_id')} attempt {source.get('run_attempt')},"
        f" event {source.get('event')}; launcher `{launcher.get('sha') or '—'}`",
        "",
    ]
    pull = source.get("pull_request")
    if pull:
        lines += [
            f"Pull request #{pull.get('number')}: base `{pull.get('base_sha')}`,"
            f" head `{pull.get('head_sha')}`; the tested commit is their merge.",
            "",
        ]
    header = "| Mode | Regression | Tests passed | Cook jobs |"
    rule = "|---|---|---|---|"
    row = (
        f"| {summary['mode']} | {summary['regression_step']} | "
        f"{counts['passed']}/{counts['planned']}"
        f" ({counts['failed']} failed, {counts['unproven']} unproven,"
        f" {counts['missing']} missing) | "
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
    reasons = [*summary["reasons"], *problems]
    if reasons:
        lines += ["Why not PASS:", ""]
        lines += [f"- {reason}" for reason in reasons]
        lines.append("")
    lines += [
        f"<details>\n<summary>Tests ({counts['planned']})</summary>\n",
        "| Suite | Test | Verdict | Cook | Compared | Mismatches | End | Detail |",
        "|---|---|---|---|---:|---:|---|---|",
    ]
    for case in summary["cases"]:
        lines.append(
            f"| {case['suite']} | {case['test']} | {case['verdict']} | {case['cook']}"
            f" | {'—' if case.get('compared') is None else case['compared']}"
            f" | {'—' if case.get('mismatches') is None else case['mismatches']}"
            f" | {case.get('end') or ('tohost' if case['tohost'] else '—')}"
            f" | {'; '.join(case['reasons'])} |"
        )
    lines += ["", "</details>", ""]
    return "\n".join(lines)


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


def check_plan(plan):
    """The tier of a matrix plan, and why it is not one the registry gives:
    each entry must be the registry's entry of its profile, every profile at
    most once, all of one tier."""
    entries = plan.get("include") if isinstance(plan, dict) else None
    if not isinstance(entries, list) or not entries:
        return None, ["empty plan"]
    problems, tiers, seen = [], set(), set()
    for entry in entries:
        profile = entry.get("profile") if isinstance(entry, dict) else None
        if profile not in REGRESSION_CONFIG["profiles"]:
            problems.append(f"plan entry of no known profile: {profile!r}")
            continue
        tier = tier_of(profile)
        tiers.add(tier)
        expected = next(e for e in matrix(tier)["include"] if e["profile"] == profile)
        if entry != expected:
            problems.append(f"plan entry of {profile} is not the registry's {expected}")
        if profile in seen:
            problems.append(f"{profile} planned twice")
        seen.add(profile)
    if len(tiers) > 1:
        problems.append(f"the plan mixes tiers {sorted(tiers)}")
    return (next(iter(tiers)) if len(tiers) == 1 else None), problems


def aggregate(  # pylint: disable=too-many-arguments
    plan, artifacts_dir, execute_result, expect_sha, run, launcher=None
):
    """Run-level check: one passing summary for every planned matrix entry,
    each of the commit the plan froze (`expect_sha`), of this run attempt and
    event (`run`) and with the tests the registry plans."""
    tier, reasons = check_plan(plan)
    if not is_commit(expect_sha):
        reasons.append(f"the plan froze no commit SHA ({expect_sha!r})")
    run_problem = identity_problem(run)
    if run_problem:
        reasons.append(run_problem)
    profiles = []
    entries = plan.get("include") if isinstance(plan, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if (
            not isinstance(entry, dict)
            or entry.get("profile") not in REGRESSION_CONFIG["profiles"]
            or not isinstance(entry.get("artifact"), str)
            or Path(entry["artifact"]).name != entry["artifact"]
        ):
            continue  # check_plan reports it
        path = artifacts_dir / entry["artifact"] / SUMMARY_PATH
        record = {
            "profile": entry["profile"],
            "target": entry.get("core"),
            "mode": entry.get("mode"),
            "artifact": entry["artifact"],
        }
        try:
            summary = validate(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            record.update(status="missing", detail=str(error))
            reasons.append(f"{entry['profile']}: no valid summary ({error})")
            profiles.append(record)
            continue
        wrong = expectation_problems(
            summary, entry["profile"], entry.get("core"), expect_sha
        )
        if summary["mode"] != entry.get("mode"):
            wrong.append(f"summary of mode {summary['mode']}")
        wrong += plan_problems(summary)
        stale = [] if run_problem else binding_problems(summary, run)
        if wrong:
            # It tested something else than planned: a failure of the run.
            wrong += stale
            record.update(status="fail", detail="; ".join(wrong), summary=summary)
            reasons += [f"{entry['profile']}: {text}" for text in wrong]
        elif stale:
            # Evidence of another run, attempt or event says nothing of this one.
            record.update(status="incomplete", detail="; ".join(stale), summary=summary)
            reasons += [f"{entry['profile']}: {text}" for text in stale]
        else:
            record.update(status=summary["verdict"], summary=summary)
            if summary["verdict"] != "pass":
                reasons.append(f"{entry['profile']}: {summary['verdict']}")
        profiles.append(record)
    if execute_result != "success":
        reasons.append(f"matrix jobs result: {execute_result}")
    verdict = combine((p["status"] for p in profiles), reasons)
    if verdict not in VERDICTS:
        verdict = "incomplete"
    return validate_run(
        {
            "schema": RUN_SCHEMA,
            "schema_version": SCHEMA_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tier": tier,
            "run": run if isinstance(run, dict) else None,
            "launcher": launcher,
            "execute_result": execute_result,
            "planned_sha": expect_sha,
            "dut_sha": expect_sha if verdict == "pass" else None,
            "profiles": profiles,
            "verdict": verdict,
            "reasons": reasons,
        }
    )


def validate_run(result):
    "Raise ValueError unless `result` is a well-formed run summary of aggregate."
    if not isinstance(result, dict) or result.get("schema") != RUN_SCHEMA:
        raise ValueError("not a run summary")
    version = result.get("schema_version")
    # pylint: disable-next=unidiomatic-typecheck
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError("unknown run summary schema")
    if result.get("verdict") not in VERDICTS:
        raise ValueError("unknown run verdict")
    sha = result.get("dut_sha")
    if sha is not None and not is_commit(sha):
        raise ValueError("bad run DUT SHA")
    reasons = result.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
        raise ValueError("bad run summary reasons")
    profiles = result.get("profiles")
    if not isinstance(profiles, list):
        raise ValueError("bad run summary profiles")
    if result["verdict"] == "pass" and (
        sha is None
        or sha != result.get("planned_sha")
        or identity_problem(result.get("run"))
        or reasons
        or not profiles
        or any(p.get("status") != "pass" for p in profiles)
    ):
        raise ValueError("a passing run summary needs its commit, run and profiles")
    return result


def append_step_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(text + "\n")
    else:
        print(text)


def main(argv=None):  # pylint: disable=too-many-locals
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("summarize")
    one.add_argument("--profile", required=True)
    one.add_argument("--expect-target")
    one.add_argument("--regression-outcome", default="")
    one.add_argument("--expect-sha", required=True, help="commit the job had to test")
    one.add_argument("--output", type=Path, default=SUMMARY_PATH)
    gate = commands.add_parser("gate")
    gate.add_argument("--summary", type=Path, default=SUMMARY_PATH)
    gate.add_argument("--expect-profile", required=True)
    gate.add_argument("--expect-target", required=True)
    gate.add_argument("--expect-sha", required=True, help="commit the job had to test")
    gate.add_argument("--artifact-name")
    gate.add_argument("--artifact-url")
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
        problems = expectation_problems(
            summary, args.expect_profile, args.expect_target, args.expect_sha
        )
        problems += plan_problems(summary) + binding_problems(summary, run_identity())
        append_step_summary(
            markdown(summary, args.artifact_name, args.artifact_url, problems)
        )
        if summary["verdict"] != "pass" or problems:
            for reason in [*summary["reasons"], *problems] or ["verdict is not pass"]:
                print(f"::error::{summary['profile']}: {reason}")
            return 1
        return 0

    try:
        plan = json.loads(args.plan)
    except ValueError as error:
        plan = None
        print(f"::error::The plan is not JSON: {error}")
    result = aggregate(
        plan,
        args.artifacts,
        args.execute_result,
        args.expect_sha,
        run_identity(),
        launcher_block(),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    run_id = result["run"] or {}
    lines = [
        f"## Tier run evidence: **{result['verdict'].upper()}**",
        "",
        f"Planned DUT SHA: `{result['planned_sha'] or 'unavailable'}`",
        "",
        f"Tested DUT SHA: `{result['dut_sha'] or 'not proven'}`",
        "",
        f"Run {run_id.get('run_id')} attempt {run_id.get('run_attempt')},"
        f" event {run_id.get('event')};"
        f" launcher `{(result['launcher'] or {}).get('sha') or '—'}`",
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

#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The native Hello of the AXI24 targets: run it through Cook, judge it.

run        For one enabled target of axi24_targets.json, the jobs
           sw-compile:TARGET, verilator-testharness-comp:TARGET and
           verilator-testharness-run:TARGET of flows/macros/full_regression.py:
           the original hello-world of flows/patterns/hello_world.py compiled
           with the target's isa.yml march/mabi and GCC 15.2.0, the target's
           RTL TestHarness without trace or tandem, one run.
summarize  Write ci-results/hello-summary.json from the files Cook left, also
           when the job stopped before anything ran.
gate       Write the step summary of one target; exit non-zero unless it
           passed, in this run attempt, on the commit the plan froze.
aggregate  The verdict of a run: PASS only when every planned target passed.
           A planned target without a valid summary is missing and fails the
           run, as does a target of the plan that the registry does not plan,
           and an artifact of a target the plan did not plan.

The gate and the aggregate check a summary again: a "pass" whose own compile,
build, run, identity or dependency evidence says otherwise is no pass. The
build options, march/mabi and ELF it records are compared with what the
registry of their own checkout gives the planned target (axi24_targets.json,
in the aggregate's sparse checkout too), never with another of its fields.

A native Hello passes only when each of these holds, read from Cook's files:
- identity: the planned commit, the one checked out and the runner's
  source_revision are one commit; the runner, identity.yml and Cook's
  compile, build and run reports all name the target;
- dependencies: prepare_dependencies.py recorded them ready, with no problem
  and every submodule patch series the commit declares in place;
- compilation: Cook's sw-compile report of hello-world for the target
  passed, with the target's march/mabi and the GCC 15.2.0 banner, and
  environment.yml records gcc-15 built from the pinned sources with the
  multilibs of gcc15.py;
- ELF: the one the runner kept, whose digest it recorded, is a RISC-V ELF of
  the target's XLEN whose C and float ABI flags are the target's. The linker
  sets EF_RISCV_RVC when any object, a library one too, was built for C: on a
  target without C that flag shows a library of another ISA;
- model: verilator-testharness-comp passed for the target, RTL, without
  trace or tandem, and the runner recorded its SHA-256. The model is not
  archived: its digest is the runner's record, never recomputed here;
- run: verilator-testharness-run passed, with its "Run hello-world" step, the
  sim_timeout of full_regression.py and no tandem, and the log has no failure
  marker and one tohost success line naming the target's ELF, with cycles;
- Cook's unified report of the job names the tested commit and agrees with
  every report the job delivered (regression_summary.check_pipeline).
No Spike compares the program and no output text is required: Thales judges
its hello-world runs on the same TestHarness the same way.

A target whose program did not run, because its toolchain, dependencies or
tools were not ready, is "missing": never a pass, and a failure of the run.
Evidence that is absent, unreadable or not of the expected type makes a
target "incomplete", with a reason naming the file and field, unless a clear
failure of the same target makes it "fail": both reasons are kept.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
# pylint: disable=wrong-import-position
import axi24
import gcc15
import prepare_dependencies
import regression_summary as rs

TEST = "hello-world"
KIND = "native-hello"
RUNNER = "axi24-hello"
SCHEMA = "cva6-cook-axi24-hello-summary"
RUN_SCHEMA = "cva6-cook-axi24-hello-run"
SCHEMA_VERSION = 1
SUMMARY_PATH = Path("ci-results") / "hello-summary.json"
VERDICTS = ("pass", "fail", "incomplete", "missing")
RUN_VERDICTS = ("pass", "fail")
EM_RISCV = 243
EF_RISCV_RVC = 0x1
FLOAT_ABI = {0x0: "soft", 0x2: "single", 0x4: "double", 0x6: "quad"}
ABI_FLOAT = {"ilp32": "soft", "lp64": "soft", "ilp32f": "single", "lp64f": "single"}
ABI_FLOAT |= {"ilp32d": "double", "lp64d": "double"}
SUCCESS = re.compile(
    r"^(?P<elf>\S+) \*\*\* SUCCESS \*\*\* \(tohost = 0\) after (?P<cycles>\d+) cycles"
)
SHA256 = re.compile(r"[0-9a-f]{64}")
# The tree of this script: the commit under test, whose declarations count.
TREE = Path(__file__).resolve().parents[2]
DEPENDENCIES = Path("ci-results") / "prepare-dependencies.json"
DEPENDENCY_SCHEMA = (prepare_dependencies.SCHEMA, 1)
ENVIRONMENT = Path("ci-results") / "cook-config" / "environment.yml"
# The aggregate job's own artifact: the target pattern matches it too.
RUN_ARTIFACT = f"{axi24.ARTIFACT_PREFIX}run-summary"


def paths(root, target):
    "Where Cook and the runner leave the files of `target`'s native Hello."
    build = Path(root) / "build" / target
    return {
        "compile": build / "compile" / TEST,
        "elab": build / "elab" / "sim_rtl_verilator_testharness",
        "run": build / "simulation" / "sim_rtl_verilator_testharness" / TEST,
        "runner": Path(root) / "build" / RUNNER / target,
        "results": Path(root) / "ci-results" / f"hello-{target}",
    }


def sha256(path):
    "SHA-256 of a file."
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def enabled_spec(registry, target):
    "The registry entry of an enabled target; ValueError otherwise."
    spec = registry["targets"].get(target)
    if spec is None:
        raise ValueError(f"{target} is not an AXI24 target")
    if spec["hello"] != "enabled":
        raise ValueError(f"the native Hello of {target} is not enabled")
    return spec


# ---------------------------------------------------------------- run


def run(root, target, registry, num_jobs="2"):
    "Compile, build and run the native Hello of `target`; the exit code."
    # pylint: disable=import-outside-toplevel
    import typer
    from run_smoke import checked_report, run_logged

    sys.path.insert(0, str(Path(root).resolve()))
    from flows.utils.recipe_report import RecipeReport

    where = paths(root, target)
    where["results"].mkdir(parents=True, exist_ok=True)
    hello = registry["hello"]
    report = RecipeReport(
        RUNNER,
        out_dir=where["runner"],
        context={"target": target, "mode": hello["mode"], "test": TEST},
        quiet=True,
    )
    commands = report.metric("Commands")

    def cook(label, arguments, directory, recipe):
        report.step(label)
        command = [sys.executable, "cook.py", *arguments]
        log = where["results"] / f"{label}.log"
        print("Running:", " ".join(command), flush=True)
        # Cook bounds the simulation (sim_timeout); Actions bounds the job.
        code, timed_out = run_logged(
            command, cwd=root, env=os.environ.copy(), log=log, timeout=None
        )
        commands.add_row(
            command=command, exit_code=code, log=log, recipe_report=directory
        )
        if code != 0 or timed_out:
            raise ValueError(f"{label}: exit={code}, timed_out={timed_out}; see {log}")
        checked_report(directory, recipe, label)
        report.success(f"{label} completed")

    try:
        report.step("Prepare")
        spec = enabled_spec(registry, target)
        report.add_context(
            {
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=root, text=True
                ).strip(),
                "batch": spec["batch"],
                "toolchain": hello["toolchain"],
                "tandem_enabled": False,
            }
        )
        report.metric("Selected tests", {KIND: [TEST]})
        report.success(f"{target}: {spec['march']} / {spec['mabi']}")
        # No --march/--mabi: the pattern takes the target's isa.yml.
        cook(
            "compile-hello",
            ["hello-world", "-t", target, "-c", hello["toolchain"], "--quiet"],
            where["compile"],
            "sw-compile",
        )
        cook(
            "compile-testharness",
            [
                "verilator-testharness-comp",
                "-t",
                target,
                "--trace-mode",
                "notrace",
                "--quiet",
                "--jobs",
                str(num_jobs),
            ],
            where["elab"],
            "verilator-testharness-comp",
        )
        cook(
            "run-hello",
            [
                "verilator-testharness-run",
                "-t",
                target,
                "-n",
                TEST,
                "--trace-mode",
                "notrace",
                "--sim-timeout",
                str(hello["sim_timeout"]),
                "--quiet",
            ],
            where["run"],
            "verilator-testharness-run",
        )
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        report.error(str(error))
        print(f"Native Hello failed: {error}", file=sys.stderr)
    finally:
        # What the run used, also after a failure: the ELF travels in the
        # artifact, the model only by its digest.
        identity = {"target": target}
        elf = where["compile"] / f"{TEST}.elf"
        model = where["elab"] / "Variane_testharness"
        if elf.is_file():
            shutil.copy2(elf, where["results"] / elf.name)
            identity["elf_sha256"] = sha256(elf)
        if model.is_file():
            identity["testharness_sha256"] = sha256(model)
        (where["results"] / "identity.yml").write_text(
            yaml.safe_dump(identity, sort_keys=False), encoding="utf-8"
        )
    try:
        report.end()
    except typer.Exit as error:
        return error.exit_code
    return 0


# ---------------------------------------------------------------- evidence


def has_c(march):
    "Whether code for `march` may use compressed instructions (C or Zca)."
    parts = march.lower().split("_")
    zc = {"zca", "zcb", "zcf", "zcd", "zcmp", "zcmt"}
    return "c" in parts[0][4:] or any(part in zc for part in parts[1:])


def elf_header(path):
    "elf_header_from() of the first bytes of a file."
    with Path(path).open("rb") as stream:
        return elf_header_from(stream.read(64))


def elf_header_from(head):
    """Class (32/64), machine, flags, C and float ABI of the header `head` of
    an ELF file; ValueError when it is not one."""
    if len(head) < 52 or head[:4] != b"\x7fELF":
        raise ValueError("not an ELF file")
    if head[4] not in (1, 2) or head[5] != 1:
        raise ValueError("not a little-endian ELF32/ELF64")
    wide = head[4] == 2
    machine = int.from_bytes(head[18:20], "little")
    offset = 48 if wide else 36
    flags = int.from_bytes(head[offset : offset + 4], "little")
    return {
        "class": 64 if wide else 32,
        "machine": machine,
        "flags": f"0x{flags:x}",
        "rvc": bool(flags & EF_RISCV_RVC),
        "float_abi": FLOAT_ABI[flags & 0x6],
    }


def described(value):
    "What a value read from YAML or JSON is, for a reason."
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (int, float)):
        return "a number"
    names = {dict: "a mapping", list: "a list", str: "a string", type(None): "absent"}
    return names.get(type(value), type(value).__name__)


def load(path, root, gaps, missing):
    """The mapping of the YAML or JSON evidence file `path`. None, with why in
    `gaps`, when there is none: `missing` when the file is absent, else what
    is wrong with it, by its path."""
    path = Path(path)
    try:
        name = path.relative_to(root).as_posix()
    except ValueError:
        name = path.name
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        gaps.append(missing)
        return None
    except (OSError, UnicodeError) as error:
        gaps.append(f"{name} is unreadable: {error}")
        return None
    json_file = path.suffix == ".json"
    try:
        data = json.loads(text) if json_file else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError):
        gaps.append(f"{name} is not valid {'JSON' if json_file else 'YAML'}")
        return None
    if not isinstance(data, dict):
        gaps.append(f"{name}: the top level is {described(data)}, not a mapping")
        return None
    return data


def mapping(data, key, name, gaps):
    "data[key] when it is a mapping; None, with a reason naming it, otherwise."
    value = data.get(key)
    if isinstance(value, dict):
        return value
    gaps.append(f"{name}: {key} is {described(value)}, not a mapping")
    return None


def is_sha256(value):
    "Whether `value` is a lowercase hexadecimal SHA-256."
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def check_toolchain(toolchains, registry, compiler, failures, gaps):
    "The gcc-15 entry of environment.yml: built from the pinned sources."
    entry = None if toolchains is None else toolchains.get(gcc15.TOOLCHAIN)
    if entry is None:
        gaps.append(f"no {gcc15.TOOLCHAIN} toolchain recorded in environment.yml")
        return
    if not isinstance(entry, dict):
        gaps.append(
            f"{ENVIRONMENT.as_posix()}: toolchains.{gcc15.TOOLCHAIN} is"
            f" {described(entry)}, not a mapping"
        )
        return
    pinned = {
        name: {"version": source["version"], "sha256": source["sha256"]}
        for name, source in gcc15.GCC15["sources"].items()
    }
    if (entry.get("build"), entry.get("sources")) != ("source", pinned):
        failures.append("the toolchain is not built from the pinned GCC15 sources")
    if entry.get("multilibs") != gcc15.multilibs(registry):
        failures.append("the toolchain was built with other multilibs")
    if compiler is not None and entry.get("version") != compiler:
        gaps.append("the compile report names another compiler than the toolchain")


def check_compile(root, target, spec, toolchains, registry, failures, gaps):
    "Cook's sw-compile report of the target's hello-world, and its toolchain."
    report = load(
        paths(root, target)["compile"] / "cook_report.yml",
        root,
        gaps,
        "no hello-world compile report",
    )
    if report is None:
        return {}
    result = {
        "status": report.get("status"),
        "toolchain": None,
        "compiler": None,
        "march": None,
        "mabi": None,
    }
    if report.get("recipe") != "sw-compile":
        gaps.append(f"compile report of recipe {report.get('recipe')!r}")
    if report.get("status") != "pass":
        failures.append(f"hello-world compilation {report.get('status')!r}")
    context = mapping(report, "context", "the hello-world compile report", gaps)
    if context is None:
        # What was compiled is unknown: no ISA or compiler is judged.
        check_toolchain(toolchains, registry, None, failures, gaps)
        return result
    result.update(
        toolchain=context.get("toolchain"),
        compiler=context.get("compiler_version"),
        march=context.get("march"),
        mabi=context.get("mabi"),
    )
    if context.get("target") != target or context.get("test_name") != TEST:
        gaps.append("compile report of another target or test")
    if (result["march"], result["mabi"]) != (spec["march"], spec["mabi"]):
        failures.append(
            f"compiled for {result['march']} / {result['mabi']}, not the target's"
            f" {spec['march']} / {spec['mabi']}"
        )
    compiler = str(result["compiler"] or "")
    if compiler != gcc15.GCC15["banner"]:
        failures.append(f"compiled with {compiler or 'an unknown compiler'!r}")
    check_toolchain(toolchains, registry, compiler, failures, gaps)
    return result


def check_elf(path, spec, failures, gaps):
    "The ELF of the target's hello-world, checked against the target's ISA."
    if not path.is_file():
        gaps.append(f"no hello-world ELF ({path.name})")
        return None
    try:
        header = elf_header(path)
    except (OSError, ValueError) as error:
        failures.append(f"hello-world ELF: {error}")
        return None
    # Recomputed from the ELF the job archives, not taken from the runner.
    header["sha256"] = sha256(path)
    if header["machine"] != EM_RISCV:
        failures.append(f"ELF machine {header['machine']}, not RISC-V")
    if header["class"] != spec["xlen"]:
        failures.append(f"ELF{header['class']} on an RV{spec['xlen']} target")
    if header["rvc"] != has_c(spec["march"]):
        failures.append(
            f"ELF {'with' if header['rvc'] else 'without'} the C flag for"
            f" {spec['march']}: an object or library of another ISA"
        )
    if header["float_abi"] != ABI_FLOAT.get(spec["mabi"]):
        failures.append(
            f"ELF float ABI {header['float_abi']}, not the {spec['mabi']} of the target"
        )
    return header


def native_build_options(target):
    "The options of the TestHarness of a native Hello: RTL, no trace or tandem."
    return {
        "target": target,
        "comp_mode": "rtl",
        "trace_mode": "notrace",
        "tandem_enabled": False,
    }


def check_build(root, target, failures, gaps):
    "The TestHarness model the run used: this target, RTL, no trace or tandem."
    directory = paths(root, target)["elab"]
    missing = "no TestHarness build report or manifest"
    report = load(directory / "cook_report.yml", root, gaps, missing)
    manifest = load(directory / "cook_manifest.yml", root, gaps, missing)
    result = {}
    if report is not None:
        result["status"] = report.get("status")
        if report.get("status") != "pass":
            failures.append(f"TestHarness build {report.get('status')!r}")
    if manifest is None:
        return result
    if manifest.get("recipe") != "verilator-testharness-comp":
        gaps.append(f"TestHarness manifest of recipe {manifest.get('recipe')!r}")
    options = mapping(manifest, "options", "the TestHarness manifest", gaps)
    if options is None:
        return result
    result["options"] = options
    wanted = native_build_options(target)
    wrong = {k: options.get(k) for k, v in wanted.items() if options.get(k) != v}
    if wrong:
        failures.append(f"TestHarness built with {wrong}")
    return result


def check_run(root, target, sim_timeout, failures, gaps):
    "The run of hello-world: this target's ELF, its own step, a cycle count."
    run_dir = paths(root, target)["run"]
    report = load(run_dir / "cook_report.yml", root, gaps, "no hello-world run report")
    expected = f"build/{target}/compile/{TEST}/{TEST}.elf"
    result = {"status": (report or {}).get("status"), "cycles": None}
    if report is not None:
        if report.get("recipe") != "verilator-testharness-run":
            gaps.append(f"run report of recipe {report.get('recipe')!r}")
        if report.get("status") != "pass":
            failures.append(f"hello-world run {report.get('status')!r}")
        context = mapping(report, "context", "the hello-world run report", gaps)
        if context is not None:
            if context.get("target") != target or context.get("test_name") != TEST:
                gaps.append("run report of another target or test")
            if context.get("tandem_enabled") is not False:
                failures.append(
                    f"run with tandem_enabled {context.get('tandem_enabled')!r}"
                )
            if context.get("sim_timeout") != sim_timeout:
                gaps.append(f"run with sim_timeout {context.get('sim_timeout')!r}")
        steps = [
            row
            for table in rs.metric_tables(report, "Summary")
            for row in (table if isinstance(table, list) else [])
            if isinstance(row, dict) and row.get("step") == f"Run {TEST}"
        ]
        if len(steps) != 1 or steps[0].get("status") != "pass":
            failures.append(f"no passing 'Run {TEST}' step")
    try:
        # The UART output of the program is in the log too: any byte goes.
        log = (run_dir / "testharness.log").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        log = ""
    if not log.strip():
        gaps.append("no simulation log")
        return result
    marker = rs.LOG_FAILURE_MARKER.search(log)
    if marker:
        failures.append(f"simulation log failure marker: {marker.group()}")
    ends = [m for m in map(SUCCESS.match, log.splitlines()) if m]
    if len(ends) != 1:
        gaps.append(f"{len(ends)} tohost success lines with a cycle count")
        return result
    if not ends[0].group("elf").endswith("/" + expected):
        failures.append(f"the run loaded {ends[0].group('elf')}, not {expected}")
    result["cycles"] = int(ends[0].group("cycles"))
    if result["cycles"] <= 0:
        failures.append("the run ended after no cycle")
    return result


def required_patches(tree=None):
    """The Git submodules with a patch series in the dependencies.yml of
    `tree`, this commit by default, as Cook reads them
    (git_dependencies.submodule_patch_series): each must be in place before
    any recipe."""
    path = Path(TREE if tree is None else tree) / "flows" / "repo_config"
    path /= "dependencies.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    declared = data.get("submodule_patches") if isinstance(data, dict) else None
    if not isinstance(declared, dict):
        raise ValueError(f"{path.name} declares no submodule_patches mapping")
    return sorted(
        sub_path
        for sub_path, config in declared.items()
        if isinstance(config, dict) and config.get("patches")
    )


def dependencies_block(root, gaps):
    """What prepare_dependencies.py recorded, checked against what the commit
    under test declares: "ready" proves nothing that the record contradicts."""
    try:
        required = required_patches()
    except (OSError, ValueError, yaml.YAMLError) as error:
        required = None
        gaps.append(f"cannot read the declared submodule patches: {error}")
    record = load(
        Path(root) / DEPENDENCIES, root, gaps, "no record of the dependency preparation"
    )
    if record is None:
        return None
    name = DEPENDENCIES.as_posix()
    block = {
        key: record.get(key)
        for key in ("status", "requested", "repos", "submodule_patches", "problems")
    }
    block["required_patches"] = required
    schema = (record.get("schema"), record.get("schema_version"))
    if schema != DEPENDENCY_SCHEMA:
        gaps.append(f"{name} of schema {schema[0]!r} version {schema[1]!r}")
    problems = record.get("problems")
    if record.get("status") != "ready":
        gaps.append(f"dependencies not prepared: {problems}")
    if not isinstance(problems, list):
        gaps.append(f"{name}: problems is {described(problems)}, not a list")
    elif problems and record.get("status") == "ready":
        gaps.append(f"dependencies recorded ready with problems: {problems}")
    patches = mapping(record, "submodule_patches", name, gaps)
    if required == []:
        gaps.append("the commit declares no submodule patch series to check")
    for sub_path in required if patches is not None and required else []:
        state = patches.get(sub_path)
        if state is True:
            continue
        if state is False:
            gaps.append(f"the patch series of {sub_path} is not in place")
        elif sub_path not in patches:
            gaps.append(f"no patch state recorded for {sub_path}")
        else:
            gaps.append(
                f"{name}: submodule_patches.{sub_path} is {described(state)},"
                " not true or false"
            )
    requested, repos = record.get("requested"), record.get("repos")
    if not isinstance(requested, list):
        gaps.append(f"{name}: requested is {described(requested)}, not a list")
    else:
        repos = repos if isinstance(repos, dict) else {}
        for repo in requested:
            entry = repos.get(repo) if isinstance(repo, str) else None
            if not isinstance(entry, dict) or entry.get("status") != "ready":
                gaps.append(f"requested dependency {repo!r} not recorded ready")
    return block


def check_runner(root, target, registry, source, failures, gaps):
    """The runner's own report: only the native Hello, of this target, on the
    commit checked out."""
    report = load(
        paths(root, target)["runner"] / "cook_report.yml",
        root,
        gaps,
        "no runner report",
    )
    result = {
        "status": "missing",
        "seconds": None,
        "target": None,
        "source_revision": None,
    }
    if report is None:
        return result
    status = report.get("status")
    result.update(
        status=status if isinstance(status, str) else "missing",
        seconds=rs.seconds(report),
    )
    if report.get("recipe") != RUNNER:
        gaps.append(f"runner report of recipe {report.get('recipe')!r}")
    if rs.metric(report, "Selected tests") != {KIND: [TEST]}:
        gaps.append("the runner selected other tests than the native Hello")
    if status != "pass":
        gaps.append(f"runner status {status!r}")
    context = mapping(report, "context", "the runner report", gaps)
    if context is None:
        return result
    result.update(
        target=context.get("target"), source_revision=context.get("source_revision")
    )
    if context.get("target") != target:
        gaps.append(f"runner report of target {context.get('target')!r}, not {target}")
    spec = registry["targets"].get(target) or {}
    wanted = {
        "mode": registry["hello"]["mode"],
        "test": TEST,
        "batch": spec.get("batch"),
        "toolchain": registry["hello"]["toolchain"],
    }
    for key, value in wanted.items():
        if context.get(key) != value:
            gaps.append(f"runner context {key} {context.get(key)!r}, not {value!r}")
    revision = context.get("source_revision")
    if not rs.is_commit(revision):
        gaps.append(f"the runner recorded no commit (source_revision {revision!r})")
    elif source["dut_sha"] and revision != source["dut_sha"]:
        failures.append(
            f"the runner ran on {revision}, not the checked-out {source['dut_sha']}"
        )
    elif source["expected_sha"] and revision != source["expected_sha"]:
        failures.append(
            f"the runner ran on {revision}, not the planned {source['expected_sha']}"
        )
    return result


def check_identity(root, target, hello, gaps):
    """What the runner recorded of its run: the target, the ELF's digest and
    the model's. The ELF is archived and its digest recomputed (check_elf);
    the model is not archived, so its digest is only the runner's record."""
    identity = load(
        paths(root, target)["results"] / "identity.yml",
        root,
        gaps,
        "no identity.yml recorded by the runner",
    )
    block = {"target": None, "elf_sha256": None, "testharness_sha256": None}
    if identity is None:
        return block
    block.update({key: identity.get(key) for key in block})
    if identity.get("target") != target:
        gaps.append(f"identity.yml of target {identity.get('target')!r}, not {target}")
    elf = hello["elf"] or {}
    if elf and identity.get("elf_sha256") != elf["sha256"]:
        gaps.append("the uploaded ELF is not the one the runner recorded")
    model = identity.get("testharness_sha256")
    if model is None:
        if hello["build"]:
            gaps.append("no TestHarness model digest recorded")
    elif not is_sha256(model):
        gaps.append(f"identity.yml testharness_sha256 {model!r} is not a SHA-256")
    return block


def summarize(root, target, *, expect_sha, run_outcome, toolchain_result, registry):
    """Summary of the native Hello evidence of `target` under `root`."""
    root = Path(root)
    failures, gaps = [], []
    spec = registry["targets"].get(target)
    if spec is None or spec["hello"] != "enabled":
        failures.append(f"{target} is not an enabled AXI24 native Hello target")
        spec = spec or {"batch": None, "xlen": None, "march": None, "mabi": None}
    source = rs.source_block(root, expect_sha)
    if not rs.is_commit(expect_sha):
        gaps.append(f"no full commit SHA to expect ({expect_sha!r})")
        source["expected_sha"] = None
    if not rs.is_commit(source["dut_sha"]):
        gaps.append("no checked-out commit recorded (ci-results/source-revision.txt)")
        source["dut_sha"] = None
    elif source["expected_sha"] and source["dut_sha"] != source["expected_sha"]:
        failures.append(
            f"tested {source['dut_sha']}, not the expected {source['expected_sha']}"
        )
    problem = rs.identity_problem(source)
    if problem:
        gaps.append(problem)
    if toolchain_result != "success":
        gaps.append(f"GCC 15.2.0 toolchain job {toolchain_result or 'not run'}")
    dependencies = dependencies_block(root, gaps)
    if run_outcome != "success":
        gaps.append(f"native Hello step {run_outcome or 'not run'}")
    where = paths(root, target)
    runner = check_runner(root, target, registry, source, failures, gaps)
    environment = load(
        root / ENVIRONMENT, root, gaps, f"no Cook environment {ENVIRONMENT.as_posix()}"
    )
    toolchains = (
        None
        if environment is None
        else mapping(environment, "toolchains", ENVIRONMENT.as_posix(), gaps)
    )
    hello = {"compile": {}, "elf": None, "build": {}, "run": {}}
    if spec.get("march"):
        hello["compile"] = check_compile(
            root, target, spec, toolchains, registry, failures, gaps
        )
        hello["elf"] = check_elf(where["results"] / f"{TEST}.elf", spec, failures, gaps)
        hello["build"] = check_build(root, target, failures, gaps)
        hello["run"] = check_run(
            root, target, registry["hello"]["sim_timeout"], failures, gaps
        )
    hello["identity"] = check_identity(root, target, hello, gaps)
    model = hello["identity"]["testharness_sha256"]
    # As the runner recorded it: the model is not archived.
    hello["testharness_sha256"] = model if is_sha256(model) else None
    if not rs.non_empty(root / rs.PIPELINE_HTML):
        gaps.append(f"no unified Cook report {rs.PIPELINE_HTML.as_posix()}")
    jobs, cook_failures, cook_problems = rs.check_pipeline(root, source["dut_sha"])
    failures += cook_failures
    gaps += cook_problems
    tools = rs.tools_block(root, gaps)
    entry = None if toolchains is None else toolchains.get(gcc15.TOOLCHAIN)
    tools["hello_gcc"] = entry.get("version") if isinstance(entry, dict) else None
    ran = (where["run"] / "cook_report.yml").is_file() or rs.non_empty(
        where["run"] / "testharness.log"
    )
    failures, gaps = list(dict.fromkeys(failures)), list(dict.fromkeys(gaps))
    if failures:
        verdict = "fail"
    elif not ran:
        verdict = "missing"
    elif gaps:
        verdict = "incomplete"
    else:
        verdict = "pass"
    return {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "target": target,
        "batch": spec.get("batch"),
        "mode": registry["hello"]["mode"],
        "test": TEST,
        "source": source,
        "tools": tools,
        "toolchain_job": toolchain_result or "not run",
        "dependencies": dependencies,
        "run_step": run_outcome or "not run",
        "runner": runner,
        "cook_jobs": jobs,
        "hello": hello,
        "verdict": verdict,
        "failures": failures,
        "reasons": failures + gaps,
    }


def well_formed(summary):
    """`summary` when it is a native Hello summary of a known schema whose
    fields have their types; ValueError otherwise. Its verdict is not
    checked against its evidence: see pass_problems()."""
    if not isinstance(summary, dict) or (
        summary.get("schema"),
        summary.get("schema_version"),
    ) != (SCHEMA, SCHEMA_VERSION):
        raise ValueError("not a native Hello summary of a known schema")
    if summary.get("verdict") not in VERDICTS:
        raise ValueError("unknown verdict")
    if not isinstance(summary.get("target"), str) or not axi24.TARGET_NAME.fullmatch(
        summary["target"]
    ):
        raise ValueError("bad target")
    reasons, failures = summary.get("reasons"), summary.get("failures")
    if not all(
        isinstance(items, list) and all(isinstance(item, str) for item in items)
        for items in (reasons, failures)
    ):
        raise ValueError("bad reasons")
    for field in ("mode", "run_step", "toolchain_job"):
        if not isinstance(summary.get(field), str):
            raise ValueError(f"{field} is {described(summary.get(field))}")
    for field in ("source", "hello"):
        if not isinstance(summary.get(field), dict):
            raise ValueError(f"{field} is {described(summary.get(field))}")
    for field in ("runner", "dependencies", "cook_jobs", "tools"):
        if not isinstance(summary.get(field), (dict, type(None))):
            raise ValueError(f"{field} is {described(summary.get(field))}")
    hello = summary["hello"]
    for step in ("compile", "build", "run"):
        if not isinstance(hello.get(step), dict):
            raise ValueError(f"hello.{step} is {described(hello.get(step))}")
    for step in ("elf", "identity"):
        if not isinstance(hello.get(step), (dict, type(None))):
            raise ValueError(f"hello.{step} is {described(hello.get(step))}")
    source = summary["source"]
    for field in ("dut_sha", "expected_sha"):
        if source.get(field) is not None and not rs.is_commit(source[field]):
            raise ValueError(f"bad {field}")
    if summary["verdict"] == "fail" and not failures:
        raise ValueError("a fail verdict names its failures")
    if summary["verdict"] != "fail" and failures:
        raise ValueError(f"a {summary['verdict']} verdict with failures")
    return summary


def same(value, wanted):
    "Equal and of one type: a JSON 0 is not false."
    return type(value) is type(wanted) and value == wanted


def configuration_problems(hello, target, registry):
    """Why the build options, compilation and ELF that the `hello` block of a
    summary records are not those the registry gives `target`, the planned
    target. Each recorded field is compared with the registry, never with
    another field of the summary."""
    spec = registry["targets"].get(target)
    if not isinstance(spec, dict) or spec.get("hello") != "enabled":
        return [f"{target!r} is no enabled native Hello target of the registry"]
    problems = []

    def compare(field, value, wanted):
        if not same(value, wanted):
            problems.append(
                f"{field} is {value!r}, where the registry's {target} needs {wanted!r}"
            )

    options = hello["build"].get("options")
    options = options if isinstance(options, dict) else {}
    for key, wanted in native_build_options(target).items():
        compare(f"hello.build.options.{key}", options.get(key), wanted)
    for key in ("march", "mabi"):
        compare(f"hello.compile.{key}", hello["compile"].get(key), spec[key])
    elf = hello.get("elf") if isinstance(hello.get("elf"), dict) else {}
    for key, wanted in (
        ("machine", EM_RISCV),
        ("class", spec["xlen"]),
        ("rvc", has_c(spec["march"])),
        ("float_abi", ABI_FLOAT.get(spec["mabi"])),
    ):
        compare(f"hello.elf.{key}", elf.get(key), wanted)
    return problems


def pass_problems(summary, target, registry):
    """Why the evidence inside the well-formed `summary` does not support a
    pass of the planned `target`: its verdict is checked again, never taken
    on trust, and what it records of the target against `registry`."""

    def block(value):
        return value if isinstance(value, dict) else {}

    problems = []
    source, hello = summary["source"], summary["hello"]
    if summary["reasons"] or summary["failures"]:
        problems.append(f"{len(summary['reasons'])} reasons are given")
    dut = source.get("dut_sha")
    if dut is None or dut != source.get("expected_sha"):
        problems.append(f"tested {dut!r}, expected {source.get('expected_sha')!r}")
    if rs.identity_problem(source):
        problems.append(rs.identity_problem(source))
    for field in ("run_step", "toolchain_job"):
        if summary[field] != "success":
            problems.append(f"{field} {summary[field]!r}")
    runner = block(summary.get("runner"))
    if runner.get("status") != "pass":
        problems.append(f"runner status {runner.get('status')!r}")
    if runner.get("target") != summary["target"]:
        problems.append(f"runner of target {runner.get('target')!r}")
    if dut is None or runner.get("source_revision") != dut:
        problems.append(f"runner on commit {runner.get('source_revision')!r}")
    dependencies = block(summary.get("dependencies"))
    required = dependencies.get("required_patches")
    patches = block(dependencies.get("submodule_patches"))
    if dependencies.get("status") != "ready" or dependencies.get("problems") != []:
        problems.append(f"dependencies {dependencies.get('status')!r}")
    if (
        not isinstance(required, list)
        or not required
        or not all(
            isinstance(path, str) and patches.get(path) is True for path in required
        )
    ):
        problems.append(f"submodule patches {patches} for {required!r}")
    jobs = block(summary.get("cook_jobs"))
    if (
        not rs.is_summary_count(jobs.get("total"))
        or jobs["total"] == 0
        or jobs.get("passed") != jobs["total"]
    ):
        problems.append(f"Cook jobs {jobs}")
    for step in ("compile", "build", "run"):
        status = hello[step].get("status")
        if status != "pass":
            problems.append(f"hello {step} status {status!r}")
    if hello["compile"].get("compiler") != gcc15.GCC15["banner"]:
        problems.append(f"compiler {hello['compile'].get('compiler')!r}")
    cycles = hello["run"].get("cycles")
    if not rs.is_summary_count(cycles) or cycles == 0:
        problems.append(f"cycles {cycles!r}")
    elf, identity = block(hello.get("elf")), block(hello.get("identity"))
    if not is_sha256(elf.get("sha256")) or elf["sha256"] != identity.get("elf_sha256"):
        problems.append("no ELF digest matching the runner's record")
    if identity.get("target") != summary["target"]:
        problems.append(f"identity.yml of target {identity.get('target')!r}")
    model = identity.get("testharness_sha256")
    if not is_sha256(model) or hello.get("testharness_sha256") != model:
        problems.append(f"TestHarness model digest {model!r}")
    problems += configuration_problems(hello, target, registry)
    return problems


def contradictions(summary, target, registry):
    "pass_problems() of a summary that says pass, as reasons."
    if summary["verdict"] != "pass":
        return []
    return [
        f"the summary says pass, but {why}"
        for why in pass_problems(summary, target, registry)
    ]


def validate(summary, registry=None):
    """Raise ValueError unless `summary` is a well-formed native Hello summary
    whose own evidence supports its verdict, for the target it names and the
    registry, that of this checkout by default."""
    summary = well_formed(summary)
    registry = axi24.load() if registry is None else registry
    problems = contradictions(summary, summary["target"], registry)
    if problems:
        raise ValueError(
            "a pass needs complete evidence of this commit, target and run: "
            + "; ".join(problems)
        )
    return summary


def expectation_problems(summary, target, sha):
    "Why `summary` is not of `target` on the planned commit `sha`."
    problems = []
    if summary["target"] != target:
        problems.append(f"summary of {summary['target']!r}, expected {target!r}")
    source = summary["source"]
    if not rs.is_commit(sha):
        problems.append(f"no full planned DUT SHA ({sha!r})")
    elif source.get("dut_sha") != sha or source.get("expected_sha") != sha:
        problems.append(f"tested {source.get('dut_sha')}, not the planned {sha}")
    return problems


def markdown(summary, artifact_name=None, artifact_url=None, problems=()):
    "Step summary text of one target."
    source = summary.get("source") or {}
    hello = summary.get("hello") or {}
    elf = hello.get("elf") or {}
    runner = summary.get("runner") or {}
    verdict = summary["verdict"] if not problems else "fail"
    lines = [
        f"### {summary['target']} / {summary['mode']} ({summary.get('batch')})",
        "",
        f"Evidence gate: **{verdict.upper()}**",
        "",
        f"Tested commit: `{source.get('dut_sha') or 'not recorded'}`"
        f" (expected `{source.get('expected_sha') or 'none'}`,"
        f" runner `{runner.get('source_revision') or 'not recorded'}`)",
        "",
        "TestHarness model SHA-256, as the runner recorded it (the model is not"
        f" archived): `{hello.get('testharness_sha256') or 'none'}`",
        "",
        f"Run {source.get('run_id')} attempt {source.get('run_attempt')},"
        f" event {source.get('event')}",
        "",
        "| Toolchain job | Dependencies | Hello step | Compiler | ELF | Cycles |",
        "|---|---|---|---|---|---:|",
        f"| {summary['toolchain_job']} |"
        f" {(summary.get('dependencies') or {}).get('status', 'missing')} |"
        f" {summary['run_step']} |"
        f" {(hello.get('compile') or {}).get('compiler') or '—'} |"
        + (
            f" ELF{elf.get('class')} {'C' if elf.get('rvc') else 'no C'}"
            f" {elf.get('float_abi')} |"
            if elf
            else " — |"
        )
        + f" {(hello.get('run') or {}).get('cycles') or '—'} |",
        "",
        "One program execution: the original hello-world, judged by its tohost"
        " result on the RTL TestHarness; no Spike comparison.",
        "",
    ]
    if artifact_url:
        lines.append(f"[Download artifact: {artifact_name}]({artifact_url})")
    else:
        lines.append("Artifact unavailable; see the upload step.")
    lines.append("")
    reasons = [*summary["reasons"], *problems]
    if reasons:
        lines += ["Why not PASS:", "", *[f"- {reason}" for reason in reasons], ""]
    return "\n".join(lines)


def check_plan(plan, registry):
    "Planned targets, and why the plan is not one the registry gives."
    entries = plan.get("include") if isinstance(plan, dict) else None
    if not isinstance(entries, list) or not entries:
        return [], ["empty plan"]
    targets, problems = [], []
    for entry in entries:
        target = entry.get("target") if isinstance(entry, dict) else None
        spec = registry["targets"].get(target) if isinstance(target, str) else None
        if spec is None:
            problems.append(f"plan entry of no AXI24 target: {target!r}")
            continue
        if spec["hello"] != "enabled":
            problems.append(
                f"plan entry of {target}, whose native Hello is not enabled"
            )
        elif entry != axi24.matrix_entry(registry, target):
            problems.append(f"plan entry of {target} is not the registry's")
        if target in targets:
            problems.append(f"{target} planned twice")
        targets.append(target)
    return targets, problems


def received_artifacts(artifacts_dir):
    """The downloaded target artifacts, {target: directory}, and the names of
    the other entries, which are no target's: the run summary of an earlier
    attempt, say."""
    received, others = {}, []
    try:
        entries = sorted(Path(artifacts_dir).iterdir())
    except OSError:
        return received, others
    for entry in entries:
        if entry.name.startswith(axi24.ARTIFACT_PREFIX) and entry.name != RUN_ARTIFACT:
            received[entry.name[len(axi24.ARTIFACT_PREFIX) :]] = entry
        else:
            others.append(entry.name)
    return received, others


def claimed_target(path):
    "The target a summary file names, or None."
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    target = data.get("target") if isinstance(data, dict) else None
    return target if isinstance(target, str) else None


def aggregate(plan, artifacts_dir, expect_sha, attempt, registry, results=None):
    """One verdict for a run: a passing summary of each planned target, of
    the planned commit and of this run attempt and event, and no artifact of
    another target. Each summary is checked again, its verdict included."""
    targets, reasons = check_plan(plan, registry)
    if not rs.is_commit(expect_sha):
        reasons.append(f"the plan froze no commit SHA ({expect_sha!r})")
    run_problem = rs.identity_problem(attempt)
    if run_problem:
        reasons.append(run_problem)
    for job, result in (results or {}).items():
        if result != "success":
            reasons.append(f"{job} job result: {result or 'unknown'}")
    received, ignored = received_artifacts(artifacts_dir)
    unplanned = sorted(set(received) - set(targets))
    for target in unplanned:
        reasons.append(f"artifact {axi24.ARTIFACT_PREFIX}{target} of no planned target")
    claims = {}
    for directory in received.values():
        claimed = claimed_target(directory / SUMMARY_PATH)
        if claimed is not None:
            claims.setdefault(claimed, []).append(directory.name)
    for claimed, names in sorted(claims.items()):
        if len(names) > 1:
            reasons.append(
                f"evidence of {claimed} in {len(names)} artifacts: {', '.join(names)}"
            )
    records = []
    for target in dict.fromkeys(targets):
        artifact = f"{axi24.ARTIFACT_PREFIX}{target}"
        record = {"target": target, "artifact": artifact}
        try:
            summary = well_formed(
                json.loads(
                    (Path(artifacts_dir) / artifact / SUMMARY_PATH).read_text(
                        encoding="utf-8"
                    )
                )
            )
        except (OSError, ValueError) as error:
            record.update(status="missing", detail=f"no valid summary: {error}")
            reasons.append(f"{target}: missing, no valid summary")
            records.append(record)
            continue
        wrong = expectation_problems(summary, target, expect_sha)
        wrong += [] if run_problem else rs.binding_problems(summary, attempt)
        # A program that did not run stays missing, whatever else is wrong.
        if summary["verdict"] == "missing":
            status, why = "missing", summary["reasons"][:3]
        elif wrong or contradictions(summary, target, registry):
            status, why = "fail", wrong + contradictions(summary, target, registry)
        else:
            status, why = summary["verdict"], summary["reasons"][:3]
        record.update(status=status, summary=summary, detail="; ".join(why))
        if status != "pass":
            detail = f" ({record['detail']})" if record["detail"] else ""
            reasons.append(f"{target}: {status}{detail}")
        records.append(record)
    counts = {
        "planned": len(records),
        **{
            key: sum(r["status"] == key for r in records)
            for key in ("pass", "fail", "incomplete", "missing")
        },
    }
    verdict = (
        "pass" if records and not reasons and counts["pass"] == len(records) else "fail"
    )
    # The commit the passing summaries say was checked out: never the plan's.
    tested = {
        r["summary"]["source"]["dut_sha"] for r in records if r["status"] == "pass"
    }
    return {
        "schema": RUN_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run": attempt if isinstance(attempt, dict) else None,
        "launcher": rs.launcher_block(),
        "planned_sha": expect_sha,
        "dut_sha": tested.pop() if verdict == "pass" and len(tested) == 1 else None,
        "counts": counts,
        "targets": records,
        "artifacts": {
            "received": sorted(f"{axi24.ARTIFACT_PREFIX}{t}" for t in received),
            "unplanned": [f"{axi24.ARTIFACT_PREFIX}{t}" for t in unplanned],
            "not_targets": ignored,
        },
        "verdict": verdict,
        "reasons": reasons,
    }


def run_markdown(result):
    "Step summary text of a run."
    counts = result["counts"]
    lines = [
        f"## AXI24 native Hello run: **{result['verdict'].upper()}**",
        "",
        f"Planned DUT SHA: `{result['planned_sha'] or 'unavailable'}`;"
        f" tested DUT SHA: `{result['dut_sha'] or 'not proven'}`",
        "",
        f"{counts['pass']}/{counts['planned']} passed; {counts['fail']} failed,"
        f" {counts['incomplete']} incomplete, {counts['missing']} missing;"
        f" {len(result['artifacts']['unplanned'])} artifacts of no planned target.",
        "",
        "| Target | Status | Cycles |",
        "|---|---|---:|",
    ]
    for record in result["targets"]:
        cycles = (
            ((record.get("summary") or {}).get("hello") or {}).get("run") or {}
        ).get("cycles")
        lines.append(f"| {record['target']} | {record['status']} | {cycles or '—'} |")
    if result["reasons"]:
        lines += ["", *[f"- {reason}" for reason in result["reasons"]]]
    return "\n".join(lines) + "\n"


def main(argv=None):  # pylint: disable=too-many-return-statements
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    execute = commands.add_parser("run", help="run the native Hello of a target")
    execute.add_argument("--target", required=True)
    one = commands.add_parser("summarize", help="summarize a target's evidence")
    one.add_argument("--target", required=True)
    one.add_argument("--expect-sha", required=True)
    one.add_argument("--run-outcome", default="")
    one.add_argument("--toolchain-result", default="")
    one.add_argument("--output", type=Path, default=SUMMARY_PATH)
    gate = commands.add_parser("gate", help="check a target's summary")
    gate.add_argument("--target", required=True)
    gate.add_argument("--expect-sha", required=True)
    gate.add_argument("--summary", type=Path, default=SUMMARY_PATH)
    gate.add_argument("--artifact-name")
    gate.add_argument("--artifact-url")
    every = commands.add_parser("aggregate", help="check every planned target")
    every.add_argument("--plan", required=True)
    every.add_argument("--artifacts", type=Path, required=True)
    every.add_argument("--expect-sha", required=True)
    every.add_argument("--toolchain-result", default="")
    every.add_argument("--hello-result", default="")
    every.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    registry = axi24.load()

    if args.command == "run":
        return run(Path.cwd(), args.target, registry, os.environ.get("NUM_JOBS", "2"))

    if args.command == "summarize":
        summary = summarize(
            Path.cwd(),
            args.target,
            expect_sha=args.expect_sha,
            run_outcome=args.run_outcome,
            toolchain_result=args.toolchain_result,
            registry=registry,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"{args.target}: {summary['verdict']}")
        return 0

    if args.command == "gate":
        try:
            summary = well_formed(json.loads(args.summary.read_text(encoding="utf-8")))
        except (OSError, ValueError) as error:
            rs.append_step_summary(
                f"Evidence gate: **FAIL**, no valid summary: {error}"
            )
            print(f"::error::No valid native Hello summary: {error}")
            return 1
        problems = expectation_problems(summary, args.target, args.expect_sha)
        problems += rs.binding_problems(summary, rs.run_identity())
        problems += contradictions(summary, args.target, registry)
        rs.append_step_summary(
            markdown(summary, args.artifact_name, args.artifact_url, problems)
        )
        if summary["verdict"] != "pass" or problems:
            for reason in [*summary["reasons"], *problems] or ["verdict is not pass"]:
                print(f"::error::{summary['target']}: {reason}")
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
        args.expect_sha,
        rs.run_identity(),
        registry,
        {"toolchain": args.toolchain_result, "native Hello": args.hello_result},
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    rs.append_step_summary(run_markdown(result))
    if result["verdict"] != "pass":
        for reason in result["reasons"]:
            print(f"::error::{reason}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

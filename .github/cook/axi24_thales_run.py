# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Run the frozen reference cases on the target's existing native RTL model."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import yaml

from axi24_thales import ANCHOR, CASES_SHA256, dependencies
from native_hello import ABI_FLOAT, EM_RISCV, elf_header, sha256
from prepare_testlists import names
import regression_summary as rs


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def revision(root):
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def cook(root, output, label, arguments):
    log = output / "commands" / (label + ".log")
    log.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "cook.py", *map(str, arguments)]
    with log.open("w") as stream:
        done = subprocess.run(
            command, cwd=root, stdout=stream, stderr=subprocess.STDOUT, check=False
        )
    return {
        "argv": command,
        "exit_code": done.returncode,
        "log": str(log.relative_to(root)),
    }


def original_entries(root, group):
    source = group[0]["source"]
    doc = yaml.safe_load((root / source).read_text())
    selected = []
    for case in group:
        matches = [e for e in doc["testlist"] if e.get("test") == case["test"]]
        require(
            len(matches) == 1,
            f"{case['id']}: missing or duplicate source entry in {source}",
        )
        entry = matches[0]
        canonical = json.dumps(
            entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        require(
            hashlib.sha256(canonical.encode()).hexdigest()
            == case["source_entry_sha256"],
            f"{case['id']}: source testlist stanza differs from pipeline 66508",
        )
        require(
            entry["asm_tests"].replace("<path_var>", "verif/tests") == case["program"],
            f"{case['id']}: the program changed path",
        )
        current = dict(entry)
        current.setdefault("march", case["march"])
        current.setdefault("mabi", case["mabi"])
        selected.append(current)
    result = {"testlist": selected}
    require(
        names(result) == [f"{c['test']}_{c['iteration']}" for c in group],
        "upstream iterations differ from the frozen selection",
    )
    return result


def checked_model(root, target, tandem):
    suffix = "_tandem" if tandem else ""
    directory = (
        root / "build" / target / "elab" / ("sim_rtl_verilator_testharness" + suffix)
    )
    report = rs.read_yaml(directory / "cook_report.yml") or {}
    manifest = rs.read_yaml(directory / "cook_manifest.yml") or {}
    options = dict(
        target=target, comp_mode="rtl", trace_mode="notrace", tandem_enabled=tandem
    )
    require(
        manifest.get("options") == options
        and report.get("status") == "pass"
        and report.get("recipe") == "verilator-testharness-comp"
        and all(report["context"].get(k) == v for k, v in options.items()),
        f"{directory.name}: model build identity mismatch",
    )
    binary = directory / "Variane_testharness"
    return {
        "path": str(binary.relative_to(root)),
        "sha256": sha256(binary),
        "verilator": report["context"]["verilator"],
        "options": options,
    }


def initial(case):
    return {
        "id": case["id"],
        "reference": case,
        "executed": False,
        "status": "not_run",
        "errors": [],
    }


def batch_rows(report, table, tests):
    tables = list(rs.metric_tables(report, table))
    require(
        len(tables) == 1 and isinstance(tables[0], list),
        f"missing or duplicate {table}",
    )
    rows = tables[0]
    require(
        sorted(r.get("test", "") for r in rows) == sorted(tests),
        f"{table}: wrong, repeated or missing ID",
    )
    return {r["test"]: r.get("status") for r in rows}


def collect(root, output, case, model, commands, batch, pk=None):
    item = initial(case)
    t = case["target"]
    test = case["test"] if pk is not None else f"{case['test']}_{case['iteration']}"
    tandem = case["mode"] == "live Spike"
    base = root / "build" / t
    comp = base / "compile" / test
    sim = (
        base
        / "simulation"
        / ("sim_rtl_verilator_testharness" + ("_tandem" if tandem else ""))
        / test
    )
    log = rs.read_text(sim / "testharness.log") or ""
    raw = rs.read_yaml(sim / "cook_report.yml") or {}
    item["commands"] = commands
    item["files"] = {
        k: str(p.relative_to(root))
        for k, p in {
            "compile": comp / "cook_report.yml",
            "run": sim / "cook_report.yml",
            "log": sim / "testharness.log",
            "model_manifest": (root / model["path"]).parent / "cook_manifest.yml",
        }.items()
    }
    item["executed"] = bool(
        log
        and raw.get("context", {}).get("target") == t
        and raw.get("context", {}).get("test_name") == test
        and "TestHarness initialized" in log
    )
    item["status"] = "unproven" if item["executed"] else "not_run"
    fatal = re.search(r"(?m)^%Error|terminate called|Assertion failed", log)
    terminal = [
        line
        for line in log.splitlines()
        if "*** SUCCESS ***" in line
        or rs.LOG_FAILURE_MARKER.search(line)
        or re.search(r"^%Error|terminate called|Assertion failed", line)
    ]
    item.update(
        terminal_lines=terminal,
        raw_cook_status=raw.get("status"),
        fail_kind=raw.get("fail_kind"),
        model_sha256=model["sha256"],
    )
    if item["executed"] and (
        fatal or rs.LOG_FAILURE_MARKER.search(log) or raw.get("status") == "fail"
    ):
        item["status"] = "failed"
    try:
        program = root / case["program"]
        input_file = output / "inputs" / (test + program.suffix)
        input_file.parent.mkdir(exist_ok=True)
        shutil.copyfile(program, input_file)
        item["program_sha256"] = sha256(input_file)
        require(
            item["program_sha256"] == sha256(program), "program changed during archival"
        )
        anchor_digest = case["source_program_sha256"]
        item["source_program_match"] = item["program_sha256"] == anchor_digest
        compiled = rs.read_yaml(comp / "cook_report.yml") or {}
        context = compiled.get("context") or {}
        elf = comp / (test + ".elf")
        elfdest = output / "elf" / elf.name
        elfdest.parent.mkdir(exist_ok=True)
        shutil.copyfile(elf, elfdest)
        item.update(
            elf_sha256=sha256(elfdest),
            elf=str(elfdest.relative_to(root)),
            header=elf_header(elfdest),
            march=context.get("march"),
            mabi=context.get("mabi"),
            compiler=context.get("compiler_version"),
            source_files=context.get("src_files"),
        )
        require(sha256(elf) == item["elf_sha256"], "ELF changed while archived")
        require(
            compiled.get("status") == "pass"
            and compiled.get("recipe") == "sw-compile"
            and context.get("target") == t
            and context.get("test_name") == test
            and context.get("toolchain") == "default_toolchain",
            "compile report or target mismatch",
        )
        require(
            item["compiler"] == "riscv-none-elf-gcc (GCC) 15.2.0"
            and (item["march"], item["mabi"]) == (case["march"], case["mabi"]),
            "compiler, ISA or ABI mismatch",
        )
        require(
            any(
                (root / p).resolve() == program.resolve()
                for p in (context.get("src_files") or [])
            ),
            "compiler did not name the reviewed program",
        )
        require(
            item["header"]["machine"] == EM_RISCV
            and item["header"]["class"] == int(case["march"][2:4])
            and item["header"]["float_abi"] == ABI_FLOAT[case["mabi"]],
            "ELF architecture mismatch",
        )
        if pk is not None:
            item["pk"] = pk
        require(item["executed"], "simulation execution not established")
        args = raw["context"]
        require(
            raw["recipe"] == "verilator-testharness-run"
            and args["comp_mode"] == "rtl"
            and args["trace_mode"] == "notrace"
            and args["tandem_enabled"] is tandem,
            "run context differs from plan",
        )
        details = "\n".join(str(line) for line in (rs.metric(raw, "Details") or []))
        require(
            model["path"] in details and str(elf) in details,
            "simulator command missing target model or application",
        )
        expected_loaded = str(elf) if pk is None else pk["loaded"]
        ends = re.findall(
            r"(/\S*) \*\*\* SUCCESS \*\*\* \(tohost = 0\) after (\d+) cycles", log
        )
        require(
            len(ends) == 1
            and len(terminal) == 1
            and ends[0][0] == expected_loaded
            and int(ends[0][1]) > 0
            and not fatal
            and not rs.LOG_FAILURE_MARKER.search(log),
            "missing, conflicting or foreign tohost exit",
        )
        item.update(cycles=int(ends[0][1]), tohost=0)
        require(
            raw.get("status") == "pass" and not raw.get("fail_kind"),
            "individual Cook exit disagrees",
        )
        if pk is None:
            require(
                batch["compile"][test] == batch["run"][test] == "pass",
                "raw testlist verdict disagrees",
            )
            native = rs.check_case(root, t, case["suite"], test, tandem, batch["run"])
            item["native"] = native.get("native")
            if tandem:
                item["files"]["tandem"] = str(
                    (sim / "testharness.log.yaml").relative_to(root)
                )
            require(
                native["verdict"] == "pass",
                "; ".join(native["reasons"]) or "case verdict",
            )
        else:
            require(
                f"{pk['loaded']} {elf} " in details
                and f"+elf_file={pk['loaded']}" in details
                and all(c["exit_code"] == 0 for c in commands.values()),
                "proxy kernel command, application or exit mismatch",
            )
        item["status"] = "pass"
        item["comparison"] = (
            "same native recipe"
            if case["source_recipe"] == "verilator-testharness-run"
            and item["source_program_match"] is True
            else "approximate port"
        )
    except (OSError, KeyError, TypeError, ValueError) as error:
        item["errors"].append(str(error))
    return item


def execute_group(root, output, group, models):
    target, suite = group[0]["target"], group[0]["suite"]
    mode = group[0]["mode"]
    group_name = suite + (
        "-reference" if group[0]["pilot_group"] == "accepted" else "-diagnostic"
    )
    results = []
    commands = {}
    try:
        tandem = mode == "live Spike"
        model = models["tandem" if tandem else "notrace"]
        if mode == "native":
            common = ["-t", target, "-c", "default_toolchain"]
            commands["pk-build"] = cook(
                root,
                output,
                "pk-build",
                ["pk-build", *common, "--jobs", "2", "--quiet"],
            )
            require(commands["pk-build"]["exit_code"] == 0, "proxy kernel build failed")
            commands["pk-compile"] = cook(
                root, output, "pk-compile", ["pk-hello-world", *common, "--quiet"]
            )
            require(
                commands["pk-compile"]["exit_code"] == 0,
                "proxy kernel application did not compile",
            )
            pk_dir = root / "build" / target / "pk"
            pk_manifest = rs.read_yaml(pk_dir / "cook_manifest.yml")["options"]
            pk_recipe = rs.read_yaml(pk_dir / "cook_report.yml")
            require(
                pk_recipe["recipe"] == "pk-build"
                and pk_recipe["status"] == "pass"
                and pk_manifest["target"] == target
                and pk_manifest["march"] == group[0]["march"]
                and pk_manifest["mabi"] == group[0]["mabi"],
                "proxy kernel identity mismatch",
            )
            pk = {
                "riscv_pk": revision(root / "tools/riscv-pk"),
                "loaded": pk_manifest["pk"],
                "dtm_path": pk_manifest["dtm_lib"],
                "march": pk_manifest["march"],
                "mabi": pk_manifest["mabi"],
            }
            for name, key in (("pk", "pk"), ("dtm", "dtm_lib")):
                source = Path(pk_manifest[key])
                require(
                    source.is_relative_to(pk_dir), "proxy kernel build path mismatch"
                )
                dest = output / "pk" / source.name
                dest.parent.mkdir(exist_ok=True)
                shutil.copyfile(source, dest)
                pk[name + "_sha256"] = sha256(dest)
            commands["pk-run"] = cook(
                root,
                output,
                "pk-run",
                [
                    "verilator-testharness-run",
                    "-t",
                    target,
                    "-n",
                    "pk-hello-world",
                    "--trace-mode",
                    "notrace",
                    "--sim-timeout",
                    "1200",
                    "--quiet",
                ],
            )
            return [collect(root, output, group[0], model, commands, {}, pk=pk)]
        data = original_entries(root, group)
        directory = output / "testlists"
        directory.mkdir(exist_ok=True)
        testlist = directory / (group_name + ".yaml")
        testlist.write_text(yaml.safe_dump(data, sort_keys=False))
        cmd = [
            "sw-compile-testlist",
            "-t",
            target,
            "-c",
            "default_toolchain",
            "-l",
            str(testlist),
            "--quiet",
        ]
        commands["compile"] = cook(root, output, "compile-" + group_name, cmd)
        require(commands["compile"]["exit_code"] == 0, "testlist compilation failed")
        args = [
            "testharness-run-testlist",
            "--simulator",
            "verilator",
            "-t",
            target,
            "-l",
            str(testlist),
            "--trace-mode",
            "notrace",
            "--quiet",
        ]
        if tandem:
            args.append("--tandem-enabled")
        commands["batch"] = cook(root, output, "simulate-" + group_name, args)
        builds = root / "build" / target
        raw_compile = rs.read_yaml(
            builds / "compile" / testlist.stem / "cook_report.yml"
        )
        batch_dir = (
            builds
            / "simulation"
            / ("testharness_verilator_" + testlist.stem + ("_tandem" if tandem else ""))
        )
        raw_run = rs.read_yaml(batch_dir / "cook_report.yml")
        for raw, recipe in (
            (raw_compile, "sw-compile-testlist"),
            (raw_run, "testharness-run-testlist"),
        ):
            require(
                raw["context"]["target"] == target
                and raw["context"]["testlist"] == str(testlist)
                and raw["recipe"] == recipe,
                "batch report identity mismatch",
            )
        batch = {
            "compile": batch_rows(raw_compile, "Compilation results", names(data)),
            "run": batch_rows(raw_run, "Test results", names(data)),
        }
        for key, raw, cmdkey in (
            ("compile", raw_compile, "compile"),
            ("run", raw_run, "batch"),
        ):
            statuses = set(batch[key].values())
            require(
                statuses <= {"pass", "fail"}
                and (statuses == {"pass"}) == (raw["status"] == "pass")
                and (statuses == {"pass"}) == (commands[cmdkey]["exit_code"] == 0),
                f"{group_name}: {key} process, rows and batch report disagree",
            )
        for case in group:
            item = collect(root, output, case, model, commands, batch)
            item["files"]["batch_compile"] = str(
                (builds / "compile" / testlist.stem / "cook_report.yml").relative_to(
                    root
                )
            )
            item["files"]["batch_run"] = str(
                (batch_dir / "cook_report.yml").relative_to(root)
            )
            item["testlist"] = str(testlist.relative_to(root))
            results.append(item)
        return results
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ) as error:
        for case in group[len(results) :]:
            item = initial(case)
            item.update(errors=[str(error)], commands=commands)
            results.append(item)
        return results


def execute(root, target, cases, expected):
    output = root / "ci-results" / ("thales-" + target)
    output.mkdir(parents=True, exist_ok=True)
    pack = dict(
        anchor=ANCHOR,
        case_list_sha256=CASES_SHA256,
        target=target,
        source=rs.source_block(root, expected),
        plan=[c["id"] for c in cases],
        cases=[initial(c) for c in cases],
        errors=[],
    )
    dest = output / "result.json"
    write_json(dest, pack)
    try:
        require(
            revision(root) == pack["source"]["dut_sha"] == expected,
            "checkout differs from frozen plan",
        )
        hello = json.loads((root / "ci-results/hello-summary.json").read_text())
        require(
            hello["target"] == target
            and hello["verdict"] == "pass"
            and hello["source"]["dut_sha"] == expected,
            "native Hello evidence unavailable for this model",
        )
        deps = json.loads((root / "ci-results/port-dependencies.json").read_text())
        want = dependencies(cases)
        require(
            deps["status"] == "ready"
            and not deps["problems"]
            and sorted(deps["requested"]) == sorted(want)
            and set(deps["repos"]) == set(want)
            and all(deps["submodule_patches"].values()),
            "port dependency evidence incomplete",
        )
        pins = yaml.safe_load((root / "flows/repo_config/dependencies.yml").read_text())
        pack["dependency_commits"] = {}
        for name in want:
            head = revision(root / pins[name]["destination"])
            require(
                head == deps["repos"][name]["commit"] == pins[name]["commit"]
                and deps["repos"][name]["status"] == "ready",
                f"{name}: wrong checkout",
            )
            pack["dependency_commits"][name] = head
        models = {"notrace": checked_model(root, target, False)}
        require(
            models["notrace"]["sha256"] == hello["hello"]["testharness_sha256"],
            "native Hello model changed",
        )
        if any(c["mode"] == "live Spike" for c in cases):
            command = cook(
                root,
                output,
                "build-tandem",
                [
                    "verilator-testharness-comp",
                    "-t",
                    target,
                    "--trace-mode",
                    "notrace",
                    "--tandem-enabled",
                    "--jobs",
                    "2",
                    "--quiet",
                ],
            )
            pack["tandem_build"] = command
            require(command["exit_code"] == 0, "live Spike model did not build")
            models["tandem"] = checked_model(root, target, True)
        pack["models"] = models
        groups = defaultdict(list)
        for case in cases:
            groups[case["suite"], case["pilot_group"] == "accepted"].append(case)
        # Each upstream suite owns its testlist, compiled names and run directories.
        # The suites share only their read-only TestHarness models.
        ids = {(c["test"], c["iteration"]) for c in cases}
        require(len(ids) == len(cases), "two cases would share an output directory")
        with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 1)) as workers:
            futures = [
                workers.submit(execute_group, root, output, group, models)
                for group in groups.values()
            ]
            by_id = {r["id"]: r for f in futures for r in f.result()}
        pack["cases"] = [by_id[c["id"]] for c in cases]
        for model in models.values():
            require(
                sha256(root / model["path"]) == model["sha256"],
                "model changed during the port",
            )
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ) as error:
        pack["errors"].append(str(error))
    write_json(dest, pack)
    count = sum(r["status"] == "pass" for r in pack["cases"])
    print(
        f"{target}: {count}/{len(cases)} pass; infrastructure: {pack['errors']}",
        flush=True,
    )
    return int(bool(pack["errors"]) or count != len(cases))

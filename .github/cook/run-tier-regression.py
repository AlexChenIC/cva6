#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Run a selected TestHarness regression through existing Cook recipes.

A regression profile compiles its testlists, builds the TestHarness and runs
each testlist. A native Hello profile runs the jobs `sw-compile:TARGET`,
`verilator-testharness-comp:TARGET` and `verilator-testharness-run:TARGET` of
flows/macros/full_regression.py with their options: the hello-world pattern
with the target's toolchain and ISA, an RTL model without trace, one run.

A Thales port profile compiles the frozen tests of its Thales testlists with
the target's ISA (plus F for the `_v` testlists, checked with riscv-isa-modify
as full_regression.py derives it), runs them on the target's TestHarness
model without trace (the model of the native Hello of the same job when that
built it; a model that failed to build there is reported, never rebuilt),
builds a model with live Spike for the live suites only, and builds pk and
its Hello world on its own (pk-build, pk-hello-world) before running them.
"""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

import typer
import yaml

from native_hello import SIM_TIMEOUT, sha256
from prepare_testlists import (
    NATIVE_HELLO_KIND,
    NATIVE_HELLO_TEST,
    PK_SIM_TIMEOUT,
    PK_SUITE,
    PK_TEST,
    PORT_KINDS,
    REGRESSION_CONFIG,
    kind,
    materialize,
    mode,
    names,
    port_plan,
    suite_tandem,
    tier_of,
)
from run_smoke import checked_report, read_yaml, run_logged

# The command is run from the repository root, like cook.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from flows.utils.recipe_report import (
    RecipeReport,
)  # pylint: disable=wrong-import-position


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument(
        "--expect-target",
        help="fail unless the profile runs on this target (the CI matrix entry)",
    )
    parser.add_argument(
        "--stage",
        default="",
        help="Thales port only: run the suites of this stage (generic, specific)",
    )
    args = parser.parse_args()
    if args.profile not in REGRESSION_CONFIG["profiles"]:
        parser.error(f"Unknown profile: {args.profile}")
    args.stage = args.stage or None
    if args.stage and kind(args.profile) not in PORT_KINDS:
        parser.error(f"{args.profile} has no stages")

    root = Path.cwd()
    output = root / "ci-results" / args.profile
    output.mkdir(parents=True, exist_ok=True)
    report = RecipeReport(
        "tier-regression",
        out_dir=root / "build" / "tier-regression" / args.profile,
        context={
            "profile": args.profile,
            "tier": tier_of(args.profile),
            "mode": mode(args.profile),
            **({"stage": args.stage} if args.stage else {}),
        },
        quiet=True,
    )
    commands = report.metric("Commands")

    def run(label, arguments, directory, recipe=None):
        report.step(label)
        command = [sys.executable, "cook.py", *arguments]
        log = output / f"{label}.log"
        print("Running:", " ".join(command), flush=True)
        # Recipes bound simulations; Actions bounds the whole job.
        code, timed_out = run_logged(
            command, cwd=root, env=os.environ.copy(), log=log, timeout=None
        )
        commands.add_row(
            command=command, exit_code=code, log=log, recipe_report=directory
        )
        if code != 0 or timed_out:
            raise ValueError(f"{label}: exit={code}, timed_out={timed_out}; see {log}")
        checked_report(directory, recipe or arguments[0], label)
        report.success(f"{label} completed")

    if kind(args.profile) == NATIVE_HELLO_KIND:
        return native_hello(args, root, output, report, run)
    if kind(args.profile) in PORT_KINDS:
        return thales_port(args, root, output, report, run)

    try:
        report.step("Prepare testlists")
        report.add_context(
            {
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], text=True
                ).strip()
            }
        )
        config, lists = materialize(args.profile, output / "testlists")
        target = config["target"]
        if args.expect_target and args.expect_target != target:
            raise ValueError(
                f"Profile {args.profile} runs on {target}, "
                f"not on the expected {args.expect_target}"
            )
        tandem_enabled = config["tandem_enabled"]
        suffix = "_tandem" if tandem_enabled else ""
        report.add_context(
            {
                "target": target,
                "environment": config["environment"],
                "tandem_enabled": tandem_enabled,
            }
        )
        report.metric(
            "Selected tests",
            {suite: names(read_yaml(Path(path))) for suite, path in lists.items()},
        )
        common = [
            "-t",
            target,
            "--trace-mode",
            "notrace",
            "--quiet",
        ]
        if tandem_enabled:
            common.append("--tandem-enabled")
        build = root / "build" / target
        for suite, testlist in lists.items():
            run(
                f"compile-{suite}",
                [
                    "sw-compile-testlist",
                    "-t",
                    target,
                    "-c",
                    "github_actions_gcc",
                    "-l",
                    testlist,
                    "--quiet",
                ],
                build / "compile" / Path(testlist).stem,
            )
        run(
            "compile-testharness",
            [
                "verilator-testharness-comp",
                *common,
                "--jobs",
                os.environ.get("NUM_JOBS", "2"),
            ],
            build / "elab" / f"sim_rtl_verilator_testharness{suffix}",
        )
        for suite, testlist in lists.items():
            try:
                run(
                    f"batch-{suite}",
                    [
                        "testharness-run-testlist",
                        "--simulator",
                        "verilator",
                        "-l",
                        testlist,
                        *common,
                    ],
                    build
                    / "simulation"
                    / f"testharness_verilator_{Path(testlist).stem}{suffix}",
                )
            except ValueError as error:
                report.error(str(error))
                print(f"Cook batch failed: {error}", file=sys.stderr)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
        subprocess.SubprocessError,
    ) as error:
        report.error(str(error))
        print(f"Cook tier regression failed: {error}", file=sys.stderr)

    # Include orchestration failures in the same report used by merge-reports.
    try:
        report.end()
    except typer.Exit as error:
        return error.exit_code
    return 0


def native_hello(args, root, output, report, run):
    "Compile, build and run the native Hello of one target; the exit code."
    config = REGRESSION_CONFIG["profiles"][args.profile]
    target = config["target"]
    build = root / "build" / target
    elf = build / "compile" / NATIVE_HELLO_TEST / f"{NATIVE_HELLO_TEST}.elf"
    model = build / "elab" / "sim_rtl_verilator_testharness" / "Variane_testharness"
    try:
        report.step("Prepare")
        report.add_context(
            {
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], text=True
                ).strip(),
                "target": target,
                "environment": config["environment"],
                "tandem_enabled": False,
                "toolchain": config["toolchain"],
            }
        )
        if args.expect_target and args.expect_target != target:
            raise ValueError(
                f"Profile {args.profile} runs on {target}, "
                f"not on the expected {args.expect_target}"
            )
        report.metric("Selected tests", {NATIVE_HELLO_KIND: [NATIVE_HELLO_TEST]})
        report.success(f"{target}: {config['march']} / {config['mabi']}")
        # No --march/--mabi: the pattern takes the target's isa.yml.
        run(
            "compile-hello",
            ["hello-world", "-t", target, "-c", config["toolchain"], "--quiet"],
            build / "compile" / NATIVE_HELLO_TEST,
            recipe="sw-compile",
        )
        run(
            "compile-testharness",
            [
                "verilator-testharness-comp",
                "-t",
                target,
                "--trace-mode",
                "notrace",
                "--quiet",
                "--jobs",
                os.environ.get("NUM_JOBS", "2"),
            ],
            build / "elab" / "sim_rtl_verilator_testharness",
        )
        run(
            "run-hello",
            [
                "verilator-testharness-run",
                "-t",
                target,
                "-n",
                NATIVE_HELLO_TEST,
                "--trace-mode",
                "notrace",
                "--sim-timeout",
                str(SIM_TIMEOUT),
                "--quiet",
            ],
            build / "simulation" / "sim_rtl_verilator_testharness" / NATIVE_HELLO_TEST,
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
        subprocess.SubprocessError,
    ) as error:
        report.error(str(error))
        print(f"Native Hello failed: {error}", file=sys.stderr)
    finally:
        # What the run used, also after a failure: the ELF travels in the
        # artifact, the model only by its digest.
        identity = {"target": target}
        if elf.is_file():
            shutil.copy2(elf, output / elf.name)
            identity["elf_sha256"] = sha256(elf)
        if model.is_file():
            identity["testharness_sha256"] = sha256(model)
        (output / "identity.yml").write_text(
            yaml.safe_dump(identity, sort_keys=False), encoding="utf-8"
        )
    try:
        report.end()
    except typer.Exit as error:
        return error.exit_code
    return 0


def git_head(path):
    "Commit of a git checkout, or None."
    try:
        return subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def thales_port(
    args, root, output, report, run
):  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    "Compile and run the frozen Thales port of one target; the exit code."
    config = REGRESSION_CONFIG["profiles"][args.profile]
    target = config["target"]
    build = root / "build" / target
    jobs = os.environ.get("NUM_JOBS", "2")
    # Tests of a batch run at the same time, one simulation per CPU: each has
    # its own directory and report, and the batch report keeps their order.
    test_jobs = os.environ.get("PORT_TEST_JOBS") or str(os.cpu_count() or 1)
    notrace = build / "elab" / "sim_rtl_verilator_testharness"
    tandem_elab = build / "elab" / "sim_rtl_verilator_testharness_tandem"
    identity = {"target": target, "profile": args.profile, "stage": args.stage or "all"}
    selected = {}
    try:
        report.step("Prepare")
        report.add_context(
            {
                "source_revision": git_head(root),
                "target": target,
                "environment": config["environment"],
                "tandem_enabled": False,
                "toolchain": config["toolchain"],
                "test_jobs": int(test_jobs),
            }
        )
        print(f"Tests of a batch run up to {test_jobs} at a time", flush=True)
        if args.expect_target and args.expect_target != target:
            raise ValueError(
                f"Profile {args.profile} runs on {target}, "
                f"not on the expected {args.expect_target}"
            )
        plan = port_plan(args.profile, args.stage)
        _, lists = materialize(args.profile, output / "testlists", args.stage)
        selected.update(
            {suite: names(read_yaml(Path(path))) for suite, path in lists.items()}
        )
        if PK_SUITE in plan:
            selected[PK_SUITE] = [PK_TEST]
        report.metric("Selected tests", selected)
        report.success(f"{target}: {config['march']} / {config['mabi']}")
        suites = config["suites"]

        # The march plus F of the `_v` testlists, as full_regression.py
        # derives it: the recipe must give the frozen string.
        plus_f = {suites[s]["march"] for s in lists if "march" in suites[s]}
        if plus_f:
            run(
                "isa-plus-f",
                [
                    "riscv-isa-modify",
                    "-t",
                    target,
                    "--isa",
                    config["march"],
                    "--add",
                    "f",
                    "--quiet",
                ],
                build / "riscv_isa_modify",
            )
            derived = (
                read_yaml(build / "riscv_isa_modify" / "modified_isa.yml") or {}
            ).get("modified_isa")
            if plus_f != {derived}:
                raise ValueError(
                    f"riscv-isa-modify gives {derived!r}, frozen {sorted(plus_f)}"
                )

        compiled = []
        for suite, testlist in lists.items():
            try:
                run(
                    f"compile-{suite}",
                    [
                        "sw-compile-testlist",
                        "-t",
                        target,
                        "-c",
                        config["toolchain"],
                        "-l",
                        testlist,
                        "--quiet",
                    ],
                    build / "compile" / Path(testlist).stem,
                )
                compiled.append(suite)
            except ValueError as error:
                # The tests it did compile still run; the report fails.
                report.error(str(error))
                print(f"Compilation failed: {error}", file=sys.stderr)

        common = ["-t", target, "--trace-mode", "notrace", "--quiet"]
        plain = [s for s in lists if not suite_tandem(config, suites[s])]
        live = [s for s in lists if suite_tandem(config, suites[s])]
        if plain or PK_SUITE in plan:
            # Built by the native Hello of this job, if it ran one; a port
            # alone builds it.
            built = (
                read_yaml(notrace / "cook_report.yml")
                if (notrace / "cook_report.yml").is_file()
                else None
            )
            if built is None:
                run(
                    "compile-testharness",
                    ["verilator-testharness-comp", *common, "--jobs", jobs],
                    notrace,
                )
            elif (
                built.get("status") != "pass"
                or not (notrace / "Variane_testharness").is_file()
            ):
                # Shared with the native Hello of this job: its failure is
                # the port's too, reported by both summaries.
                raise ValueError(
                    "the TestHarness model of this job did not build"
                    f" (status {built.get('status')!r}); the port does not rebuild it"
                )
            else:
                report.success("TestHarness model of the native Hello step reused")
        for suite in plain:
            testlist = lists[suite]
            try:
                run(
                    f"batch-{suite}",
                    [
                        "testharness-run-testlist",
                        "--simulator",
                        "verilator",
                        "-l",
                        testlist,
                        *common,
                        "--jobs",
                        test_jobs,
                    ],
                    build
                    / "simulation"
                    / f"testharness_verilator_{Path(testlist).stem}",
                )
            except ValueError as error:
                report.error(str(error))
                print(f"Cook batch failed: {error}", file=sys.stderr)
        if live:
            run(
                "compile-testharness-tandem",
                [
                    "verilator-testharness-comp",
                    *common,
                    "--tandem-enabled",
                    "--jobs",
                    jobs,
                ],
                tandem_elab,
            )
            for suite in live:
                testlist = lists[suite]
                try:
                    run(
                        f"batch-{suite}",
                        [
                            "testharness-run-testlist",
                            "--simulator",
                            "verilator",
                            "-l",
                            testlist,
                            *common,
                            "--tandem-enabled",
                            "--jobs",
                            test_jobs,
                        ],
                        build
                        / "simulation"
                        / f"testharness_verilator_{Path(testlist).stem}_tandem",
                    )
                except ValueError as error:
                    report.error(str(error))
                    print(f"Cook batch failed: {error}", file=sys.stderr)
        if PK_SUITE in plan:
            # pk and its program are built here, for this target, from the
            # pinned riscv-pk; then run once on the model without trace.
            run(
                "pk-build",
                [
                    "pk-build",
                    "-t",
                    target,
                    "-c",
                    config["toolchain"],
                    "--jobs",
                    jobs,
                    "--quiet",
                ],
                build / "pk",
            )
            run(
                "pk-compile",
                ["pk-hello-world", "-t", target, "-c", config["toolchain"], "--quiet"],
                build / "compile" / PK_TEST,
                recipe="sw-compile",
            )
            run(
                "pk-run",
                [
                    "verilator-testharness-run",
                    *common[:2],
                    "-n",
                    PK_TEST,
                    "--trace-mode",
                    "notrace",
                    "--sim-timeout",
                    str(PK_SIM_TIMEOUT),
                    "--quiet",
                ],
                build / "simulation" / "sim_rtl_verilator_testharness" / PK_TEST,
            )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
        subprocess.SubprocessError,
    ) as error:
        report.error(str(error))
        print(f"Thales port failed: {error}", file=sys.stderr)
    finally:
        # What the run used, also after a failure: the digests of each
        # program, of the models and of pk; the files stay on the runner.
        identity["models"] = {
            name: sha256(path / "Variane_testharness")
            for name, path in (("notrace", notrace), ("tandem", tandem_elab))
            if (path / "Variane_testharness").is_file()
        }
        elfs = {}
        for suite, tests in selected.items():
            for test in tests if suite != PK_SUITE else []:
                elf = build / "compile" / test / f"{test}.elf"
                elfs[test] = sha256(elf) if elf.is_file() else None
        pk_manifest = (
            read_yaml(build / "pk" / "cook_manifest.yml")
            if (build / "pk" / "cook_manifest.yml").is_file()
            else None
        )
        pk_options = (
            pk_manifest.get("options") if isinstance(pk_manifest, dict) else None
        )
        pk_options = pk_options if isinstance(pk_options, dict) else {}
        if (build / "pk").is_dir() or (build / "compile" / PK_TEST).is_dir():
            app = build / "compile" / PK_TEST / f"{PK_TEST}.elf"
            elfs[PK_TEST] = sha256(app) if app.is_file() else None
            identity["pk"] = {
                "riscv_pk": git_head(root / "tools" / "riscv-pk"),
                "march": pk_options.get("march"),
                "mabi": pk_options.get("mabi"),
                "toolchain": pk_options.get("toolchain"),
                **{
                    f"{name}_sha256": sha256(Path(pk_options[name]))
                    for name in ("pk", "dtm_lib")
                    if pk_options.get(name) and Path(pk_options[name]).is_file()
                },
            }
        identity["elf_sha256"] = elfs
        (output / "identity.yml").write_text(
            yaml.safe_dump(identity, sort_keys=False), encoding="utf-8"
        )
    try:
        report.end()
    except typer.Exit as error:
        return error.exit_code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

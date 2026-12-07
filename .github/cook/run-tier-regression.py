#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Run a selected TestHarness regression through existing Cook recipes.

A regression profile compiles its testlists, builds the TestHarness and runs
each testlist. A native Hello profile runs the jobs `sw-compile:TARGET`,
`verilator-testharness-comp:TARGET` and `verilator-testharness-run:TARGET` of
flows/macros/full_regression.py with their options: the hello-world pattern
with the target's toolchain and ISA, an RTL model without trace, one run.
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
    REGRESSION_CONFIG,
    kind,
    materialize,
    mode,
    names,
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
    args = parser.parse_args()
    if args.profile not in REGRESSION_CONFIG["profiles"]:
        parser.error(f"Unknown profile: {args.profile}")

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


if __name__ == "__main__":
    raise SystemExit(main())

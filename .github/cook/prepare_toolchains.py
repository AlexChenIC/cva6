#!/usr/bin/env python3
# Copyright 2026 OpenHW Group
# Licensed under the Apache License, Version 2.0, see LICENSE for details.
# SPDX-License-Identifier: Apache-2.0

"""Generate cook.py compiler configuration for GitHub runners."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

import yaml


def require_executable(path: Path) -> Path:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"Missing executable tool: {path}")
    return path.resolve()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def first_version_line(path: Path) -> str:
    result = subprocess.run(
        [str(path), "--version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return (result.stdout or result.stderr).splitlines()[0]


def find_tool(name: str, install_variable: str) -> Path:
    install_dir = os.environ.get(install_variable)
    if install_dir:
        return require_executable(Path(install_dir) / "bin" / name)
    path = shutil.which(name)
    if path is None:
        raise ValueError(f"Missing executable tool: {name}")
    return require_executable(Path(path))


def tool_metadata(path: Path) -> dict[str, Any]:
    return {
        "version": first_version_line(path),
        "binary": {"path": str(path), "sha256": sha256(path)},
    }


def gcc_entry(riscv: Path, prefix: str) -> tuple[dict[str, Any], dict[str, Any]]:
    bin_dir = riscv / "bin"
    tools = {
        "GCC": f"{prefix}gcc",
        "OBJDUMP": f"{prefix}objdump",
        "NM": f"{prefix}nm",
    }
    paths = {name: require_executable(bin_dir / tool) for name, tool in tools.items()}
    entry = {
        "TOOLS_PATH": str(riscv),
        "CLANG": None,
        **tools,
        "TARGET_TOOLCHAIN": prefix.rstrip("-"),
    }
    metadata = {
        "version": first_version_line(paths["GCC"]),
        "target_toolchain": prefix.rstrip("-"),
        "binaries": {
            name.lower(): {"name": tools[name], "sha256": sha256(path)}
            for name, path in paths.items()
        },
    }
    return entry, metadata


def gcc15_entry(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """The GCC 15.2.0 of the AXI24 native Hello, built in `root` by
    build-gcc15.sh from the pinned sources: its compiler.yml entry and its
    metadata. Its BUILD-INFO.json must record the spec of this commit."""
    # pylint: disable-next=import-outside-toplevel
    import gcc15

    problems = gcc15.verify(root)
    if problems:
        raise ValueError(f"GCC 15.2.0 in {root}: {'; '.join(problems)}")
    entry, metadata = gcc_entry(root, gcc15.GCC15["prefix"])
    info_path = root / "BUILD-INFO.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    metadata.update(
        build="source",
        sources={
            name: {"version": source["version"], "sha256": source["sha256"]}
            for name, source in gcc15.GCC15["sources"].items()
        },
        multilibs=info["spec"]["multilibs"],
        build_info_sha256=sha256(info_path),
        built=info.get("finished"),
        tls=info.get("tls"),
    )
    return entry, metadata


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--tandem-enabled", action="store_true")
    parser.add_argument(
        "--gcc15",
        type=Path,
        help="also declare the GCC 15.2.0 that build-gcc15.sh built here, as"
        " gcc-15 and as the default_toolchain of the targets (AXI24 native"
        " Hello only; the regressions keep github_actions_gcc)",
    )
    args = parser.parse_args()

    try:
        toolchain_name = "github_actions_gcc"
        riscv = Path(os.environ["RISCV"]).resolve()
        prefix = os.environ["CV_SW_PREFIX"]
        output_dir = args.output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=True)

        gcc, gcc_metadata = gcc_entry(riscv, prefix)
        compiler_data = {toolchain_name: gcc}
        toolchains = {toolchain_name: gcc_metadata}
        if args.gcc15:
            gcc15, gcc15_metadata = gcc15_entry(args.gcc15.resolve())
            # Named like the gcc-15 of flows/config/compiler.yml; the targets
            # have no my_TARGET_toolchain entry, so default_toolchain is
            # theirs, as in flows/macros/full_regression.py.
            compiler_data |= {"gcc-15": gcc15, "default_toolchain": dict(gcc15)}
            toolchains["gcc-15"] = gcc15_metadata
        environment = {
            "schema_version": 1,
            "required_toolchain": toolchain_name,
            "toolchains": toolchains,
            "simulation_tools": {
                "verilator": tool_metadata(
                    find_tool("verilator", "VERILATOR_INSTALL_DIR")
                ),
            },
            "trace_tools": {
                "spike-dasm": {
                    "path": str(find_tool("spike-dasm", "SPIKE_INSTALL_DIR")),
                    "sha256": sha256(find_tool("spike-dasm", "SPIKE_INSTALL_DIR")),
                },
            },
            # Requested preparation mode, not proof that a comparison has run.
            "validation_mode": "live-tandem" if args.tandem_enabled else "rtl-only",
            "reference_model": "vendor-spike" if args.tandem_enabled else None,
        }

        (output_dir / "compiler.yml").write_text(
            yaml.safe_dump(compiler_data, sort_keys=False), encoding="utf-8"
        )
        (output_dir / "techno.yml").write_text("{}\n", encoding="utf-8")
        (output_dir / "environment.yml").write_text(
            yaml.safe_dump(environment, sort_keys=False), encoding="utf-8"
        )
        print(f"Prepared {toolchain_name} in {output_dir}")
        print(environment["toolchains"][toolchain_name]["version"])
        if args.gcc15:
            print(f"Prepared gcc-15 in {output_dir}: {toolchains['gcc-15']['version']}")
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"ERROR: {error}") from error


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# Copyright 2026 OpenHW Group
# Licensed under the Apache License, Version 2.0, see LICENSE for details.
# SPDX-License-Identifier: Apache-2.0

"""Generate cook.py compiler configuration for GitHub runners."""

from __future__ import annotations

import argparse
import hashlib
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


def xpack_entry(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """The xPack GCC 15.2.0 of the native Hello smoke, installed in `root`
    from the pinned archive: its compiler.yml entry and its metadata."""
    # pylint: disable-next=import-outside-toplevel
    from native_hello import XPACK

    entry, metadata = gcc_entry(root, XPACK["prefix"])
    if not metadata["version"].endswith(" " + XPACK["version"]):
        raise ValueError(f"Not GCC {XPACK['version']}: {metadata['version']}")
    metadata.update(
        distribution=XPACK["distribution"],
        release=XPACK["release"],
        archive=XPACK["archive"],
        archive_sha256=XPACK["sha256"],
    )
    return entry, metadata


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--tandem-enabled", action="store_true")
    parser.add_argument(
        "--xpack-gcc",
        type=Path,
        help="also declare the xPack GCC installed here, as gcc-15 and as the"
        " default_toolchain of the targets (native Hello smoke only)",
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
        if args.xpack_gcc:
            xpack, xpack_metadata = xpack_entry(args.xpack_gcc.resolve())
            # Named like the gcc-15 of flows/config/compiler.yml; the
            # targets have no my_TARGET_toolchain entry, so default_toolchain
            # is theirs, as in flows/macros/full_regression.py.
            compiler_data |= {"gcc-15": xpack, "default_toolchain": dict(xpack)}
            toolchains["gcc-15"] = xpack_metadata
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
        for name, metadata in toolchains.items():
            print(f"Prepared {name} in {output_dir}: {metadata['version']}")
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"ERROR: {error}") from error


if __name__ == "__main__":
    main()

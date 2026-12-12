#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""GCC 15.2.0 of the AXI24 native Hello: what build-gcc15.sh builds, the
cache key of that build and the check of an installed build.

The public Thales pipelines compile hello-world on the AXI targets with
"riscv-none-elf-gcc (GCC) 15.2.0"; only that banner is known, not the binary.
build-gcc15.sh builds that release from the pinned release tarballs below,
with the configure options of util/toolchain-builder and one addition: a
multilib for each base ISA and ABI of the 24 AXI targets (multilibs()).
The Tier 1 and Tier 2 regressions keep their own GCC 13.2.

spec    Write the build spec (JSON) for build-gcc15.sh; print its cache key.
verify  Exit non-zero unless an installed build is this spec, by its banner
        and the BUILD-INFO.json that build-gcc15.sh wrote with it.

The prebuilt xPack GCC 15.2.0-1 does not fit: it implements __thread with
emulated TLS, whose malloc reaches the ecall of libgloss's _sbrk, and
hello-world ends in the trap handler (tohost 1337).
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
# pylint: disable-next=wrong-import-position
import axi24

GCC15 = {
    "build": "source",
    "prefix": "riscv-none-elf-",
    "version": "15.2.0",
    "banner": "riscv-none-elf-gcc (GCC) 15.2.0",
    "sources": {
        "binutils": {
            "version": "2.45",
            "url": "https://ftp.gnu.org/gnu/binutils/binutils-2.45.tar.xz",
            "sha256": "c50c0e7f9cb188980e2cc97e4537626b1672441815587f1eab69d2a1bfbef5d2",
            "tag": "binutils-2_45",
            "commit": "2bc7af1ff7732451b6a7b09462a815c3284f9613",
        },
        "gcc": {
            "version": "15.2.0",
            "url": "https://ftp.gnu.org/gnu/gcc/gcc-15.2.0/gcc-15.2.0.tar.xz",
            "sha256": "438fd996826b0c82485a29da03a72d71d6e3541a83ec702df4271f6fe025d24e",
            "tag": "releases/gcc-15.2.0",
            "commit": "5115c7e447fc07457443df874bf57840e8316d5f",
        },
        "newlib": {
            "version": "4.5.0.20241231",
            "url": "https://sourceware.org/pub/newlib/newlib-4.5.0.20241231.tar.gz",
            "sha256": "33f12605e0054965996c25c1382b3e463b0af91799001f5bb8c0630f2ec8c852",
            "tag": "newlib-4.5.0",
            "commit": "5e5e51f1dc56a99eb4648c28e00d73b6ea44a8b0",
        },
    },
}
# What a cached build depends on besides the spec: changing one rebuilds.
INPUTS = (
    ".github/cook/build-gcc15.sh",
    "util/toolchain-builder/config/global.sh",
)
TOOLCHAIN = "gcc-15"


def multilibs(registry=None):
    """The --with-multilib-generator entries: one per base ISA and ABI of all
    the registered AXI targets, enabled or pending, so that the toolchain does
    not change as their native Hellos are enabled. GCC picks a library of the
    same ABI whose ISA is a subset of the target's; its default list has none
    for, e.g., rv32imf/ilp32f or rv64imc/lp64, and hello-world links with
    -nostartfiles, which skips GCC's check for that, so a library of another
    ISA or XLEN would be linked. Each entry keeps the target's single-letter
    extensions among IMAFDC, with Zicsr and Zifencei that every target has."""
    registry = axi24.load() if registry is None else registry
    entries = set()
    for target, config in registry["targets"].items():
        base, *extensions = config["march"].split("_")
        letters = base[4:].replace("g", "imafd")
        if base[:4] not in ("rv32", "rv64") or not letters.startswith("i"):
            raise ValueError(f"{target}: unexpected march {config['march']}")
        if "g" not in base[4:] and not {"zicsr", "zifencei"} <= set(extensions):
            raise ValueError(f"{target}: march without Zicsr and Zifencei")
        kept = "".join(letter for letter in "imafdc" if letter in letters)
        entries.add(f"{base[:4]}{kept}_zicsr_zifencei-{config['mabi']}--")
    return sorted(entries)


def spec(registry=None):
    "Everything the GCC15 build is made of, as build-gcc15.sh reads it."
    entries = multilibs(registry)
    return {**GCC15, "multilibs": entries, "multilib_generator": ";".join(entries)}


def spec_text(registry=None):
    "The spec as build-gcc15.sh and BUILD-INFO.json hold it."
    return json.dumps(spec(registry), indent=2, sort_keys=True) + "\n"


def cache_key(root, text, image=None):
    """Cache key of a GCC15 build: the spec, the build script, the
    toolchain-builder options it sources, and the runner image."""
    digest = hashlib.sha256(text.encode("utf-8"))
    for name in INPUTS:
        digest.update(name.encode("utf-8") + b"\0" + (Path(root) / name).read_bytes())
    image = image or os.environ.get("ImageOS", "local")
    return f"cook-gcc-{GCC15['version']}-source-{image}-{digest.hexdigest()[:20]}"


def banner(gcc):
    "First line of `gcc --version`, or why there is none."
    try:
        done = subprocess.run(
            [str(gcc), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, str(error)
    lines = (done.stdout or "").splitlines()
    if done.returncode or not lines:
        return None, f"exit {done.returncode}"
    return lines[0], None


def verify(install, registry=None):
    """Why the build installed in `install` is not the GCC15 of this spec;
    an empty list when it is."""
    install = Path(install)
    gcc = install / "bin" / f"{GCC15['prefix']}gcc"
    problems = []
    if not gcc.is_file() or not os.access(gcc, os.X_OK):
        return [f"no executable {gcc}"]
    found, error = banner(gcc)
    if found != GCC15["banner"]:
        problems.append(
            f"{gcc.name} --version: {found or error!r}, not {GCC15['banner']!r}"
        )
    info_path = install / "BUILD-INFO.json"
    try:
        info = json.loads(info_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return problems + [f"no readable {info_path.name}: {error}"]
    if not isinstance(info, dict) or info.get("spec") != spec(registry):
        problems.append(f"{info_path.name} records another build spec")
    elif info.get("banner") != GCC15["banner"]:
        problems.append(f"{info_path.name} records the banner {info.get('banner')!r}")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("spec", help="write the build spec, print its key")
    write.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("verify", help="check an installed GCC15 build")
    check.add_argument("--install", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "spec":
            text = spec_text()
            args.output.write_text(text, encoding="utf-8")
            print(cache_key(Path.cwd(), text))
            return 0
        problems = verify(args.install)
    except (OSError, ValueError) as error:
        print(f"::error::{error}")
        return 1
    for problem in problems:
        print(f"::error::GCC 15.2.0 build: {problem}")
    if problems:
        return 1
    print(f"{GCC15['banner']} from the pinned sources, as specified, in {args.install}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

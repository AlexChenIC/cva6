#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Evidence of the native Hello smoke, and the compile check of its toolchain.

The native Hello smoke runs the original hello-world program of
flows/patterns/hello_world.py on a target's Verilator TestHarness, RTL only:
the program is compiled with the target's own march and mabi, and passes when
it ends through tohost. Here are the checks the evidence gate adds for it, on
the files Cook left:

- the compilation: Cook's sw-compile report, for this target and test, with
  the target's march/mabi and GCC 15.2.0 built from the pinned sources;
- the ELF the run loaded: a RISC-V ELF of the target's XLEN whose C and float
  ABI flags are the target's. The linker sets EF_RISCV_RVC when any object,
  a library one too, was built for C: on a target without C that flag shows a
  library of the wrong ISA;
- the TestHarness model: built by verilator-testharness-comp for this target,
  RTL, without trace or tandem;
- the run: the tohost success names this target's ELF and a cycle count.

`probe` compiles and links hello-world for targets of the smoke with that
toolchain, without simulating anything: it shows the toolchain can build each
of them, never that one runs. `gcc15-spec` writes what build-gcc15.sh builds
and prints the cache key of that build.
"""

import argparse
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
# pylint: disable-next=wrong-import-position
from prepare_testlists import NATIVE_HELLO, NATIVE_HELLO_TEST, hello_profile

# The compiler of the smoke: GCC 15.2.0, the release the Thales pipeline
# compiled hello-world with ("riscv-none-elf-gcc (GCC) 15.2.0"), built by
# build-gcc15.sh from these release tarballs with the configure options of
# util/toolchain-builder plus a multilib for each ISA of the smoke
# (multilibs()). Not the same binary as Thales's: only its banner is known.
# The prebuilt xPack GCC 15.2.0-1 does not fit: it implements __thread with
# emulated TLS, whose malloc reaches the ecall of libgloss's _sbrk, and
# hello-world ends in the trap handler (tohost 1337) on every target.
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
GCC15_INPUTS = (
    ".github/cook/build-gcc15.sh",
    "util/toolchain-builder/config/global.sh",
)
TOOLCHAIN = "gcc-15"
SIM_TIMEOUT = 300  # seconds, SIM_TIMEOUT of flows/macros/full_regression.py
EM_RISCV = 243
EF_RISCV_RVC = 0x1
FLOAT_ABI = {0x0: "soft", 0x2: "single", 0x4: "double", 0x6: "quad"}
ABI_FLOAT = {"ilp32": "soft", "lp64": "soft", "ilp32f": "single", "lp64f": "single"}
ABI_FLOAT |= {"ilp32d": "double", "lp64d": "double"}
SUCCESS = re.compile(
    r"^(?P<elf>\S+) \*\*\* SUCCESS \*\*\* \(tohost = 0\) after (\d+) cycles"
)


def multilibs():
    """The --with-multilib-generator entries of GCC15: one per base ISA and
    ABI of the smoke's targets. GCC picks a library of the same ABI whose
    ISA is a subset of the target's; its default list has none for, e.g.,
    rv32imf/ilp32f or rv64imc/lp64, and hello-world links with -nostartfiles,
    which skips GCC's check for that, so a library of another ISA or XLEN
    would be linked. Each entry keeps the target's single-letter extensions
    among IMAFDC, with Zicsr and Zifencei that every target has."""
    entries = set()
    for target, spec in NATIVE_HELLO.items():
        base, *extensions = spec["march"].split("_")
        letters = base[4:].replace("g", "imafd")
        if base[:4] not in ("rv32", "rv64") or not letters.startswith("i"):
            raise ValueError(f"{target}: unexpected march {spec['march']}")
        if "g" not in base[4:] and not {"zicsr", "zifencei"} <= set(extensions):
            raise ValueError(f"{target}: march without Zicsr and Zifencei")
        kept = "".join(letter for letter in "imafdc" if letter in letters)
        entries.add(f"{base[:4]}{kept}_zicsr_zifencei-{spec['mabi']}--")
    return sorted(entries)


def gcc15_spec():
    "Everything the GCC15 build is made of, as build-gcc15.sh reads it."
    return {
        **GCC15,
        "multilibs": multilibs(),
        "multilib_generator": ";".join(multilibs()),
    }


def gcc15_key(root, spec_text):
    """Cache key of a GCC15 build: the spec, the build script, the
    toolchain-builder options it sources, and the runner OS."""
    digest = hashlib.sha256(spec_text.encode("utf-8"))
    for name in GCC15_INPUTS:
        digest.update(name.encode("utf-8") + b"\0" + (root / name).read_bytes())
    image = os.environ.get("ImageOS", "local")
    return f"cook-gcc-{GCC15['version']}-source-{image}-{digest.hexdigest()[:20]}"


def sha256(path):
    "SHA-256 of a file."
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_yaml(path):
    "A YAML mapping, or None."
    try:
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def has_c(march):
    "Whether code for `march` may use compressed instructions (C or Zca)."
    parts = march.lower().split("_")
    letters = parts[0][4:]
    zc = {"zca", "zcb", "zcf", "zcd", "zcmp", "zcmt"}
    return "c" in letters or any(part in zc for part in parts[1:])


def elf_header(path):
    """Class (32/64), machine, flags, C and float ABI of an ELF; ValueError
    when it is not one."""
    with path.open("rb") as stream:
        head = stream.read(64)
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


def check_elf(path, target, failures, gaps):
    "The ELF of `target`'s hello-world, checked against the target's ISA."
    spec = NATIVE_HELLO[target]
    if not path.is_file():
        gaps.append(f"no hello-world ELF ({path.name})")
        return None
    try:
        header = elf_header(path)
    except (OSError, ValueError) as error:
        failures.append(f"hello-world ELF: {error}")
        return None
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


def toolchain_entry(environment):
    "The GCC15 toolchain recorded in environment.yml, or None."
    entry = ((environment or {}).get("toolchains") or {}).get(TOOLCHAIN)
    return entry if isinstance(entry, dict) else None


def check_compile(root, target, environment, failures, gaps):
    "Cook's sw-compile report of the target's hello-world."
    spec = NATIVE_HELLO[target]
    path = root / "build" / target / "compile" / NATIVE_HELLO_TEST / "cook_report.yml"
    report = read_yaml(path)
    if report is None:
        gaps.append("no hello-world compile report")
        return {}
    context = report.get("context") or {}
    result = {
        "status": report.get("status"),
        "toolchain": context.get("toolchain"),
        "compiler": context.get("compiler_version"),
        "march": context.get("march"),
        "mabi": context.get("mabi"),
    }
    if report.get("recipe") != "sw-compile":
        gaps.append(f"compile report of recipe {report.get('recipe')!r}")
    if context.get("target") != target or context.get("test_name") != NATIVE_HELLO_TEST:
        gaps.append("compile report of another target or test")
    if report.get("status") != "pass":
        failures.append(f"hello-world compilation {report.get('status')!r}")
    if (result["march"], result["mabi"]) != (spec["march"], spec["mabi"]):
        failures.append(
            f"compiled for {result['march']} / {result['mabi']}, not the target's"
            f" {spec['march']} / {spec['mabi']}"
        )
    compiler = str(result["compiler"] or "")
    if compiler != GCC15["banner"]:
        failures.append(f"compiled with {compiler or 'an unknown compiler'!r}")
    entry = toolchain_entry(environment)
    if entry is None:
        gaps.append(f"no {TOOLCHAIN} toolchain recorded in environment.yml")
    else:
        pinned = {
            name: {"version": source["version"], "sha256": source["sha256"]}
            for name, source in GCC15["sources"].items()
        }
        if (entry.get("build"), entry.get("sources")) != ("source", pinned):
            failures.append("the toolchain is not built from the pinned GCC15 sources")
        if entry.get("multilibs") != multilibs():
            failures.append("the toolchain was built with other multilibs")
        if entry.get("version") != compiler:
            gaps.append("the compile report names another compiler than the toolchain")
    return result


def check_build(root, target, failures, gaps):
    "The TestHarness model the run used: this target, RTL, no trace or tandem."
    directory = root / "build" / target / "elab" / "sim_rtl_verilator_testharness"
    report = read_yaml(directory / "cook_report.yml")
    manifest = read_yaml(directory / "cook_manifest.yml")
    if report is None or manifest is None:
        gaps.append("no TestHarness build report or manifest")
        return {}
    options = manifest.get("options") or {}
    if report.get("status") != "pass":
        failures.append(f"TestHarness build {report.get('status')!r}")
    if manifest.get("recipe") != "verilator-testharness-comp":
        gaps.append(f"TestHarness manifest of recipe {manifest.get('recipe')!r}")
    wanted = {
        "target": target,
        "comp_mode": "rtl",
        "trace_mode": "notrace",
        "tandem_enabled": False,
    }
    wrong = {k: options.get(k) for k, v in wanted.items() if options.get(k) != v}
    if wrong:
        failures.append(f"TestHarness built with {wrong}")
    return {"status": report.get("status"), "options": options}


def check_run(run_dir, target, report, failures, gaps):
    "The run of hello-world: this target's ELF, its own step, a cycle count."
    expected = f"build/{target}/compile/{NATIVE_HELLO_TEST}/{NATIVE_HELLO_TEST}.elf"
    context = (report or {}).get("context") or {}
    steps = [
        row
        for table in (report or {}).get("metrics") or []
        if isinstance(table, dict) and table.get("name") == "Summary"
        for row in table.get("data") or []
        if isinstance(row, dict) and row.get("step") == f"Run {NATIVE_HELLO_TEST}"
    ]
    if len(steps) != 1 or steps[0].get("status") != "pass":
        failures.append(f"no passing 'Run {NATIVE_HELLO_TEST}' step")
    if context.get("sim_timeout") != SIM_TIMEOUT:
        gaps.append(f"run with sim_timeout {context.get('sim_timeout')!r}")
    try:
        text = (run_dir / "testharness.log").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return {}
    ends = [m for m in map(SUCCESS.match, text.splitlines()) if m]
    if len(ends) != 1:
        gaps.append(f"{len(ends)} tohost success lines with a cycle count")
        return {}
    cycles = int(ends[0].group(2))
    if not ends[0].group("elf").endswith("/" + expected):
        failures.append(f"the run loaded {ends[0].group('elf')}, not {expected}")
    if cycles <= 0:
        failures.append("the run ended after no cycle")
    return {"cycles": cycles}


def check_case(root, target, run_dir, report, failures, gaps):
    "Identity of one native Hello case; extends `failures` and `gaps`."
    environment = read_yaml(root / "ci-results" / "cook-config" / "environment.yml")
    profile = hello_profile(target)
    identity = read_yaml(root / "ci-results" / profile / "identity.yml") or {}
    result = {
        "batch": NATIVE_HELLO[target]["batch"],
        "compile": check_compile(root, target, environment, failures, gaps),
        "elf": check_elf(
            root / "ci-results" / profile / f"{NATIVE_HELLO_TEST}.elf",
            target,
            failures,
            gaps,
        ),
        "build": check_build(root, target, failures, gaps),
        "run": check_run(run_dir, target, report, failures, gaps),
        "testharness_sha256": identity.get("testharness_sha256"),
    }
    elf = result["elf"] or {}
    if elf and identity.get("elf_sha256") != elf.get("sha256"):
        gaps.append("the uploaded ELF is not the one the runner recorded")
    if not identity.get("testharness_sha256"):
        gaps.append("no TestHarness model digest recorded")
    return result


def probe_targets(selection):
    "The targets of a probe: `all`, or comma-separated targets of the smoke."
    if selection.strip() == "all":
        return list(NATIVE_HELLO)
    names = [name.strip() for name in selection.split(",") if name.strip()]
    unknown = sorted(set(names) - set(NATIVE_HELLO))
    if not names or unknown:
        raise ValueError(f"not native Hello targets: {unknown or selection!r}")
    return [target for target in NATIVE_HELLO if target in names]


def probe(root, output, targets):
    """Compile and link hello-world for `targets` with the GCC15 toolchain of
    CONFIG_DIR; write output/probe.json and probe.md.
    Returns the number of targets that do not build."""
    output.mkdir(parents=True, exist_ok=True)
    config_dir = Path(os.environ["CONFIG_DIR"])
    environment = read_yaml(config_dir / "environment.yml")
    compiler = read_yaml(config_dir / "compiler.yml") or {}
    gcc = compiler.get(TOOLCHAIN) or {}
    tools = Path(str(gcc.get("TOOLS_PATH"))) / "bin" / str(gcc.get("GCC"))
    rows = []
    for target in targets:
        spec = NATIVE_HELLO[target]
        command = [
            sys.executable,
            "cook.py",
            "hello-world",
            "-t",
            target,
            "-c",
            "default_toolchain",
            "--quiet",
        ]
        log = output / f"{target}.log"
        with log.open("w", encoding="utf-8") as stream:
            done = subprocess.run(
                command, cwd=root, stdout=stream, stderr=subprocess.STDOUT, check=False
            )
        multilib = subprocess.run(
            [
                str(tools),
                f"-march={spec['march']}",
                f"-mabi={spec['mabi']}",
                "-print-multi-directory",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        failures, gaps = [], []
        if done.returncode:
            failures.append(f"cook.py hello-world exit {done.returncode}")
        built = check_compile(root, target, environment, failures, gaps)
        elf_path = root / "build" / target / "compile" / NATIVE_HELLO_TEST
        elf_path = elf_path / f"{NATIVE_HELLO_TEST}.elf"
        elf = check_elf(elf_path, target, failures, gaps)
        if elf_path.is_file():
            (output / target).mkdir(exist_ok=True)
            shutil.copy2(elf_path, output / target / elf_path.name)
        rows.append(
            {
                "target": target,
                "batch": spec["batch"],
                "march": spec["march"],
                "mabi": spec["mabi"],
                "command": " ".join(command[1:]),
                "exit_code": done.returncode,
                "compiler": built.get("compiler"),
                "multilib": (multilib.stdout or multilib.stderr).strip(),
                "elf": elf,
                "result": "builds" if not failures and not gaps else "fails",
                "reasons": failures + gaps,
            }
        )
    failed = [row for row in rows if row["result"] != "builds"]
    (output / "probe.json").write_text(
        json.dumps(
            {
                "what": "compile and link only: no target was simulated",
                "of": len(NATIVE_HELLO),
                "toolchain": toolchain_entry(environment),
                "targets": rows,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    lines = [
        f"## Native Hello compile check: {len(rows) - len(failed)}/{len(rows)} build"
        f" ({len(rows)} of the {len(NATIVE_HELLO)} targets)",
        "",
        "Compile and link of the original hello-world with each target's own"
        f" march/mabi and {GCC15['banner']}, built from the pinned sources."
        " Nothing was simulated: this is not a smoke result.",
        "",
        "| Batch | Target | march / mabi | Multilib | ELF | Result |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        elf = row["elf"] or {}
        shown = (
            f"ELF{elf['class']} {'C' if elf['rvc'] else 'no C'} {elf['float_abi']}"
            if elf
            else "—"
        )
        lines.append(
            f"| {row['batch']} | {row['target']} | `{row['march']}` / {row['mabi']}"
            f" | `{row['multilib']}` | {shown} | {row['result']}"
            + (f": {'; '.join(row['reasons'])}" if row["reasons"] else "")
            + " |"
        )
    (output / "probe.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("probe", help="compile hello-world for targets")
    check.add_argument("--output", type=Path, required=True)
    check.add_argument("--targets", default="all", help="all, or comma-separated")
    spec = commands.add_parser("gcc15-spec", help="write the GCC15 build spec")
    spec.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "gcc15-spec":
        text = json.dumps(gcc15_spec(), indent=2, sort_keys=True) + "\n"
        args.output.write_text(text, encoding="utf-8")
        print(gcc15_key(Path.cwd(), text))
        return 0
    failed = probe(Path.cwd(), args.output.resolve(), probe_targets(args.targets))
    text = (args.output / "probe.md").read_text(encoding="utf-8")
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(text)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

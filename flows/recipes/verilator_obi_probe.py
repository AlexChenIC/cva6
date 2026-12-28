# Copyright 2026 OpenHW Foundation
#
# Licensed under the Solderpad Hardware Licence, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
# You may obtain a copy of the License at https://solderpad.org/licenses/

# Please refer to flows/README.md to add target

"""
Verilator probe of the exact cv32a60x target on its OBI buses.

The TestHarness recipes stay AXI-only (TESTHARNESS_HIERS). This separate
recipe elaborates the selected target's unmodified cva6_example_obi
(hier: obi, MEM_OBI) in
verif/tb/obi_probe, whose memory model serves fetch, load and store, and
runs a program compiled by sw-compile on it. The program is preloaded from
its loadable ELF segments, read here with pyelftools: no Spike library is
linked. The run ends on the store of the DUT to tohost seen on the OBI
store bus; the driver decodes it and returns 0 only for a pass.
"""

from contextlib import contextmanager
from pathlib import Path
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil

import typer
from elftools.elf.constants import P_FLAGS
from elftools.elf.elffile import ELFFile

from flows.utils.autocompletion import autocompletion_testname_compiled
from flows.utils.manifest import (
    MANIFEST_NAME,
    get_manifest_option,
    read_manifest,
    require_prerequisite,
    write_manifest,
)
from flows.utils.recipe_report import REPORT_NAME, RecipeReport
from flows.utils.run_cmd import run_cmd
from flows.utils.target_config import Cva6Hier, read_config_or_exit_testbench_cfg

app = typer.Typer()

# This dedicated recipe accepts only the pinned 60x configuration.
PROBE_TARGET = "cv32a60x"
PROBE_TARGETS = (PROBE_TARGET,)
ELAB_NAME = "sim_rtl_verilator_obi_probe"
TOP = "cva6_obi_probe_tb"
DRIVER = "verif/tb/obi_probe/cva6_obi_probe_main.cpp"
FLIST = "verif/tb/obi_probe/Flist.obi_probe"
BUILD_RECIPE = "verilator-obi-probe-comp"
OWNER_FILE = ".cook-obi-owner"
# Memory of the testbench (cva6_obi_probe_tb MemBase / MemWords)
MEM_BASE = 0x8000_0000
MEM_BYTES = 4 * 2**18


def _check_target(target, report):
    if target not in PROBE_TARGETS:
        report.error_exit(
            f"Supported OBI probe targets: {', '.join(PROBE_TARGETS)}; got {target}", env=True
        )
    read_config_or_exit_testbench_cfg(target, report, supported=(Cva6Hier.obi,))


@contextmanager
def _probe_lock(repo_dir, report):
    # Keep the model and all output names stable across cooperating probe
    # builds/runs. Lock an existing directory, so early rejection writes nothing.
    fd = os.open(repo_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            report.error_exit("Another OBI probe is active in this checkout", env=True)
        yield
    finally:
        os.close(fd)


def _check_path(repo_dir, path, report):
    # All callers construct a strict child from fixed components or a checked
    # single test name. Also reject links along the path, including dangling ones.
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        report.error_exit(f"Cannot resolve {path}: {exc}", env=True)
    if resolved != path or repo_dir not in resolved.parents:
        report.error_exit(f"Unsafe OBI probe path: {path}", env=True)


def _owner_identity(path, recipe):
    stat = path.stat()
    return f"{recipe}\n{path}\n{stat.st_dev}:{stat.st_ino}\n"


def _prepare_output(repo_dir, path, report):
    _check_path(repo_dir, path, report)
    owner = path / OWNER_FILE
    try:
        if os.getenv("OBI_BOUND") == "1" and os.path.lexists(path):
            report.error_exit("Bound run requires fresh output", env=True)
        if path.exists():
            if not path.is_dir() or owner.is_symlink() or not owner.is_file():
                report.error_exit(f"Not an owned OBI probe output: {path}", env=True)
            if owner.read_text(encoding="utf-8") != _owner_identity(path, report.recipe):
                report.error_exit(f"OBI probe ownership mismatch: {path}", env=True)
            shutil.rmtree(path)
        path.mkdir(parents=True)
        with owner.open("x", encoding="utf-8") as marker:
            marker.write(_owner_identity(path, report.recipe))
    except (OSError, UnicodeError) as exc:
        report.error_exit(f"Cannot prepare OBI probe output {path}: {exc}", env=True)
    report.set_out_dir(path)


def _expected_model_digest(elab_dir, target, report):
    manifest = read_manifest(elab_dir, report)
    if not isinstance(manifest, dict) or manifest.get("recipe") != BUILD_RECIPE:
        report.error_exit("Missing or invalid OBI build manifest", env=True)
    opts = manifest.get("options")
    if (
        not isinstance(opts, dict)
        or opts.get("target") != target
        or opts.get("top") != TOP
    ):
        report.error_exit("OBI build manifest has the wrong target or top", env=True)
    digest = opts.get("binary_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        report.error_exit("Missing or invalid model SHA-256 in the OBI build manifest", env=True)
    return digest


@app.command()
def verilator_obi_probe_comp(
    target: str = typer.Option(
        PROBE_TARGET, "--target", "-t", help="OBI target: cv32a60x only"
    ),
    jobs: int = typer.Option(2, "--jobs", "-j", help="Verilator parallel jobs"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Errors only"),
):
    """
    Elaborate the selected target's OBI probe testbench with Verilator
    """
    report = RecipeReport(
        BUILD_RECIPE,
        title="VERILATOR OBI PROBE COMPILATION",
        context={"target": target, "jobs": jobs},
        quiet=quiet,
    )
    repo_dir = Path.cwd()
    _check_target(target, report)
    with _probe_lock(repo_dir, report):
        _compile_model(repo_dir, target, jobs, report)


def _compile_model(repo_dir, target, jobs, report):
    elab_dir = repo_dir / "build" / target / "elab" / ELAB_NAME
    _prepare_output(repo_dir, elab_dir, report)
    binary = elab_dir / f"V{TOP}"
    report.step("Check prerequisites")
    verilator = shutil.which("verilator")
    if verilator is None:
        report.error_exit("verilator: Not found", env=True)
    report.success(f"verilator: {verilator}")

    version = run_cmd(
        cmd=[verilator, "--version"], check=True, report=report, log_file=None, timeout=60
    ).strip()
    if report.failed:
        report.end("Verilator version check failed")
    report.add_context({"verilator": version})
    report.success("Prerequisites OK")

    env_vars = {
        "CVA6_REPO_DIR": str(repo_dir),
        "TARGET_CFG": target,
        "HPDCACHE_DIR": str(repo_dir / "core" / "cache_subsystem" / "hpdcache"),
    }
    verilator_cmd = [
        verilator,
        "--build",
        "-j",
        str(jobs),
        *(["-DN_OBI_60X"] if target == PROBE_TARGET else []),
        "--no-timing",
        str(repo_dir / "verilator_config.vlt"),
        "-f",
        str(repo_dir / "config" / "target" / target / "Flist.cva6"),
        "-f",
        str(repo_dir / FLIST),
        "--unroll-count",
        "256",
        "-Wall",
        "-Werror-PINMISSING",
        "-Werror-IMPLICIT",
        "-Wno-fatal",
        "-Werror-USERFATAL",
        "-Wno-PINCONNECTEMPTY",
        "-Wno-ASSIGNDLY",
        "-Wno-DECLFILENAME",
        "-Wno-UNUSED",
        "-Wno-UNOPTFLAT",
        "-Wno-BLKANDNBLK",
        "-Wno-style",
        "-CFLAGS",
        "-std=c++17 -DN_OBI_60X" if target == PROBE_TARGET else "-std=c++17",
        "--cc",
        "--top-module",
        TOP,
        "--threads-dpi",
        "none",
        "--Mdir",
        str(elab_dir),
        "-O3",
        "--exe",
        str(repo_dir / DRIVER),
    ]

    report.step("LAUNCH VERILATOR")
    log_file = elab_dir / "compilation.log"
    (elab_dir / "verilator.version").write_text(version + "\n", encoding="utf-8")
    (elab_dir / "compilation.command").write_text(
        shlex.join(verilator_cmd) + "\n", encoding="utf-8"
    )
    run_cmd(
        cmd=verilator_cmd,
        check=True,
        report=report,
        cwd=repo_dir,
        env=env_vars,
        error_patterns=[r"^%Error"],
        warning_patterns=[r"^%Warning"],
        log_file=log_file,
        timeout=1800,
    )
    report.analyze_log(
        log_file,
        name="compilation.log analysis",
        error_patterns=[r"^%Error"],
        warning_patterns=[r"^%Warning"],
    )
    if report.failed:
        report.end("Verilator build failed")
    _check_path(repo_dir, binary, report)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        report.error_exit(f"Executable model {binary.name} not generated")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    report.success(f"{binary.name} generated, sha256 {digest}")

    _check_path(repo_dir, elab_dir / MANIFEST_NAME, report)
    write_manifest(
        elab_dir,
        BUILD_RECIPE,
        {"target": target, "top": TOP, "binary_sha256": digest},
        report=report,
    )
    if _expected_model_digest(elab_dir, target, report) != digest:
        report.error_exit("Could not verify the written OBI build manifest")
    report.log("Generated files", [str(p.relative_to(repo_dir)) for p in (binary, log_file)])
    report.end("Completed")


def _elf_image(elf_path, report):
    """
    Loadable segments of an RV32 ELF as 32-bit little-endian words of the
    testbench memory, and its tohost symbol. Bytes past p_filesz up to
    p_memsz are zero; a segment outside the memory is an error.
    """
    words = {}
    segments = []
    with elf_path.open("rb") as f:
        elf = ELFFile(f)
        hdr = elf.header
        if (
            elf.elfclass != 32
            or not elf.little_endian
            or hdr["e_machine"] != "EM_RISCV"
            or hdr["e_type"] != "ET_EXEC"
        ):
            report.error_exit(
                f"{elf_path.name}: expected a little-endian RV32 executable, got "
                f"class {elf.elfclass} {hdr['e_machine']} {hdr['e_type']}",
                env=True,
            )
        entry = hdr["e_entry"]
        for seg in elf.iter_segments():
            if seg["p_type"] != "PT_LOAD" or seg["p_memsz"] == 0:
                continue
            base, filesz, memsz = seg["p_paddr"], seg["p_filesz"], seg["p_memsz"]
            if base < MEM_BASE or base + memsz > MEM_BASE + MEM_BYTES:
                report.error_exit(
                    f"segment 0x{base:x}+0x{memsz:x} outside the testbench memory "
                    f"0x{MEM_BASE:x}+0x{MEM_BYTES:x}"
                )
            data = seg.data()[:filesz] + bytes(memsz - filesz)
            for i, byte in enumerate(data):
                addr = base + i - MEM_BASE
                word = words.setdefault(addr >> 2, [0, 0, 0, 0])
                word[addr & 3] = byte
            flags = seg["p_flags"]
            segments.append(
                {
                    "paddr": f"0x{base:08x}",
                    "filesz": filesz,
                    "memsz": memsz,
                    "flags": "".join(
                        c
                        for c, bit in (("R", P_FLAGS.PF_R), ("W", P_FLAGS.PF_W), ("X", P_FLAGS.PF_X))
                        if flags & bit
                    ),
                }
            )
        symtab = elf.get_section_by_name(".symtab")
        tohost = None
        if symtab is not None:
            for sym in symtab.iter_symbols():
                if sym.name == "tohost":
                    tohost = sym["st_value"]
    if not segments:
        report.error_exit(f"{elf_path.name}: no loadable segment")
    return words, segments, entry, tohost


def _write_hex(words, hex_file):
    "$readmemh image: @<word index> then one 32-bit word per line"
    lines = []
    previous = None
    for index in sorted(words):
        if previous is None or index != previous + 1:
            lines.append(f"@{index:x}")
        b = words[index]
        lines.append(f"{b[3]:02x}{b[2]:02x}{b[1]:02x}{b[0]:02x}")
        previous = index
    hex_file.write_text("\n".join(lines) + "\n", encoding="ascii")


@app.command()
def verilator_obi_probe_run(
    target: str = typer.Option(
        PROBE_TARGET, "--target", "-t", help="OBI target: cv32a60x only"
    ),
    test_name: str = typer.Option(
        ...,
        "--testname",
        "-n",
        help="Cook-compiled test name",
        autocompletion=autocompletion_testname_compiled,
    ),
    max_cycles: int = typer.Option(
        200000, "--max-cycles", help="Cycles without tohost before the run fails"
    ),
    sim_timeout: int = typer.Option(300, "--sim-timeout", help="Wall clock limit (s)"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Errors only"),
):
    """
    Run one sw-compile program on the selected target's OBI probe testbench
    """
    report = RecipeReport(
        "verilator-obi-probe-run",
        title="VERILATOR OBI PROBE RUN",
        context={"target": target, "test_name": test_name, "max_cycles": max_cycles},
        quiet=quiet,
    )
    repo_dir = Path.cwd()
    _check_target(target, report)
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", test_name)
        or test_name.lower() in (MANIFEST_NAME, REPORT_NAME)
    ):
        report.error_exit(f"Expected a single non-reserved Cook test name, got {test_name!r}", env=True)
    with _probe_lock(repo_dir, report):
        _run_model(repo_dir, target, test_name, max_cycles, sim_timeout, report)


def _bound_run(cmd, cwd, token, digest, elf, image, report, timeout):
    """Linux candidate only. Bind exec to the measured file and wait for that child."""
    import signal
    import stat
    import subprocess

    def measured(path):
        _check_path(Path.cwd(), path, report)
        s = path.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != os.getuid():
            report.error_exit("Unsafe probe evidence", env=True)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    binary = Path(cmd[0])
    pre = [measured(p) for p in (binary, elf, cwd / "elf_image.hex")]
    if pre != [digest, image["elf_sha256"], image["hex_sha256"]]:
        report.error_exit("Input changed before launch", env=True)
    if any(os.path.lexists(cwd / n) for n in ("obi_bus.log", "preload.hex")):
        report.error_exit("Unexpected bus log", env=True)
    with binary.open("rb") as model, (cwd / "obi_probe.log").open("xb") as out, \
            (cwd / "driver.stderr").open("xb") as err:
        fd = model.fileno()
        if hashlib.sha256(model.read()).hexdigest() != digest:
            report.error_exit("Model file descriptor changed", env=True)
        proc = subprocess.Popen(
            cmd, cwd=cwd, executable=f"/proc/self/fd/{fd}", pass_fds=(fd,),
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            report.error_exit("Private model timed out", env=True)
        if os.fstat(fd) != binary.stat() or not os.path.samestat(os.fstat(fd), binary.stat()):
            report.error_exit("Model path changed", env=True)
        model.seek(0)
        if hashlib.sha256(model.read()).hexdigest() != digest:
            report.error_exit("Model changed in place", env=True)
        out.write((cwd / "driver.stderr").read_bytes())
    if rc != 0:
        report.error(f"Command failed ({rc})")
    if pre != [measured(p) for p in (binary, elf, cwd / "elf_image.hex")]:
        report.error_exit("Input changed during launch", env=True)
    record = {
        "token": token, "pid": proc.pid, "parent": os.getpid(), "rc": rc,
        "cmd": cmd, "cwd": str(cwd), "inputs": pre,
        "logs": {n: measured(cwd / n) for n in ("obi_probe.log", "obi_bus.log", "driver.stderr", "preload.hex")},
    }
    with (cwd / "launch.json").open("x") as f:
        json.dump(record, f)


def _run_model(repo_dir, target, test_name, max_cycles, sim_timeout, report):
    build_root = repo_dir / "build" / target
    compile_dir = build_root / "compile" / test_name
    elab_dir = build_root / "elab" / ELAB_NAME
    sim_dir = build_root / "simulation" / ELAB_NAME / test_name
    elf = compile_dir / f"{test_name}.elf"
    binary = elab_dir / f"V{TOP}"
    for path in (elf, compile_dir / MANIFEST_NAME, binary, elab_dir / MANIFEST_NAME):
        _check_path(repo_dir, path, report)
    _prepare_output(repo_dir, sim_dir, report)

    report.step("Check prerequisites")
    require_prerequisite(
        elf,
        f"compiled software for test '{test_name}'",
        f"./cook.py sw-compile -t {target} -c <toolchain> --out {test_name} <sources>",
        report=report,
    )
    require_prerequisite(
        binary, "OBI probe model", f"./cook.py verilator-obi-probe-comp -t {target}", report
    )
    compile_manifest = read_manifest(compile_dir, report)
    if not isinstance(compile_manifest, dict) or compile_manifest.get("recipe") != "sw-compile":
        report.error_exit("Missing or invalid sw-compile manifest", env=True)
    sw_options = compile_manifest.get("options")
    if not isinstance(sw_options, dict) or (
        sw_options.get("target") != target or sw_options.get("test_name") != test_name
    ):
        report.error_exit("Software manifest has the wrong target or test name", env=True)
    expected_digest = _expected_model_digest(elab_dir, target, report)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        report.error_exit(f"Invalid OBI model executable: {binary}", env=True)
    model_digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    model_identity = {
        "model": str(binary.relative_to(repo_dir)),
        "model_sha256": model_digest,
        "manifest_model_sha256": expected_digest,
    }
    report.add_context(model_identity, table="Model identity")
    if model_digest != expected_digest:
        report.error_exit("Actual OBI model SHA-256 differs from the build manifest", env=True)
    report.success("Prerequisites OK")

    # ==========================================================
    # PRELOAD IMAGE
    # ==========================================================
    report.step("ELF preload image")
    elf_digest = hashlib.sha256(elf.read_bytes()).hexdigest()
    words, segments, entry, tohost = _elf_image(elf, report)
    manifest_tohost = (get_manifest_option(compile_manifest, "symbols") or {}).get("tohost")
    if tohost is None:
        report.error_exit(f"{elf.name}: no tohost symbol")
    if manifest_tohost is None or int(str(manifest_tohost), 16) != tohost:
        report.error_exit(
            f"tohost of the ELF (0x{tohost:x}) differs from the sw-compile manifest "
            f"({manifest_tohost})"
        )
    if entry != MEM_BASE:
        report.error_exit(f"entry 0x{entry:x} is not the boot address 0x{MEM_BASE:x}")
    hex_file = sim_dir / "elf_image.hex"
    _write_hex(words, hex_file)
    image = {
        "elf": str(elf.relative_to(repo_dir)),
        "elf_sha256": elf_digest,
        "entry": f"0x{entry:08x}",
        "tohost": f"0x{tohost:08x}",
        "segments": segments,
        "words": len(words),
        "hex_sha256": hashlib.sha256(hex_file.read_bytes()).hexdigest(),
        **model_identity,
    }
    (sim_dir / "elf_image.json").write_text(json.dumps(image, indent=2) + "\n")
    report.add_context(image, table="Preload")
    report.success(f"ELF sha256 {elf_digest}, {len(segments)} segment(s), tohost 0x{tohost:x}")

    # ==========================================================
    # SIMULATION
    # ==========================================================
    report.step("LAUNCH SIMULATION")
    log_file = sim_dir / "obi_probe.log"
    bus_log = sim_dir / "obi_bus.log"
    sim_cmd = [
        str(binary),
        f"+elf_hex={hex_file}",
        f"+tohost_addr={tohost:x}",
        f"+bus_log={bus_log}",
        f"+max_cycles={max_cycles}",
    ]
    if target == PROBE_TARGET:
        capture_id = os.urandom(16).hex()
        sim_cmd.extend([
            f"+n_run={capture_id}", f"+n_target={target}", f"+n_case={test_name}",
            f"+n_model={model_digest}", f"+n_elf={elf_digest}",
            f"+n_hex={image['hex_sha256']}",
        ])
    failed_before = report.failed
    if os.getenv("OBI_BOUND") == "1":
        sim_cmd.append(f"+n_readback={sim_dir / 'preload.hex'}")
        _bound_run(sim_cmd, sim_dir, capture_id, model_digest, elf, image, report, sim_timeout)
    else:
        run_cmd(
            cmd=sim_cmd,
            check=True,
            report=report,
            cwd=sim_dir,
            error_patterns=[r"(\*\*\* FAILED \*\*\*|^%Error|ERROR)"],
            warning_patterns=[r"(^%Warning)"],
            highlight_patterns=[r"\*\*\* SUCCESS \*\*\*"],
            log_file=log_file,
            timeout=sim_timeout,
        )
    run_failed = report.failed and not failed_before

    # ==========================================================
    # VERDICT
    # ==========================================================
    # A pass needs the exit code 0 of the driver, its SUCCESS line, no
    # failure marker, and the store to tohost in the bus log.
    report.step(f"Run {test_name}")
    text = log_file.read_text(encoding="utf-8", errors="replace")
    bus = bus_log.read_text(encoding="utf-8", errors="replace") if bus_log.exists() else ""
    tohost_writes = re.findall(r"store tohost raw=0x([0-9a-f]+)", bus)
    fetches = len(re.findall(r" fetch A ", bus))
    loads = len(re.findall(r" load  A ", bus))
    stores = len(re.findall(r" store A ", bus))
    report.metric(
        "OBI bus",
        {
            "fetch address phases": fetches,
            "load address phases": loads,
            "store address phases": stores,
            "tohost raw": ", ".join(f"0x{v}" for v in tohost_writes) or "none",
        },
    )
    cycles = re.search(r"\*\*\* (?:SUCCESS|FAILED) \*\*\*.* after (\d+) cycles", text)
    if cycles:
        report.set_label(f"{int(cycles.group(1)) / 1000:.2f} kCycles")
    failures = [m for m in ("*** FAILED ***", "ERROR", "%Error") if m in text]
    if failures:
        report.error(f"{test_name}: failure marker(s): " + ", ".join(failures))
    elif run_failed:
        report.error(f"{test_name}: the run did not complete, see above")
    elif "*** SUCCESS *** (tohost = 0)" not in text:
        report.error(f"{test_name}: missing successful tohost result")
    elif tohost_writes != ["00000001"] or fetches == 0:
        report.error(f"{test_name}: no store of 1 to tohost or no fetch in {bus_log.name}")
    else:
        report.success(f"{test_name}: tohost = 1 stored by the DUT on the OBI store bus")

    write_manifest(
        sim_dir,
        "verilator-obi-probe-run",
        {"target": target, "test_name": test_name, "elf_sha256": elf_digest},
        report=report,
    )
    report.log(
        "Generated files",
        [str(p.relative_to(repo_dir)) for p in (log_file, bus_log, hex_file) if p.exists()],
    )
    report.end("Completed")

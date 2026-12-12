# SPDX-License-Identifier: Apache-2.0
"""Run the frozen DUT's real Cook recipes; validate their evidence on Ubuntu."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

import yaml


TARGET = "profile_rvi20u32"
NAME = "sim_rtl_verilator_obi_probe"
BUILD = Path("build") / TARGET
ELAB = BUILD / "elab" / NAME
MODEL = ELAB / "Vcva6_obi_probe_tb"
CASES = {
    # Exact same ELF, generated hex, and original Mac sw-compile manifest.
    "rv32i-selfcheck-pass": (
        "848c3d8606bd0cd60430d154975ecb0c4e334ec081a179e11cfd9b3f0e9bbe54",
        "906cfdf3bb4584d980be0afd1e0ee065476577bec8f24c36df629328c7f4d236",
        "ee40a2848aa9eb2af43c7dc46f7dfaea5967c2865dd430e1977f8b215531fbb5",
    ),
    "rv32i-selfcheck-fail": (
        "aed155bc5554813d9be97736e78efd850c3dc0572f01aaaa1471b4d7d6b84a76",
        "38ba433f3302d3174c94d200c17009f6dbea424661dfc5e0118fb347393b0aeb",
        "a1a324d7b5c00b0ee930d70be0e4c8354ae64f528c42cf54a64fa96b943b53ef",
    ),
    "rv32i-unsupported-access": (
        "bcb7e0cba61c13cb514c77f76e548f91412a969717e30845d9f1d249e912b9f5",
        "7c3a75bc566fd5dbcf2f933c5165d4ce84b86d75b409c1927757c82ae3bb9239",
        "201feb11e820f1f9b1f93af31ac5965082dd13e91bb5cbe788b9fff1dde43078",
    ),
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_yaml(path):
    return yaml.safe_load(path.read_text())


def record(out, item):
    print(json.dumps(item, sort_keys=True), flush=True)
    with (out / "events.jsonl").open("a") as f:
        f.write(json.dumps(item, sort_keys=True) + "\n")


def invoke(out, name, args, trace=False):
    cmd = ["./cook.py", *args]
    if trace:
        # Keep the actual driver's exit separately from Cook's exit (both red
        # cases yield child 2 and Cook 1). One file per PID avoids interleaving.
        cmd = ["strace", "-ff", "-qq", "-s", "512", "-e", "trace=execve,exit_group",
               "-o", str(Path(os.environ["RUNNER_TEMP"]) / f"{name}.pid"), *cmd]
    record(out, {"step": name, "argv": cmd})
    with (out / f"{name}.log").open("w") as log:
        proc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=False)
    record(out, {"step": name, "cook_rc": proc.returncode})
    return proc.returncode


def driver_exit(out, name):
    marker = f'execve("{MODEL.resolve()}",'
    codes = []
    for path in Path(os.environ["RUNNER_TEMP"]).glob(f"{name}.pid.*"):
        text = path.read_text()
        exec_lines = [line for line in text.splitlines()
                      if line.startswith(marker) and line.endswith("= 0")]
        if exec_lines:
            exits = [line for line in text.splitlines() if line.startswith("exit_group(")]
            (out / f"{path.name}.driver.log").write_text("\n".join(exec_lines + exits) + "\n")
            codes.extend(int(n) for n in re.findall(r"^exit_group\((\d+)\)", text, re.M))
    require(len(codes) == 1, f"{name}: expected exactly one observed model exit, got {codes}")
    return codes[0]


def required_files(directory, *names):
    for name in names:
        path = directory / name
        require(path.is_file() and path.stat().st_size > 0, f"missing or empty evidence: {path}")


def data_transfers(bus, name):
    """Match each accepted data address to its in-order response on that port."""
    requests = {"load": [], "store": []}
    responses = {"load": [], "store": []}
    tohost = []
    last_cycle = -1
    for line in bus.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[1] not in requests:
            continue
        cycle, port, phase = int(fields[0]), fields[1], fields[2]
        require(cycle >= last_cycle, "out-of-order data bus log")
        last_cycle = cycle
        if phase in ("W", "V"):
            continue
        if phase == "tohost":
            require(port == "store" and len(fields) == 4, "malformed tohost marker")
            tohost.append((cycle, int(fields[3].removeprefix("raw="), 16)))
            continue
        if phase == "A":
            fmt = (r"r (0x[\da-f]+) be=([01]{4})" if port == "load" else
                   r"w (0x[\da-f]+) be=([01]{4}) wdata=(0x[\da-f]+)")
            match = re.fullmatch(fmt, " ".join(fields[3:]))
            require(match, f"invalid {port} address phase")
            word = int(match[3], 16) if port == "store" else None
            requests[port].append((cycle, int(match[1], 16), int(match[2], 2), word))
        else:
            require(phase == "R", f"unknown {port} phase {phase}")
            fmt = r"rdata=(0x[\da-f]+) err=([01])" if port == "load" else r"err=([01])"
            match = re.fullmatch(fmt, " ".join(fields[3:]))
            require(match, f"invalid {port} response")
            index = len(responses[port])
            require(index < len(requests[port]) and requests[port][index][0] < cycle,
                    f"{port} response without an earlier outstanding request")
            word = int(match[1], 16) if port == "load" else requests[port][index][3]
            responses[port].append((cycle, word, int(match.groups()[-1])))
    complete = {}
    for port in requests:
        require(len(requests[port]) == len(responses[port]), f"missing {port} response")
        # address, byte enable, transaction data, response error
        complete[port] = [(req[1], req[2], rsp[1], rsp[2])
                          for req, rsp in zip(requests[port], responses[port])]
    if name == "rv32i-unsupported-access":
        require(complete["load"] == [(0x80100000, 15, 0, 1)]
                and not complete["store"] and not tohost, "wrong out-of-range transaction")
        return None
    ok = name == "rv32i-selfcheck-pass"
    raw = 1 if ok else 5
    loads = [(0x80002000, 15, 0xC0DEF00D, 0), (0x80002040, 15, 0x5A5AC3C3, 0)]
    if ok:
        loads.extend([(0x80002044, 15, 0x0F1E2D3C, 0), (0x80002048, 15, 0x1122A544, 0)])
    stores = [(0x80002040, 15, 0x5A5AC3C3, 0), (0x80002044, 15, 0x0F1E2D3C, 0),
              (0x80002049, 2, 0x0000A500, 0), (0x80001000, 15, raw, 0)]
    require(complete["load"] == loads and complete["store"] == stores,
            "unexpected self-check load/store data or response")
    for store, load in zip(requests["store"], requests["load"][1:]):
        require(store[0] < load[0], "readback before write")
    final_issue = requests["store"][-1][0]
    require(tohost == [(final_issue, raw)], "tohost marker does not match the final store")
    return responses["store"][-1][0]


def validate_case(name, model_sha, cook_rc, driver_rc):
    directory = BUILD / "simulation" / NAME / name
    required_files(directory, "cook_report.yml", "cook_manifest.yml", "elf_image.hex",
                   "elf_image.json", "obi_bus.log", "obi_probe.log")
    compiled = BUILD / "compile" / name
    required_files(compiled, f"{name}.elf", "cook_manifest.yml")
    report = read_yaml(directory / "cook_report.yml")
    metadata = json.loads((directory / "elf_image.json").read_text())
    context = report["context"]
    bus = (directory / "obi_bus.log").read_text()
    log = (directory / "obi_probe.log").read_text()
    elf_sha, image_sha, compile_manifest_sha = CASES[name]
    require(sha(compiled / f"{name}.elf") == elf_sha
            and sha(compiled / "cook_manifest.yml") == compile_manifest_sha,
            "actual software input differs from the frozen files")
    manifest = read_yaml(directory / "cook_manifest.yml")
    require(manifest["recipe"] == "verilator-obi-probe-run" and manifest["options"] == {
        "target": TARGET, "test_name": name, "elf_sha256": elf_sha,
    }, "wrong simulation manifest")
    require(report["recipe"] == "verilator-obi-probe-run", "missing OBI run report")
    require(context["target"] == TARGET and context["cva6_hier"] == "obi"
            and context["test_name"] == name, "wrong target/hierarchy/program")
    for item in (metadata, context):
        require(item["model"] == str(MODEL)
                and item["model_sha256"] == item["manifest_model_sha256"] == model_sha,
                "model identity mismatch")
        require(item["elf_sha256"] == elf_sha and item["hex_sha256"] == image_sha,
                "ELF or preload identity mismatch")
        require(item["entry"] == "0x80000000" and item["tohost"] == "0x80001000",
                "ELF entry/tohost mismatch")
    require(sha(directory / "elf_image.hex") == image_sha, "actual hex differs")
    address = re.findall(r"^\d+ (fetch|load|store)\s+A ", bus, re.M)
    final_ack = data_transfers(bus, name)
    raw = re.findall(r"^\d+ store tohost raw=0x([0-9a-f]+)$", bus, re.M)
    wait = bus.count("req held, gnt low")
    require(address.count("fetch") > 0 and wait > 0, "missing fetch/grant-stall evidence")
    counts = re.search(r"driver: OBI address phases fetch (\d+) load (\d+) store (\d+), "
                       r"testbench errors (\d+)", log)
    require(counts and tuple(map(int, counts.groups()[:3])) ==
            tuple(address.count(phase) for phase in ("fetch", "load", "store")),
            "bus phases differ from the driver")
    ok = name == "rv32i-selfcheck-pass"
    require(cook_rc == (0 if ok else 1) and driver_rc == (0 if ok else 2),
            f"unexpected Cook/driver exit {cook_rc}/{driver_rc}")
    require(report["status"] == ("pass" if ok else "fail")
            and report["fail_kind"] == (None if ok else "test"), "wrong Cook verdict")
    cycles = re.search(r"DUT cycles after reset (\d+)", log)
    require(cycles and int(cycles[1]) > 0, "missing DUT cycles")
    if name == "rv32i-unsupported-access":
        require(not raw and "raw tohost value written by the DUT" not in log
                and counts[4] == "1" and int(cycles[1]) == 2000, "unexpected timeout result")
        require("*** FAILED *** (obi-probe: no tohost write within 2000 cycles)" in log
                and not address.count("store") and address.count("load") == 1,
                "expected one load and no store")
    else:
        raw_word, code = ("00000001", 0) if ok else ("00000005", 2)
        require(raw == [raw_word] and f"0x{raw_word}, decoded code {code}" in log
                and f"wdata 0x{raw_word} be 1111" in log
                and f"memory word at tohost 0x{raw_word}" in log, "tohost provenance")
        require(counts[4] == "0" and "err=1" not in bus, "unexpected bus error")
        verdict = "SUCCESS" if ok else "FAILED"
        require(f"*** {verdict} *** (tohost = {code}) after {cycles[1]} cycles" in log,
                "driver verdict")
        drained = re.search(r"cycle (\d+): store responses drained", log)
        require(drained and final_ack < int(drained[1]) < int(cycles[1]),
                "tohost store response missing before completion")
    return {"case": name, "cook_rc": cook_rc, "driver_rc": driver_rc, "raw_tohost": raw,
            "cycles": int(cycles[1]), "fetch": address.count("fetch"), "load": address.count("load"),
            "store": address.count("store"), "tohost_ack_cycle": final_ack, "request_wait": wait,
            "response_wait": bus.count("rvalid held, rready low"),
            "model_sha256": model_sha, "elf_sha256": elf_sha, "hex_sha256": image_sha}


def check_target_files():
    root = Path.cwd()
    targets = root / "config" / "target"
    selected = targets / TARGET
    expected = [selected / "Flist.cva6", root / "verif/tb/obi_probe/Flist.obi_probe"]
    argv = shlex.split((ELAB / "compilation.command").read_text())
    flists = [Path(arg) for i, arg in enumerate(argv) if i and argv[i - 1] == "-f"]
    require(flists == expected, "wrong target or testbench filelist in build command")
    # Verilator lists the files it actually read as S records. The target filelist
    # delegates to core/Flist.cva6, where TARGET_CFG selects rtl_cfg_pkg.sv.
    deps = ELAB / f"{MODEL.name}__verFiles.dat"
    sources = {Path(shlex.split(line)[-1]) for line in deps.read_text().splitlines()
               if line.startswith("S ")}
    config_sources = {f for f in sources if f.parent.parent == targets
                      and f.name in ("Flist.cva6", "rtl_cfg_pkg.sv")}
    require(config_sources == {expected[0], selected / "rtl_cfg_pkg.sv"},
            "Verilator source evidence selects a different target")
    require({expected[1], root / "core/Flist.cva6", root / "core/cva6_example_obi.sv"} <= sources,
            "missing OBI DUT or filelist among actual Verilator inputs")


def check_software_manifest(path, name):
    doc = read_yaml(path)
    options = doc["options"]
    assembly = "rv32i_unsupported_access.S" if name.endswith("-access") else "rv32i_selfcheck.S"
    defines = ["SELFCHECK_NEGATIVE"] if name.endswith("-fail") else []
    require(doc["recipe"] == "sw-compile" and options["target"] == TARGET
            and options["test_name"] == name and options["march"] == "rv32i"
            and options["mabi"] == "ilp32"
            and options["linker_file"] == f"config/target/{TARGET}/link.ld"
            and options["src_files"] == [f"verif/tests/custom/cook_rv32i_selfcheck/{assembly}"]
            and options["preprocessor_directives"] == defines, "wrong software build provenance")


def validate_build(rc):
    required_files(ELAB, MODEL.name, "cook_manifest.yml", "cook_report.yml",
                   "compilation.command", "compilation.log", "verilator.version",
                   f"{MODEL.name}__verFiles.dat")
    check_target_files()
    report = read_yaml(ELAB / "cook_report.yml")
    require(rc == 0 and report["recipe"] == "verilator-obi-probe-comp"
            and report["status"] == "pass" and report["context"]["target"] == TARGET
            and report["context"]["cva6_hier"] == "obi",
            "model build failed")
    model_sha = sha(MODEL)
    manifest = read_yaml(ELAB / "cook_manifest.yml")
    require(manifest["recipe"] == "verilator-obi-probe-comp"
            and manifest["options"] == {"target": TARGET, "top": "cva6_obi_probe_tb",
                                        "binary_sha256": model_sha}, "invalid build identity")
    return model_sha


def main():
    out = Path(os.environ["EVIDENCE"])
    for name, (elf_sha, _, manifest_sha) in CASES.items():
        src = Path(__file__).parent / "inputs" / name
        dst = BUILD / "compile" / name
        dst.mkdir(parents=True)
        for fname, expected in ((f"{name}.elf", elf_sha), ("cook_manifest.yml", manifest_sha)):
            shutil.copyfile(src / fname, dst / fname)
            require(sha(dst / fname) == expected, f"{name}: wrong {fname}")
        check_software_manifest(dst / "cook_manifest.yml", name)
    rc = invoke(out, "build", ["verilator-obi-probe-comp", "-t", TARGET, "-j", "2"])
    required_files(out, "source.txt", "actual-dut.txt", "gitlinks.txt", "git-dependencies.log",
                   "pip-hashes.txt", "pip-freeze.txt", "riscv-pk.txt", "core-v-verif.patch",
                   "hpdcache.patch", "verilator-source.txt", "verilator-version.txt", "build.log")
    model_sha = validate_build(rc)
    record(out, {"model": str(MODEL), "model_sha256": model_sha})
    failed = []
    for name in CASES:
        args = ["verilator-obi-probe-run", "-t", TARGET, "-n", name]
        if name == "rv32i-unsupported-access":
            args += ["--max-cycles", "2000"]
        rc = invoke(out, name, args, trace=True)
        try:
            required_files(out, f"{name}.log")
            child = driver_exit(out, name)
            record(out, {"case": name, "driver_rc": child})
            require(sha(MODEL) == model_sha, "model changed between programs")
            record(out, validate_case(name, model_sha, rc, child))
        except (ValueError, KeyError, TypeError, OSError, yaml.YAMLError) as exc:
            failed.append(name)
            record(out, {"case": name, "error": str(exc)})
    require(not failed, f"Unverified programs: {failed}")


if __name__ == "__main__":
    main()

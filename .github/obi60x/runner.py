# SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
"""Single-job, private Linux candidate. No registration, publishing or score import."""
from collections import Counter
import ctypes
import hashlib
import select
import struct
import io
import json
import os
from pathlib import Path
import re
import shlex
import signal
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile

HERE = Path(__file__).absolute().parent
sys.path.insert(0, str(HERE))
import evidence as ev
from evidence import COMP, SIM, TARGET, TOP, need, digest, raw, plain, parse, exact

REPO = "AlexChenIC/cva6"
REF = "refs/heads/jchen/ci/stage3-p03-obi60x-smoke"
WF = ".github/workflows/cambridge-obi60x-smoke.yml"
PARENT = "bc70d82da186048a64b95060fb22f388895a2909"
TREE = "89efde29ea6e314e0e645671d92d5aea7d27c1e8"
CP = "/usr/bin/python3.12"
PR = "sim_rtl_verilator_obi_probe"
LINK = "config/target/cv32a60x/link.ld"
OPTS = ["nostdlib", "nostartfiles", "static", "fuse-ld=lld"]
LABEL = "probe-llvm18"
CONFIG = """probe-llvm18:
  TOOLS_PATH: "/usr/lib/llvm-18"
  CLANG: "clang"
  GCC:
  OBJDUMP: "llvm-objdump"
  NM: "llvm-nm"
  TARGET_TOOLCHAIN: "riscv32-unknown-elf"
"""
LIMIT = 760

IDS = ("C1", "C2", "C3b", "C3", *ev.ORIGINALS)
PREVIOUS = "84e08046dbcd8a294bcb54687fdf4cc64f4e89b0"
PREVIOUS_TREE = "b775a39b016bbb758d064ff81ff6fce6e02e4b72"
IS_FIRST = False
ZERO = "0"*40
REPO_ID = "1128911372"
EXPECTED = {"C1": (0, 0, "pass", 1, 0), "C2": (2, 1, "fail", 5, 2),
            "C3": (2, 1, "fail", None, None), "C3b": (2, 1, "fail", None, None)}
EXPECTED.update(dict.fromkeys(ev.ORIGINALS,EXPECTED["C1"]))
ISA = "rv32imc_zicsr_zifencei_zba_zbb_zbs_zbc_zcb"


def hex_digest(s, length=64):
    return type(s) is str and s!="0"*length and bool(re.fullmatch("[0-9a-f]{%d}" % length, s))


def identity(env):
    for k, v in {"GITHUB_EVENT_NAME": "push", "GITHUB_REPOSITORY": REPO, "GITHUB_REF": REF,
                 "GITHUB_REPOSITORY_ID": REPO_ID, "GITHUB_RUN_ATTEMPT": "1",
                 "AB_RUNNER": "github-hosted", "RUNNER_OS": "Linux",
                 "RUNNER_ARCH": "X64", "GITHUB_ACTIONS": "true",
                 "AB_WORKFLOW": f"{REPO}/{WF}@{REF}",
                 "AB_CREATED": "true" if IS_FIRST else "false",
                 "AB_BEFORE": ZERO if IS_FIRST else PREVIOUS}.items():
        need(env.get(k) == v, "route")
    head, rid = env["GITHUB_SHA"], env["GITHUB_RUN_ID"]
    need(hex_digest(head, 40) and head not in (PARENT, PREVIOUS, ZERO) and
         head == env["AB_LAUNCHER"] == env["AB_AFTER"] and
         re.fullmatch("[1-9][0-9]{0,18}", rid), "identity")
    return head, int(rid)


def initial():
    return dict(schema="ab.obi60x.1", repo=REPO, repo_id=REPO_ID, ref=REF,
                target=TARGET, workflow=WF, event="push", base=PARENT, base_tree=TREE,
                required_parent=PREVIOUS, parent_tree=PREVIOUS_TREE, actual_parent=None,
                source_sha=None, actual_checkout=None, tree=None, launcher_sha=None,
                run_id=None, attempt=None, model_sha256=None, dut_sha=None,
                status="INCOMPLETE", first_error=None, build="NOT_RUN", tools={},
                stages=[], steps=[], writers_stopped=False, release_credit=False,
                originals={k:"NOT_RUN" for k in ev.ORIGINALS},
                cases=[dict(id=k, expected=list(EXPECTED[k]), executed=False,
                            raw_verdict="NOT_RUN", expectation_met=False,
                            evidence_status="NOT_RUN", reason="not_started") for k in IDS])


def batch(doc):
    rows = doc["cases"]
    need([r["id"] for r in rows] == list(IDS), "selection")
    done = [r for r in rows if r["executed"] is True]
    need(done == rows[:len(done)], "sequence")
    for row in done:
        need(row["source_sha"] == doc["source_sha"] == doc["actual_checkout"] ==
             doc["launcher_sha"] == doc["dut_sha"] and row["tree"] == doc["tree"] and
             row["model_sha256"] == doc["model_sha256"] and exact(row["attempt"], 1)
             and exact(doc["attempt"], 1) and exact(row["run_id"], doc["run_id"]) and
             hex_digest(row["elf_sha256"]) and hex_digest(row["model_sha256"]), "mixed_identity")
    unique=[r for r in done if r["id"]!="hello-world-stall"]
    need(len({r["elf_sha256"] for r in unique})==len(unique),"duplicate_elf")
    # These are two run names for exactly one program. Independently compile
    # and require the same image, not just similar output or termination.
    if len(done)!=len(unique):
        both=[r for r in done if r["id"] in ev.HELLO]
        need(len(both)==2 and both[0]["id"]!=both[1]["id"] and
             all(both[0][k]==both[1][k] for k in ("elf_sha256","hex_sha256","preprocessed_sha256","readback_sha256"))
             and both[0]["capture_sha256"]!=both[1]["capture_sha256"],"an_pair")
    return len(done)


def finish_controls(doc):
    need(batch(doc)==len(IDS) and doc["writers_stopped"] is True and not doc["first_error"] and
         doc["actual_parent"]==PREVIOUS and doc["checkout_after"]==doc["source_sha"]
         and doc["checkout_tree_after"]==doc["tree"] and doc["build"]=="CHECKED"
         and exact(doc["build_rc"],0) and exact(doc["cook_dependencies_rc"],0) and
         doc["stages"] == [dict(name=k,status="CHECKED") for k in BUDGET], "incomplete")
    for row in doc["cases"]:
        key, obs = row["id"], row["observation"]
        got = (row["driver_rc"],row["cook_rc"],row["cook_status"],obs["raw_tohost"],obs["decoded"])
        need(row["expectation_met"] is (key != "C3") and exact(row["sw_rc"],0) and
             all(exact(v,w) for v,w in zip(got, EXPECTED[key])) and
             row["raw_verdict"] == ("PASS" if key=="C1" or key in ev.ORIGINALS else "FAIL") and
             row["compiler"]["all_zero"] is True and obs["useful_fetch"]>0 and
             row["compiler"]["git_prefix"]["count"]==6 and row["compiler"]["git_prefix"]["all_zero"] is True and
             row["launch_pid_verified"] is True and
             all(hex_digest(row[label+"_sha256"]) for label in
                 ("launch.json","driver.stderr","obi_probe.log","obi_bus.log","cook_report.yml",
                  "hex","readback","capture")), "control_gate")
        if key in ("C3", "C3b"):
            need(obs["cycles"]==2000 and obs["error_address"]==ev.BAD and obs["cause"]==5
                 and obs["fault_pc"]==ev.BASE+4 and obs["requests"][2]==0 and
                 obs["load_fault_cycle"]>=obs["load_err_cycle"], "error_chain")
            need(obs["reset_vector_verified"] is True and obs["requests"][1] == 1 and obs["fault_events"] == 1 and obs["err"] == 1
                 and not obs["ordered_stores"] and obs["data_queues_empty"], "error_chain")
            if key == "C3b":
                need(row.get("resident_dump_words") == 17 and not obs["regression_only"]
                     and not obs["vector_illegal_events"] and not obs["compressed_highs"]
                     and obs["vector_returns"] >= obs["vector_issues"] >= obs["vector_commits"] >= 2
                     and obs["load_fault_cycle"] < obs["first_vector"] < obs["last_vector"]
                     and max(obs["max_resident_gap"], 1999 - obs["last_vector"]) < 32,
                     "resident_path")
            else:
                need(row.get("legacy_rejection") == "trap" and row.get("regression_hit") is True
                     and obs["regression_only"] and obs["vector_illegal_events"] > 0
                     and obs["compressed_highs"] > 0 and not obs["vector_commits"], "legacy_missing")
        if key in ev.FIVE:
            count,ops={"ADD":(37,52),"BEQ":(20,39),"JAL":(2,2),"LW":(18,24),"SW":(22,34)}[key]
            need(row["selection"]=="rv32ui-p-"+key.lower() and row["run_key"]==row["selection"]+"_0"
                 and obs["passed_body"] is True and [p[0] for p in obs["points"]]==list(range(2,count+2))
                 and sum(p[1] for p in obs["points"])==obs["operations"]==len(obs["operation_pc"])==ops
                 and obs["err"]==0 and obs["data_queues_empty"] and row["compiler"]["pid_tree_and_waits"] is True
                 and hex_digest(row["compiler"]["input_set_sha256"]) and hex_digest(row["preprocessed_sha256"])
                 and row["compiler"]["archive_count"]==0 and doc["originals"][key]=="MATCHED","al_gate")
        if key in ev.HELLO:
            need(obs["formatted_bytes"]==16 and obs["tls_digest"]==digest(b"0: Hello World !")
                 and obs["request_stalls"]>0 and obs["data_counts"]==obs["requests"][1:],"an_hello")
            if key=="hello-world-stall":
                prev=next(x for x in doc["cases"] if x["id"]=="hello-world")["observation"]
                need(obs["request_stalls"]>prev["request_stalls"] and obs["cycles"]>prev["cycles"],"an_stall")
        if key in ev.AN:
            need(row["selection"]==key and row["run_key"]==key+"_0" and
                 obs["passed_body"] is True and obs["retired"]>0 and obs["comparison_count"]>0 and
                 hex_digest(obs["execution_digest"]) and obs["err"]==0 and obs["data_queues_empty"] and
                 row["compiler"]["pid_tree_and_waits"] is True and hex_digest(row["compiler"]["input_set_sha256"])
                 and hex_digest(row["preprocessed_sha256"]) and row["compiler"]["archive_count"]==0
                 and doc["originals"][key]=="MATCHED","an_gate")
    need(len({r["capture_sha256"] for r in doc["cases"]})==len(IDS),"mixed_identity")
    doc["status"]="AN_DIRECTED_MATCHED"


BENDER = ".github/workflows/bender-up-to-date.yml"
BENDER_PAIR = ('728690ca88584384a0ee62a1418bbfa6755068e5b46c66db094005950339889f', 'c6833fd95feaf1a46a1fb86564a1642698041c685fb6633fcde2d983a7891fa0')
LOCK_PATH = ".github/obi60x/lock.json"
PATHS = frozenset([
    ".github/obi60x/evidence.py", ".github/obi60x/lock.json",
    ".github/obi60x/runner.py", ".github/obi60x/test_evidence.py", WF,
    "flows/recipes/verilator_obi_probe.py", "verif/tb/obi_probe/Flist.obi_probe",
    "verif/tb/obi_probe/cva6_obi_probe_main.cpp", "verif/tb/obi_probe/cva6_obi_probe_port.sv",
    "verif/tb/obi_probe/cva6_obi_probe_tb.sv", "verif/tb/obi_probe/n_observe.svh",
    "verif/tb/obi_probe/n_taps.sv", "verif/tests/custom/cook_rv32i_selfcheck/rv32i_selfcheck.S",
    "verif/tests/custom/cook_rv32i_selfcheck/rv32i_unsupported_access.S",
    "verif/tests/custom/cook_rv32i_selfcheck/rv32i_obi_fault_resident.S",
])


def expected_delta(lock, lock_sha):
    # A lock never contains its own hash. The enclosing tree and the entire
    # table (including lock_sha) must also be compared by the outside reviewer.
    addition = {**lock["probe"], **lock["ci_sources"], WF: lock["workflow"], LOCK_PATH: lock_sha}
    need(set(addition) == PATHS and len(PATHS) == 15 and len(lock["probe"]) == 10
         and len(lock["ci_sources"]) == 3 and all(hex_digest(v) for v in addition.values()), "allowlist")
    rows = {k: ("A", "100644", None, v) for k, v in addition.items()}
    need(lock["bender_change"] is not None, "bender_contract")
    if lock["bender_change"] is not None:
        need(BENDER_PAIR is not None and lock["bender_change"] == dict(path=BENDER, status="M", mode="100644",
             before=BENDER_PAIR[0], after=BENDER_PAIR[1]), "bender_contract")
        rows[BENDER] = ("M", "100644", *BENDER_PAIR)
    return rows


def verify_direct(rows):
    need(rows == ['M\t.github/obi60x/evidence.py', 'M\t.github/obi60x/lock.json', 'M\t.github/obi60x/runner.py', 'M\t.github/obi60x/test_evidence.py', 'M\t.github/workflows/bender-up-to-date.yml', 'M\t.github/workflows/cambridge-obi60x-smoke.yml'], "delta")


def name_status(entries):
    return [entries[k][0]+"\t"+k for k in sorted(entries)]


def git_oid(kind, payload):
    raw_header = kind.encode("ascii")+b" "+str(len(payload)).encode("ascii")+b"\0"
    return hashlib.sha1(raw_header+payload).hexdigest()


def verify_owner(root, key, doc):
    dev, ino = private_dir(root)
    need((dev,ino)==key and raw(root,root/".owner",256)==
         f"{doc['source_sha']} {doc['run_id']} 1 {dev} {ino}\n".encode(), "private_owner")


def annotate(step, payload):
    # Publish only a reviewed diagnostic class and optional source location.
    for pattern,code in ((rb"^%Error", "VERILATOR_ERROR"),
                         (rb"fatal error:", "TOOL_FATAL"),
                         (rb"error: ", "TOOL_ERROR"),
                         (rb"^fatal: ", "GIT_FATAL"),
                         (rb"^make(?:\[\d+\])?: \*\*\*", "MAKE_ERROR")):
        m=re.search(pattern,payload,re.M)
        if m:
            step["diagnostic"]=code
            line=payload[m.start():].split(b"\n",1)[0]
            step["diagnostic_sha256"]=digest(line)
            loc=re.search(rb"\b(cva6_obi_probe_(?:tb|port)\.sv|n_taps\.sv|n_observe\.svh|cva6_obi_probe_main\.cpp):([0-9]{1,6})",line)
            if loc:
                step["probe_source"]=loc[1].decode("ascii")
                step["line"]=int(loc[2])
            break

def secure_components(p):
    for parent in reversed(p.parents):
        s = parent.lstat()
        need(stat.S_ISDIR(s.st_mode) and s.st_uid == 0 and not s.st_mode & 0o022, "host_parent")


def alias_trace(alias):
    # Resolve each component explicitly. Reject loops and writable parent directories.
    p, tail, chain = Path("/"), list(Path(alias).parts[1:]), []
    while tail:
        part = tail.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            need(p != Path("/"), "alias_escape")
            p = p.parent
            continue
        child = p/part
        s = child.lstat()
        need(s.st_uid == 0, "alias_owner")
        if stat.S_ISLNK(s.st_mode):
            target = Path(os.readlink(child))
            need(len(chain) < 16, "alias_loop")
            chain.append((str(child), str(target), s.st_dev, s.st_ino))
            p = Path("/") if target.is_absolute() else p
            tail = list(target.parts[1:] if target.is_absolute() else target.parts) + tail
        else:
            need(not s.st_mode & 0o6022 and (not tail or stat.S_ISDIR(s.st_mode)), "alias_mode")
            p = child
    need(Path(alias).resolve(strict=True) == p, "host_alias")
    return str(p), chain


def locked(path, pin, tool):
    p = Path(path)
    secure_components(p)
    before = p.lstat()
    need(stat.S_ISREG(before.st_mode) and before.st_uid == 0 and 0 < before.st_size < 512 << 20
         and not before.st_mode & 0o6022 and (not tool or os.access(p, os.X_OK)), "host_mode")
    with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as f:
        start = os.fstat(f.fileno())
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
        stop = os.fstat(f.fileno())
    attrs = lambda s: (s.st_dev, s.st_ino, s.st_uid, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    need(attrs(before) == attrs(start) == attrs(stop) == attrs(p.lstat()), "host_race")
    if pin is not None:
        need(h.hexdigest() == pin, "host_bytes")
    return h.hexdigest()


def verify_host(lock, software):
    contract = lock["host_contract"]
    need(len(lock["host"]) == 36 and len(lock["aliases"]) == 12 and
         set(contract["files"]) == set(lock["host"]), "host_inventory")
    count = 0
    for k, pin in lock["host"].items():
        decl = contract["files"][k]
        if (decl["stage"] == "software") != software:
            continue
        names = [name for name, dst in lock["aliases"].items() if dst == k]
        start = {a: alias_trace(a) for a in names}
        locked(k, pin, decl["role"] == "tool")
        for a in names:
            need(start[a][0] == k and start[a] == alias_trace(a), "host_alias")
        count += 1
    need(count == (8 if software else 28), "host_inventory")


# Linux experimental profile. The signed / independently measured profile
# above stays separate. No input path, env flag or CLI knob supplies a verdict.
LLVM = "/usr/lib/llvm-18/bin/"
BIN = "/usr/bin/"
VERSIONS = {
    "python": ([CP, "--version"], r"Python (3\.12\.3)\b"),
    "git": ([BIN+"git", "--version"], r"git version (2\.56\.1)\b"),
    "gcc": ([BIN+"gcc", "-dumpfullversion"], r"^(13\.3\.0)$"),
    "cxx": ([BIN+"g++", "-dumpfullversion"], r"^(13\.3\.0)$"),
    "cpu": ([BIN+"g++", "-dumpmachine"], r"^(x86_64-linux-gnu)$"),
    "ld": ([BIN+"ld", "--version"], r"GNU ld .*?\b(2\.42)\b"),
    "size": ([BIN+"size", "--version"], r"GNU size .*?\b(2\.42)\b"),
    "strace": ([BIN+"strace", "--version"], r"strace -- version (6\.8)\b"),
    "clang": ([LLVM+"clang", "--version"], r"clang version (18\.1\.3)\b"),
    "riscv32": ([LLVM+"clang", "--print-targets"], r"(?m)^\s*(riscv32)\s+-"),
    "lld": ([LLVM+"ld.lld", "--version"], r"LLD (18\.1\.3)\b"),
    "objdump": ([LLVM+"llvm-objdump", "--version"], r"LLVM version (18\.1\.3)\b"),
    "nm": ([LLVM+"llvm-nm", "--version"], r"LLVM version (18\.1\.3)\b"),
}
# Stage ceilings are additionally subject to one monotonic 760-second deadline.
BUDGET = dict(host=70, checkout=245, fixed_materials=160, cook_dependencies=70,
              verilator=730, build=710, control_tools=35, C1=145, C2=145, C3b=145, C3=145, **dict.fromkeys(ev.ORIGINALS,145))


def safe_atom(value):
    if type(value) is str and re.fullmatch(r"[a-zA-Z0-9._+~:-]{1,70}", value):
        return value
    return "UNKNOWN"


def precondition(tools, item, expected, actual, label):
    if not exact(expected, actual):
        tools["difference"] = dict(item=item, expected=safe_atom(str(expected)),
                                   actual=safe_atom(str(actual)))
        raise ValueError(label)


def platform_check(lock, observed, tools, inventory=False):
    want = lock["host_contract"]["platform"]
    image = observed["ImageVersion"]
    tools.update(profile="EXPERIMENTAL", full_bootstrap_proved=False, signer_approved=False,
                 independence="NOT_PROVED", strict_mode="UNVERIFIED", image=safe_atom(image),
                 reference_image=want["ImageVersion"], image_drift=image != want["ImageVersion"],
                 image_os=safe_atom(observed["ImageOS"]), inventory_only=inventory)
    for k in ("kernel", "machine", "distro", "python", "uid_zero", "isolated", "no_site"):
        precondition(tools, k, want[k], observed[k], "platform")
    if not inventory:
        precondition(tools, "runner", "github-hosted", observed["runner"], "platform")
        need(type(image) is str and re.fullmatch(r"[0-9]{8}\.[0-9]{1,4}\.[0-9]{1,5}", image), "image_metadata")
        precondition(tools, "ImageOS", "ubuntu24", observed["ImageOS"], "platform")
    for k, v in (("abi", "cpython-312-x86_64-linux-gnu"), ("pointer_bits", 64),
                 ("little_endian", True), ("clean_env", True), ("actual_python", True),
                 ("linux_os", True), ("same_user", True)):
        precondition(tools, k, v, observed[k], "host_abi")
    tools["abi"] = observed["abi"]


def local_platform():
    import sysconfig
    release = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines()
                   if "=" in line and not line.startswith("#"))
    ubuntu = release.get("ID", "").strip('"') == "ubuntu"
    version = release.get("VERSION_ID", "").strip('"')
    bad = ("LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH", "PYTHONHOME", "PYTHONPATH")
    return dict(kernel=os.uname().sysname, machine=os.uname().machine, runner=os.environ.get("AB_RUNNER"),
                ImageVersion=os.environ.get("ImageVersion"), ImageOS=os.environ.get("ImageOS"),
                distro=("Ubuntu " if ubuntu else "other-")+version, python="%s.%s" % sys.version_info[:2],
                uid_zero=os.geteuid() == 0, same_user=os.geteuid() == os.getuid(),
                isolated=bool(sys.flags.isolated), no_site=bool(sys.flags.no_site),
                linux_os=sys.platform == "linux", pointer_bits=ctypes.sizeof(ctypes.c_void_p)*8,
                little_endian=sys.byteorder=="little", abi=sysconfig.get_config_var("SOABI"),
                actual_python=os.path.samefile("/proc/self/exe", CP) and sys.implementation.name=="cpython",
                clean_env=not any(os.environ.get(k) for k in bad) and not os.path.lexists("/etc/ld.so.preload"))


def stable(s):
    return (s.st_dev,s.st_ino,s.st_nlink,s.st_uid,s.st_gid,s.st_mode,
            s.st_size,s.st_mtime_ns,s.st_ctime_ns)


def package_file(p):
    secure_components(p)
    before=p.lstat()
    need(before.st_uid==0 and stat.S_ISREG(before.st_mode) and before.st_nlink==1 and
         not before.st_mode & 0o022 and 0<before.st_size<=32<<20, "package_file")
    with os.fdopen(os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC),"rb") as f:
        opened=os.fstat(f.fileno())
        b=f.read(before.st_size+1)
        after=os.fstat(f.fileno())
    # atime alone can change on an otherwise stable read.
    need(len(b)==before.st_size and
         stable(before)==stable(opened)==stable(after)==stable(p.lstat()), "package_file")
    return b.decode("utf8")


def packages(status):
    out = {}
    for stanza in status.split("\n\n"):
        row = dict(l.split(": ",1) for l in stanza.splitlines()
                   if l.startswith(("Architecture: ", "Package: ", "Version: ", "Status: ")))
        if row.get("Status") != "install ok installed" or row.get("Architecture") not in ("all","amd64"):
            continue
        name = row["Package"]
        need(name not in out, "package_duplicate")
        out[name] = [row["Version"], row["Architecture"]]
    return out


def measure_files(lock, tools):
    files, aliases = lock["host"], lock["aliases"]
    decl = lock["host_contract"]["files"]
    need(len(files)==36 and set(files)==set(decl) and len(aliases)==12 and
         set(aliases.values()) <= set(files), "host_inventory")
    db = packages(package_file(Path("/var/lib/dpkg/status")))
    result, chains, owners = {}, {}, {}
    tools.update(host="SCANNING", measured=result, aliases=chains, packages=owners)
    for path, pin in sorted(files.items()):
        name, desc = path.rsplit("/", 1)[-1], decl[path]
        key = desc["deb"]
        need(re.fullmatch(r"[a-z0-9+.-]+", key), "host_package")
        actual, arch = db.get(key, ("MISSING", None))
        precondition(tools, name+".deb", desc["version"], actual, "host_package")
        listed = [Path("/var/lib/dpkg/info")/(key+suffix+".list") for suffix in ("", ":amd64")]
        found = [p for p in listed if p.is_file()]
        precondition(tools, name+".owner", True, len(found)==1 and
                     path in package_file(found[0]).splitlines(), "host_package")
        owners[key] = [actual, arch]
        try:
            got = locked(path, None, desc["role"]=="tool")
        except (ValueError, OSError):
            precondition(tools, name, pin, "MISSING_OR_UNSAFE", "host_bytes")
        precondition(tools, name, pin, got, "host_bytes")
        result[name] = got
    need(len(result)==36, "host_inventory")
    for alias, target in sorted(aliases.items()):
        key = alias.rsplit("/",1)[-1]
        try:
            dest, chain = alias_trace(alias)
            stable = bool(chain) and (dest, chain) == alias_trace(alias)
        except (OSError, ValueError, RuntimeError):
            dest, stable = "MISSING", False
        precondition(tools, key+".alias", target.rsplit("/",1)[-1],
                     dest.rsplit("/",1)[-1] if stable and dest == target else "MISSING_OR_OTHER", "host_alias")
        chains[key] = [dest.rsplit("/",1)[-1], digest(json.dumps(chain).encode())]
    need(len(chains)==12, "host_inventory")
    tools["host"] = "PINNED_FILES_AND_DEB"


def check_tool_output(k, text, tools):
    match = re.search(VERSIONS[k][1], text.strip())
    if not match:
        # Keep a version token or a fingerprint, never diagnostics or paths.
        numbers = re.search(r"\b[0-9]{1,4}\.[0-9]{1,4}(?:\.[0-9]{1,5})?\b", text)
        tools["difference"] = dict(item=k, expected="LOCKED_VERSION_OR_TARGET",
            actual=numbers.group() if numbers else digest(text.encode()))
        raise ValueError("tool_version")
    tools.setdefault("versions", {})[k] = match[1]


def validate_rtlib(text, root):
    need(re.fullmatch(r"[^\r\n\x00]*\n?",text), "rtlib_query")
    name = text.strip()
    if not name:
        return digest(b"")
    need(re.fullmatch(r"/[a-zA-Z0-9/.+_-]+/libclang_rt\.builtins(?:-riscv32)?\.a", name)
         and ".." not in Path(name).parts and str(Path(name)) == name
         and (name.startswith("/usr/lib/llvm-18/") or name.startswith("/usr/lib/clang/")),
         "rtlib_query")
    # These three controls require no external archive. No reviewed RISC-V
    # builtins are supplied. Do not mask an existing archive or alter Cook.
    try:
        os.lstat(name)
    except FileNotFoundError:
        pass
    else:
        raise ValueError("rtlib_unapproved")
    return digest(name.encode())


def loaded_host(lock):
    # This is a snapshot of the launcher, not a proof of every descendant's loader graph.
    mappings = {}
    for line in Path("/proc/self/maps").read_text().splitlines():
        pieces=line.split(None,5)
        if len(pieces)!=6 or "x" not in pieces[1] or not pieces[5].startswith("/"):
            continue
        p=Path(pieces[5])
        need(str(p).startswith(("/usr/lib/","/usr/bin/")) and str(p)==str(p.resolve(strict=True))
             and p.stat().st_ino==int(pieces[4]), "host_mapping")
        if str(p) not in mappings:
            mappings[str(p)] = locked(p,lock["host"].get(str(p)),False)
    need(CP in mappings and "/usr/lib/x86_64-linux-gnu/libc.so.6" in mappings
         and "/usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2" in mappings, "host_mapping")
    return dict(total=len(mappings), pinned=sum(k in lock["host"] for k in mappings),
                observation_sha256=digest(json.dumps(mappings, sort_keys=True).encode()))


def probe_capabilities(candidate):
    # This code runs only on the proposed Linux job. First check a private child,
    # then repeat the inherited restriction after the runner has called offline().
    trace = candidate.root/"capability.trace"
    check = """import errno,os,socket,sys
s=open('/proc/self/status').read().splitlines()
assert any(x.split()==['NoNewPrivs:', '1'] for x in s)
assert any(x.split()==['Seccomp:', '2'] for x in s)
try:
    socket.socket()
except OSError as e:
    assert e.errno==errno.EPERM
else:
    raise SystemExit(4)
print('NETWORK_DENIED')
"""
    launch = """import os,subprocess,sys
sys.path.insert(0,sys.argv[1])
import runner
runner.offline()
with open(runner.CP, 'rb') as exe:
    fd=exe.fileno()
    cmd=[runner.CP,'-ISB','-c',sys.argv[2]]
    p=subprocess.Popen(cmd,executable='/proc/self/fd/'+str(fd),pass_fds=(fd,))
    assert p.wait(timeout=6)==0
"""
    out, _ = candidate.call([BIN+"strace","-f","-s","256","-o",str(trace),
                             "-e","trace=execve,wait4,exit_group","--",CP,"-ISB","-c",
                             launch,str(HERE),check], 13, candidate.root, capture=True)
    s = raw(candidate.root, trace, 65536).decode("ascii")
    need(out == "NETWORK_DENIED" and 'execve("/proc/self/fd/' in s and "wait4(" in s and
         "exit_group(0)" in s and "+++ exited with 0 +++" in s and
         not re.search(r"exit_group\([1-9]", s), "capability")
    candidate.doc["tools"]["capability"] = dict(private_fd=True, strace=True, child_seccomp=True,
                                                 trace_sha256=digest(s.encode()))
    return check


def inventory_linux(candidate, inventory=False):
    tools, lock = candidate.doc["tools"], candidate.lock
    platform_check(lock, local_platform(), tools, inventory)
    measure_files(lock, tools)
    tools["launcher_mappings"] = loaded_host(lock)
    tools["lock_sha256"] = digest((HERE/"lock.json").read_bytes())
    for k, (cmd, _) in VERSIONS.items():
        need(cmd[0] in lock["host"] or cmd[0] in lock["aliases"], "unlocked_tool")
        out, _ = candidate.call(cmd, 6, candidate.root, capture=True)
        check_tool_output(k, out, tools)
    query = lock["host_contract"]["commands"]["C1"]["query"]
    fq=[v.replace("-march=rv32i","-march="+ISA) for v in query]
    need(all(x["query"] == (fq if k in ev.ORIGINALS else query)
             for k,x in lock["host_contract"]["commands"].items()),"rtlib_query")
    extra,_=candidate.call(fq,6,candidate.root,capture=True)
    tools["five_rtlib_sha256"]=validate_rtlib(extra,candidate.root)
    text, _ = candidate.call(query, 6, candidate.root, capture=True)
    tools["rtlib_absent_path_sha256"] = validate_rtlib(text, candidate.root)
    need(not os.path.lexists(LLVM+"size") and not os.path.lexists(LLVM+"git"), "size_shadow")
    candidate.deny_check = probe_capabilities(candidate)
    tools["host"] = "EXPERIMENTAL_MATCH"


def process_owner():
    # Linux only. Adopt orphaned grandchildren across new sessions. Never
    # enumerate unrelated processes or send a signal by process-group number.
    libc = ctypes.CDLL(None, use_errno=True)
    state = ctypes.c_int()
    need(libc.prctl(36, 1, 0, 0, 0)==0 and libc.prctl(37, ctypes.byref(state), 0, 0, 0)==0
         and state.value==1 and hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
         "private_owner")
    os.close(os.pidfd_open(os.getpid()))
    return children()


def children():
    ids = Path("/proc/self/task/"+str(os.getpid())+"/children").read_text().split()
    need(all(k.isdecimal() and int(k)>1 for k in ids), "private_owner")
    return [int(k) for k in ids]


VL_MAKE = ["/usr/bin/make", "-C", "src", "-j2", "opt", "VL_NOOPT=1"]


MAKE_STATES = {
    "direct_state": ("pending", "zero", "nonzero", "signal", "timeout", "unknown"),
    "child_state": ("unchecked", "none", "zero", "pending_zero", "expired",
                    "nonzero", "signal", "unknown", "ownership", "bounds", "residual"),
    "cleanup_state": ("unneeded", "stopped", "unconfirmed"),
}


def check_wait(step, tool_make, command_end):
    if not tool_make:
        need(not children(), "process_leak")
        return
    rc = step["rc"]
    step["direct_state"] = ("unknown" if type(rc) is not int else
                            "signal" if rc < 0 else "nonzero" if rc else "zero")
    if step["direct_state"] != "zero":
        try:
            step["adopted"] = len(children())
        except Exception:
            step["adopted"] = None
        raise ValueError("verilator_make")

    # One shared grace interval, never an extension of the command or stage.
    # Only the private subreaper's direct children can be waited on.
    step["child_state"] = "ownership"
    start = time.monotonic()
    stop = min(command_end, start + 0.250)
    pending = children()
    step["adopted"] = len(pending)
    if len(set(pending)) != len(pending) or len(pending) > 64:
        step["child_state"] = "bounds"
        raise ValueError("process_leak")
    deferred = False

    def before_stop():
        now = time.monotonic()
        if not start <= now < stop:
            step["child_state"] = "expired"
            raise ValueError("process_leak")
        return stop - now

    for pid in pending:
        before_stop()
        step["child_state"] = "ownership"
        need(type(pid) is int and pid > 1, "private_owner")
        handle = os.pidfd_open(pid)
        try:
            for _ in range(52):
                step["child_state"] = "ownership"
                need(pid in children(), "private_owner")
                before_stop()
                step["child_state"] = "unknown"
                got, status = os.waitpid(pid, os.WNOHANG)
                need(type(got) is int and type(status) is int, "process_leak")
                if got == 0:
                    need(status == 0, "process_leak")
                    deferred = True
                    time.sleep(min(0.005, before_stop()))
                    continue
                need(got == pid and 0 <= status <= 65535, "process_leak")
                if os.WIFSIGNALED(status):
                    step["child_state"] = "signal"
                    raise ValueError("process_leak")
                need(os.WIFEXITED(status), "process_leak")
                if os.WEXITSTATUS(status) != 0:
                    step["child_state"] = "nonzero"
                    raise ValueError("process_leak")
                need(status == 0, "process_leak")
                before_stop()
                break
            else:
                step["child_state"] = "expired"
                raise ValueError("process_leak")
        finally:
            os.close(handle)
    step["child_state"] = "ownership"
    if children():
        step["child_state"] = "residual"
        raise ValueError("process_leak")
    before_stop()
    step["child_state"] = "pending_zero" if deferred else "zero" if pending else "none"
    step["reaped_zero"] = len(pending)


def archive_revision(spec, script):
    need(spec["commit"] == "848d926ebd4addacacd294dc84e35d9d4ae8078c" and
         spec["version"] == "5.050" and spec["size"] == 6347117 and
         spec["sha256"] == "0e8e4243a98ca7d806a04b8cb19d5f0ed18a246da8f8f1725a075d5ee2e0964e" and
         digest(script) == "07c6e87bf0fbad4647d90165149297ef75e90f25a09a12ea5eb4b4528ddd523c",
         "verilator")
    return spec["commit"]


def verify_revision(rev, header):
    need(header == ('static const char* const DTVERSION_rev = "' + rev + '";\n').encode("ascii"),
         "verilator")


def make_failure(candidate, step, log):
    # Failure path only. Never copy unfinished or free-form messages.
    if step.get("writers_stopped") is not True:
        return
    verify_owner(candidate.root, candidate.owner, candidate.doc)
    need(not children(), "process_leak")
    blob = bounded_log(candidate.root, log, 32 << 20)
    step["output"] = digest(blob)
    annotate(step, blob)
    for token, label in ((b"File size limit exceeded", "FILE_LIMIT"),
                         (b"File too large", "FILE_SIZE"),
                         (b"No space left on device", "SPACE"),
                         (b"Killed", "KILLED"),
                         (b"Permission denied", "PERMISSION"),
                         (b"Operation not permitted", "NOT_PERMITTED"),
                         (b"No such file or directory", "MISSING"),
                         (b"undefined reference", "LINK")):
        if token in blob:
            step["make_hint"] = label
            break
    for target in (b"V3PchAstMT.h.gch", b"V3PchAstNoMT.h.gch", b"verilator_bin"):
        if any(b"***" in line and target in line for line in blob.splitlines()):
            step["make_target"] = target.decode("ascii")
            break


def finish_owned():
    # A pidfd plus renewed proof of direct ancestry excludes PID reuse.
    until = time.monotonic()+4
    while time.monotonic() < until:
        group = children()
        if not group:
            return
        for pid in group:
            try:
                handle = os.pidfd_open(pid)
                try:
                    if pid in children() and not os.waitpid(pid,os.WNOHANG)[0]:
                        signal.pidfd_send_signal(handle,signal.SIGKILL)
                finally:
                    os.close(handle)
            except (ProcessLookupError, ChildProcessError):
                continue
        time.sleep(0.02)
    need(not children(), "cleanup_unconfirmed")


def bound_output():
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    limit = min(x for x in (512 << 20, soft, hard) if x >= 0)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))


def bound_software():
    # Pre-exec in the private strace child only, never on the runner or model.
    # Limit parallel software/linker activity without changing compiler flags.
    bound_output()
    allowed = os.sched_getaffinity(0)
    need(bool(allowed), "private_owner")
    chosen = {min(allowed)}
    os.sched_setaffinity(0, chosen)
    need(os.sched_getaffinity(0) == chosen, "private_owner")


def private_dir(root):
    st = root.stat()
    need(root.resolve(strict=True)==root and stat.S_ISDIR(st.st_mode)
         and st.st_uid==os.getuid() and st.st_mode & 0o077==0, "private_owner")
    return st.st_dev, st.st_ino


def bounded_log(root, path, limit):
    plain(root, path)
    need(path.stat().st_size <= limit, "log_size")
    with path.open("rb") as f:
        b = f.read(limit+1)
    need(len(b) == path.stat().st_size and len(b) <= limit, "log_size")
    return b


def offline():
    # Inherit a non-privileged, irreversible network restriction into Cook and all children.
    lib = ctypes.CDLL("/usr/lib/x86_64-linux-gnu/libseccomp.so.2.5.5")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x7fff0000))
    need(ctx.value, "offline")
    for api in (b"socket", b"connect", b"sendto", b"sendmsg", b"sendmmsg", b"io_uring_setup"):
        nr = lib.seccomp_syscall_resolve_name(api)
        need(nr >= 0 and lib.seccomp_rule_add(ctx, 0x50001, nr, 0) == 0, "offline")
    need(ctypes.CDLL(None).prctl(38,1,0,0,0)==0 and lib.seccomp_load(ctx) == 0, "offline")
    lib.seccomp_release(ctx)



# Exact declaration, repository identity, proposed transport, gitlink and root tree.
# The AB reviewer must independently accept these routes before a run. Nothing
# in a live response supplies a URL, revises a pin or authorizes another source.
TRANSPORTS = {
    "core/cache_subsystem/hpdcache": (
        "https://github.com/openhwgroup/cv-hpdcache.git",604651903,
        "https://github.com/openhwfoundation/cv-hpdcache.git",
        "84793b6b6729e889f042b9f96d8a3df907843029","1ae61348298f74513472ced418ea40ff6c11c3df"),
    "core/cvfpu": (
        "https://github.com/openhwgroup/cvfpu.git",149990255,
        "https://github.com/openhwfoundation/cvfpu.git",
        "355c388ed0899643d41194aed22d3bd2c09e84b3","05f2bf4d0d28ba79c607ea8a677feed62cd19c37"),
    "core/cvfpu/src/fpu_div_sqrt_mvp": (
        "https://github.com/pulp-platform/fpu_div_sqrt_mvp.git",None,
        "https://github.com/pulp-platform/fpu_div_sqrt_mvp.git",
        "86e1f558b3c95e91577c41b2fc452c86b04e85ac","c8629afd9629ef27838f933e1ea2542ab5b54382"),
    "verif/core-v-verif": (
        "https://github.com/openhwgroup/core-v-verif",224885491,
        "https://github.com/openhwfoundation/core-v-verif.git",
        "b137fd2518df92b5101c9229a59aee9d7bdf1e92","62af5be4f0c94f04d49fe9147a61510d46c3fa72")
}


def route_spec(path, declared, entry):
    need(path in TRANSPORTS, "undeclared")
    original, number, fixed, oid, tree = TRANSPORTS[path]
    need(declared==original and entry==dict(url=original,head=oid,tree=tree), "source_pin")
    need(number is not None or fixed==original, "unmapped")
    return number,fixed


def compare_repo(path, body):
    _, number, fixed, _, _ = TRANSPORTS[path]
    need(number is not None and type(body) is bytes and 0<len(body)<=131072,"source_identity")
    record=parse(body)
    name=fixed.removeprefix("https://github.com/").removesuffix(".git")
    org, slug=name.split("/")
    need(type(record) is dict and type(record.get("owner")) is dict and
         exact(record.get("id"),number) and record.get("full_name")==name and
         record.get("name")==slug and record["owner"].get("login")==org and
         record["owner"].get("type")=="Organization" and record.get("visibility")=="public" and
         record.get("private") is False and record.get("fork") is False and
         record.get("disabled") is False and record.get("archived") is False and
         record.get("clone_url")==fixed and record.get("html_url")==fixed[:-4] and
         record.get("url")=="https://api.github.com/repos/"+name, "source_identity")
    return dict(id=number, metadata_sha256=digest(body), approved_by_observation=False)


# Fixed classification only. No response text, addresses, headers, or
# credentials leave the process. This cannot authorize an identity.
META_FLAGS = frozenset("""
ok redirect auth refused absent limited server other location encoding
retry_hint exhausted reset_unavailable reset_le5 reset_le15 reset_le30 reset_le60 reset_later
""".split())


def metadata_view(x):
    if (type(x) is not dict or set(x) != META_FLAGS or
            not all(type(k) is str and type(v) is int and v in (0, 1)
                    for k, v in x.items()) or
            sum(x[k] for k in x if k.startswith("reset_"))!=1 or
            sum(x[k] for k in ("ok", "redirect", "auth", "refused", "absent",
                               "limited", "server", "other")) != 1):
        return {"incomplete": 1}
    return dict(x)


def metadata_failure(res):
    flags = dict.fromkeys(META_FLAGS, 0)
    status = res.status
    category = {200: "ok", 401: "auth", 403: "refused", 404: "absent", 429: "limited"}
    flags[category.get(status, "redirect" if 300 <= status < 400 else
                       "server" if 500 <= status < 600 else "other")] = 1
    flags["location"] = int(res.getheader("Location") is not None)
    flags["encoding"] = int(res.getheader("Content-Encoding") not in (None, "identity"))
    flags["retry_hint"] = int(res.getheader("Retry-After") is not None)
    flags["exhausted"] = int(res.getheader("X-RateLimit-Remaining") == "0")
    flags[reset_bucket(res)]=1
    return metadata_view(flags)


def reset_bucket(res):
    import time
    val=res.getheader("X-RateLimit-Reset")
    if type(val) is str and re.fullmatch(r"[1-9][0-9]{9}",val):
        dt=int(val)-int(time.time())
        if dt>0:
            return next((k for secs,k in ((300,"reset_le5"),(900,"reset_le15"),
                        (1800,"reset_le30"),(3600,"reset_le60")) if dt<=secs),"reset_later")
    return "reset_unavailable"


def repository_identity(path,number,deadline,doc):
    # Three fixed public repository metadata records only. No redirect, token,
    # URL substitution, retry, recursive HTTP object reader or archive fallback.
    import http.client
    need(number is not None and TRANSPORTS[path][1]==number, "source_pin")
    need(time.monotonic()<deadline, "deadline")
    conn=http.client.HTTPSConnection("api.github.com",timeout=min(12, max(1,deadline-time.monotonic())))
    try:
        conn.request("GET","/repositories/"+str(number),
                     headers={"User-Agent":"AB-cva6-obi-dependencies","Accept-Encoding":"identity"})
        with conn.getresponse() as res:
            try:
                need(res.status==200 and res.getheader("Location") is None and
                     res.getheader("Content-Encoding") in (None,"identity"), "metadata_endpoint")
            except ValueError:
                try:
                    doc["metadata_failure"] = metadata_failure(res)
                except Exception:
                    doc["metadata_failure"] = {"incomplete": 1}
                raise
            fields=res.headers.get_all("Content-Length",[])
            need(not fields or len(fields)==1 and fields[0].isdecimal() and
                 0<int(fields[0])<=131072 and not res.chunked, "metadata_length")
            payload=res.read(131073)
            need(time.monotonic()<deadline and (not fields or len(payload)==int(fields[0])),
                 "metadata_length")
            return compare_repo(path,payload)
    finally:
        conn.close()


class Fixed(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("redirect")


def download(x, host, deadline):
    need(x["url"].startswith("https://"+host+"/") and 0 < x["size"] < 16 << 20, "source")
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}), Fixed())
    need(deadline>time.monotonic(), "deadline")
    with op.open(x["url"], timeout=min(20,max(1,deadline-time.monotonic()))) as f:
        need(f.geturl() == x["url"] and f.status == 200, "redirect")
        chunks, total = [], 0
        while total<=x["size"]:
            need(time.monotonic()<deadline, "deadline")
            part=f.read1(min(x["size"]+1-total, 1<<18))
            if not part:
                break
            chunks.append(part)
            total+=len(part)
        blob=b"".join(chunks)
    need(len(blob) == x["size"] and digest(blob) == x["sha256"], "archive")
    return blob


def unpack(dst, name, data, exe=False):
    p = Path(name)
    need(not p.is_absolute() and p.parts and ".." not in p.parts and str(p) == name
         and p.suffix not in (".pth", ".pyc") and p.name not in ("sitecustomize.py", "usercustomize.py"),
         "member")
    plain(dst, dst/p, fresh=True)
    (dst/p).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (dst/p).open("xb") as f:
        f.write(data)
    if exe:
        (dst/p).chmod(0o700)


# AD uses only the pinned Ubuntu files in a private, non-installed prefix.
FLEX_PIN = "5a531245b548c483f38d5f6021a7010774655cb0ddcc966c4abafd6313a38696"
FLEX_EXE = "/usr/bin/flex"
FLEX_CXX = (LLVM+"clang", "--driver-mode=g++")
FLEX_HEADER = "usr/include/FlexLexer.h"
FLEX_INPUT = b"%option c++ noyywrap\n%%\n.   { return 1; }\n\\n  { return 2; }\n%%\n"


def flex_contract(spec):
    payload = (json.dumps(spec, ensure_ascii=False, sort_keys=True, indent=2,
                          allow_nan=False)+"\n").encode()
    need(digest(payload) == FLEX_PIN, "flex_contract")
    return spec


def flex_decoder(spec):
    # This additional host dependency is separate from the original 36 files.
    desc = flex_contract(spec)["decoder"]
    pkg = desc["package"]
    info = packages(package_file(Path("/var/lib/dpkg/status")))
    need(info.get(pkg) == [desc["version"], "amd64"], "flex_decoder")
    candidates = [Path("/var/lib/dpkg/info")/(pkg+s+".list") for s in ("", ":amd64")]
    listing, = [f for f in candidates if f.is_file()]
    path = desc["path"]
    need(path in package_file(listing).splitlines(), "flex_decoder")
    locked(path, desc["sha256"], False)
    lib = ctypes.CDLL(path)
    locked(path, desc["sha256"], False)
    call = lib.ZSTD_decompress
    call.argtypes = (ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t)
    call.restype = ctypes.c_size_t

    def decode(blob, size):
        need(type(size) is int and 0 < size <= 65536, "flex_tar")
        buf = ctypes.create_string_buffer(size)
        need(call(buf, size, blob, len(blob)) == size, "flex_tar")
        return buf.raw

    return decode


def flex_members(key, blob, spec, decode):
    p = flex_contract(spec)["packages"][key]
    need(len(blob) == p["size"] and digest(blob) == p["sha256"]
         and blob[:8] == b"!<arch>\n", "flex_archive")
    pos = 8
    selected = {}
    for part in ("debian-binary", "control.tar.zst", "data.tar.zst"):
        head = blob[pos:pos+60]
        need(len(head) == 60 and head[:16].rstrip(b" /") == part.encode()
             and head[58:] == b"\x60\n", "flex_archive")
        size = int(head[48:58])
        pos += 60
        need(0 < size <= len(blob)-pos, "flex_archive")
        body = blob[pos:pos+size]
        pos += size
        if size % 2:
            need(blob[pos:pos+1] == b"\n", "flex_archive")
            pos += 1
        if part == "debian-binary":
            need(body == b"2.0\n", "flex_archive")
            continue
        control = part.startswith("control.")
        length, expected = p["tar"]["control" if control else "data"]
        stream = decode(body, length)
        need(len(stream) == length and digest(stream) == expected, "flex_tar")
        want = {"./control": p["control_sha256"]} if control else p["files"]
        # The complete tar is pinned. No extractall, links, triggers or helpers.
        with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as tar:
            for name, pin in want.items():
                entry, = [f for f in tar if f.name == name]
                need(entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not entry.linkname
                     and 0 < entry.size <= 32768, "flex_member")
                payload = tar.extractfile(entry).read()
                need(len(payload) == entry.size and digest(payload) == pin, "flex_member")
                if control:
                    for field in ("Package: "+key, "Source: flex", "Architecture: amd64",
                                  "Version: "+p["version"], "Depends: "+p["depends"]):
                        need(field.encode() in payload.splitlines(), "flex_identity")
                else:
                    selected[name[2:]] = payload
    need(pos == len(blob), "flex_archive")
    return selected


def flex_header(root, prefix, spec):
    need(prefix == root/"flex-input", "flex_prefix")
    path = prefix/FLEX_HEADER
    pin = flex_contract(spec)["packages"]["libfl-dev"]["files"]["./"+FLEX_HEADER]
    header = raw(root, path, 8192)
    need(len(header) == 6893 and digest(header) == pin and b"class FlexLexer" in header,
         "flex_header")
    return path


def flex_dependencies(body, header):
    tokens = body.replace(b"\\\n", b" ").split()
    hits = [v for v in tokens if v.rsplit(b"/", 1)[-1] == b"FlexLexer.h"]
    need(hits == [os.fsencode(header)], "flex_include")
    return digest(body)


def flex_make_config(mk, include):
    lines = [b.strip() for b in mk.splitlines()]
    for line in ("CXX = "+" ".join(FLEX_CXX), "LEX = "+FLEX_EXE,
                 "CPPFLAGS += "+include, "CFG_CXXFLAGS_PCH_I = -include-pch",
                 "CPPFLAGS += -MMD"):
        need(lines.count(line.encode()) == 1, "flex_makefile")


def flex_probe(job, prefix, spec, record):
    where = job.root/"flex-check"
    plain(job.root, where, fresh=True).mkdir(mode=0o700)
    header = flex_header(job.root, prefix, spec)
    need(re.fullmatch(r"/[a-zA-Z0-9._/-]+", str(header)), "flex_prefix")
    include = "-I"+str(header.parent)
    for exe in (FLEX_EXE, FLEX_CXX[0]):
        locked(exe, job.lock["host"][exe], True)
    source = where/"check.l"
    with source.open("xb") as f:
        f.write(FLEX_INPUT)
    need(raw(job.root, source) == FLEX_INPUT, "flex_source")
    record.update(phase="generate", input_sha256=digest(FLEX_INPUT),
                  include_sha256=digest(include.encode()))
    rc, _ = job.call([FLEX_EXE, "-ocheck.cpp", "check.l"], 12, cwd=where, checked=False)
    record["flex_rc"] = rc
    need(exact(rc, 0), "flex_generate")
    cpp = raw(job.root, where/"check.cpp", 1 << 20)
    need(b"#include <FlexLexer.h>" in cpp, "flex_source")
    record.update(phase="compile", generated_sha256=digest(cpp))
    need(flex_header(job.root, prefix, spec) == header, "flex_header")
    args = [*FLEX_CXX, include, "-MD", "-MF", "check.d", "-c", "check.cpp", "-o", "check.o"]
    rc, _ = job.call(args, 25, cwd=where, checked=False)
    record["cxx_rc"] = rc
    need(exact(rc, 0), "flex_compile")
    obj = raw(job.root, where/"check.o", 2 << 20)
    need(obj[:6] == b"\x7fELF\x02\x01" and obj[16:20] == b"\x01\x00\x3e\x00", "flex_object")
    record.update(phase="dependency", object_sha256=digest(obj))
    dep = flex_dependencies(raw(job.root, where/"check.d", 2 << 20), header)
    need(flex_header(job.root, prefix, spec) == header, "flex_header")
    record.update(phase="probe_checked", probe_dep_sha256=dep)
    return include


def flex_setup(job, blobs):
    spec = flex_contract(job.lock["flex_inputs"])
    record = dict(phase="packages", spec_sha256=FLEX_PIN, verified={})
    job.doc["tools"]["flex"] = record
    need(set(blobs) == set(spec["packages"]), "flex_archive")
    decode = flex_decoder(spec)
    record["decoder_sha256"] = spec["decoder"]["sha256"]
    prefix = job.root/"flex-input"
    plain(job.root, prefix, fresh=True).mkdir(mode=0o700)
    for key in ("libfl2", "libfl-dev"):
        files = flex_members(key, blobs[key], spec, decode)
        for name, b in files.items():
            unpack(prefix, name, b)
            need(raw(job.root, prefix/name, 32768) == b, "flex_member")
        record["verified"][key] = digest(blobs[key])
    header = flex_header(job.root, prefix, spec)
    record["header_sha256"] = digest(raw(job.root, header))
    include = flex_probe(job, prefix, spec, record)
    return include, record


def materials(root, lock, deadline):
    site = root/"py"
    site.mkdir()
    for x in lock["wheels"].values():
        with zipfile.ZipFile(io.BytesIO(download(x, "files.pythonhosted.org", deadline))) as z:
            need(sum(m.file_size for m in z.infolist()) < 128 << 20, "wheel")
            for m in z.infolist():
                need(not stat.S_ISLNK(m.external_attr >> 16), "wheel_link")
                if not m.is_dir():
                    unpack(site, m.filename, z.read(m))
    v = lock["verilator"]
    dst = root/"verilator"
    dst.mkdir()
    with tarfile.open(fileobj=io.BytesIO(download(v, "codeload.github.com", deadline)), mode="r:gz") as tar:
        seen = 0
        for m in tar:
            first, _, tail = m.name.partition("/")
            need(first == "verilator-"+v["commit"], "source_root")
            if m.isdir() or m.issym() and [tail, m.linkname] in v["links"]:
                continue
            seen += m.size
            need(m.isfile() and seen <= v["uncompressed"], "source_member")
            unpack(dst, tail, tar.extractfile(m).read(), bool(m.mode & 0o111))
        need(seen == v["uncompressed"], "archive_size")
    for k, h in v["license_files"].items():
        need(digest(raw(root, dst/k)) == h, "license")
    return site, dst


def run_args(spec):
    return [SIM, "-t", TARGET, "-n", spec["key"], "--max-cycles", str(spec["limit"]),
            "--sim-timeout", "65"]



TESTROOT = "verif/tests/riscv-tests"
SUITES = ("https://github.com/riscv-software-src/riscv-tests.git", "https://github.com/riscv/riscv-test-env.git")
FIVE_OPTS = ["static", "mcmodel=medany", "fvisibility=hidden", "nostdlib", "nostartfiles",
             *["I"+TESTROOT+"/"+p for p in ("isa/macros/scalar/", "env/p/", "riscv-target/spike/")],
             "fuse-ld=lld"]


def fixed_sources(job, post):
    root, b, lock = job.root, job.base, job.lock["five"]
    for path, want in lock["base_files"].items():
        need(digest(raw(root,b/path))==want,"al_base")
    inventory={}
    for path,item in lock["files"].items():
        body=raw(root,b/TESTROOT/path)
        prefix="post_" if post else ""
        need(len(body)==item[prefix+"bytes"] and digest(body)==item[prefix+"sha256"] and
             git_oid("blob", body)==item[prefix+"blob"],"al_source")
        inventory[path]=digest(body)
    need(len(inventory)==25 and inventory["LICENSE"]==inventory["env/LICENSE"]==
         "43b7309213293b4323d65301a90e05472579abcd51feb260a850354bcb49ff8f","license")
    return ev.table(inventory)


def load_five(job):
    lock=job.lock["five"]
    b=job.base
    suite=b/TESTROOT
    info=job.doc["five_inputs"]=dict(pins=lock["pins"],trees=lock["trees"],engine="LLVM18_ENGINEERING",
                                     native_llvm22="NOT_RUN",phase="tests")
    for j,key in enumerate(("tests","env")):
        info["phase"]=key
        if j:
            need(job.g(suite,"ls-tree","HEAD","env")=="160000 commit "+lock["pins"]["env"]+"\tenv"
                 and job.g(suite,"config","--file",".gitmodules","--get","submodule.env.url")==SUITES[1],"gitlink")
        job.repo(suite/"env" if j else suite, SUITES[j], lock["pins"][key], lock["trees"][key])
    info["before"]=fixed_sources(job,False)
    for j,path in enumerate(lock["patch_order"]):
        info["phase"]="patch"+str(j+1)
        folder=suite/"env" if j else suite
        # The top-level -dirty annotation is metadata. Pin the gitlink and patch env itself next.
        body=raw(job.root,b/path).decode()
        if not j:
            marker="Subproject commit "+lock["pins"]["env"]
            need(("-"+marker+"\n+"+marker+"-dirty\n") in body,"gitlink")
        job.g(folder,"apply","--whitespace=nowarn","--exclude=env",str(b/path))
        names=sorted(n[4:] if j else n for n,item in lock["files"].items() if item["patch"]==path)
        need(len(names)==(4 if j else 6) and
             sorted(job.g(folder,"diff","--ignore-submodules=all","--name-only").splitlines())==names,"al_patch")
    info.update(after=fixed_sources(job,True),phase="checked")
    need(not os.path.exists(suite/"riscv-target/spike"), "al_extra")
    rows=raw(job.root,b/"verif/tests/base_rv32_p.yaml").decode().splitlines()
    for k in ev.FIVE:
        spec=job.lock["controls"][k]
        x=spec["line"]-1
        need(spec["selector"]=="rv32ui-p-"+k.lower() and spec["iteration"]==0 and
             spec["key"]==spec["selector"]+"_0" and
             rows.count("  - test: "+spec["selector"])==1 and
             rows[x:x+4]==["  - test: "+spec["selector"],"    iterations: 1","    <<: *common_test_config",
                           "    asm_tests: "+spec["source"].replace("verif/tests","<path_var>")],"selection")


ABI_FILES={'stdint.h': '#pragma once\ntypedef __SIZE_TYPE__ size_t;\ntypedef __UINTPTR_TYPE__ uintptr_t;\ntypedef __INTPTR_TYPE__ intptr_t;\ntypedef unsigned char uint8_t;\ntypedef signed char int8_t;\ntypedef unsigned short uint16_t;\ntypedef short int16_t;\ntypedef unsigned int uint32_t;\ntypedef int int32_t;\ntypedef unsigned long long uint64_t;\ntypedef long long int64_t;\n#define NULL ((void*)0)\n', 'string.h': '#pragma once\n#include <stdint.h>\nvoid *memcpy(void *,const void *,size_t);\nvoid *memset(void *,int,size_t);\nint strcmp(const char *,const char *);\nchar *strcpy(char *,const char *);\nsize_t strlen(const char *);\nsize_t strnlen(const char *,size_t);\n', 'stdarg.h': '#pragma once\ntypedef __builtin_va_list va_list;\n#define va_start __builtin_va_start\n#define va_end __builtin_va_end\n#define va_arg __builtin_va_arg\n', 'stdio.h': '#pragma once\n#include <stdint.h>\nint printf(const char *,...);\nint sprintf(char *,const char *,...);\nint putchar(int);\nint puts(const char *);\n', 'limits.h': '#define CHAR_BIT __CHAR_BIT__\n', 'sys/signal.h': '#define SIGABRT 6\n', 'abi.c': '// Verification-side RV32I ABI support for the formatter in common/syscalls.c.\n// Unsigned 64-bit shift and subtract. No input/output or firmware endpoints.\ntypedef unsigned long long u64;\nstatic u64 divide(u64 a, u64 b, u64 *r) {\n    u64 d=b,mask=1,q=0;\n    if (!d) { *r=a; return ~(u64)0; }\n    while ((d <= (a >> 1)) && !(d >> 63)) { d <<= 1; mask <<= 1; }\n    while (mask) {\n        if (a>=d) { a-=d; q|=mask; }\n        d >>= 1;\n        mask >>= 1;\n    }\n    *r=a;\n    return q;\n}\nu64 __udivdi3(u64 a,u64 b) { u64 r; return divide(a,b,&r); }\nu64 __umoddi3(u64 a,u64 b) { u64 r; divide(a,b,&r); return r; }\n', 'stddef.h': '#pragma once\n#include <stdint.h>\n#define offsetof(t,n) __builtin_offsetof(t,n)\n', 'alloca.h': '#pragma once\n#define alloca(n) __builtin_alloca(n)\n'}
HELLO_OPTS=FIVE_OPTS[:5]+["nostdinc","ffreestanding","fno-builtin","O0","Ibuild/abi","Iverif/tests/custom/env","Iverif/tests/custom/common","fuse-ld=lld"]

def verify_abi(job,spec,create=False):
    base=job.base/"build"/"abi"
    if create:
        plain(job.root,base,fresh=True)
        base.mkdir(mode=0o700)
        (base/"sys").mkdir(mode=0o700)
    for name,value in ABI_FILES.items():
        p=base/name
        if create:
            plain(job.root,p,fresh=True)
            with p.open("xb") as f:
                f.write(value.encode())
        need(raw(job.root,p)==value.encode() and spec["abi"][name]==digest(value.encode()),"an_abi")

AN_OPTS=FIVE_OPTS[:5]+["Iverif/tests/custom/env","Iverif/tests/custom/common","includebuild/an-crt.h","fuse-ld=lld"]
AN_HEADER=b'#include "crt.S"\n.text\n'

def check_opens(events, owners, expected, base):
    custom=bool(expected.get("units")) or expected["key"] in {k+"_0" for k in ev.AN}
    folder=base if custom else base/TESTROOT
    required=set(expected["input_set"])
    seen=set()
    for pid,lines in events.items():
        if owners.get(pid) not in ("compile","backend","link"):
            continue
        for line in lines:
            m=re.fullmatch(r'openat\(AT_FDCWD, "([^"]+)", O_RDONLY[^)]*\)\s+= [0-9]+',line)
            if not m:
                continue
            p=Path(os.path.normpath(base/m[1]))
            if p.suffix in ((".h",".S",".c") if expected.get("units") else (".h",".S")):
                need(folder in p.parents and p.resolve()==p and owners[pid]!="link","al_extra")
                name=str(p.relative_to(folder))
                need(name in required,"al_extra")
                seen.add(name)
    need(seen==required and len(seen)==(len(expected["input_set"]) if expected.get("units") else 4 if custom else 5),"al_open")
    return digest(json.dumps(sorted(seen)).encode())


def al_diagnostic(job, row):
    body=bounded_log(job.root,job.root/("log-"+str(len(job.doc["steps"])-1)),32<<20)
    row["software_diagnostic"]={k:body.count(x) for k,x in {
        "unsupported":b"unsupported","isa":b"invalid arch","argument":b"argument",
        "assembler":b"invalid operand","include":b"file not found","opcode":b"unrecognized",
        "undefined":b"undefined symbol","relocation":b"relocation","lld":b"ld.lld:",
        "abi_type":b"unknown type name","prototype":b"conflicting types","undeclared":b"undeclared",
        "uint_div":b"__udivdi3","uint_mod":b"__umoddi3","preprocess":b"preprocess",
        "abi_sys":b"syscalls.c:","abi_hello":b"hello_world.c:","abi_util":b"util.h:",
        "tls":b"TLS","duplicate":b"duplicate symbol","compiler_api":b"incompatible",
        "error":b"error:","options":b"No such option","traceback":b"Traceback"}.items()}

def control_args(spec):
    orig = "selector" in spec
    args = ["sw-compile", "-t", TARGET, "-c", LABEL, "--linker", LINK, "--march", ISA if orig else "rv32i",
            "--mabi", "ilp32"]
    for o in (spec["options"] if spec.get("units") else AN_OPTS if spec.get("an") else FIVE_OPTS if orig else OPTS):
        args.extend(["--options", o])
    args.extend(["--out", spec["key"]])
    for d in spec["defines"]:
        args.extend(["--define", d])
    return args + spec.get("units",[spec["source"]])


def load_yaml(path, root):
    import yaml

    class Checked(yaml.SafeLoader):
        pass

    def unique(loader, node):
        return ev.pairs(loader.construct_pairs(node, deep=True))
    Checked.add_constructor("tag:yaml.org,2002:map", unique)
    return yaml.load(raw(root, path, 8 << 20), Loader=Checked)


def check_git_trace(lines, base, patches):
    starts, exits, dirs, seq = {}, {}, {}, []
    for line in lines.splitlines():
        x = parse(line)
        s, e = x["sid"], x["event"]
        need(e not in ("child_start", "error"), "git_trace")
        if e == "start":
            need(s not in starts, "git_start")
            starts[s] = x["argv"][1:]
            seq.append(s)
        if e == "exit":
            need(s in starts and s not in exits and exact(x["code"], 0), "git_exit")
            exits[s] = True
        if e == "def_repo":
            need(s in starts and s not in dirs, "git_owner")
            dirs[s] = str(Path(x["worktree"]).relative_to(base))
    want = []
    for d, n, _ in patches:
        tree = (".", ["ls-tree", "HEAD", "--", d])
        if not any(w[0] == d for w in want):
            want.extend([tree, (d, ["rev-parse", "HEAD"]),
                         (d, ["status", "--porcelain", "--untracked-files=no"]), tree])
        want.append((d, ["apply", str(base/n)]))
    need(starts.keys() == exits.keys() == dirs.keys() and len(seq) == 21
         and [(dirs[s], starts[s]) for s in seq] == want, "git_sequence")


def check_projection(root, base, lock, post):
    files = {}
    for n in lock["projection"]:
        if os.path.lexists(base/n):
            files[n] = digest(raw(root, base/n))
    need(len(files) == (377 if post else 376) and ev.table(files) == lock["after" if post else "before"],
         "projection")
    need(len(lock["patches"]) == 13 and len(lock["paths"]) == 33 and len(lock["witness"]) == 2,
         "input_count")
    for _, n, h in lock["patches"]:
        need(digest(raw(root, base/n)) == h, "patch")
    for k, h in {**lock["probe"], **lock["software_sources"]}.items():
        need(digest(raw(root, base/k)) == h, "source")
    need(len(lock["probe"]) == 10, "probe_count")
    if post:
        for n, h in lock["paths"].items():
            if h is None:
                need(not os.path.lexists(base/n), "deleted_path")
            else:
                need(files[n] == h, "patched_path")
        for d, h in lock["witness"].items():
            need(digest(raw(root, base/d/".gitignore")) == h, "witness")
        need(ev.table({**files, **lock["al_probe"]})==lock["al_combined"] and
             ev.table({"@after":ev.table(files),**lock["probe"]})==lock["combined"],"candidate")


SW_SYS = "trace=execve,execveat,exit_group,clone,clone3,fork,vfork,wait4,write,writev,openat,chdir,fchdir"


class ObjectCapture:
    """Hold only private temporary RV32 objects; no alteration to Cook, PATH or the linker."""
    def __init__(self, root):
        self.root, self.fds = root, {}
        libc = ctypes.CDLL(None, use_errno=True)
        self.watch = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
        need(self.watch >= 0, "object_watch")
        if libc.inotify_add_watch(self.watch, os.fsencode(root), 0x188) < 0:
            os.close(self.watch)
            raise ValueError("object_watch")

    def drain(self):
        while True:
            try:
                packet = os.read(self.watch, 65536)
            except BlockingIOError:
                return
            need(packet, "object_watch")
            pos = 0
            while pos<len(packet):
                wd, mask, cookie, size = struct.unpack_from("iIII", packet, pos)
                pos += 16
                need(wd>=0 and not mask & 0xC000 and pos+size<=len(packet), "object_watch")
                name = packet[pos:pos+size].split(b"\0",1)[0].decode("ascii")
                pos += size
                if not re.fullmatch(r"(rv32i_(selfcheck|unsupported_access|obi_fault_resident)|add|beq|jal|lw|sw|alu_chain_test|false_4k_alias|dhrystone_main|dhrystone|coremark_main|core_portme|core_list_join|core_matrix|core_state|core_util|uart|hello_world|syscalls|abi|crt|irq_mtval_zero|load_bus_error|mbe_ro_zero|mcause_warl|minstret-write-rv32|mstatus_wpri|ras_empty_younger_pred)-[a-zA-Z0-9_]+\.o", name):
                    continue
                need(len(self.fds)<12, "object_watch")
                path = self.root/name
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    continue
                old = self.fds.get(str(path))
                self.fds[str(path)] = fd
                if old is not None:
                    os.close(old)
                s = os.fstat(fd)
                need(s.st_uid==os.getuid() and stat.S_ISREG(s.st_mode) and s.st_nlink<=1 and
                     not s.st_mode & 0o022, "object_owner")

    def wait(self, p, seconds):
        end = time.monotonic()+seconds
        while p.poll() is None:
            left = end-time.monotonic()
            if left<=0:
                raise subprocess.TimeoutExpired("sw", seconds)
            if select.select([self.watch],[],[],min(left,0.01))[0]:
                self.drain()
        self.drain()
        return p.returncode

    def snapshot(self):
        result = {}
        for path, fd in self.fds.items():
            s = os.fstat(fd)
            if not s.st_size:
                continue
            need(52<=s.st_size<=1<<20 and s.st_nlink==0 and not os.path.lexists(path), "object_lifetime")
            body = os.pread(fd,s.st_size,0)
            need(len(body)==s.st_size and stable(os.fstat(fd))==stable(s) and not os.path.lexists(path), "object_race")
            result[path]=body
        return result

    def close(self):
        for fd in [*self.fds.values(),self.watch]:
            os.close(fd)


def defined_symbols(body):
    sh=struct.unpack_from("<I",body,32)[0]
    count=struct.unpack_from("<H",body,48)[0]
    sections=[struct.unpack_from("<10I",body,sh+i*40) for i in range(count)]
    sym,=[s for s in sections if s[1]==2]
    off=sections[sym[6]][4]
    names=set()
    for pos in range(sym[4],sym[4]+sym[5],16):
        ix,_,_,info,_,sec=struct.unpack_from("<IIIBBH",body,pos)
        if sec and info>>4 in (1,2):
            end=body.find(b"\0",off+ix)
            need(end>off+ix,"object_symbols")
            names.add(body[off+ix:end])
    return names

def object_evidence(body, orig=False, custom=False, unit=None, bundled=None):
    need(52<=len(body)<=1<<20 and body[:7]==b"\x7fELF\x01\x01\x01" and
         struct.unpack_from("<HHI",body,16)==(1,243,1), "object_abi")
    sh, flags = struct.unpack_from("<II",body,32)
    width, count = struct.unpack_from("<HH",body,46)
    need(flags==int(orig) and width==40 and 0<count<1024 and 52<=sh<=len(body)-40*count, "object_abi")
    sections = [struct.unpack_from("<10I",body,sh+i*40) for i in range(count)]
    syms = [s for s in sections if s[1]==2]
    need(len(syms)==1 and syms[0][9]==16, "object_symbols")
    off, size = syms[0][4:6]
    need(16<=size and size%16==0 and off+size<=len(body), "object_symbols")
    for pos in range(off,off+size,16):
        info, _, sec = struct.unpack_from("<BBH",body,pos+12)
        if not sec and info>>4:
            strings=sections[syms[0][6]]
            at=strings[4]+struct.unpack_from("<I",body,pos)[0]
            name=body[at:body.find(b"\0",at)]
            # Only the locked target linker script defines these CRT addresses.
            if bundled is not None:
                need(info>>4 in (1,2) and name in bundled,"an_undefined")
                continue
            if unit is not None:
                externals={
                    "hello_world": {b"printf"},
                    "syscalls": {b"main",b"__umoddi3",b"__udivdi3",b"_tdata_begin",b"_tdata_end",
                                 b"_tbss_end",b"tohost",b"fromhost"},
                    "crt": {b"__global_pointer$",b"_end",b"main"},
                    "abi": set()}
                need(info>>4 in (1,2) and name in externals[unit],"an_undefined")
                continue
            need(orig and ((not custom and info>>4==2 and name in ev.WEAK) or
                           (custom and info>>4==1 and name in (b"__global_pointer$", b"_end"))),"undefined")
    return digest(body)



PATCH_GITLINKS = (
    ("verif/core-v-verif", "b137fd2518df92b5101c9229a59aee9d7bdf1e92"),
    ("core/cache_subsystem/hpdcache", "84793b6b6729e889f042b9f96d8a3df907843029"),
)


def native_prefix(events, start, end, parents, born, waits, wait_times, base):
    """Prove the six mandatory Git commands in the same Cook invocation."""
    expected = []
    for path, oid in PATCH_GITLINKS:
        root_call = (str(base), ["git", "ls-tree", "HEAD", "--", path])
        expected.extend((root_call, root_call,
                         (str(base/path), ["git", "merge-base", oid, "HEAD"])))
    launches, spans, cook, version = {}, [], [], []
    for pid, lines in events.items():
        cmds = [(i,*compiler_line(row)) for i,row in enumerate(lines) if row.startswith("execve(")]
        launches[pid] = cmds
        for _, name, args, rv in cmds:
            if rv=="0" and name==CP:
                cook.append(pid)
            if rv=="0" and name==LLVM+"clang" and "--version" in args:
                version.append(pid)
        if any(name in (BIN+"git",LLVM+"git") or args and args[0]=="git"
               for _, name,args,_ in cmds):
            spans.append((start[pid],end[pid],pid))
    need(len(cook)==len(version)==1 and len(spans)==len(expected),"git_prefix_count")
    root, ver = cook[0], version[0]
    prior, misses, proof = start[root], 0, []
    for (first,last,pid),(cwd,want) in zip(sorted(spans),expected):
        need(parents.get(pid)==waits.get(pid)==root and pid not in parents.values(), "git_prefix_parent")
        need(prior<=born[pid]<=first<=last<=end[root] and
             born[pid]<=wait_times[pid]<=end[root], "git_prefix_order")
        prior=max(last,wait_times[pid])
        cmds=launches[pid]
        need(len(cmds) in (1,2) and cmds[-1][1:]==(BIN+"git",want,"0"),"git_prefix_exec")
        if len(cmds)==2:
            need(cmds[0][1:]==(LLVM+"git",want,"-1 ENOENT (No such file or directory)"),
                 "git_prefix_miss")
            misses+=1
        # CPython sets the requested working directory before searching PATH.
        # Subsequent Git setup may only re-enter that same locked directory.
        changes = []
        for i,line in enumerate(events[pid]):
            need(line.startswith(("execve(", "chdir(", "openat(", "write(", "writev(")) or
                 line=="+++ exited with 0 +++" or re.fullmatch(r"exit_group\(0\)\s+= \?",line),
                 "git_prefix_event")
            if line.startswith("chdir("):
                hit=re.fullmatch(r'chdir\("([^"\\]*)"\)\s+= 0',line)
                need(hit and (hit[1]==cwd or (i>cmds[-1][0] and hit[1]==".")), "git_prefix_cwd")
                changes.append(i)
        need(changes and [i for i in changes if i<cmds[0][0]]==[changes[0]] and
             all(i<cmds[0][0] or i>cmds[-1][0] for i in changes), "git_prefix_cwd")
        proof.append([pid,root,want,cwd,first,last,wait_times[pid],len(changes)])
    need(prior<=born.get(ver,-1)<=start[ver], "git_prefix_order")
    return {entry[2] for entry in spans}, dict(count=6, misses=misses, all_zero=True,
        cwd_bound=True, confirmed_waits=6, sha256=digest(json.dumps(proof).encode()))


# Rejected streams stay private. Only the finite histogram below can
# accompany a failure. No line values, process identifiers or argument data.
TRACE_FORMS = """empty return_question return_other syscall_unknown syscall_number
unfinished detached resumed marker signal directory exit_call restart futex
thread_setup memory process_io signal_mask tracer annotation closing paren
ellipsis numeric equals word_call word_text bracket punctuation""".split()
TRACE_TOOLS = "cook clang lld objdump size nm git other no_exec miss".split()
TRACE_FIELDS = frozenset("""
streams exec_streams no_exec_streams thread_edges waited_streams
unmatched_streams unmatched_events exact_repeats subject_events
exec_before exec_after exec_successes parent_present direct_thread
parent_thread wait_seen parent_wait own_wait children parents_until_exec
ancestor_exec ancestor_in_time born_after_exec parent_terminal
terminal_zero group_zero ends_during_parent group_exit_seen
first last_before_terminal truncated unfinished has_result result_unknown
starts_unknown blank_payload long_line annotation pointer quote
has_parens has_comma kernel_restart syscall_shape incomplete_trace
""".split()) | frozenset(p+s for p in ("form_", "seen_") for s in TRACE_FORMS) | frozenset(
    p+s for p in ("stream_", "owner_") for s in TRACE_TOOLS)


def trace_view(hist):
    if (type(hist) is not dict or not hist or
            not all(type(k) is str and k in TRACE_FIELDS and
                    type(v) is int and 0 <= v <= 65535 for k, v in hist.items())):
        return {"incomplete_trace": 1}
    return dict(hist)


def trace_form(line):
    if not line:
        return "empty"
    if re.fullmatch(r"=\s+\?", line):
        return "return_question"
    if line.startswith("= "):
        return "return_other"
    for prefix, kind in (
        (("???", "unknown syscall"), "syscall_unknown"),
        (("syscall_", "SYS_"), "syscall_number"),
        (("<unfinished",), "unfinished"), (("<detached",), "detached"),
        (("<... ",), "resumed"), (("+++ ", "--- "), "marker"),
        (("SIG",), "signal"), (("chdir(", "fchdir("), "directory"),
        (("exit(", "exit_group("), "exit_call"), (("restart_syscall(",), "restart"),
        (("futex(", "futex_waitv("), "futex"),
        (("set_robust_list(", "rseq(", "set_tid_address(", "gettid("), "thread_setup"),
        (("brk(", "mprotect(", "mmap(", "madvise(", "munmap("), "memory"),
        (("read(", "close(", "lseek(", "readlink(", "newfstatat(", "fcntl("), "process_io"),
        (("rt_sig", "sigaltstack("), "signal_mask"), (("strace:",), "tracer"),
        (("/*",), "annotation"), ((")",), "closing"), (("(",), "paren"),
        (("...",), "ellipsis"), (("[", "{"), "bracket"), (("=",), "equals")):
        if line.startswith(prefix):
            return kind
    if line[0].isdigit():
        return "numeric"
    if re.match(r"[a-zA-Z_]\w*\(", line):
        return "word_call"
    return "word_text" if line[0].isalpha() else "punctuation"


def trace_summary(bad, clean, events, parent, birth, ended, waits, git_pids):
    pid, text = bad
    tools = {CP:"cook", LLVM+"clang":"clang", LLVM+"ld.lld":"lld",
             LLVM+"llvm-objdump":"objdump", BIN+"size":"size", LLVM+"llvm-nm":"nm",
             BIN+"git":"git"}
    roles, exec_time, threads, unknown = {}, {}, set(), {}
    h = dict(streams=len(events), waited_streams=len(waits), unmatched_events=0)
    for who, payload in clean.items():
        roles[who] = "no_exec"
        for line in payload.decode("ascii").splitlines():
            clock, entry = line.split(None, 1)
            if entry.startswith("execve("):
                exe, _, rv = compiler_line(entry)
                if rv == "0":
                    roles[who] = tools.get(exe, "other")
                    a, b = clock.split(".")
                    exec_time[who] = int(a)*1000000+int(b)
                elif who not in exec_time:
                    roles[who] = "miss"
            elif who not in git_pids and not (entry == "+++ exited with 0 +++" or
                    entry.startswith("--- SIGCHLD ") or re.fullmatch(r"exit_group\(0\)\s+= \?",entry)):
                unknown[who] = unknown.get(who, 0)+1
                key = "seen_"+trace_form(entry)
                h[key] = h.get(key, 0)+1
                h["unmatched_events"] += 1
        for line in events[who]:
            if line.startswith(("clone(", "clone3(")):
                child = re.search(r" = (\d+)$", line)
                if child and re.search(r"\bCLONE_THREAD\b", line):
                    threads.add(int(child[1]))
    rows = events[pid]
    offset = rows.index(text)
    owner = parent.get(pid)
    anc = owner
    visited = {pid}
    while anc is not None and anc not in exec_time and anc not in visited:
        visited.add(anc)
        anc = parent.get(anc)
    h["form_"+trace_form(text)] = 1
    h["stream_"+roles[pid]] = 1
    h["owner_"+roles.get(anc,"no_exec")] = 1
    h.update(exec_streams=len(exec_time), no_exec_streams=len(events)-len(exec_time),
        thread_edges=len(threads), unmatched_streams=len(unknown), subject_events=unknown.get(pid,0),
        exact_repeats=rows.count(text), exec_before=sum(x.startswith("execve(") for x in rows[:offset]),
        exec_after=sum(x.startswith("execve(") for x in rows[offset+1:]),
        exec_successes=sum(x.startswith("execve(") and x.endswith(" = 0") for x in rows),
        parents_until_exec=len(visited)-1, children=sum(x==pid for x in parent.values()),
        own_wait=sum(x==pid for x in waits.values()))
    for name,value in (
        ("parent_present", owner in events), ("direct_thread", pid in threads),
        ("parent_thread", owner in threads), ("wait_seen", pid in waits),
        ("parent_wait", pid in waits and waits[pid]==owner),
        ("ancestor_exec", anc in exec_time), ("ancestor_in_time", anc in exec_time and
            exec_time[anc] <= birth.get(pid,-1) <= ended[anc]),
        ("born_after_exec", owner in exec_time and birth.get(pid,-1)>=exec_time[owner]),
        ("parent_terminal", owner in ended), ("terminal_zero", rows[-1]=="+++ exited with 0 +++"),
        ("group_zero", any(x.startswith("exit_group(0)") for x in rows)),
        ("ends_during_parent", owner in ended and ended[pid]<=ended[owner]),
        ("group_exit_seen", any(x.startswith("exit_group(0)") for x in events.get(anc,[]))),
        ("first", offset==0), ("last_before_terminal", offset==len(rows)-2),
        ("truncated", "..." in text), ("unfinished","<unfinished" in text),
        ("has_result", "=" in text), ("result_unknown", text.endswith("= ?")),
        ("starts_unknown", text.startswith("?")), ("blank_payload", not text.strip()),
        ("long_line", len(text)>=16384), ("annotation", "/*" in text),
        ("pointer", "0x" in text), ("quote", '"' in text),
        ("has_parens", "(" in text and ")" in text), ("has_comma", "," in text),
        ("kernel_restart", "ERESTART" in text),
        ("syscall_shape", bool(re.fullmatch(r"\w+\(.*\)\s+= .+",text)))):
        h[name] = int(value)
    return trace_view(h)


def trace_sources(traces, expected, base, objects, rt_digest, diag=None):
    # Reconstruct the one query executed by unmodified B. Keep write bytes,
    # fork/wait relationships and actual linker input file opens private.
    clean, parent, waits, events, birth, ended = {}, {}, {}, {}, {}, {}
    first_time, wait_times = {}, {}
    for pid, payload in traces.items():
        subset, seen = [], []
        events[pid] = seen
        terminal = exiting = False
        last = 0
        for line in payload.decode("ascii").splitlines():
            match = re.fullmatch(r"([0-9]+)\.([0-9]{6})\s+(.+)",line)
            need(match and not terminal,"compiler_trace")
            now = int(match[1])*1000000+int(match[2])
            text = match[3]
            need(not text.startswith("execveat("), "unsupported_exec")
            need(now>=last, "compiler_order")
            last=now
            need(not exiting or text=="+++ exited with 0 +++", "compiler_exit")
            if text.startswith("exit_group("):
                need(re.fullmatch(r"exit_group\(0\)\s+= \?",text), "compiler_exit")
                exiting=True
            seen.append(text)
            first_time.setdefault(pid,now)
            if text.startswith(("clone(", "clone3(", "fork(", "vfork(")):
                child = re.search(r" = (\d+)$", text)
                if child:
                    who = int(child[1])
                    need(who>1 and who not in parent,"compiler_parent")
                    parent[who], birth[who] = pid, now
                else:
                    need(text.startswith("clone3(") and " = -1 ENOSYS " in text,"compiler_parent")
            elif text.startswith("wait4("):
                done = re.search(r" = (\d+)$",text)
                if done and int(done[1]):
                    who = int(done[1])
                    need(who not in waits and "WEXITSTATUS(s) == 0" in text, "compiler_wait")
                    requested = re.match(r"wait4\((-?\d+),",text)
                    need(requested and int(requested[1]) in (-1,who) and
                         who in birth and birth[who]<=now, "compiler_wait")
                    waits[who]=pid
                    wait_times[who]=now
            elif text.startswith(("write(", "writev(", "openat(")):
                continue
            else:
                terminal = text=="+++ exited with 0 +++"
                if terminal:
                    ended[pid]=now
                subset.append(line)
        need(terminal and pid in ended,"compiler_exit")
        clean[pid]=("\n".join(subset)+"\n").encode()
    git_pids, prefix = native_prefix(events,first_time,ended,parent,birth,waits,wait_times,base)
    # All six processes are checked independently, then rejoined below.
    rejected = []
    try:
        report = control_chain({pid:bb for pid,bb in clean.items() if pid not in git_pids},
                               expected, base, rejected)
    except ValueError:
        if diag is not None and rejected:
            try:
                diag["trace_failure"] = trace_summary(rejected[0], clean, events, parent, birth,
                                                      ended, waits, git_pids)
            except Exception:
                diag["trace_failure"] = {"incomplete_trace": 1}
        raise
    report.update(git_prefix=prefix,processes_with_prefix=len(traces))
    by_exec = {}
    for pid, rows in events.items():
        for text in rows:
            if not text.startswith("execve("):
                continue
            exe, args, rv = compiler_line(text)
            if rv!="0":
                continue
            if pid in git_pids:
                need(exe==BIN+"git", "git_prefix_exec")
                tag="git"
            elif exe==CP:
                tag="cook"
            elif exe==LLVM+"clang":
                tag=("query" if "-print-libgcc-file-name" in args else "version" if "--version" in args
                     else "backend" if args[1] in ("-cc1as","-cc1") else "compile")
            elif exe==LLVM+"ld.lld":
                tag="link"
                obj = link_command(args,expected,base)
            else:
                tag=exe.split("/")[-1]
            need(any(t.startswith("exit_group(0)") for t in rows), "compiler_exit")
            by_exec[pid]=tag
    who={tag:pid for pid,tag in by_exec.items()}
    root, driver, linker, query = (who[k] for k in ("cook","compile","link","query"))
    need(set(events)==set(parent)|{root} and root not in parent, "compiler_parent")
    report["lld_no_exec_children"] = sum(
        1 for child, owner in parent.items() if owner == linker and child not in by_exec)
    need(set(waits)==set(by_exec)-{root}, "compiler_wait")
    for pid in events:
        if pid!=root:
            need(birth[pid] <= first_time[pid] and birth[pid] <= ended[parent[pid]], "compiler_parent")
        anc, chain = pid, set()
        while anc!=root:
            need(anc not in chain and anc in parent and birth[anc] <= ended[anc], "compiler_parent")
            chain.add(anc)
            anc=parent[anc]
    for pid,tag in by_exec.items():
        if pid!=root:
            owner = driver if tag in ("backend","link") else root
            need(parent.get(pid)==owner and waits.get(pid)==owner and ended[pid]<=ended[owner], "compiler_wait")
    stdout = ""
    for line in events[query]:
        if line.startswith(("write(1,","writev(1,", "write(2,", "writev(2,")):
            m=re.fullmatch(r'write\(1, ("[^"]*"), (\d+)\)\s+= (\d+)', line)
            need(m and m[2]==m[3], "rtlib_stdout")
            part=json.loads(m[1])
            need(len(part.encode())==int(m[2]), "rtlib_stdout")
            stdout+=part
    need(validate_rtlib(stdout, base)==rt_digest,"rtlib_disagreement")
    bound=obj if isinstance(obj,tuple) else (obj,)
    need(len(bound)==len(objects) and set(objects)==set(bound),"object_missing")
    if "input_set" in expected:
        report["input_set_sha256"]=check_opens(events,by_exec,expected,base)
    units=expected.get("units")
    bundled=None
    if expected["key"] in ("coremark_0","dhrystone_0"):
        bundled={b"__global_pointer$",b"_end",b"_tdata_begin",b"_tdata_end",b"_tbss_end"}
        for path in bound:
            bundled.update(defined_symbols(objects[path]))
    outputs=[]
    for j,path in enumerate(bound):
        outputs.append(object_evidence(objects[path],"input_set" in expected,
                       expected["key"] in {k+"_0" for k in ev.AN},
                       Path(units[j]).stem if units else None,bundled))
    writes,reads=set(),set()
    for pid,rows in events.items():
        for line in rows:
            if not line.startswith("openat("):
                continue
            need(not re.search(r'\.a"',line),"link_archive")
            if not re.search(r'\.o"',line):
                continue
            match=[k for k in bound if '"'+k+'"' in line]
            if pid==linker:
                need(len(match)==1 and "O_RDONLY" in line and re.search(r' = [0-9]+$',line),"link_input")
                reads.add(match[0])
            if "O_WRONLY" in line or "O_RDWR" in line:
                need(len(match)==1 and by_exec.get(pid) in ("compile","backend") and
                     re.search(r" = [0-9]+$",line),"object_owner")
                writes.add(match[0])
    need(writes==reads==set(bound),"object_unbound")
    obj_hash=digest(json.dumps(outputs).encode()) if units else outputs[0]
    if units:
        report["unit_digests"]=outputs
    report.update(object_sha256=obj_hash, query_stdout_sha256=digest(stdout.encode()),
                  compiler_rt="EMPTY" if not stdout.strip() else "ABSENT", pid_tree_and_waits=True,
                  input_map_sha256=digest(json.dumps([expected["source_sha256"],obj,obj_hash,
                      expected["elf"],report["timeline_sha256"]]).encode()))
    return report


def compiler_line(line):
    m = re.fullmatch(r'execve\("([a-zA-Z0-9._+/-]+)", (\[.*\]), (?:0x[\da-f]+(?: /\* \d+ vars? \*/)?|NULL)\)\s+= (.+)', line)
    need(m is not None, "compiler_exec")
    args = json.loads(m[2])
    need(type(args) is list and all(type(a) is str for a in args), "exec_args")
    return m[1], args, m[3]


def link_command(args, spec, base):
    gc=spec["key"]=="coremark_0"
    need(args.count("-gc-sections")==int(gc) and
         ("-Wl,-gc-sections" in spec["driver"])==gc,"link_input")
    if gc:
        args=[a for a in args if a!="-gc-sections"]
    outfile = spec["elf"].replace("<ROOT>", str(base))
    units=spec.get("units")
    if units:
        n=len(units)
        names=[a for a in args[1:] if a.endswith(".o")]
        need(len(names)==n and len(set(names))==n,"link_input")
        for a,b in zip(units,names):
            need(Path(b).parent==base.parent and str(Path(b))==b and
                 re.fullmatch(re.escape(Path(a).stem)+r"-[a-zA-Z0-9_]+\.o",Path(b).name),"link_input")
        i=args.index(names[0])
        need(args[i:i+n]==names,"link_input")
        args=args[:i]+[names[0]]+args[i+n:]
    source = Path(spec["source"]).stem
    obj = None
    script = output = None
    # LLVM 18.1.3 BareMetal.cpp puts -Bstatic immediately after its
    # inputs. Here the exact driver has one source, no runtime or libs.
    values = iter(args[1:])
    for value in values:
        if value == "-Bstatic":
            need(obj is not None and args[1:3] == [obj, "-Bstatic"]
                 and args.count("-Bstatic") == 1
                 and all(f in spec["driver"] for f in
                         ("-static", "-nostdlib", "-nostartfiles", "-fuse-ld=lld",
                          "--target=riscv32-unknown-elf")), "link_input")
        elif value == "-o":
            need(output is None, "link_output")
            output = next(values, None)
        elif value in ("-T", "--script") or value.startswith("-T"):
            need(script is None, "link_script")
            script = next(values, None) if value in ("-T","--script") else value[2:]
        elif value == "-m":
            need(next(values, None) == "elf32lriscv", "link_abi")
        elif value.startswith("-L"):
            directory = value[2:] or next(values, "")
            need(os.path.normpath(directory).startswith(("/usr/lib/llvm-18/", "/usr/lib/clang/")) and
                 not directory.startswith("@"), "link_search")
        elif value == "-z":
            need(next(values, None) in ("relro", "now"), "link_input")
        elif value in ("-static", "-X", "--no-relax", "--relax", "--no-rosegment",
                       "--build-id", "--hash-style=gnu", "--eh-frame-hdr"):
            continue
        else:
            p = Path(value)
            need(obj is None and p.parent == base.parent and str(p) == value and
                 re.fullmatch(re.escape(source)+r"-[a-zA-Z0-9_]+\.o", p.name), "link_input")
            obj = value
    need(output == outfile and script == LINK and obj is not None, "link_output")
    return tuple(names) if units else obj


def rejected_trace_event(text, base, records):
    # Diagnostics only. A tool label reports the last observed successful
    # exec in this stream, never ownership or acceptance of the command.
    role = "unbound"
    if records and records[-1][3] == "0":
        exe = records[-1][1]
        role = {CP: "cook", LLVM+"clang": "clang", LLVM+"ld.lld": "lld",
                LLVM+"llvm-objdump": "objdump", BIN+"size": "size",
                LLVM+"llvm-nm": "nm"}.get(exe, "unbound")
    if text.startswith("chdir("):
        if re.fullmatch(r'chdir\("\."\)\s+= 0', text):
            kind = "dot"
        elif re.fullmatch(r'chdir\("' + re.escape(str(base)) + r'"\)\s+= 0', text):
            kind = "base"
        else:
            kind = "chdir"
    elif text.startswith("fchdir("):
        kind = "fchdir"
    elif text.startswith("--- SIG"):
        kind = "sigpipe" if text.startswith("--- SIGPIPE ") else "signal"
    elif text.startswith("<... "):
        kind = "resumed"
    elif text.startswith(("+++ ", "--- ")):
        kind = "marker"
    else:
        kind = "unknown"
    return "trace_" + kind + "_" + role


def control_chain(traces, expected, base, rejected=None):
    # Private strace -ff -ttt output. Require unique exec, final rc and ordering
    # per process. A no-exec worker still needs its own successful terminal.
    timeline = []
    need(0 < len(traces) <= 128 and sum(map(len, traces.values())) <= 8<<20, "compiler_chain")
    for pid, payload in traces.items():
        need(type(pid) is int and pid>1, "compiler_pid")
        records = []
        last = 0
        terminal = False
        for line in payload.decode("ascii").splitlines():
            m = re.fullmatch(r"([0-9]+)\.([0-9]{6})\s+(.+)", line)
            need(m is not None and not terminal, "compiler_trace")
            now = int(m[1])*1000000+int(m[2])
            need(now >= last, "compiler_clock")
            text = m[3]
            last = now
            if text == "+++ exited with 0 +++":
                terminal = True
            elif text.startswith("execve("):
                records.append((now, *compiler_line(text)))
            elif text.startswith("--- SIGCHLD "):
                need("CLD_EXITED" in text and "si_status=0" in text, "compiler_exit")
            elif not re.fullmatch(r"exit_group\(0\)\s+= \?",text):
                if text.startswith("exit_group("):
                    raise ValueError("compiler_exit")
                if rejected is not None:
                    rejected.append((pid, text))
                raise ValueError(rejected_trace_event(text, base, records))
        need(terminal and len(records)<=2, "compiler_exit")
        if not records:
            continue
        start, exe, args, rv = records[-1]
        need(rv == "0" and args, "compiler_exec")
        missed = len(records)==2
        if missed:
            first, miss, argv, status = records[0]
            need(miss==LLVM+"size" and exe==BIN+"size" and argv==args and
                 status=="-1 ENOENT (No such file or directory)", "search_miss")
            start = first
        if exe==CP:
            tag="cook"
        elif exe==LLVM+"clang":
            tag=("backend" if len(args)>1 and args[1] in ("-cc1","-cc1as") else
                 "query" if "-print-libgcc-file-name" in args else
                 "version" if "--version" in args else "compile")
        else:
            tag={LLVM+"ld.lld":"link", LLVM+"llvm-objdump":"objdump",
                 BIN+"size":"size", LLVM+"llvm-nm":"nm"}.get(exe)
            need(tag is not None,"tool")
        if tag in ("cook","query","compile","version","objdump","size","nm"):
            key = "driver" if tag=="compile" else tag
            want = [s.replace("<ROOT>",str(base)) for s in expected[key]]
            need(args==want and exe==(BIN+"size" if tag=="size" else want[0]), "exec_args")
        elif tag=="backend":
            need(args[0]==exe and "-triple" in args and any(x.startswith("riscv32") for x in args)
                 and not any(x.startswith(("@","-load","-plugin")) or x.endswith((".a",".so"))
                             for x in args), "backend")
        else:
            need(args[0]==exe, "link_input")
            link_command(args, expected, base)
        timeline.append((start,last,pid,tag,missed))
    timeline.sort()
    steps = [x for x in timeline if x[3]!="backend"]
    need([v[3] for v in steps]==["cook","version","query","compile","link","objdump","size","nm"],
         "compiler_chain")
    root, version, query, build, link, dump, size, nm = steps
    need(root[0]<version[0] and version[1]<=query[0] and query[1]<=build[0] and
         build[0]<link[0] and link[1]<=build[1] and build[1]<=dump[0] and
         dump[1]<=size[0] and size[1]<=nm[0] and nm[1]<=root[1], "compiler_order")
    need(all(build[0]<s<=z<=link[0] for s,z,_,k,_ in timeline if k=="backend"), "backend_order")
    return dict(order=[x[3] for x in steps], processes=len(traces), size_misses=int(size[4]),
                size_binary="x86_64-linux-gnu-size", archive_count=0, all_zero=True,
                timeline_sha256=digest(json.dumps(timeline).encode()))


# Diagnostic replay of the original, failed C3 capture only. This is not a
# substitute for ev.judge. Never publish PCs, register values or raw rows.
C3_FIELDS = frozenset("""
incomplete frames terminal_match store_req store_accept host_seen host_commit
load_accept bad_load_accept load_error lsu_error fetch_errors trap_flush
traps access_faults fault_pc fault_csr fault_after_consume other_traps
illegal_traps vector_traps vector_zero_fetch vector_word_fetch
retired after_trap_retired after_trap_loads mtvec_boot_offset
rejected_issue before_fault on_fault after_fault invalid duplicate
halfword odd no_delivery not_earlier vector_first vector_high text_word
prior_delivery discarded_delivery purged_delivery aligned_word_seen
same_tick_delivery exception_count_before load_error_before
""".split())


def c3_view(info):
    if (type(info) is not dict or set(info) != C3_FIELDS or
            not all(type(k) is str and type(v) is int and 0 <= v <= 2000
                    for k, v in info.items())):
        return {"incomplete": 1}
    return dict(info)


def c3_summary(samples, spec, run, cook, status):
    from collections import defaultdict, deque
    h = dict.fromkeys(C3_FIELDS, 0)
    issued, delivered = set(), defaultdict(deque)
    purged, seen, lost = set(), set(), set()
    vector = ev.BASE + 64
    for t, d, post, close in samples:
        h["frames"] += 1
        dv, ia, flush, kill, ipc, tid, *_ = d["R_ISSUE"]
        ptr, _, ack, _, pc, _, _, _, ex, cause, *_ = d["COM"]
        before = h["fault_pc"]
        h["retired"] += int(bool(ack))
        h["after_trap_retired"] += int(bool(before and ack))
        if ack or ex:
            issued.discard(ptr)
        if ex:
            h["traps"] += 1
            h["trap_flush"] += int(bool(flush))
            h["access_faults"] += int(cause == 5)
            h["illegal_traps"] += int(cause == 2)
            h["vector_traps"] += int(pc == vector)
            if cause == 5 and pc == ev.BASE+4:
                h["fault_pc"] += 1
                h["fault_csr"] += int(post[:2] == [pc, 5])
                h["fault_after_consume"] += int(h["lsu_error"] > 0)
            else:
                h["other_traps"] += 1
        if flush:
            issued.clear()
        if kill or flush:
            purged.update(addr for addr in delivered if delivered[addr])
            delivered.clear()
        f, l, s = d["F"], d["L"], d["S"]
        h["store_req"] += int(bool(s[0]))
        h["store_accept"] += int(bool(s[0] and s[1]))
        h["host_commit"] += int(bool(s[0] and s[1] and s[2] == ev.HOST))
        h["host_seen"] += int(bool(post[3] or post[4] or post[6]))
        h["mtvec_boot_offset"] += int(post[2] == vector)
        if l[0] and l[1]:
            h["load_accept"] += 1
            h["bad_load_accept"] += int(l[2] == ev.BAD and l[3] == 0)
            h["after_trap_loads"] += int(bool(before))
        if l[7] and l[8] and l[11]:
            h["load_error"] += 1
            h["lsu_error"] += int(d["LSU"][1:6] == [1, 0, 1, 1, 1] and d["LSU"][8] == 5)
        fv, fr, fe, fpc, ins, _ = d["R_FETCH"]
        front = d["FRONT"]
        fire = f[7] and f[8]
        useful = (fire and fv and fr and not fe and not any(
            (front[0], front[1], front[3], front[4], front[7], *d["SIDE"][:2])))
        if ia and not (kill or flush) and not h["rejected_issue"]:
            fifo = delivered.get(ipc)
            if not (dv and tid not in issued and ipc % 4 == 0 and fifo and fifo[0] < t):
                h.update(rejected_issue=1, before_fault=int(not h["fault_pc"]),
                    on_fault=int(bool(ex and cause == 5 and pc == ev.BASE+4)),
                    after_fault=int(bool(before)), invalid=int(not dv),
                    duplicate=int(tid in issued), halfword=int(ipc%4 == 2), odd=ipc%2,
                    no_delivery=int(not fifo), not_earlier=int(bool(fifo and fifo[0]>=t)),
                    vector_first=int(ipc == vector), vector_high=int(ipc == vector+2),
                    text_word=int(ev.BASE <= ipc < ev.BASE+28 and ipc%4 == 0),
                    prior_delivery=int(ipc in seen), discarded_delivery=int(ipc in lost),
                    purged_delivery=int(ipc in purged), aligned_word_seen=int((ipc & ~3) in seen),
                    same_tick_delivery=int(bool(useful and fpc == ipc)),
                    exception_count_before=h["traps"]-int(bool(ex)),
                    load_error_before=h["load_error"]-int(bool(l[7] and l[8] and l[11])))
            else:
                fifo.popleft()
                issued.add(tid)
        if fire:
            h["fetch_errors"] += int(bool(f[11]))
            if useful:
                seen.add(fpc)
                delivered[fpc].append(t)
                h["vector_word_fetch"] += int(fpc == vector)
                h["vector_zero_fetch"] += int(fpc == vector and ins == f[9] == 0)
            else:
                lost.add(fpc)
    h["terminal_match"] = int(h["frames"] == spec["limit"] == 2000 and
        close == [0, 0, 1] and (run["rc"], cook, status) == (2, 1, "fail"))
    return c3_view(h)


# Read-only diagnostic after rejection. A level count cannot distinguish
# a held exception from a second CSR-changing event across a flush.
EDGE_FLAGS = frozenset("""
complete separated load_post vector_pre vector_post vector_event fault_flush
vector_flush gap_quiet gap_csr fresh_request clean_delivery low_owner
high_follows distinct_commit issue_pair aligned_first no_data_write
""".split())


def edge_view(row):
    if (type(row) is not dict or set(row) != EDGE_FLAGS or
            not all(type(k) is str and type(v) is int and v in (0, 1)
                    for k, v in row.items())):
        return {"complete": 0}
    return dict(row)


def edge_summary(samples):
    from collections import deque
    h = dict.fromkeys(EDGE_FLAGS, 0)
    seq = list(samples)
    if (len(seq) != 2000 or seq[-1][3] != [0, 0, 1] or
            any(t != i for i, (t, _, _, _) in enumerate(seq))):
        return {"complete": 0}
    v = ev.BASE + 64
    fault = [ev.BASE + 4, 5, v]
    vector = [v, 2, v]
    h["complete"] = 1
    h["no_data_write"] = int(all(not d["S"][0] and not any(p[3:]) for _, d, p, _ in seq))
    exceptions = [t for t, d, _, _ in seq if d["COM"][8]]
    if len(exceptions) < 2:
        return h
    a, b = exceptions[:2]
    _, first, p, _ = seq[a]
    _, second, z, _ = seq[b]
    x, y = first["COM"], second["COM"]
    h["separated"] = int(b > a + 1)
    h["load_post"] = int(x[2:4] == [0, 0] and x[4] == fault[0] and
                         x[8:10] == [1, 5] and p[:3] == fault)
    h["vector_pre"] = int(y[10:13] == fault)
    h["vector_post"] = int(z[:3] == vector)
    h["vector_event"] = int(y[1:4] == [1, 0, 0] and y[4] == v and y[8:10] == [1, 2])
    h["fault_flush"] = int(first["R_ISSUE"][2] == 1)
    h["vector_flush"] = int(second["R_ISSUE"][2] == 1)
    gap = seq[a+1:b]
    h["gap_quiet"] = int(bool(gap) and all(not (d["COM"][2] or d["COM"][8])
                                         for _, d, _, _ in gap))
    h["gap_csr"] = int(bool(gap) and all(d["COM"][10:13] == post[:3] == fault
                                       for _, d, post, _ in gap))
    h["distinct_commit"] = int(all(h[k] for k in (
        "separated", "load_post", "vector_pre", "vector_post", "vector_event",
        "fault_flush", "vector_flush", "gap_quiet", "gap_csr")))
    pending, delivery, issued = deque(), [], []
    clean = True
    for t, d, _, _ in seq[:b]:
        f, front, rf = d["F"], d["FRONT"], d["R_FETCH"]
        dv, ia, flush, kill, pc, tag, _, _, tw, depth = d["R_ISSUE"]
        if t > a:
            if flush or kill:
                clean = False
            if ia and not (flush or kill):
                valid = (dv == ia == 1 and (tw, depth) == (2, 4) and 0 <= tag < depth and
                         d["P_OPERAND"][:2] == [1, tag] and d["ISSUE"][0] == tag and
                         d["ISSUE"][2] == 1)
                issued.append((t, pc, tag, valid))
        if f[7] and f[8]:
            if not pending:
                return h
            req, addr, aid = pending.popleft()
            if req >= t or f[10] != aid:
                return h
            if (t > a and addr == v and req > a and rf == [1, 1, 0, v, 0, 32] and
                    f[7:10] == [1, 1, 0] and f[11] == 0 and
                    front[:8] == [0, 0, 1, 0, 0, 1, 1, 0] and front[9] == 1 and
                    not any(d["SIDE"][:2])):
                delivery.append(t)
        if f[0] and f[1]:
            if f[3] or len(pending) >= 4:
                return h
            pending.append((t, f[2], f[6]))
            if t > a and f[2] == v:
                h["fresh_request"] = 1
    h["clean_delivery"] = int(clean and len(delivery) == 1)
    if issued:
        t, pc, tag, valid = issued[0]
        h["aligned_first"] = int(valid and pc == v)
        h["low_owner"] = int(h["clean_delivery"] and h["aligned_first"] and
                             delivery[0] < t < b and y[0] == tag and
                             all(j[3] for j in issued) and
                             len({j[2] for j in issued}) == len(issued))
        if len(issued) >= 2:
            u, next_pc, other, ok = issued[1]
            h["high_follows"] = int(h["low_owner"] and t < u < b and
                                    next_pc == v+2 and ok and other != tag)
    h["issue_pair"] = int(h["distinct_commit"] and h["high_follows"])
    return edge_view(h)


def checked_observation(row, case, spec, mem, run, log, bus, stderr, cook, status, sim):
    args = (case, spec, mem, run, log, bus, stderr, cook, status, sim)
    try:
        regular = ev.judge(*args)
    except ValueError as exc:
        if case == "C3" and str(exc) == "trap":
            # Never grant credit to the old case. Its rejection must be
            # independently explained by a complete second trace walk.
            row["legacy_rejection"] = "trap"
            legacy = ev.judge(*args, regression=True)
            row["regression_hit"] = True
            return legacy
        if case in ("C3", "C3b"):
            try:
                row["c3_failure"] = c3_summary(ev.frames(log, run, spec), spec, run, cook, status)
                row["c3_transition"] = edge_summary(ev.frames(log, run, spec))
            except Exception:
                row["c3_failure"] = {"incomplete": 1}
        raise
    need(case != "C3", "legacy_unexpected")
    return regular


def remaining_seconds(start, now):
    need(now >= start, "clock")
    secs = LIMIT-(now-start)
    need(secs > 5, "deadline")
    return secs-5


class Candidate:
    def __init__(self, root, doc, started):
        self.owner = private_dir(root)
        self.base = root/"checkout"
        self.root, self.doc, self.started = root, doc, started
        self.lock = parse((HERE/"lock.json").read_bytes())
        self.model = self.binary = None
        self.tokens = set()
        self.cfg = root/"config"
        self.cfg.mkdir()
        (self.cfg/"compiler.yml").write_text(CONFIG)
        self.env = dict(PATH="/usr/bin:/bin", HOME=str(root), TMPDIR=str(root), XDG_CACHE_HOME=str(root/"cache"),
                        PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", CCACHE_DISABLE="1",
                        LANG="C.UTF-8", LC_ALL="C.UTF-8", CONFIG_DIR=str(self.cfg),
                        GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                        GIT_ATTR_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1",
                        GIT_NO_LAZY_FETCH="1", GIT_LFS_SKIP_SMUDGE="1", GIT_OPTIONAL_LOCKS="0",
                        GIT_CEILING_DIRECTORIES=str(root), OBI_BOUND="1")
        self.git = ["/usr/bin/git", "-c","fetch.fsckObjects=true", "-c", "core.hooksPath=/dev/null", "-c", "maintenance.auto=false",
                    "-c", "gc.auto=0", "-c", "credential.helper=", "-c", "protocol.allow=never",
                    "-c", "http.followRedirects=false", "-c", "submodule.recurse=false"]

    def stage(self, name):
        self.stop_at = min(time.monotonic()+BUDGET[name], self.started+LIMIT)
        self.doc["stages"].append(dict(name=name, status="INCOMPLETE"))

    def remaining(self):
        now = time.monotonic()
        seconds = min(remaining_seconds(self.started, now), self.stop_at-now)
        need(seconds>0, "deadline")
        return seconds

    def ok(self):
        self.remaining()
        self.doc["stages"][-1]["status"] = "CHECKED"

    def call(self, cmd, timeout=30, cwd=None, env=None, capture=False, checked=True, watcher=None):
        cwd = cwd or self.base
        verify_owner(self.root,self.owner,self.doc)
        need(not children(), "private_owner")
        need(self.root == cwd or self.root in cwd.parents, "cwd")
        need(cwd.resolve(strict=True) == cwd, "cwd")
        idx = len(self.doc["steps"])
        log = self.root/f"log-{idx}"
        cap = self.root/f"capture-{idx}"
        start = time.monotonic()
        seconds = min(timeout, self.remaining())
        tool_make = (cmd == VL_MAKE and cwd == self.root/"verilator" and
                     self.doc["stages"][-1]["name"] == "verilator" and
                     checked is True and watcher is None and not capture)
        step = dict(rc=None, argv=digest(json.dumps(cmd).encode()), output=None)
        if tool_make:
            step.update(direct_state="pending", child_state="unchecked", cleanup_state="unneeded")
        self.doc["steps"].append(step)
        with log.open("xb") as err, cap.open("xb") as result:
            p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                                 stdout=result if capture else err, stderr=err,
                                 preexec_fn=bound_software if watcher is not None else bound_output,
                                 start_new_session=True, env={**self.env, **(env or {})})
            try:
                step["rc"] = p.wait(timeout=seconds) if watcher is None else watcher.wait(p, seconds)
                check_wait(step, tool_make, start + seconds)
            except BaseException as exc:
                # The identity-checked job owns all of these direct/adopted children.
                # Preserve the first error. No result or private cleanup on uncertainty.
                try:
                    finish_owned()
                    step["writers_stopped"] = True
                except Exception:
                    step["writers_stopped"] = False
                if tool_make:
                    if step["direct_state"] == "pending":
                        step["direct_state"] = ("timeout" if isinstance(exc, subprocess.TimeoutExpired)
                                                else "unknown")
                    step["cleanup_state"] = "stopped" if step["writers_stopped"] else "unconfirmed"
                    try:
                        make_failure(self, step, log)
                    except Exception:
                        step["failure_recorded"] = False
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise ValueError("timeout") from None
                raise
            finally:
                step["seconds"] = round(time.monotonic()-start, 3)
        private_log = bounded_log(self.root,log,32 << 20)
        step["output"] = digest(private_log)
        if p.returncode:
            annotate(step, private_log)
        payload = bounded_log(self.root, cap, 2 << 20)
        if capture:
            step["captured"] = digest(payload)
        need(not checked or p.returncode == 0, "subprocess")
        self.remaining()
        return (payload.decode().strip() if capture else p.returncode), p.pid

    def g(self, cwd, *args, protocol=""):
        return self.call(self.git+list(args), timeout=135 if protocol else 30, cwd=cwd,
                         env=dict(GIT_ALLOW_PROTOCOL=protocol), capture=True)[0]

    def repo(self, d, url, head, tree, source=False):
        if os.path.lexists(d):
            need(d.resolve() == d and d.is_dir() and not list(d.iterdir()), "git_directory")
        else:
            plain(self.root, d, fresh=True).mkdir()
        self.g(d,"init","--template=","--initial-branch=abi-local","-q")
        if not source:
            need(url in SUITES or re.fullmatch("https://github.com/(openhwfoundation|pulp-platform)/[A-Za-z0-9._-]+", url),
                 "dependency_origin")
        self.g(d, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
               "--depth=25" if source else "--depth=1", url, head, protocol="file" if source else "https")
        need(self.g(d, "rev-parse", head+"^{tree}") == tree and not self.g(d, "remote"), "git_tree")
        need(self.g(d,"rev-parse","--verify",head+"^{commit}")==head, "git_commit")
        self.g(d,"fsck","--strict","--no-reflogs","--no-dangling",head)
        self.g(d, "checkout", "--detach", "-q", head)
        need(self.g(d, "rev-parse", "HEAD") == head, "git_head")

    def source_head(self):
        src = Path.cwd()
        need(HERE == src/".github/obi60x" and src.resolve() == src and
             src == Path(os.environ["GITHUB_WORKSPACE"]), "checkout")
        sha = self.doc["source_sha"]
        tree = subprocess.check_output(self.git+["rev-parse", "HEAD", "HEAD^{tree}", "HEAD^"],
                                       cwd=src, env=self.env, stderr=subprocess.DEVNULL, timeout=15).decode().split()
        need(len(tree) == 3 and tree[0] == sha and tree[2] == PREVIOUS
             and re.fullmatch("[a-f0-9]{40}", tree[1]), "checkout_sha")
        return tree


    def snapshot(self):
        src = Path.cwd()
        checkout, tree, parent = self.source_head()
        doc = self.doc
        doc.update(tree=tree, actual_checkout=checkout, actual_parent=parent)
        b, lock = self.base, self.lock
        self.repo(b, str(src), checkout, tree, True)
        history = self.g(b, "cat-file", "commit", checkout).split("\n\n",1)[0].splitlines()
        need([l for l in history if l.startswith("parent ")] == ["parent "+PREVIOUS] and
             history[0] == "tree "+tree and self.g(b, "rev-parse", PREVIOUS+"^{tree}")==PREVIOUS_TREE,
             "parent")
        need(self.g(b,"rev-parse",PARENT+"^{tree}")==TREE and
             lock["inputs"]["B"] == dict(head=PARENT,tree=TREE), "base")
        lock_bytes = raw(self.root, b/LOCK_PATH)
        need(parse(lock_bytes)==lock, "lock")
        allowed = expected_delta(lock, digest(lock_bytes))
        direct = self.g(b, "diff", "--name-status", "--no-ext-diff", "--no-textconv",
                        "--no-renames", PREVIOUS, checkout).splitlines()
        verify_direct(direct)
        need(self.g(b, "rev-parse", PREVIOUS+":"+BENDER) ==
             "1744d93a73da690adc418cc62cea04aa57abf896", "bender_preimage")
        diff = self.g(b, "diff", "--name-status", "--no-ext-diff", "--no-textconv",
                      "--no-renames", PARENT, checkout).splitlines()
        need(diff == name_status(allowed), "delta")
        for n,(op,mode,before,after) in allowed.items():
            body = raw(self.root,b/n)
            info = self.g(b, "ls-tree", checkout, "--", n)
            need(info.startswith(mode+" blob ") and info.endswith("\t"+n) and
                 git_oid("blob", body)==info.split()[2] and digest(body)==after, "entry")
            need((src/n).resolve(strict=True)==src/n and (src/n).read_bytes()==body, "source_checkout")
            old = self.g(b, "ls-tree", PARENT, "--", n)
            if op=="M":
                need(n==BENDER and old.startswith("100644 blob ") and
                     digest(subprocess.check_output(self.git+["cat-file","blob",PARENT+":"+n],
                         cwd=b,env=self.env,stderr=subprocess.DEVNULL,timeout=10))==before, "bender_preimage")
            else:
                need(not old, "preimage")
        doc.update(delta_sha256=digest(json.dumps(allowed,sort_keys=True,separators=(",",":")).encode()),
                   bender_sha256=allowed[BENDER][3], lock_sha256=digest(lock_bytes))
        paths = list(lock["inputs"])
        need(paths == ["B", "core/cache_subsystem/hpdcache", "core/cvfpu",
                       "core/cvfpu/src/fpu_div_sqrt_mvp", "verif/core-v-verif"], "closure")
        for k in paths[1:]:
            v = lock["inputs"][k]
            parent = "core/cvfpu" if k.startswith("core/cvfpu/") else ""
            relative = str(Path(k).relative_to(parent or "."))
            need(self.g(b/parent,"ls-tree","HEAD","--",relative)
                 == f"160000 commit {v['head']}\t{relative}", "gitlink")
            need(digest(raw(self.root,b/parent/".gitmodules")) ==
                 self.lock["module_files"][parent or "B"], "module_file")
            declared = self.g(b/parent,"config","--no-includes","--file",".gitmodules",
                              "--get-regexp",r"^submodule\..*\.(path|url)$")
            entries = {}
            for entry in declared.splitlines():
                key,value = entry.split(None,1)
                need(key not in entries, "duplicate_module")
                entries[key]=value
            owner, = [name[:-4] for name,value in entries.items() if name.endswith(".path") and value==relative]
            need(entries[owner+"url"]==v["url"], "declared_url")
            doc["dependency_index"]=paths.index(k)
            number,transport = route_spec(k,entries[owner+"url"],v)
            identity = (repository_identity(k,number,self.stop_at,doc) if number is not None
                        else dict(id=None,direct=True))
            doc.setdefault("repository_identity",{})[k]=identity
            self.repo(b/k, transport, v["head"], v["tree"])
            identity.update(gitlink_verified=True,checkout_verified=True,
                            head=v["head"],tree=v["tree"])
        self.assert_heads()
        doc["pins"] = {k:[v["head"],v["tree"]] for k,v in lock["inputs"].items()}

    def profile(self):
        cfg = self.base/"config/target"/TARGET
        desc = load_yaml(cfg/"testbench_cfg.yml", self.root)
        isa = load_yaml(cfg/"isa.yml", self.root)
        rtl = raw(self.root,cfg/"rtl_cfg_pkg.sv").decode("utf8")
        need(desc["hier"]=="obi" and isa["march"]==ISA and isa["mabi"]=="ilp32"
             and "localparam CVA6ConfigXlen = 32;" in rtl and
             "MemSubsystem: config_pkg::MEM_OBI," in rtl, "target_isa")
        self.doc["configuration"] = dict(isa=ISA,mabi="ilp32",memory="MEM_OBI",
            xlen=32,software="rv32i",rtl_sha256=digest(rtl.encode("utf8")),
            flist_sha256=digest(raw(self.root,cfg/"Flist.cva6")))


    def assert_heads(self):
        for k, v in self.lock["inputs"].items():
            base = k == "B"
            d = self.base if base else self.base/k
            head = self.doc["source_sha"] if base else v["head"]
            tree = self.doc["tree"] if base else v["tree"]
            need(self.g(d, "rev-parse", "HEAD", "HEAD^{tree}").split() == [head, tree], "head_drift")
            need(not self.g(d, "diff", "--cached", "--name-only", "HEAD"), "index")

    def cook(self, args, timeout, *, env=None, sw=None):
        cmd = [CP, "-BSs", "./cook.py", *args]
        if sw:
            cmd = ["/usr/bin/strace", "-ff", "-ttt", "-s", "16384", "-o", str(sw),
                   "-e", SW_SYS, "--", *cmd]
            watcher = ObjectCapture(self.root)
            try:
                pair = self.call(cmd, timeout=timeout, env=env, checked=False, watcher=watcher)
                self.objects = watcher.snapshot() if pair[0]==0 else {}
                return pair
            finally:
                watcher.close()
        return self.call(cmd, timeout=timeout, env=env, checked=False)

    def inputs(self):
        b, lock = self.base, self.lock
        plain(self.root, b/"build", fresh=True)
        check_projection(self.root, b, lock, False)
        trace = self.root/"git-trace"
        rc, _ = self.cook(["git-dependencies", "--submodules-only"], 60,
                          env={"GIT_TRACE2_EVENT": str(trace)})
        self.doc["cook_dependencies_rc"] = rc
        need(rc == 0, "dependencies")
        log = b/"build/git_dependencies/cook_report.yml"
        report = load_yaml(log, self.root)
        need(report["recipe"] == "git-dependencies" and report["status"] == "pass"
             and report["label"] == "PASS" and
             report["context"]["submodules_only"] is True and report["context"]["force"] is False
             and report["context"]["repo"] == [] and log.read_bytes().count(b"Applied patch:") == 13,
             "dependency_report")
        check_git_trace(raw(self.root, trace), b, lock["patches"])
        check_projection(self.root, b, lock, True)
        self.assert_heads()
        for k in lock["inputs"]:
            if k == "B":
                expected = set(lock["witness"])
                d = b
            else:
                d = b/k
                expected = {p[len(k)+1:] for p in lock["paths"] if p.startswith(k+"/")}
                if k in lock["witness"]:
                    expected.add(".gitignore")
            actual = set(self.g(d, "diff", "--name-only", "--no-renames").splitlines())
            actual.update(self.g(d, "ls-files", "--others", "--exclude-standard").splitlines())
            if k == "B":
                actual.discard("build/git_dependencies/cook_report.yml")
            need(actual == expected, "dependency_delta")
        self.doc.update(projection=lock["combined"], dependency_report=digest(log.read_bytes()))

    def verilator(self, d, blobs):
        include, record = flex_setup(self, blobs)
        self.call(["/usr/bin/autoconf"], 45, cwd=d)
        # Use the locked LLVM driver for this private C++ configuration.
        # VL_NOOPT controls compilation of the tool alone, not the DUT.
        verify_host(self.lock, True)
        cxx = " ".join(FLEX_CXX)
        self.call(["/bin/sh", "./configure", "--prefix="+str(self.root/"local")], 90,
                  cwd=d, env={"CXX": cxx, "LEX": FLEX_EXE, "CPPFLAGS": include})
        mk = raw(self.root, d/"src/Makefile_obj")
        need(("CXX = "+cxx).encode() in mk.splitlines() and
             b"CFG_CXXFLAGS_PCH_I = -include-pch" in mk.splitlines(), "verilator")
        self.doc["tools"]["host_cxx"] = "clang18-cxx-pch"
        flex_make_config(mk, include)
        header = flex_header(self.root, self.root/"flex-input", self.lock["flex_inputs"])
        need(include == "-I"+str(header.parent), "flex_include")
        for exe in (FLEX_EXE, FLEX_CXX[0]):
            locked(exe, self.lock["host"][exe], True)
        record.update(phase="building", makefile_sha256=digest(mk))
        # Archive mode explicitly supported by this locked src/config_rev.
        # The full source commit labels only this build. Still verify the
        # emitted revision, executable version and both actual binaries.
        rev = archive_revision(self.lock["verilator"], raw(self.root, d/"src/config_rev"))
        need(not os.path.lexists(d/"src/config_rev.h"), "verilator")
        self.call(VL_MAKE, 670, cwd=d, env={"VERILATOR_SRC_VERSION": rev})
        revision_header = raw(self.root, d/"src/config_rev.h", 1024)
        verify_revision(rev, revision_header)
        self.doc["tools"]["source"] = rev
        need(flex_header(self.root, self.root/"flex-input", self.lock["flex_inputs"]) == header,
             "flex_header")
        dep = flex_dependencies(raw(self.root, d/"src/obj_opt/V3ParseLex.d", 2 << 20), header)
        record.update(phase="build_checked", actual_dep_sha256=dep)
        self.env.update(PATH=str(d/"bin")+":/usr/bin:/bin", VERILATOR_ROOT=str(d))
        exe = d/"bin/verilator"
        v = self.call([str(exe), "--version"], capture=True)[0]
        need(re.match(r"^Verilator 5\.050\b", v), "verilator")
        self.doc["tools"].update(verilator="5.050", source=self.lock["verilator"]["commit"],
                                 launcher=digest(raw(self.root, exe)),
                                 backend=digest(raw(self.root, d/"bin/verilator_bin", 512 << 20)))

    def build(self):
        b = self.base
        self.doc["build"] = "INCOMPLETE"
        plain(self.root, b/"build"/TARGET, fresh=True)
        path = b/"build"/TARGET/"elab"/PR
        rc, _ = self.cook([COMP, "-t", TARGET, "-j", "2"], 670)
        self.doc["build_rc"] = rc
        self.doc["build"] = "FAIL" if rc else "UNVERIFIED"
        for k in ("compilation.log", "cook_report.yml", "compilation.command", "verilator.version"):
            if os.path.lexists(path/k):
                self.doc[k+"_sha256"] = digest(raw(self.root, path/k))
        if rc and os.path.lexists(path/"compilation.log"):
            annotate(self.doc["steps"][-1], bounded_log(self.root,path/"compilation.log",32<<20))
        need(rc == 0, "compile_rc")
        ev.owner(self.root, path, COMP)
        args = shlex.split(raw(self.root, path/"compilation.command").decode())
        need(args[:5] == [str(self.root/"verilator/bin/verilator"), "--build", "-j", "2", "-DN_OBI_60X"]
             and args[args.index("--Mdir")+1] == str(path)
             and args[args.index("--top-module")+1] == TOP and str(b/"config/target"/TARGET/"Flist.cva6") in args
             and raw(self.root, path/"verilator.version").startswith(b"Verilator 5.050"), "build_command")
        self.binary = path/("V"+TOP)
        self.model = ev.check_build(rc, load_yaml(path/"cook_report.yml", self.root),
                                    load_yaml(path/"cook_manifest.yml", self.root),
                                    raw(self.root, self.binary, 512 << 20),
                                    raw(self.root, path/"compilation.log"))
        need(os.access(self.binary, os.X_OK), "executable")
        self.doc.update(build="CHECKED", model_sha256=self.model)

    def control(self, row):
        case = row["id"]
        spec = dict(self.lock["controls"][case])
        orig = case in ev.ORIGINALS
        if orig:
            need(fixed_sources(self,True)==self.doc["five_inputs"]["after"],"al_source")
            row.update(selection=spec["selector"],run_key=spec["key"],progress={})
            spec.update(_labels={},_progress=row["progress"])
        if case in ev.HELLO+ev.BENCH:
            verify_abi(self,spec,case==ev.HELLO[0])
        elif case in ev.AN:
            path=self.base/"build"/"an-crt.h"
            if case==ev.AN[0]:
                plain(self.root,path,fresh=True)
                with path.open("xb") as f:
                    f.write(AN_HEADER)
            need(raw(self.root,path)==AN_HEADER and spec["adapter"]==digest(AN_HEADER),"an_header")
        key = spec["key"]
        out = self.base/"build"/TARGET
        comp = out/"compile"/key
        sim = out/"simulation"/PR/key
        plain(self.root, comp, fresh=True)
        plain(self.root, sim, fresh=True)
        self.assert_heads()
        check_projection(self.root, self.base, self.lock, True)
        row["reason"] = "software"
        row["evidence_status"] = "SOFTWARE_PENDING"
        sw = self.root/("compiler-"+case)
        need(not list(self.root.glob(sw.name+".*")), "not_fresh")
        verify_host(self.lock, True)
        need(not os.path.lexists(LLVM+"size") and not os.path.lexists(LLVM+"git"), "size_shadow")
        need([(k,self.lock["inputs"][k]["head"]) for k,v in PATCH_GITLINKS]==list(PATCH_GITLINKS),
             "gitlink")
        attested = self.lock["host_contract"]["commands"][case]
        need(attested["source_sha256"]==digest(raw(self.root,self.base/spec["source"])) and
             [CP,"-BSs","./cook.py",*control_args(spec)]==attested["cook"] and
             [CP,"-BSs","./cook.py",*run_args(spec)]==attested["run"], "control_command")
        if orig:
            # Hash the actual preprocessor output from a separate fixed invocation.
            # The traced Cook invocation below must also open exactly the locked source set.
            driver=attested["driver"]
            args=[v for v in driver[:driver.index("-o")] if not v.startswith(("-T","-fuse-ld="))]
            args += [driver[-1],"-E","-P"]
            try:
                pp,_=self.call(args,15,capture=True)
            except Exception:
                al_diagnostic(self,row)
                raise
            indices=[int(x) for x in re.findall(r"\btest_([0-9]+)\s*:",pp)]
            if case in ev.BENCH:
                need(all(x in pp for x in ("_start:", "GLOBAL_PATTERN_", "void _init(", "tohost_exit")),"an_preprocess")
            elif case in ev.HELLO:
                need(all(x in pp for x in ("_start:", "Hello World !","void _init(","init_tls();","tohost_exit","__udivdi3(")),"an_preprocess")
            elif case in ev.AN:
                need(all(pp.count(k)==1 for k in ("_start:", "main:", "_init:", "_exit:", "\ntohost:")),"an_preprocess")
            else:
                need(indices==[p["num"] for p in spec["points"]] and "tohost" in pp,"al_preprocess")
            row["preprocessed_sha256"]=digest(pp.encode())
            row["preprocessed_numbers"]=len(indices)
        rc, _ = self.cook(control_args(spec), 45, sw=sw)
        if case in ev.HELLO+ev.BENCH:
            verify_abi(self,spec)
        elif case in ev.AN:
            need(raw(self.root,path)==AN_HEADER,"an_header")
        if rc and orig:
            al_diagnostic(self,row)
        row["sw_rc"] = rc
        need(rc == 0, "software")
        traces = {}
        for f in self.root.glob(sw.name+".*"):
            need(re.fullmatch(re.escape(sw.name)+r"\.[1-9][0-9]*", f.name), "compiler_pid")
            need(len(traces) < 128, "compiler_chain")
            traces[int(f.suffix[1:])] = raw(self.root, f, 4<<20)
            need(sum(map(len,traces.values()))<=8<<20, "compiler_chain")
        row["compiler"] = trace_sources(traces, self.lock["host_contract"]["commands"][case], self.base,
                                       self.objects, self.doc["tools"]["five_rtlib_sha256" if orig else "rtlib_absent_path_sha256"], row)
        verify_host(self.lock, True)
        row["compiler"]["trace_sha256"] = digest(json.dumps(
            {k:digest(v) for k,v in traces.items()}, sort_keys=True).encode())
        for suffix in (".size", ".dump"):
            row["sw"+suffix+"_sha256"] = digest(raw(self.root, comp/(key+suffix), 4<<20))
        rep = load_yaml(comp/"cook_report.yml", self.root)
        swm = load_yaml(comp/"cook_manifest.yml", self.root)
        need(rep["recipe"] == swm["recipe"] == "sw-compile" and rep["status"] == "pass",
             "software_report")
        expected = dict(target=TARGET, test_name=key, toolchain=LABEL, march=ISA if orig else "rv32i", mabi="ilp32",
                        linker_file=LINK, preprocessor_directives=spec["defines"], options=spec["options"] if spec.get("units") else AN_OPTS if spec.get("an") else FIVE_OPTS if orig else OPTS,
                        src_files=spec.get("units",[spec["source"]]))
        opts = swm["options"]
        mismatch=sum(1<<j for j,(k,v) in enumerate(expected.items()) if opts.get(k)!=v)
        addr=int(opts["symbols"]["tohost"],16)
        if case in ev.BENCH:
            row["progress"].update(manifest_mask=mismatch,
                    host_page=(addr-ev.BASE)//4096 if ev.BASE<=addr<ev.BAD and not addr%4096 else -1)
        need(mismatch==0,"software_manifest")
        need(addr==ev.HOST,"bm_host_address")
        elf_path = comp/(key+".elf")
        b = raw(self.root, elf_path)
        if orig:
            row["elf_sha256"]=digest(b)
            row["progress"]["elf_flags"]=struct.unpack_from("<I",b,36)[0]
        mem, image, segments = ev.inspect_elf(b, case, spec)
        if case == "C3b":
            dump = raw(self.root, comp/(key+".dump"), 4<<20)
            need(digest(dump) == row["sw.dump_sha256"], "disassembly")
            row["resident_dump_words"] = ev.resident_dump(dump, spec)
        hashes = [self.model, digest(b), digest(image)]
        ev.owner(self.root, self.binary.parent, COMP)
        need(digest(raw(self.root, self.binary, 512 << 20)) == self.model, "model_drift")
        row.update(elf_sha256=hashes[1], model_sha256=self.model, hex_sha256=hashes[2],
                   reason="simulation_unconfirmed", evidence_status="UNVERIFIED")
        need(raw(self.root,elf_path)==b and not os.path.lexists(sim), "elf_prelaunch")
        rc, pid = self.cook(run_args(spec), 85)
        row["cook_rc"] = rc
        for n in ("launch.json", "obi_probe.log", "obi_bus.log", "driver.stderr", "cook_report.yml"):
            if os.path.lexists(sim/n):
                row[n+"_sha256"] = digest(raw(self.root, sim/n, (420 if case in ev.BENCH else 128)<<20))
        ev.owner(self.root, sim, SIM)
        log, bus, stderr = (raw(self.root, sim/k, (420 if case in ev.BENCH else 128)<<20) for k in ("obi_probe.log", "obi_bus.log", "driver.stderr"))
        row["stop_diagnostic"] = ev.diagnostic_stop(log)
        run = parse(raw(self.root, sim/"launch.json", 16384))
        preload_mem = raw(self.root, sim/"preload.hex", 8 << 20)
        token = ev.binding(run, model=hashes[0], elf=hashes[1], image=hashes[2], pid=pid,
                           binary=self.binary, sim=sim, spec=spec, log=log, bus=bus, stderr=stderr,
                           preload=preload_mem, used=self.tokens)
        need(type(run["rc"]) is int and -255 <= run["rc"] < 256 and len(token) == 32, "driver")
        row.update(executed=True, driver_rc=run["rc"], raw_verdict="FAIL" if run["rc"] else "PASS",
                   reason="control_unverified", source_sha=self.doc["source_sha"], tree=self.doc["tree"],
                   run_id=self.doc["run_id"], attempt=1)
        self.doc["dut_sha"] = self.doc["source_sha"]
        ev.readback(preload_mem, mem)
        row["readback_sha256"] = digest(preload_mem)
        if case == "C3b":
            need(row["readback_sha256"] == spec["expected_preload_sha256"], "resident_image")
        need(digest(raw(self.root, self.binary, 512 << 20)) == self.model
             and raw(self.root, elf_path) == b and raw(self.root, sim/"elf_image.hex") == image,
             "post_inputs")
        preload = parse(raw(self.root, sim/"elf_image.json"))
        need(preload == dict(elf=str(elf_path.relative_to(self.base)), elf_sha256=hashes[1],
             entry=f"0x{ev.BASE:08x}", tohost=f"0x{ev.HOST:08x}", segments=segments, words=len(mem),
             hex_sha256=hashes[2], model=str(self.binary.relative_to(self.base)), model_sha256=self.model,
             manifest_model_sha256=self.model), "preload")
        report = load_yaml(sim/"cook_report.yml", self.root)
        manifest = load_yaml(sim/"cook_manifest.yml", self.root)
        need(report["recipe"] == manifest["recipe"] == SIM and
             report["context"]["test_name"] == key and report["context"]["target"] == TARGET
             and manifest["options"] == dict(target=TARGET, test_name=key, elf_sha256=hashes[1])
             and report.get("fail_kind") == ("test" if case != "C1" and rc else None), "simulation_report")
        row["capture_sha256"] = digest(token.encode("ascii"))
        row["launch_pid_verified"] = True
        need(report["status"] in ("pass", "fail"), "simulation_report")
        row["cook_status"] = report["status"]
        if orig:
            need(fixed_sources(self,True)==self.doc["five_inputs"]["after"],"al_source")
            try:
                row["observation"]=ev.judge(case,spec,mem,run,log,bus,stderr,rc,report["status"],sim)
            except ValueError as exc:
                # A rejected proof stays red. Continue with a fresh program only after rechecking ownership.
                reason=dict(stage=case,**fault(exc))
                row.update(reason=reason["code"],evidence_status="OBSERVED_MISMATCH",rejected=reason)
                if self.doc["first_error"] is None:
                    self.doc["first_error"]=reason
                self.doc["originals"][case]="REJECTED"
        else:
            row["observation"] = checked_observation(row, case, spec, mem, run, log, bus, stderr, rc, report["status"], sim)
        self.assert_heads()
        check_projection(self.root, self.base, self.lock, True)
        batch(self.doc)
        if orig:
            if "rejected" in row:
                return
            self.doc["originals"][case]="MATCHED"
            row.update(reason="matched_original",expectation_met=True,evidence_status="OBSERVED_MATCH_REVIEW_REQUIRED")
            return
        if case == "C3":
            need(row.get("regression_hit") is True, "legacy_missing")
            row.update(reason="original_rejected", expectation_met=False,
                       evidence_status="LEGACY_REJECTION_CONFIRMED")
            return
        row.update(reason="matched_control", expectation_met=True,
                   evidence_status="OBSERVED_MATCH_REVIEW_REQUIRED")

    def preflight(self, inventory=False):
        self.stage("host")
        need(not process_owner(), "private_owner")
        inventory_linux(self, inventory)
        self.ok()

    def execute(self):
        doc, lock = self.doc, self.lock
        self.preflight()
        need(doc["tools"]["host"]=="EXPERIMENTAL_MATCH", "host_inventory")
        self.stage("checkout")
        self.snapshot()
        load_five(self)
        self.ok()
        self.stage("fixed_materials")
        site, vsrc = materials(self.root, lock, self.stop_at)
        flex = flex_contract(lock["flex_inputs"])
        blobs = {k: download(v, "archive.ubuntu.com", self.stop_at)
                 for k, v in flex["packages"].items()}
        sys.path.insert(0, str(site))
        self.env["PYTHONPATH"] = str(site)
        self.remaining()
        offline()
        banner, _ = self.call([CP,"-ISB","-c",self.deny_check], 8, self.root, capture=True)
        need(banner=="NETWORK_DENIED", "offline")
        doc["tools"]["inherited_seccomp"] = True
        doc["tools"]["post_filter_mappings"] = loaded_host(lock)
        doc["tools"]["materials"] = dict(wheels=len(lock["wheels"]), pinned=True,
            evidence=digest(json.dumps([lock["wheels"],lock["verilator"],lock["inputs"]],sort_keys=True).encode()))
        self.ok()
        self.stage("cook_dependencies")
        self.profile()
        self.inputs()
        self.ok()
        self.stage("verilator")
        self.verilator(vsrc, blobs)
        need(self.doc["tools"]["flex"]["phase"] == "build_checked", "flex_include")
        self.ok()
        self.stage("build")
        self.build()
        self.ok()
        self.stage("control_tools")
        verify_host(lock, True)
        doc["tools"]["control"] = "LLVM 18 / LLD / RV32I / ILP32"
        need(lock["host_contract"]["control_path"] == "/usr/lib/llvm-18/bin:/usr/bin", "search_path")
        self.env["PATH"] = lock["host_contract"]["control_path"]
        self.env["CCACHE_DISABLE"] = "1"
        need(not lock["experimental"]["compiler_rt_archives"] and (self.cfg/"compiler.yml").read_text()==CONFIG, "tool_contract")
        self.ok()
        for row in doc["cases"]:
            self.stage(row["id"])
            self.control(row)
            self.ok()
            if "rejected" in row:
                self.doc["stages"][-1]["status"]="FAILED"
        self.assert_heads()
        verify_host(lock, False)
        verify_host(lock, True)
        need(not children() and self.owner==private_dir(self.root), "private_owner")
        self.remaining()
        final=self.source_head()
        need(final==[doc["actual_checkout"],doc["tree"],PREVIOUS] and
             doc["launcher_sha"]==doc["source_sha"], "checkout_sha")
        doc.update(checkout_after=final[0], checkout_tree_after=final[1], writers_stopped=True)
        finish_controls(doc)

REVIEWED_CODES = frozenset("""
an_alias an_byte an_calls an_cdata an_chain an_cload an_compare an_count an_cpath an_csr an_cstore an_end an_exit an_failure an_format an_gate an_handler an_header an_hook an_irq an_link an_log an_mret an_mtval an_operands an_path an_preprocess an_ras an_return an_side_effect an_stack an_start an_system an_tls an_trap an_write an_labels bm_host_address bm_label bm_pc bm_ready bm_end bm_frame bm_response bm_window bm_count bm_state bm_crc bm_params bm_exception bm_stop bm_bus bm_header bm_field bm_store bm_range bm_host an_pair an_hello an_abi an_undefined an_mask an_labels an_stall an_local an_cancel an_misaligned an_stim an_token an_word an_hook
flex_contract flex_decoder flex_archive flex_tar flex_member flex_identity
flex_header flex_source flex_include flex_prefix flex_object flex_generate flex_compile flex_makefile
reset_vector slot_identity slot_time high_without_low high_slot missing_high instruction_word low_slot
disassembly resident_image vector_csr csr_continuity unexpected_write extra_load
legacy_alias trap_flush resident_retirement resident_issue resident_delivery resident_path
legacy_missing legacy_unexpected stale_fetch original_rejected
accepted_issue alias_escape alias_loop alias_mode alias_owner allowlist
archive archive_size backend backend_order base bender_contract
bender_preimage bounds buffer build_command build_failure bus_header
bus_log candidate capability capture checkout checkout_sha
cleanup_unconfirmed clock closure commit_owner compare_operands compile_rc
compiler_chain compiler_clock compiler_exec compiler_exit compiler_order compiler_parent
compiler_pid compiler_trace compiler_wait constant consumer control_command
control_data control_flow control_gate control_program cwd cycle
deadline declared_url deleted_path delta dependencies dependency_delta
dependency_origin dependency_report direction directory_owner drain driver
driver_report duplicate_elf duplicate_key duplicate_module duration dynamic
early_store elf_prelaunch elf_size entry error_chain error_message
exec_args executable fall fault_consumer fault_issue fetch_word
file_owner file_size flush_load foreign_row framing front
git_commit git_directory git_exit git_head git_owner git_prefix_count
git_prefix_cwd git_prefix_event git_prefix_exec git_prefix_miss git_prefix_order git_prefix_parent
git_sequence git_start git_trace git_tree gitlink grant_memory
grant_owner head_drift held_payload host_abi host_alias host_bytes
host_inventory host_mapping host_mode host_package host_parent host_race
identity image_metadata incomplete index input_count invocation
issue_taps launch layout license link_abi link_archive
link_input link_output link_script link_search load load_data
load_id load_issue load_writeback lock log_size logs
member metadata_endpoint metadata_length missing_parent mixed_identity model_digest
model_drift module_file not_fresh object_abi object_lifetime object_missing
object_owner object_race object_symbols object_unbound object_watch offline
orphan_store overlap ownership package_duplicate package_file parent
patch patched_path path pid pipeline platform
port post_inputs pre_done pre_row pre_tick preimage
preload private_owner private_parent probe_count probe_shape process_leak
projection projection_size queue raw_result read_buffer readback_index
readback_size readback_word redirect reset response retire
rise route rtlib_disagreement rtlib_query rtlib_stdout rtlib_unapproved
run_header runtime_error rv32i search_miss search_path selection
self_check sequence side simulation_report size_shadow software
software_manifest software_report source source_checkout source_identity source_member
source_pin source_root stop store_commit store_id store_owner
strings subprocess summary symbol_duplicate symbol_section symbols
target_isa timeout tohost tool tool_contract tool_version
trailing trap truncated undeclared undefined unexpected_error
unlocked_tool unmapped unsupported_exec verdict verilator verilator_make violations
wheel wheel_link witness
""".split()) | frozenset(
    "trace_" + kind + "_" + role
    for kind in ("dot", "base", "chdir", "fchdir", "sigpipe", "signal", "resumed", "marker", "unknown")
    for role in ("unbound", "cook", "clang", "lld", "objdump", "size", "nm")
)


REVIEWED_CODES |= frozenset(['al_access', 'al_add', 'al_base', 'al_branch', 'al_comparison', 'al_delivery', 'al_discard', 'al_duplicate', 'al_early', 'al_edges', 'al_end', 'al_exception', 'al_extra', 'al_fail', 'al_gate', 'al_hart', 'al_host', 'al_jump', 'al_labels', 'al_link', 'al_load', 'al_map', 'al_missing', 'al_mret', 'al_opcode', 'al_open', 'al_operands', 'al_order', 'al_patch', 'al_pc', 'al_preprocess', 'al_raw', 'al_readback', 'al_registers', 'al_skip', 'al_source', 'al_split', 'al_spurious', 'al_store', 'al_system', 'al_tail', 'al_waw', 'al_width', 'al_writeback'])

def fault(exc):
    # Avoid free-form diagnostics. Retain the last candidate frame for triage.
    tb = exc.__traceback__
    mark = {}
    while tb:
        f=Path(tb.tb_frame.f_code.co_filename)
        if f in (HERE/"runner.py", HERE/"evidence.py"):
            if tb.tb_frame.f_code.co_name != "need":
                mark = dict(file=f.name,line=tb.tb_lineno)
        tb=tb.tb_next
    label = str(exc)
    if type(exc) is not ValueError or label not in REVIEWED_CODES:
        label = {TimeoutError:"timeout", FileNotFoundError:"missing_path",
                 PermissionError:"permission", KeyError:"missing_field"}.get(type(exc),"unverified")
    return dict(code=label, **mark)


def stop(doc, exc):
    stage = doc["stages"][-1] if doc["stages"] else None
    name = stage["name"] if stage else "entry"
    if stage and stage["status"]!="CHECKED":
        stage["status"]="FAILED"
    if doc["first_error"] is None:
        doc["first_error"]=dict(stage=name, **fault(exc))
    doc["status"]="INCOMPLETE"
    for row in doc["cases"]:
        if row["id"]==name and not row["expectation_met"] and "rejected" not in row:
            row["stopped_at"]=dict(stage=name,**fault(exc))
            row["reason"]=row["stopped_at"]["code"]
            if row["executed"]:
                row["evidence_status"]="OBSERVED_MISMATCH"
            elif row.get("cook_rc") is not None or row["evidence_status"]=="UNVERIFIED":
                row["evidence_status"]="EXECUTION_UNCONFIRMED"
                row["raw_verdict"]="UNKNOWN"


def project(doc):
    tool_keys = ("five_rtlib_sha256","versions","control","verilator","source","launcher","backend","host_cxx","flex","image",
                 "image_drift","image_os","abi","host","lock_sha256","inherited_seccomp",
                 "rtlib_absent_path_sha256","difference","materials","capability")
    result = {k:v for k,v in doc.items() if k not in ("tools","steps","cases")}
    if "metadata_failure" in doc:
        result["metadata_failure"] = metadata_view(doc["metadata_failure"])
    result["steps"] = [{k:v for k,v in step.items() if k in
        ("rc","argv","output","captured","seconds","writers_stopped","diagnostic",
         "diagnostic_sha256","probe_source","line","adopted","reaped_zero",
         "make_hint","make_target","failure_recorded")} for step in doc["steps"]]
    for internal, view in zip(doc["steps"], result["steps"]):
        for key, choices in MAKE_STATES.items():
            value = internal.get(key)
            if type(value) is str and value in choices:
                view[key] = value
    result["tools"]={k:doc["tools"][k] for k in tool_keys if k in doc["tools"]}
    files=doc["tools"].get("measured",{})
    result["tools"]["host_files"]={Path(k).name:h for k,h in files.items() if hex_digest(h)}
    result["tools"]["packages_sha256"]=digest(json.dumps(
        doc["tools"].get("packages",{}),sort_keys=True).encode())
    result["cases"]=[]
    for row in doc["cases"]:
        view={k:v for k,v in row.items() if k in (
            "id","expected","executed","expectation_met","reason","raw_verdict","evidence_status",
            "source_sha","tree","run_id","attempt","sw_rc","cook_rc","driver_rc","cook_status",
            "selection","run_key","progress","stopped_at","rejected","preprocessed_numbers","software_diagnostic",
            "stop_diagnostic","compiler","observation","launch_pid_verified") or k.endswith("_sha256")}
        if "trace_failure" in row:
            view["trace_failure"] = trace_view(row["trace_failure"])
        if row.get("id") == "C3b" and row.get("resident_dump_words") == 17:
            view["resident_dump_words"] = 17
        if row.get("id") == "C3":
            view["regression_hit"] = row.get("regression_hit") is True
            view["legacy_rejection"] = "trap" if row.get("legacy_rejection") == "trap" else None
        if row.get("id") in ("C3","C3b") and "c3_failure" in row:
            view["c3_failure"] = c3_view(row["c3_failure"])
            if "c3_transition" in row:
                view["c3_transition"] = edge_view(row["c3_transition"])
        result["cases"].append(view)
    result["matched_controls"]=sum(r["expectation_met"] is True for r in doc["cases"][:3])
    result["legacy_regression_hit"] = doc["cases"][3].get("regression_hit") is True
    result["matched_originals"]=sum(r["expectation_met"] is True for r in doc["cases"][4:9])
    result["matched_extension"]=sum(r["expectation_met"] is True for r in doc["cases"][9:])
    result["primary_pair_matched"]=all(r["expectation_met"] is True for r in doc["cases"][:2])
    return result


def publish(doc, out, summary):
    result=project(doc)
    payload=json.dumps(result,sort_keys=True,allow_nan=False,separators=(",",":")).encode()+b"\n"
    need(len(payload)<480<<10 and b"/home/" not in payload and b"/Users/" not in payload, "projection_size")
    lines=["### cv32a60x · AN · "+doc["status"], "",
           "Commit \x60"+(doc["source_sha"] or "unconfirmed")+"\x60. Experimental controls and LLVM 18 engineering cases.",
           "", "| Control | Driver | Cook | Raw verdict | Expectation matched |",
           "|---|---:|---:|---|---|"]
    for row in doc["cases"]:
        lines.append("| {} | {} | {} | {} | {} |".format(row["id"],row.get("driver_rc","—"),
            row.get("cook_rc","—"),row["raw_verdict"],row["expectation_met"]))
    if doc["first_error"]:
        a=doc["first_error"]
        lines.extend(["","Stopped in \x60"+a["stage"]+"\x60 at \x60"+a["code"]+"\x60."])
    lines.extend(["","C2 and C3b retain FAIL. C3 stays rejected. Legacy regression confirmed = "+str(result["legacy_regression_hit"])+". Originals reported separately. Native LLVM 22 not run.",
                  "Receipt SHA-256 \x60"+digest(payload)+"\x60.",""])
    with (out/"result.json").open("xb") as f:
        f.write(payload)
    with summary.open("a") as f:
        f.write("\n".join(lines))


def main():
    started=time.monotonic()
    os.umask(0o077)
    need(not sys.argv[1:] and sys.flags.isolated and sys.flags.no_site and
         sys.flags.dont_write_bytecode, "invocation")
    doc=initial()
    head,rid=identity(os.environ)
    doc.update(source_sha=head,launcher_sha=head,run_id=rid,attempt=1,
               url=f"https://github.com/{REPO}/actions/runs/{rid}")
    temp=Path(os.environ["RUNNER_TEMP"])
    need(temp.is_absolute() and temp.resolve(strict=True)==temp and
         temp.stat().st_uid==os.getuid(), "private_parent")
    out=temp/"ab-obi60x-public"
    out.mkdir(mode=0o700)
    summary=Path(os.environ["GITHUB_STEP_SUMMARY"])
    need(temp in summary.parents and summary.resolve()==summary and
         summary.is_file() and summary.stat().st_uid==os.getuid() and summary.stat().st_nlink==1, "summary")
    try:
        private=Path(tempfile.mkdtemp(prefix="ab-obi60x-", dir=temp))
        dev,ino=private_dir(private)
        with (private/".owner").open("x") as f:
            f.write(f"{head} {rid} 1 {dev} {ino}\n")
        job=Candidate(private,doc,started)
        verify_owner(private,job.owner,doc)
        job.execute()
        verify_owner(private,job.owner,doc)
        finish_controls(doc)
    except Exception as exc:
        stop(doc,exc)
        try:
            doc["writers_stopped"]=not children() and not any(
                s.get("writers_stopped") is False for s in doc["steps"])
        except Exception:
            doc["writers_stopped"]=False
    doc["elapsed_seconds"]=round(time.monotonic()-started,3)
    publish(doc,out,summary)
    return 0 if doc["status"]=="AN_DIRECTED_MATCHED" and not doc["first_error"] else 1


if __name__=="__main__":
    sys.exit(main())

# SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
"""Candidate evidence checks. No shell, machine discovery, synthetic LINK or PID inference."""
from collections import Counter, defaultdict, deque
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from struct import unpack_from

BASE = 0x80000000
HOST = BASE + 4096
BAD = BASE + 2**20
DATA = BASE + 8192
RW = DATA + 64
TARGET = "cv32a60x"
TOP = "cva6_obi_probe_tb"
COMP = "verilator-obi-probe-comp"
SIM = "verilator-obi-probe-run"
PORTS = "FLSAPZ"
WIDTH = dict.fromkeys(PORTS, 17)
WIDTH.update(STIM=7,P_MEM=15, P_SRC=6, SIDE=12, FULL=5, COM=14, ISSUE=16, PIPE=10,
             FRONT=11, LSU=10, P_BUF=18, P_OPERAND=10, R_FETCH=7, R_ISSUE=11, R_SLOT=5)
IDS = ("C1", "C2", "C3b", "C3")


def need(ok, label):
    if not ok:
        raise ValueError(label)


def digest(x):
    return hashlib.sha256(x).hexdigest()


def pairs(items):
    d = dict(items)
    need(len(d) == len(items), "duplicate_key")
    return d


def parse(raw):
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: need(False, "constant"))


def exact(a, b):
    return type(a) is type(b) and a == b


def plain(root, path, fresh=False):
    need(root.is_absolute() and root.resolve(strict=True) == root and root in path.parents
         and ".." not in path.parts and path.resolve() == path, "path")
    for p in (root, *[v for v in reversed(path.parents) if root in v.parents]):
        if not os.path.lexists(p):
            need(fresh, "missing_parent")
            continue
        st = p.lstat()
        need(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
             and not st.st_mode & 0o022, "directory_owner")
    if fresh:
        need(not os.path.lexists(path), "not_fresh")
    else:
        s = path.lstat()
        need(stat.S_ISREG(s.st_mode) and s.st_nlink == 1
             and s.st_uid == os.getuid() and not s.st_mode & 0o022, "file_owner")
    return path


def raw(root, path, limit=128 << 20):
    plain(root, path)
    need(0 < path.stat().st_size <= limit, "file_size")
    return path.read_bytes()


def owner(root, path, recipe):
    stamp = raw(root, path / ".cook-obi-owner", 4096)
    st = path.stat()
    need(stamp == f"{recipe}\n{path}\n{st.st_dev}:{st.st_ino}\n".encode(), "ownership")


def table(files):
    return digest("".join(files[k] + "  " + k + "\n" for k in sorted(files)).encode())


def check_build(rc, report, manifest, model, log):
    need(exact(rc, 0) and report["recipe"] == COMP and report["status"] == "pass"
         and report["context"]["target"] == TARGET and not re.search(rb"(?m)^%Error", log)
         and log.strip(), "build_failure")
    need(model.startswith(b"\x7fELF") and manifest["recipe"] == COMP and
         manifest["options"] == dict(target=TARGET, top=TOP, binary_sha256=digest(model)),
         "model_digest")
    return digest(model)


def inspect_elf(b, case, spec):
    """ELF32 program headers and symbols checked independently of the Cook preload."""
    need(52 <= len(b) <= 16 << 20, "elf_size")

    def part(i, n):
        need(0 <= i <= i + n <= len(b), "bounds")
        return b[i:i+n]

    ident, et, em, ver, pc, ph, sh, flags, eh, pe, pn, se, sn, si = unpack_from("<16sHHIIIIIHHHHHH", b)
    need(ident[:7] == b"\x7fELF\x01\x01\x01" and (et, em, ver, pc, flags, eh, pe, se)
         == (2, 243, 1, BASE, int(case in ORIGINALS), 52, 32, 40) and 0 < pn <= 128 and 0 < si < sn <= 1024, "rv32i")
    ranges, mem, segs = [], {}, []
    for i in range(pn):
        t, off, va, pa, fs, ms, perm, align = unpack_from("<8I", b, ph+i*pe)
        need(t not in (2, 3), "dynamic")
        if t != 1:
            continue
        need(va == pa and BASE <= pa < BAD and fs <= ms <= BAD-pa and
             (align in (0, 1) or not align & (align-1) and (pa-off) % align == 0), "load")
        if not ms:
            continue
        need(all(pa >= hi or pa+ms <= lo for lo, hi, _, _ in ranges), "overlap")
        ranges.append((pa, pa+ms, perm, fs))
        segs.append(dict(paddr=f"0x{pa:08x}", filesz=fs, memsz=ms,
                         flags="".join(k for k, mask in zip("RWX", (4, 2, 1)) if perm & mask)))
        for j, v in enumerate(part(off, fs) + bytes(ms-fs), pa):
            mem[j & ~3] = mem.get(j & ~3, 0) | (v << ((j & 3)*8))
    need(any(lo == BASE and fl & 1 and fs >= (16 if case in ORIGINALS else spec["reference_text"]["bytes"])
             for lo, hi, fl, fs in ranges) and
         any(lo <= HOST <= hi-8 and fl & 2 for lo, hi, fl, fs in ranges), "layout")
    sections = [unpack_from("<10I", b, sh+i*se) for i in range(sn)]
    sym, = [s for s in sections if s[1] == 2]
    need(sym[9] == 16 and sym[5] % 16 == 0 and sym[5] <= 1 << 20, "symbols")
    strings = sections[sym[6]]
    need(strings[1] == 3, "strings")
    names = part(strings[4], strings[5])
    syms = {}
    for i in range(sym[4], sym[4]+sym[5], 16):
        ix, value, _, info, _, sec = unpack_from("<IIIBBH", b, i)
        end = names.find(b"\0", ix)
        need(end >= ix and (sec or info >> 4 == 0 or (case in FIVE and info >> 4 == 2 and names[ix:end] in WEAK)), "undefined")
        name = names[ix:end]
        if case in FIVE and re.fullmatch(rb"test_[0-9]+|fail|pass|linkaddr_2|target_2|tdat",name):
            need(0<sec<sn and sections[sec][2]&2 and sections[sec][3]<=value<sections[sec][3]+sections[sec][5] and
                 (name==b"tdat" or sections[sec][2]&4) and name.decode() not in spec["_labels"], "al_labels")
            spec["_labels"][name.decode()]=value
        if case in BENCH and name in (b"tohost_exit",b"setStats",b"GLOBAL_PATTERN_start",b"GLOBAL_PATTERN_end",
                b"Proc_1",b"Proc_5",b"Proc_8",b"core_bench_list",b"core_bench_matrix",b"core_bench_state",
                b"Int_Glob",b"Bool_Glob",b"Ch_1_Glob",b"Ch_2_Glob",b"Arr_1_Glob",b"Arr_2_Glob"):
            need(0<sec<sn and sections[sec][2]&2 and BASE<=value<BAD and
                 name.decode() not in spec["_labels"],"bm_label")
            spec["_labels"][name.decode()]=value
            spec["_labels"][name.decode()+"_size"]=unpack_from("<I",b,i+8)[0]
        if case in HELLO and name in (b"init_tls",b"putchar",b"tohost_exit",b"vprintfmt",b"printf",b"syscall"):
            size=unpack_from("<I",b,i+8)[0]
            need(size and 0<sec<sn and sections[sec][2]&4 and BASE<=value<value+size<=BAD and
                 name.decode() not in spec["_labels"],"an_labels")
            spec["_labels"][name.decode()]=value
            spec["_labels"][name.decode()+"_size"]=size
        if case in AN and name in (b"__global_pointer$",b"_end"):
            need(BASE<value<BAD and sec>0 and name.decode() not in spec["_labels"],"an_labels")
            spec["_labels"][name.decode()]=value
        if case in AN and re.fullmatch(rb"main|_init|_exit|exit|trap_entry|handle_trap|fail[0-9_a-z]*|page_a|page_b|scratch|ret[123]_site|trap_handler|irq_mei_hook|irq_count|seen_cause|seen_mtval|err_load|mis_load|trap_count|load_err_word",name):
            need(0<sec<sn and sections[sec][2]&2 and sections[sec][3]<=value<sections[sec][3]+sections[sec][5] and
                 (name in (b"page_a",b"page_b",b"scratch",b"irq_count",b"seen_cause",b"seen_mtval",b"trap_count",b"load_err_word") or sections[sec][2]&4) and name.decode() not in spec["_labels"],"an_labels")
            spec["_labels"][name.decode()]=value
        if name in (b"_start", b"tohost"):
            need(name not in syms and 0 < sec < sn, "symbol_duplicate")
            s = sections[sec]
            need(s[2] & 2 and s[3] <= value < s[3]+s[5], "symbol_section")
            syms[name] = value
    need(syms == {b"_start": BASE, b"tohost": HOST} and mem[HOST] == mem[HOST+4] == 0, "symbols")
    if case in AN:
        labels=spec["_labels"]
        if case=="irq_mtval_zero":
            hook=labels.get("irq_mei_hook",0)
            spec["_progress"]["hook_offset"]=hook-BASE if BASE<=hook<BAD else -1
            need(labels["main"]==0x80003000
                 and [p for p in range(0x80003004,0x80003080,4)
                      if instruction(mem,p-4)==0x3002a073 and instruction(mem,p)==19]==[hook],"an_hook")
        if case=="load_bus_error":
            need(labels.get("load_err_word")==0x80004000 and mem.get(0x80004000)==0x12345678,"an_word")
        if case in BENCH:
            need({"GLOBAL_PATTERN_start","GLOBAL_PATTERN_end","main","_init","tohost_exit","setStats"}<=set(labels)
                 and HOST<labels["_init"]<BAD and HOST<labels["main"]<BAD,"bm_label")
        elif case in HELLO:
            need({"init_tls","printf","vprintfmt","putchar","exit","tohost_exit","main"}<=set(labels)
                 and HOST<labels["_init"]<BAD and BASE<labels["_exit"]<HOST,"an_labels")
        else:
            need({"main","_exit","_init","trap_entry","handle_trap","__global_pointer$","_end"}<=set(labels) and
             BASE<labels["_init"]<labels["_exit"]<HOST<labels["main"],"an_labels")
    elif case in FIVE:
        program_symbols(spec,spec["_labels"])
    else:
        text = b"".join(mem[BASE+i].to_bytes(4, "little") for i in range(0, spec["reference_text"]["bytes"], 4))
        need(digest(text) == spec["reference_text"]["sha256"], "control_program")
        if case not in ("C3", "C3b"):
            need(mem[DATA] == 0xc0def00d and [mem[RW+i] for i in (0, 4, 8, 12)]
                 == [0xdeadbeef, 0xdeadbeef, 0x11223344, 0], "control_data")
    lines, prev = [], -8
    for addr in sorted(mem):
        if addr != prev + 4:
            lines.append(f"@{(addr-BASE)//4:x}")
        lines.append(f"{mem[addr]:08x}")
        prev = addr
    return mem, ("\n".join(lines)+"\n").encode(), segs


def binding(record, *, model, elf, image, pid, binary, sim, spec, log, bus, stderr, preload, used):
    key, limit = spec["key"], spec["limit"]
    token = record["token"]
    need(re.fullmatch("[a-f0-9]{32}", token) and token not in used, "capture")
    used.add(token)
    need(type(pid) is int and pid > 1 and exact(record["parent"], pid)
         and type(record["pid"]) is int and record["pid"] > 1 and record["pid"] != pid, "pid")
    cmd = [str(binary), f"+elf_hex={sim / 'elf_image.hex'}", f"+tohost_addr={HOST:x}",
           f"+bus_log={sim / 'obi_bus.log'}", f"+max_cycles={limit}", f"+n_run={token}",
           f"+n_target={TARGET}", f"+n_case={key}", f"+n_model={model}", f"+n_elf={elf}",
           f"+n_hex={image}", f"+n_readback={sim / 'preload.hex'}"]
    need(record["cmd"] == cmd and record["cwd"] == str(sim)
         and record["inputs"] == [model, elf, image], "launch")
    need(record["logs"] == {"obi_probe.log": digest(log), "obi_bus.log": digest(bus),
                            "driver.stderr": digest(stderr), "preload.hex": digest(preload)}
         and log.endswith(stderr), "logs")
    return token


def readback(preload, words):
    # This file is written by the testbench itself, before clocking the DUT.
    seen = 0
    for line in preload.splitlines():
        if line.startswith(b"@"):
            need(re.fullmatch(rb"@[0-9a-f]{1,8}", line) and int(line[1:], 16) == seen, "readback_index")
            continue
        need(re.fullmatch(rb"[0-9a-f]{8}", line) and seen < 1 << 18
             and int(line, 16) == words.get(BASE+4*seen, 0), "readback_word")
        seen += 1
    need(seen == 1 << 18, "readback_size")


def diagnostic_stop(log):
    # Recovery only. A complete STOP never repairs a gap or promotes a broken stream.
    rows = [line.split() for line in log.splitlines() if re.fullmatch(
        rb"N1 [0-9a-f]{32} STOP(?: [0-9a-f]{1,16}){8}", line)]
    return dict(stop_count=len(rows), stop_rc=int(rows[0][-1], 16) if len(rows) == 1 else None)


def frames(log, run, spec):
    """Only OBSERVED rows. Intra-edge scheduling order is irrelevant, barriers are strict."""
    token = run["token"]
    lines = iter(log.decode("ascii").splitlines())

    def row():
        for line in lines:
            if line.startswith("[obi-probe] ") or line.startswith("*** "):
                continue
            fields = line.split()
            need(fields[:2] == ["N1", token] and len(fields) >= 4, "foreign_row")
            return fields[2:]
        raise ValueError("truncated")

    def nums(label, size):
        label2, *fields = row()
        need(label2 == label and len(fields) == size and
             all(re.fullmatch("[0-9a-f]{1,2048}", s) for s in fields), "framing")
        return [int(s, 16) for s in fields]

    need(row() == ["RUN", "OBSERVED", TARGET, spec["key"], *run["inputs"],
                   f"{run['pid']:x}", f"{spec['limit']:x}"], "run_header")
    for tick in range(10):
        need(nums("RISE", 2) == [tick, 0] and nums("FALL", 1) == [tick]
             and nums("CLOSE", 5) == [tick, 0, 0, 0, 0], "reset")
    for t in range(spec["limit"]):
        need(nums("RISE", 2) == [t+10, 1], "rise")
        d = {}
        for _ in WIDTH:
            k, *f = row()
            need(k in WIDTH and k not in d and len(f) == WIDTH[k] and
                 all(re.fullmatch("[0-9a-f]{1,2048}", x) for x in f), "pre_row")
            tick, *d[k] = [int(x, 16) for x in f]
            need(tick == t, "pre_tick")
        need(nums("FALL", 1) == [t+10], "fall")
        post, close = nums("POST", 8), nums("CLOSE", 5)
        need(post[0] == t+1 and close[:2] == [t+10, t+1], "cycle")
        yield t, d, post[1:], close[2:]
        if close[2]:
            break
    need(nums("STOP", 8) == [run["pid"], t+11, t+1, *close[2:], 0, run["rc"]], "stop")
    need(all(line.startswith("*** ") for line in lines), "trailing")


def check_terminal(case, spec, rc, cook, status, done, host, errors, cycles):
    e = spec["terminal"]
    real = dict(driver_rc=rc, cook_rc=cook, cook_status=status, done=done,
                raw=host, tb_errors=errors)
    need(all(exact(v, e[k]) for k, v in real.items()), "raw_result")
    need(type(cycles) is int and 0 < cycles <= spec["limit"] and
         (case not in ("C3", "C3b") or cycles == spec["limit"] == 2000), "duration")
    if case in ("C3", "C3b"):
        return "*** FAILED *** (obi-probe: no tohost write within 2000 cycles) after 2000 cycles"
    marker = "SUCCESS" if case == "C1" or case in ORIGINALS else "FAILED"
    return f"*** {marker} *** (tohost = {host >> 1}) after {cycles} cycles"


def control_path(case):
    # Word offsets in the locked .text. C1 jumps over fail. C2 takes comparison 2.
    if case == "C1":
        return [*range(31), 33, 34, 35]
    if case == "C2":
        return [*range(22), 32, 33, 34, 35, 36]
    need(case in ("C3", "C3b"), "selection")
    return [0]


VECTOR = BASE + 64
JUMP = 0x0000006f


class Slots:
    """One-use delivery tokens. Only the original C3 zero vector has two slots."""
    def __init__(self):
        self.words = defaultdict(deque)
        self.epoch = self.highs = self.low_pairs = 0
        self.high = None

    def purge(self):
        self.words.clear()
        self.high = None
        self.epoch += 1

    def offer(self, tick, pc, word):
        need(pc % 4 == 0 and 0 <= word < 2**32, "fetch_word")
        self.words[pc].append((self.epoch, tick, word))

    def issue(self, tick, pc, tid, tap, case, fault):
        slot_pc, slot_tid, raw_ins, compressed = tap
        need((slot_pc, slot_tid) == (pc, tid) and compressed in (0, 1)
             and not pc & 1, "slot_identity")
        if pc & 2:
            need(self.high is not None, "high_without_low")
            epoch, delivered, low, address, word = self.high
            need(case == "C3" and fault is not None and address+2 == pc
                 and epoch == self.epoch and fault < delivered < low < tick
                 and compressed and word == 0 and raw_ins == word >> 16,
                 "high_slot")
            self.high = None
            self.highs += 1
            return epoch, delivered, word
        need(self.high is None, "missing_high")
        need(self.words[pc], "accepted_issue")
        epoch, delivered, word = self.words[pc].popleft()
        need(epoch == self.epoch and delivered < tick, "accepted_issue")
        if word & 3 == 3:
            need(not compressed and raw_ins == word, "instruction_word")
        else:
            need(case == "C3" and fault is not None and fault < delivered
                 and VECTOR <= pc < HOST and word == 0 and compressed
                 and raw_ins == (word & 65535), "low_slot")
            self.high = (epoch, delivered, tick, pc, word)
            self.low_pairs += 1
        return epoch, delivered, word


def resident_dump(payload, spec):
    # Compare every disassembled word to the independently pinned RV32I image.
    rows = {}
    for line in payload.decode("ascii").splitlines():
        m = re.fullmatch(r"\s*([0-9a-fA-F]+):\s+([0-9a-fA-F]{8}|(?:[0-9a-fA-F]{2}\s+){3}[0-9a-fA-F]{2})\s+(.+)", line)
        if not m:
            continue
        pc = int(m[1], 16)
        if BASE <= pc <= VECTOR:
            need(pc not in rows and pc % 4 == 0, "disassembly")
            rows[pc] = (int(m[2],16) if len(m[2]) == 8 else int.from_bytes(bytes.fromhex(m[2]),"little"))
            if pc == VECTOR:
                need(re.match(r"(?:j|jal)\s+", m[3].lstrip()), "disassembly")
    need(list(rows) == list(range(BASE, VECTOR+4, 4)) and
         list(rows.values()) == spec["words"] and rows[VECTOR] == JUMP, "disassembly")
    return len(rows)


def observe(case, spec, words, samples, bus, rc, cook, status, *, regression=False):
    need(not regression or case == "C3", "selection")
    extra = vector_commits = vector_issues = vector_returns = 0
    last_vector = first_vector = previous_trap = None
    decode_op = an_decode if case in AN else decode
    prog = Hello(case,spec,words) if case in HELLO else Directed(case,spec,words) if case in AN else Program(case,spec,words) if case in FIVE else None
    slots, dispatched = (FetchSlots() if prog else Slots()), {}
    request_epochs = deque()
    max_gap = 0
    if case == "C3b":
        need(words.get(VECTOR) == JUMP and [words.get(BASE+i*4) for i in range(17)] == spec["words"],
             "resident_image")
    previous_post = None
    mem = dict(words)
    q = {p: deque() for p in PORTS}
    waits, stalls, blocked, issued, buffers, values = {}, Counter(), Counter(), {}, {}, {}
    operands = {}
    compares = {6: [0xc0def00d, 0xc0def00d]}
    if case == "C1":
        compares.update({20: [0x5a5ac3c3]*2, 23: [0x0f1e2d3c]*2, 28: [0x1122a544]*2})
    elif case == "C2":
        compares[21] = [0x5a5ac3c3, 0x5a5ac3c2]
    else:
        compares = {}
    loads, stores, authorized, retired, accepted = [], [], deque(), [], Counter()
    useful = err_count = seen = raw_host = trap_count = flushes = dropped = 0
    trap = response = fault_pc = error_at = host_at = None
    buslog = iter(bus.decode("ascii").splitlines())
    need(next(buslog, "") == "# cycle bus phase we addr be wdata|rdata err", "bus_header")

    def expect(line):
        need(next(buslog, "").split() == line.split(), "bus_log")

    for t, d, post, close in samples:
        load_case=case=="load_bus_error"
        irq_case=case=="irq_mtval_zero"
        injected=int(load_case and error_at is None and d["L"][:5]==[1,1,0x80004000,0,15])
        need(d["STIM"]==[int(load_case),int(irq_case),injected,int(load_case and error_at is not None),
                         int(irq_case and prog.irq),int(irq_case and prog.irq_on is not None)],"an_stim")
        com, pipe, front = d["COM"], d["PIPE"], d["FRONT"]
        ptr, valid, ack, drop, pc, op, rd, value, ex, cause, *csr = com
        dv, ia, flush, kill, ipc, tid, st, stid, tw, depth = d["R_ISSUE"]
        need(all(v in (0, 1) for v in [valid, ack, drop, ex, dv, ia, flush, kill, st, *front])
             and (tw, depth) == (2, 4) and tid < depth and ptr < depth, "pipeline")
        need(d["P_OPERAND"][:2] == [ia, tid] and d["P_OPERAND"][-3:] == [2, 32, 32]
             and d["ISSUE"][0] == tid and d["ISSUE"][2] == ia and d["ISSUE"][4] == kill
             and d["P_SRC"][-1] == 32, "issue_taps")
        iw, instr, cw, cs = d["FULL"]
        need(pipe[5:] == [iw, cw, iw, cw] and 32 < iw <= 8192 and 32 < cw <= 8192
             and instr.bit_length() <= iw and cs.bit_length() <= cw and pipe[:2] == [ack, ack],
             "probe_shape")
        pre_done = int(seen and not q["S"])
        side = d["SIDE"]
        need(side[8:] == [0, HOST, seen] and all(x in (0, 1) for x in side[:8]), "side")
        flushes += int(any(side[:2]))
        pre_counts = [accepted[p] for p in "FLS"]+[sum(stalls.values()), sum(blocked.values())]
        if case == "C3b" or regression:
            # Reset drives mtvec_q to zero. mtvec_rst_load_q transfers
            # boot+0x40 on the first rising edge with reset deasserted.
            if t == 0:
                need(csr == [0, 0, 0] and post[:3] == [0, 0, VECTOR] and
                     not (ack or ex or ia), "reset_vector")
            else:
                need(post[2] == VECTOR and csr[2] == VECTOR, "vector_csr")
            if previous_post is not None:
                need(csr == previous_post, "csr_continuity")
            if ex or trap_count:
                need(not pipe[2] or (not ex and pipe[3] == 0), "unexpected_write")
            if t and not ex:
                need(post[:3] == csr, "csr_continuity")
            previous_post = list(post[:3])
            need(not (st or d["S"][0] or d["S"][7] or any(post[3:])), "unexpected_write")
            if trap_count:
                need(not d["L"][0] and not d["L"][7], "extra_load")
        if ack or ex:
            if prog:
                prog.diag.update(frame=t, commit_pc=pc-BASE if BASE<=pc<BAD else -1)
            need(ptr in issued and issued[ptr][0] == pc and issued[ptr][1] < t, "commit_owner")
            addr, start = issued.pop(ptr)
            generation, delivery, original = dispatched.pop((ptr, start))
            need(delivery < start < t, "slot_time")
            need(not drop and not (ack and ex), "retire")
            if prog:
                need(valid or ex, "retire")
                if load_case and ex and not prog.faults:
                    need(response and (ptr,start)==response[:2] and error_at<response[2]<=t,"an_token")
                    prog.err_token=True
                    prog.diag.update(injected_cycle=error_at,response_cycle=response[2],exception_cycle=t)
                if load_case and ex and prog.faults:
                    token=getattr(prog,"local_token",None)
                    need(token and token[:2]==(ptr,start) and token[2]<=t and not d["L"][7],"an_local")
                prog.commit(t,pc,original,operands[(ptr,start)],pipe,rd,value,ex,cause,csr,post,flush)
            if ex and prog:
                need(not st and not drop, "al_exception")
            elif ex:
                if regression and trap_count:
                    need(case == "C3" and previous_trap+1 < t and valid and flush and
                         pc == VECTOR and cause == 2 and original == 0 and
                         previous_trap < delivery and post[:2] == [VECTOR, 2], "legacy_alias")
                    previous_trap = t
                    extra += 1
                else:
                    need(case in ("C3", "C3b") and response and (ptr, start) == response[:2]
                         and t >= response[2] and pc == BASE+4 and cause == 5
                         and post[:2] == [pc, 5] and not trap_count, "trap")
                    if regression or case == "C3b":
                        need(retired == [0] and flush and valid and original == 0x0002a303, "trap_flush")
                    trap, trap_count = t, trap_count+1
                    previous_trap = t
            else:
                if case == "C3b" and trap_count:
                    need(pc == VECTOR and original == JUMP and rd == 0 and trap < delivery
                         and not st, "resident_retirement")
                    vector_commits += 1
                    if first_vector is None:
                        first_vector = t
                    max_gap = max(max_gap, t - (last_vector if last_vector is not None else trap))
                    last_vector = t
                need(valid and (pc & ~3 if prog else pc) in words, "retire")
                word = original if prog else words[pc]
                offset = (pc-BASE)//4
                if offset in compares:
                    need(word & 0x707f == 0x1063 and operands[(ptr, start)] == compares[offset],
                         "compare_operands")
                need(bool(st) == (decode_op(word)[0]=="sw" if prog else word & 127 == 35), "store_commit")
                if st:
                    need(stid == ptr, "store_id")
                    authorized.append((pc, t))
                if (decode_op(word)[0]=="lw" if prog else word & 127 == 3):
                    need((ptr, start) in values and values.pop((ptr, start)) == value
                         and pipe[2:5] == [1, rd, value] and rd == (decode_op(word)[1] if prog else (word >> 7) & 31)
                         and rd > 0, "load_writeback")
                retired.append((pc-BASE)//4)
        else:
            need(not st, "orphan_store")
        # A local, misaligned LSU exception has no external response.
        # Save its exact issue identity before a same-edge older trap flush.
        live=dict(issued) if load_case else {}
        if flush:
            need(not buffers and not values, "flush_load")
            issued.clear()
            dispatched.clear()
        if kill or flush:
            slots.purge()
        if ia and not (kill or flush):
            if prog:
                prog.diag.update(issue=t,issue_offset=ipc-BASE if BASE<=ipc<BAD else -1)
            need(dv and tid not in issued, "accepted_issue")
            token = slots.issue(t, ipc, tid, d["R_SLOT"], case, trap)
            dispatched[tid, t] = token
            if case == "C3b" and trap_count:
                need(ipc == VECTOR and token[2] == JUMP and token[1] > trap, "resident_issue")
                vector_issues += 1
            issued[tid] = (ipc, t)
            operands[tid, t] = d["P_OPERAND"][2:4]

        buf, lsu = d["P_BUF"], d["LSU"]
        wr, wi, wt, rd_en, ri, rt, mask, stale, squashed, ov, oe, ot, data, *dims = buf
        local_fault=load_case and ov and not rd_en
        if load_case and (ov or oe or squashed or rd_en):
            prog.diag.update(lsu_cycle=t,buf_events=[wr,rd_en,mask,stale,squashed,ov,oe,ot,lsu[8]],flush=flush)
        if local_fault:
            need(oe and lsu[8]==4 and not wr and not d["L"][7] and ot in live and
                 live[ot][0]==prog.sym["mis_load"] and live[ot][1]<t and
                 instruction(words,live[ot][0])==0x0019a383,"an_misaligned")
            if flush:
                need(ex and cause==5 and pc==prog.sym["err_load"],"an_cancel")
                prog.diag["discarded_local"]=t
            else:
                need(prog.faults==[(prog.sym["err_load"],5)] and not hasattr(prog,"local_token"),"an_local")
                prog.local_token=(ot,live[ot][1],t)
        need(dims == [1, 2, 2, 32] and wi < 2 and ri < 2 and mask < 4 and stale < 4
             and all(x in (0, 1) for x in (wr, rd_en, squashed, ov, oe))
             and mask == sum(1 << x for x in buffers) and
             lsu == [ri, (mask >> ri) & 1, (stale >> ri) & 1, rd_en, ov, oe, rt, ot, lsu[8]]
             and ov == (1 if local_fault else rd_en) and oe <= ov and not (squashed and (wr or rd_en or mask)), "buffer")
        if wr:
            need(wt in issued and wi not in buffers and issued[wt][1] < t
                 and (decode_op(instruction(words,issued[wt][0]))[0]=="lw" if prog else words[issued[wt][0]] & 127 == 3), "load_issue")
            buffers[wi] = (wt, issued[wt][1])
        active, failed, exp_pm, seen_fetch = [], [], [], False
        for p, label in zip(PORTS, ("fetch", "load", "store", "amo", "ptw", "zcmt")):
            req, gnt, addr, we, be, wd, aid, rv, ready, val, rid, err, aw, ap, rw, rp = d[p]
            need(all(v in (0, 1) for v in (req, gnt, we, rv, ready, err)) and
                 addr < 1 << 34 and be <= 15 and max(wd, val) < 1 << 32
                 and 0 < aw < 2048 and 0 < rw < 2048 and ap.bit_length() <= aw
                 and rp.bit_length() <= rw and (p in "FLS" or not (req or rv)), "port")
            period = dict(F=7, L=3, S=5).get(p)
            delay=case=="hello-world-stall" and p in "FLS" and t%5 in (0,1)
            need(gnt == int(len(q[p]) < 4 and not delay and (not period or (t+1) % period != 0))
                 and rv == int(bool(q[p])), "queue")
            for tag, on, wait, payload in (("W", req, not gnt, (addr, we, be, wd, aid, aw, ap)),
                                            ("V", rv, not ready, (val, rid, err, rw, rp))):
                prev = waits.pop((p, tag), None)
                need(prev is None or on and prev == payload, "held_payload")
                if on and wait:
                    waits[p, tag] = payload
                    (stalls if tag == "W" else blocked)[p] += 1
            acc = req & gnt
            bad = int(acc and not BASE <= addr < BAD)
            failed.append(bad)
            need(not bad or case in ("C3", "C3b") and p == "L" and addr == BAD, "unexpected_error")
            word = mem.get(addr & ~3, 0)
            if p in "LS":
                exp_pm += [acc, acc-bad] + ([we] if p == "S" else []) + [
                    addr, be, (addr >> 2) & 0x3ffff] + ([wd] if p == "S" else []) + [
                    word if acc and not bad and (we == (p == "S")) else 0]
            if acc:
                need(we == int(p == "S"), "direction")
                if p == "F":
                    request_epochs.append(slots.epoch)
                accepted[p] += 1
                active.append(f"{t} {label} A {'w' if we else 'r'} 0x{addr:09x} be={be:04b}" +
                              (f" wdata=0x{wd:08x}" if we else ""))
                ident = None
                if p == "L":
                    need(aid in buffers and (case in HELLO or addr % 4 == 0), "load_id")
                    ident = buffers[aid]
                    need(ident[0] in issued and issued[ident[0]][1] == ident[1], "grant_owner")
                    load_pc = issued[ident[0]][0]
                    byte=case=="mbe_ro_zero" and instruction(words,load_pc)&0x707f==0x4003
                    if case in HELLO:
                        nbytes=mem_shape(instruction(words,load_pc))[0]
                        need(be==((1<<nbytes)-1)<<(addr&3),"an_mask")
                    else:
                        need(be==(1 if byte else 15),"load_id")
                    if injected:
                        need(load_pc==prog.sym["err_load"] and word==0x12345678 and not bad,"an_word")
                        error_at=t
                        bad=1
                    elif bad:
                        need(load_pc == BASE+4 and ident[1] < t and fault_pc is None, "fault_issue")
                        error_at = t
                        fault_pc = load_pc
                    loads.append((addr, word if not bad else 0, load_pc if prog else (load_pc-BASE)//4))
                if p == "S":
                    need(authorized and be, "store_owner")
                    store_pc, stime = authorized.popleft()
                    need(stime <= t, "early_store")
                    stores.append((addr, be, wd, store_pc if prog else (store_pc-BASE)//4))
                    mask32 = sum(255 << (8*i) for i in range(4) if be >> i & 1)
                    mem[addr & ~3] = word & ~mask32 | wd & mask32
                    if addr & ~3 == HOST:
                        need(addr == HOST and be == 15 and wd & 1 and not seen, "tohost")
                        host_at = t
                        seen, raw_host = 1, wd
                        active.append(f"{t} store tohost raw=0x{wd:08x}")
                q[p].append((aid, 0 if bad or we else word, bad, addr, ident, t))
            if rv:
                a, v, e, old_addr, ident, before = q[p][0]
                need((rid, val, err) == (a, v, e) and before < t, "response")
                if ready:
                    q[p].popleft()
                    active.append(f"{t} {label} R " +
                                  ("" if p == "S" else f"rdata=0x{val:08x} ") + f"err={err}")
                    if p == "F":
                        seen_fetch = True
                        grant_epoch = request_epochs.popleft()
                        fv, fr, fe, fpc, ins, bits = d["R_FETCH"]
                        pending, giveup, useful_rsp, replay, lost, valid_f, inflight, flushing, _, fr2 = front
                        need(valid_f and useful_rsp == 1-pending and bits == 32 and fr2 == fr, "front")
                        if fv and fr and not fe and not any((pending, giveup, replay, lost, flushing, *side[:2])):
                            need(inflight and (fpc & ~3 if prog else fpc)==old_addr and fpc % (2 if prog else 4)==0
                                 and ins == val == words.get(old_addr, 0), "fetch_word")
                            if not (kill or flush):
                                need(grant_epoch == slots.epoch, "stale_fetch")
                                slots.offer(t, fpc, ins)
                                if case == "C3b" and trap_count and fpc == VECTOR:
                                    need(ins == JUMP and before > trap, "resident_delivery")
                                    vector_returns += 1
                            useful += 1
                        else:
                            dropped += 1
                    if p == "L":
                        need(rd_en and ri == rid and buffers.pop(ri, None) == ident
                             and ident[0] == rt == ot and lsu[1:4] == [1, 0, 1] and oe == err
                             and ident[0] in issued and issued[ident[0]][1] == ident[1], "consumer")
                        if err:
                            need(lsu[8] == 5 and not val and not data and not response, "fault_consumer")
                            response = (*ident, t)
                        else:
                            byte=case=="mbe_ro_zero" and instruction(words,issued[ident[0]][0])&0x707f==0x4003
                            expected_data=load_bits(instruction(words,issued[ident[0]][0]),old_addr,val) if case in HELLO else (val&255 if byte else val)
                            need(data == expected_data and ident not in values, "load_data")
                            values[ident] = data
            if p == "L":
                need(rd_en == (rv & ready), "read_buffer")
        need(d["P_MEM"] == exp_pm, "grant_memory")
        need(side[2:8] == failed, "violations")
        err_count += int(any(failed))
        for tag in "WV":
            for p, label in zip("FLS", ("fetch", "load", "store")):
                if (p, tag) in waits:
                    expect(f"{t} {label} " + (f"W req held, gnt low 0x{d[p][2]:09x}" if tag == "W"
                                               else "V rvalid held, rready low"))
        for line in active:
            expect(line)
        need(post[3:] == [seen, raw_host, pre_done, mem[HOST]]
             and close == [pre_done, raw_host, err_count], "pre_done")
    need(next(buslog, None) is None and useful and not q["S"] and not q["L"] and
         not authorized and not values and not buffers and all(p == "F" for p, _ in waits), "drain")
    path = [] if prog else control_path(case)
    if prog:
        full=prog.finish(loads,stores)
    elif case == "C3b":
        need(trap_count == 1 and not extra and retired == [0] + [16]*vector_commits
             and vector_returns >= vector_issues >= vector_commits >= 2
             and trap < first_vector <= last_vector and max(max_gap,t-last_vector) < 32
             and not slots.highs, "resident_path")
    else:
        need(retired[:len(path)] == path and (len(retired) == len(path) or
             case != "C3" and all(i == path[-1]+1 for i in retired[len(path):])), "control_flow")
    if regression:
        need(extra > 0 and slots.highs > 0 and slots.low_pairs >= slots.highs,
             "legacy_missing")
    if case in ("C3", "C3b"):
        need(loads == [(BAD, 0, 1)] and not stores and trap_count == 1 and trap >= response[2]
             and not seen, "error_chain")
    elif not prog:
        want = [(DATA, 0xc0def00d, 2), (RW, 0x5a5ac3c3, 17)]
        if case == "C1":
            want += [(RW+4, 0x0f1e2d3c, 21), (RW+8, 0x1122a544, 24)]
        need(loads == want and len(stores) == 4 and stores[:2] == [
            (RW, 15, 0x5a5ac3c3, 11), (RW+4, 15, 0x0f1e2d3c, 14)] and
            stores[2][0] == RW+9 and stores[2][1] == 2 and stores[2][2] & 0xff00 == 0xa500
            and stores[2][3] == 16 and mem[RW+8] == 0x1122a544 and
            stores[3] == (HOST, 15, raw_host, path[-1]) and not trap_count, "self_check")
    if case in HELLO:
        need(not err_count and all(accepted[p] for p in "FLS") and sum(stalls.values())>0,"an_stall")
        full["grant_waits"]=[stalls[p] for p in "FLS"]
        loads,stores=[],[]
    marker = check_terminal(case, spec, rc, cook, status, *close, t+1)
    return dict(**(full if prog else {}),reset_vector_verified=bool(case == "C3b" or regression), max_resident_gap=max_gap, vector_returns=vector_returns, vector_issues=vector_issues,
                vector_commits=vector_commits, first_vector=first_vector, last_vector=last_vector,
                compressed_highs=slots.highs, compressed_lows=slots.low_pairs, generations=slots.epoch,
                fault_events=trap_count, vector_illegal_events=extra, regression_only=regression,
                err=err_count, cause=5 if trap_count else None, fault_pc=fault_pc,
                ordered_loads=loads, ordered_stores=stores, final_host_register=raw_host,
                store_responses=accepted["S"]-len(q["S"]), data_queues_empty=not q["L"] and not q["S"],
                failed_compare_pc=BASE+4*21 if case=="C2" else None,
                error_address=loads[0][0] if trap_count else None,
                pre_counts=pre_counts, marker=marker, cycles=t+1, error_at=error_at, host_at=host_at, useful_fetch=useful, discarded_or_unused=dropped,
                flush_samples=flushes, requests=[accepted[p] for p in "FLS"],
                request_stalls=sum(stalls.values()), response_stalls=sum(blocked.values()),
                remaining_fetch=len(q["F"]), pending_fetch_hold=("F", "W") in waits,
                raw_tohost=raw_host if seen else None, decoded=raw_host >> 1 if seen else None,
                load_fault_cycle=trap, load_err_cycle=response[2] if response else None)


def judge(case, spec, mem, run, log, bus, stderr, cook, status, sim, *, regression=False):
    stats = bench(case,spec,mem,run,log,bus,cook,status) if case in BENCH else observe(case, spec, mem, frames(log, run, spec), bus, run["rc"], cook, status, regression=regression)
    marker = stats.pop("marker")
    lines = log.decode("ascii").splitlines()
    need(stderr == (marker+"\n").encode() and [l for l in lines if "***" in l] == [marker], "verdict")
    need(not any("%Error" in l or "%Fatal" in l for l in lines), "runtime_error")
    faults = [l for l in lines if "ERROR" in l]
    need(not faults if case not in ("C3", "C3b") else len(faults) == 1 and re.fullmatch(
        rf"\[obi-probe\] ERROR cycle {stats['error_at']}: unsupported access or broken address phase "
        r"\(fetch 0 load 1 store 0 amo 0 ptw 0 zcmt 0\)", faults[0]), "error_message")
    f, l, s = stats["requests"]
    n = stats["cycles"]
    required = [f"memory base 0x{BASE:09x}, 262144 words, image {sim / 'elf_image.hex'}",
                f"word at base after preload: 0x{mem[BASE]:08x}", f"tohost address: 0x{HOST:09x}",
                f"driver: {n+10} clock cycles (10 in reset), DUT cycles after reset {n}",
                f"driver: OBI address phases fetch {f} load {l} store {s}, testbench errors {len(faults)}"]
    if case not in ("C3", "C3b"):
        required += [f"cycle {stats['host_at']}: DUT store to tohost 0x{HOST:09x} on the OBI store bus, "
                     f"wdata 0x{stats['raw_tohost']:08x} be 1111",
                     f"cycle {n-1}: store responses drained, memory word at tohost 0x{stats['raw_tohost']:08x}"]
        required.append(f"driver: raw tohost value written by the DUT 0x{stats['raw_tohost']:08x}, "
                        f"decoded code {stats['decoded']}")
        f0, l0, s0, w0, v0 = stats["pre_counts"]
        required += [f"OBI address phases: fetch {f0}, load {l0}, store {s0}; errors 0",
                     f"cycles with req held under gnt low: {w0}; with rvalid held under rready low: {v0}"]
    need(Counter(l for l in lines if l.startswith("[obi-probe] ")) ==
         Counter(["[obi-probe] "+r for r in required]+faults), "driver_report")
    return stats

# Fixed RV32UI body checks. ELF symbols designate regions, never a pass oracle.
FIVE = ("ADD", "BEQ", "JAL", "LW", "SW")
MASK32 = (1 << 32)-1
WEAK = (b"stvec_handler", b"mtvec_handler")


def signed(v, n):
    return v - (1 << n) if v >> (n-1) else v


def instruction(mem, pc):
    def half(a):
        return mem.get(a & ~3, 0) >> (16 if a & 2 else 0) & 65535
    lo = half(pc)
    return lo if lo & 3 != 3 else lo | half(pc+2) << 16


class FetchSlots(Slots):
    """Match literal RV32IMC instruction halves, including a split across responses."""
    def offer(self, tick, pc, word):
        need(pc % 2 == 0 and 0 <= word < 2**32, "fetch_word")
        if not pc & 2:
            self.words[pc].append((self.epoch, tick, word & 65535))
        self.words[pc | 2].append((self.epoch, tick, word >> 16))

    def issue(self, tick, pc, tid, tap, case, fault):
        slot_pc, slot_tid, bits, small = tap
        need(pc % 2 == 0 and (slot_pc, slot_tid)==(pc, tid) and case in ORIGINALS, "slot_identity")
        def take(a):
            need(self.words[a], "al_delivery")
            generation, when, half = self.words[a].popleft()
            need(generation==self.epoch and when<tick, "slot_time")
            return when,half
        start,raw = take(pc)
        need(small==int(raw & 3 != 3), "al_width")
        if small:
            self.highs += int(bool(pc & 2))
            self.low_pairs += int(not pc & 2)
        else:
            end,hi = take(pc+2)
            need(end>start if pc&2 else end==start, "al_split")
            raw |= hi << 16
        need(raw == bits, "al_raw")
        return self.epoch,start,raw


def decode(w):
    # Return (operation, destination, rs1, rs2, immediate), x0 for unused regs.
    if w & 3 == 3:
        op,rd,f,a,b = w&127, w>>7&31, w>>12&7, w>>15&31, w>>20&31
        imm = signed(w>>20,12)
        if op==99:
            off = signed((w>>31)<<12 | (w>>7&1)<<11 | (w>>25&63)<<5 | (w>>8&15)<<1,13)
            need(f in (0,1,4,5,6,7), "al_branch")
            return ("beq","bne","","","blt","bge","bltu","bgeu")[f],0,a,b,off
        if op==111:
            return "jal",rd,0,0,signed((w>>31)<<20 | (w&0xff000) | (w>>20&1)<<11 | (w>>21&1023)<<1,21)
        if op==51 and not f and not w>>25:
            return "add",rd,a,b,0
        if op==19 and f==0:
            return "addi",rd,a,0,imm
        if op==19 and f==1 and not w>>25:
            return "slli",rd,a,0,b
        if op==19 and f==4:
            return "xori",rd,a,0,imm
        if op in (55,23):
            return ("lui" if op==55 else "auipc"),rd,0,0,w&~4095
        if op==3 and f==2:
            return "lw",rd,a,0,imm
        if op==35 and f==2:
            return "sw",0,a,b,signed((w>>25)<<5 | rd,12)
        if op==15 and f==0:
            return "fence",0,0,0,0
        if op==115:
            return "system",rd,a,0,w>>20
    else:
        f, q, d, b = w>>13, w&3, w>>7&31, w>>2&31
        k = signed((w>>12&1)<<5|b,6)
        if q==1 and f in (1,5):
            off = (w>>12&1)<<11|(w>>11&1)<<4|(w>>9&3)<<8|(w>>8&1)<<10|(w>>7&1)<<6|(w>>6&1)<<7|(w>>3&7)<<1|(w>>2&1)<<5
            return "jal",int(f==1),0,0,signed(off,12)
        if q==1 and f in (6,7):
            off = (w>>12&1)<<8|(w>>10&3)<<3|(w>>5&3)<<6|(w>>3&3)<<1|(w>>2&1)<<5
            return ("beq" if f==6 else "bne"),0,8+(d&7),0,signed(off,9)
        if q==1 and f in (0,2):
            return "addi",d,d if f==0 else 0,0,k
        if q==1 and f==3 and d not in (0,2):
            return "lui",d,0,0,(k<<12)&MASK32
        if q==2 and f==0 and k>0:
            return "slli",d,d,0,k
        if q==2 and f==4 and d and b:
            return "add",d,d if w>>12&1 else 0,b,0
        if q==2 and f==2 and d:
            return "lw",d,2,0,(w>>12&1)<<5|(w>>4&7)<<2|(w>>2&3)<<6
        if q==2 and f==6:
            return "sw",0,2,b,(w>>9&15)<<2|(w>>7&3)<<6
        if q==0 and f in (2,6):
            offset=(w>>10&7)<<3|(w>>6&1)<<2|(w>>5&1)<<6
            return ("lw" if f==2 else "sw"),8+(b&7) if f==2 else 0,8+(d&7),8+(b&7) if f==6 else 0,offset
    raise ValueError("al_opcode")


def program_symbols(spec, sym):
    pts=spec["points"]
    need([p["num"] for p in pts]==list(range(2,len(pts)+2)) and
         spec["count"]==len(pts) and sum(p["repeats"] for p in pts)==spec["operations"], "al_map")
    labels={int(k[5:]):v for k,v in sym.items() if re.fullmatch(r"test_[0-9]+",k)}
    need(sorted(labels)==[p["num"] for p in pts] and
         all(BASE<pc<sym["fail"]<sym["pass"]<HOST for pc in labels.values()) and
         [labels[n] for n in sorted(labels)]==sorted(set(labels.values())), "al_labels")
    spec["_sym"]=sym


def add_binding(p,w,args,regs):
    # The assembler can contract exactly these two source forms to RVC.
    # Require the actual encoding, ordered operands, identities and writeback.
    op,d,a,b,_=decode(w)
    source=[int(p[n][1:]) for n in ("rs1","rs2","rd")]
    actual=[a,b,d]
    need(op=="add","al_add")
    if actual==source:
        form="direct" if w&3==3 else "compressed"
    elif (p["num"],w)==(18,0x9106) and source==[1,2,2] and actual==[2,1,2]:
        form="c.add_x2_x1"
    elif (p["num"],w)==(36,0x8106) and source==[1,0,2] and actual==[0,1,2]:
        form="c.mv_x2_x1"
    else:
        raise ValueError("al_registers")
    need(args==[regs[a],regs[b]] and [regs[source[0]],regs[source[1]]]==[p["lhs"],p["rhs"]]
         and (sum(args)&MASK32)==p["low_sum"],"al_add")
    return form


class Program:
    def __init__(self, case, spec, words):
        self.case,self.spec, self.sym = case, spec, spec["_sym"]
        self.words=words
        self.labels={self.sym["test_"+str(p["num"])]:p for p in spec["points"]}
        self.p=None
        self.reg=[0]*32
        self.pc=BASE
        self.counts=[]
        self.edges=[]
        self.ops=[]
        self.forms=[]
        self.exceptions=[]
        self.rds=[]
        self.wrs=[]
        self.events=[]
        self.traps=[]
        self.passed=self.entered=self.host=False
        self.diag=spec["_progress"]
        self.diag.update(retirements=0, completed=0, ops=0)
        self.start=self.sym["test_2"]
        self.end=self.sym["pass"]

    def complete(self):
        p=self.p
        if p is None:
            return
        need(self.n==p["repeats"] and self.num_marked==1, "al_missing")
        if self.case=="BEQ":
            need(self.direction==p["edges"] and self.cmp==int(p["num"]==21), "al_edges")
        elif self.case=="JAL":
            need(self.cmp==1 and self.direction==["JUMP"], "al_link")
        else:
            need(self.cmp==p["compares"], "al_comparison")
        if self.case=="SW":
            need(self.read==self.n, "al_readback")
        if self.case=="LW" and p["num"] in (18,19):
            need(self.waw, "al_waw")
        self.counts.append([p["num"],self.n,self.cmp])
        self.diag["completed"]=len(self.counts)
        self.p=None

    def commit(self,t,pc,w,args,pipe,rd,val,ex,cause,csr,post,flush):
        self.diag.update(at=t,offset=pc-BASE if BASE<=pc<BAD else -1)
        need(pc==self.pc and pc%2==0 and w==instruction(self.words,pc),"al_pc")
        seq=pc+(4 if w&3==3 else 2)
        self.events.append([t,pc,w,ex])
        if ex:
            need(not self.entered and w&127==115 and w>>20 in (0x180,0x3a0,0x3b0,0x302,0x303)
                 and cause==2 and flush and post[:2]==[pc,2] and pc<csr[2]<self.start
                 and pc not in self.traps,"al_exception")
            self.traps.append(pc)
            self.exceptions.append([pc,w>>20,cause,csr[2]])
            self.pc=csr[2]
            return
        self.diag["retirements"]+=1
        if pc in self.labels:
            self.complete()
            p=self.labels[pc]
            need(self.entered and p["num"]==len(self.counts)+2 and not self.passed,"al_order")
            self.p=p
            self.n=self.cmp=self.read=self.num_marked=0
            self.direction=[]
            self.waw=False
            self.diag["number"]=p["num"]
        if pc==self.end:
            self.complete()
            need(len(self.counts)==len(self.labels) and not self.passed,"al_early")
            self.passed=True
        need(pc!=self.sym["fail"] and (pc<self.start if not self.entered else pc>=self.start),"al_fail")
        op,d,a,b,k=decode(w)
        x,y=self.reg[a],self.reg[b]
        p=self.p
        self.pc=seq
        write=None
        if op=="system":
            need(not self.entered,"al_system")
            if w==0x30200073:
                need(csr[0]==self.start,"al_mret")
                self.pc=csr[0]
                self.entered=True
            elif d:
                need(k==0xf14 and val==0,"al_hart")
                write=0
        elif op=="jal":
            write=seq
            self.pc=pc+k
            if p:
                need(self.case=="JAL","al_jump")
                if p["num"]==2:
                    need(d==4 and seq==self.sym["linkaddr_2"] and self.pc==self.sym["target_2"],"al_link")
                else:
                    need(not d and x==0 and self.reg[1]==1,"al_discard")
                    self.skip(seq,self.pc)
                self.edges.append([p["num"],pc,self.pc,seq,d])
                self.direction.append("JUMP")
                self.hit(pc)
            elif self.passed:
                need(self.host and d==0 and self.pc==pc,"al_tail")
        elif op.startswith("b"):
            need(args==[x,y],"al_operands")
            take={"beq":x==y,"bne":x!=y,"blt":signed(x,32)<signed(y,32),
                  "bge":signed(x,32)>=signed(y,32),"bltu":x<y,"bgeu":x>=y}[op]
            self.pc=pc+k if take else seq
            if p:
                if op=="beq":
                    need(self.case=="BEQ","al_branch")
                    if p["num"]==21:
                        need(take and a==b==0 and self.reg[1]==1,"al_skip")
                        self.skip(seq,self.pc)
                    self.direction.append("T" if take else "NT")
                    self.edges.append([p["num"],pc,pc+k,self.pc,int(take)])
                    self.hit(pc)
                elif self.pc==self.end:
                    need(op=="bne" and (a,b)==(0,3) and take and self.num_marked==1,"al_end")
                elif pc+k==self.sym["fail"] and self.case!="BEQ" or (p["num"]==21 and self.case=="BEQ" and pc+k==self.sym["fail"]):
                    reg=int(p.get("compare_reg","x1")[1:])
                    expected=p.get("expected",3)
                    other=7
                    if self.case=="JAL" and p["num"]==2:
                        reg,other,expected=2,4,self.sym["linkaddr_2"]
                    need(op=="bne" and (a,b)==(reg,other) and x==y==expected and
                         not take and self.reg[3]==p["num"],"al_comparison")
                    self.cmp+=1
        elif op=="sw":
            address=(x+k)&MASK32
            if p:
                need(self.case=="SW" and self.read==self.n and
                     address==self.sym["tdat"]+p["offset"] and y==p["word"],"al_store")
                self.hit(pc)
            else:
                need(self.passed and not self.host and address==HOST and b==3 and y==1,"al_host")
                self.host=True
            self.wrs.append([address,15,y,pc])
        elif op=="lw":
            address=(x+k)&MASK32
            need(p and self.case in ("LW","SW") and address==self.sym["tdat"]+p["read_offset"],"al_load")
            if self.case=="LW":
                self.hit(pc)
            else:
                need(self.read+1==self.n,"al_readback")
                self.read+=1
            write=p["word"]
            self.rds.append([address,write,pc])
        elif op=="add":
            write=(x+y)&MASK32
            if p and self.case=="ADD":
                # addi x6,x14,0 in the forwarding checks can be a C.MV.
                bypass=20<=p["num"]<=22 and (a,b,d)==(0,14,6) and w==0x833a
                if not bypass:
                    self.diag.update(add_rd=d,add_rs1=a,add_rs2=b,short=int(w&3!=3))
                    self.forms.append([p["num"],add_binding(p,w,args,self.reg),d,a,b])
                    self.hit(pc)
        elif op=="addi":
            write=(x+k)&MASK32
        elif op=="slli":
            write=(x<<k)&MASK32
        elif op=="xori":
            write=(x^k)&MASK32
        elif op=="auipc":
            write=(pc+k)&MASK32
        elif op=="lui":
            write=k
        else:
            need(op=="fence","al_opcode")
        if write is not None and d:
            need(rd==d and pipe[2:5]==[1,d,write] and val==write,"al_writeback")
            self.reg[d]=write
            if p and d==3 and write==p["num"]:
                self.num_marked+=1
            if p and self.case=="LW" and p["num"] in (18,19) and self.n and d==2 and op=="addi" and write==2:
                self.waw=True
        else:
            need(not pipe[2] or pipe[3]==0,"al_spurious")
        self.reg[0]=0

    def hit(self,pc):
        self.n+=1
        need(self.n<=self.p["repeats"],"al_duplicate")
        self.ops.append(pc)
        self.diag["ops"]=len(self.ops)

    def skip(self,start,end):
        for _ in range(4):
            w=instruction(self.words,start)
            need(decode(w)==("addi",1,1,0,1),"al_skip")
            start+=4 if w&3==3 else 2
        need(start==end,"al_skip")

    def finish(self,loads,stores):
        need(self.passed and self.host and not self.p and len(self.ops)==self.spec["operations"],"al_early")
        need([list(x) for x in loads]==self.rds and [list(x) for x in stores]==self.wrs,"al_access")
        need([p[0] for p in self.counts]==list(range(2,self.spec["count"]+2)),"al_missing")
        return dict(points=self.counts,add_forms=self.forms,startup_csr=self.exceptions,operations=len(self.ops),operation_pc=self.ops,
                    control_edges=self.edges,retired=self.diag["retirements"],startup_traps=len(self.traps),
                    path_sha256=digest(json.dumps(self.events).encode()),passed_body=True)

AN = ("false_4k_alias", "mcause_warl", "alu_chain_test", "mbe_ro_zero", "mstatus_wpri", "minstret-write", "ras_empty_younger_pred","load_bus_error","irq_mtval_zero","hello-world","hello-world-stall","dhrystone","coremark")
ORIGINALS = FIVE + AN

def an_decode(w):
    if w&3==3:
        if w&127==103:
            return "jalr",w>>7&31,w>>15&31,0,signed(w>>20,12)
        if w&0x707f==0x4003:
            return "lw",w>>7&31,w>>15&31,0,signed(w>>20,12)
        if w&127==3 and w>>12&7 in (0,1,5):
            return "lw",w>>7&31,w>>15&31,0,signed(w>>20,12)
        if w&127==35 and w>>12&7 in (0,1):
            return "sw",0,w>>15&31,w>>20&31,signed((w>>25)<<5|(w>>7&31),12)
        if w&127 not in (3,35,99,111,115):
            return "other",0,0,0,0
    else:
        f,q=w>>13,w&3
        if q==2 and f==4 and not (w>>2&31) and w>>7&31:
            return "jalr",w>>12&1,w>>7&31,0,0
        if q==0 and f==4:
            sub,a,b=w>>10&7,8+(w>>7&7),8+(w>>2&7)
            k=(w>>5&1)*2+(0 if sub&1 else w>>6&1)
            need(sub<4,"an_cmem")
            return ("lw",b,a,0,k) if sub<2 else ("sw",0,a,b,k)
        if (q,f) not in ((1,1),(1,5),(1,6),(1,7),(0,2),(0,6),(2,2),(2,6)):
            return "other",0,0,0,0
    return decode(w)

def an_marks(key, cmp, cs, hits):
    checks={
        "false_4k_alias":[0x13579bdf],
        "mcause_warl":[0x8000001f,0],
        "alu_chain_test":[320,7,102,5,10,10,0,8,16,12,4,12,9,2],
        "mbe_ro_zero":[0,0,120],
        "mstatus_wpri":[0,0,0],
        "minstret-write":[5,MASK32,256],
        "ras_empty_younger_pred":list(range(31,-1,-1))*3+[96]}
    beq={"alu_chain_test":[7],"mstatus_wpri":[1],"ras_empty_younger_pred":[96]}.get(key,[])
    need(len(cmp)==len(checks[key]),"an_count")
    for j,(op,x,y,taken) in enumerate(cmp):
        eq=j in beq
        need(x==checks[key][j] and y==(0 if key=="ras_empty_younger_pred" and j<96 else x)
             and op==("beq" if eq else "bne") and taken==((x==y)==eq),"an_compare")
    need(hits==([32]*3 if key=="ras_empty_younger_pred" else [0]*3),"an_ras")
    csr_map={"mbe_ro_zero":[784,784,768,768],"mstatus_wpri":[768]*4+[784]*4,
             "mcause_warl":[834]*6,"minstret-write":[2946,2818,2818,2946,2818,2946,2818,2818,2946,2818]}
    need([c[0] for c in cs]==csr_map.get(key,[]),"an_csr")
    if key=="mcause_warl":
        need(cs[1][1]==MASK32 and cs[2][2]==0x8000001f and cs[3][1]==0x7fe0 and
             cs[4][2]==0 and cs[5][1]==cs[0][2],"an_csr")
    if key=="mstatus_wpri":
        need(all(cs[j+1][1]==MASK32 and cs[j+3][1]==cs[j][2] for j in (0,4))
             and not cs[2][2]&0x7f800015 and not cs[6][2]&0xffffffcf,"an_csr")
    if key=="mbe_ro_zero":
        need(cs[0][1]==48 and not cs[1][2]&48 and cs[2][1]==64 and not cs[3][2]&64,"an_csr")
    if key=="minstret-write":
        need([c[2] for c in cs if c[2]!=None]==checks[key],"an_csr")

class Directed:
    """Fixed assembly bodies, original crt.S weak startup, no syscall library."""
    def __init__(self,key,spec,words):
        self.key,self.sym,self.words=key,spec["_labels"],words
        self.diag=spec["_progress"]
        self.pc=BASE
        self.reg=[0]*32
        self.hist=Counter()
        self.body=False
        self.faults,self.returns=[],[]
        self.irq_on=self.irq_off=None
        self.irq=self.err_token=False
        self.events,self.cmp,self.cs,self.rd,self.wr=[],[],[],[],[]
        self.diag.update(retirements=0,comparisons=0)

    def commit(self,t,pc,w,args,pipe,rd,val,ex,cause,csr,post,flush):
        s=self.sym
        need(pc==self.pc and w==instruction(self.words,pc),"an_path")
        if ex:
            if self.key=="load_bus_error":
                need((not self.faults and pc==s["err_load"] and cause==5 and self.err_token) or
                     (len(self.faults)==1 and pc==s["mis_load"] and cause==4),"an_chain")
                self.resume=pc+4
            else:
                need(self.key=="irq_mtval_zero" and self.irq and not self.faults
                     and pc>s["irq_mei_hook"] and cause==0x8000000b,"an_irq")
                self.resume=pc
                self.irq=False
                self.irq_off=t
            self.faults.append((pc,cause))
            self.diag.update(faults=len(self.faults),last_cause=cause)
            need(flush and post[:2]==[pc,cause] and csr[2]==s["trap_handler"],"an_trap")
            self.pc=s["trap_handler"]
            return
        if self.key=="irq_mtval_zero" and pc==s["irq_mei_hook"]:
            need(w==19 and self.irq_on is None,"an_hook")
            self.irq_on=t
            self.irq=True
        need(pc not in (s.get("trap_entry"),s.get("handle_trap")) and
             not any(pc==v for k,v in s.items() if k.startswith("fail")),"an_failure")
        self.hist[pc]+=1
        self.events.append([t,pc,w,rd,val])
        self.diag["retirements"]+=1
        if pc==s["main"]:
            need(self.hist[s["_init"]]==1 and not self.body,"an_start")
            self.body=True
        if pc==s["_exit"]:
            need(self.body and self.reg[10]==0,"an_exit")
            self.body=False
        op,d,a,b,k=an_decode(w)
        x,y=self.reg[a],self.reg[b]
        seq=pc+(4 if w&3==3 else 2)
        nxt=seq
        if op in ("beq","bne","blt","bge","bltu","bgeu"):
            need(args==[x,y],"an_operands")
            taken=dict(beq=x==y,bne=x!=y,bltu=x<y,bgeu=x>=y,
                       blt=signed(x,32)<signed(y,32),bge=signed(x,32)>=signed(y,32))[op]
            if self.body:
                self.cmp.append([op,x,y,taken])
                self.diag.update(comparisons=len(self.cmp),lhs=x,rhs=y)
            if taken:
                nxt=pc+k
        elif op in ("jal","jalr"):
            nxt=pc+k if op=="jal" else (x+k)&0xfffffffe
            need(not d or pipe[2:5]==[1,d,seq],"an_link")
        elif w==0x30200073:
            need(len(self.faults)==len(self.returns)+1 and csr[0]==self.resume and flush,"an_mret")
            self.returns.append(self.resume)
            nxt=self.resume
        elif op=="system" and self.body:
            clear_mie=(self.key=="irq_mtval_zero" and w==0x3002b073 and x==8 and len(self.returns)==1)
            need(((w>>12)&7 in (1,2) or clear_mie) and (not d or pipe[2:5]==[1,d,val]),"an_system")
            self.cs.append([k,x,val if d else None])
        elif op=="lw":
            self.rd.append(((x+k)&MASK32,val,pc))
        elif op=="sw":
            self.wr.append(((x+k)&MASK32,15,y,pc))
        if pipe[2] and pipe[3]:
            need(pipe[3:5]==[rd,val],"an_write")
            self.reg[rd]=val
        self.pc=nxt

    def finish(self,loads,stores):
        s=self.sym
        need(all(self.hist[s[k]]==1 for k in ("main","_exit","_init")) and not self.body
             and stores==self.wr and stores[-1][:3]==(HOST,15,1) and
             s["_exit"]<=stores[-1][3]<s["_exit"]+24,"an_end")
        hit=[self.hist[s.get("ret%d_site"%i)] for i in (1,2,3)]
        if self.key in ("load_bus_error","irq_mtval_zero"):
            exc_marks(self.key,s,self,loads,stores)
        else:
            an_marks(self.key,self.cmp,self.cs,hit)
        m=[x[:3] for x in stores[:-1]]
        if self.key in ("load_bus_error","irq_mtval_zero"):
            need(self.hist[s["trap_handler"]]==len(self.faults)>0,"an_handler")
        elif self.key=="false_4k_alias":
            a,b=s["page_a"],s["page_b"]
            need(b-a==4096 and not a%4096 and m==[(b+24,15,0x13579bdf),(a+24,15,0x55667788)]
                 and len(loads)==1 and loads==self.rd and loads[0][:2]==(b+24,0x13579bdf),"an_alias")
        elif self.key=="mbe_ro_zero":
            need(m==[(s["scratch"],15,0x12345678)] and len(loads)==len(self.rd)==1
                 and loads[0]==(s["scratch"],0x12345678,self.rd[0][2]) and
                 self.rd[0][:2]==(s["scratch"],120),"an_byte")
        elif self.key=="ras_empty_younger_pred":
            need(len(m)==len(loads)==3 and loads==self.rd and
                 m==[(m[0][0]+j*4,15,v) for j,(_,v,_) in enumerate(loads)] and
                 [i[0] for i in m]==[i[0] for i in loads],"an_stack")
        else:
            need(not self.rd and not loads and not m,"an_side_effect")
        return dict(passed_body=True,exceptions=self.faults,mret_targets=self.returns,mei=[self.irq_on,self.irq_off],
                    load_error=self.err_token,retired=len(self.events),main_pc=s["main"],exit_pc=s["_exit"],
                    comparison_count=len(self.cmp),body_csr=self.cs,return_sites=hit,
                    comparisons_digest=digest(str(self.cmp).encode()),execution_digest=digest(str(self.events).encode()))
def exc_marks(key,s,prog,loads,stores):
    def ops(rows):
        return [r[:2] for r in rows]
    def data(rows):
        return [(a,v) for a,b,v,pc in rows if b==15]
    faults=prog.faults
    if key=="load_bus_error":
        expect=[(s["err_load"],5),(s["mis_load"],4)]
        need(faults==expect and prog.returns==[p+4 for p,c in expect] and prog.err_token,"an_chain")
        base=s["trap_count"]
        values=[2,5,s["err_load"],4,s["mis_load"]]
        need(loads[0]==(s["load_err_word"],0,s["err_load"]) and
             prog.rd==loads[1:] and ops(prog.rd)==[(base,0),(base,1)]+[(base+4*j,v) for j,v in enumerate(values)],"an_handler")
        need(data(stores[:-1])==[(base+4,5),(base+8,expect[0][0]),(base,1),
                                (base+12,4),(base+16,expect[1][0]),(base,2)],"an_log")
        need(prog.cmp==[["bne",v,v,False] for v in values],"an_compare")
    else:
        need(len(faults)==1 and faults[0][1]==0x8000000b and prog.returns==[faults[0][0]]
             and prog.hist[s["irq_mei_hook"]]==1 and prog.irq_on<prog.irq_off and not prog.irq,"an_irq")
        cnt,cause,v=s["irq_count"],s["seen_cause"],s["seen_mtval"]
        need(data(stores[:-1])==[(cnt,0),(cause,0x8000000b),(v,0),(cnt,1)] and prog.rd==loads
             and ops(loads)==[(cnt,0),(cnt,1),(cnt,1),(cause,0x8000000b),(v,0)],"an_handler")
        need(prog.cmp==[["bne",1,0,True]]+[["bne",a,a,False] for a in [1,0x8000000b,0]]
             and [0x300,8,None] in prog.cs and [0x343,0x5a5a5a5a,None] in prog.cs and [0x343,0,0] in prog.cs,"an_mtval")

HELLO=("hello-world","hello-world-stall")

def mem_shape(w):
    if w&3==3:
        f=w>>12&7
        return (1<<(f&3), f<4)
    if w&3==0 and w>>13==4:
        return (1<<((w>>10)&1),bool(w>>6&1) and bool(w>>10&1))
    return (4,False)

def load_bits(w,addr,data):
    size,sx=mem_shape(w)
    x=data>>(8*(addr&3))&((1<<(8*size))-1)
    return (signed(x,size*8) if sx else x)&MASK32

class Hello(Directed):
    def __init__(self,*args):
        super().__init__(*args)
        self.bytes=[]
        self.calls=[]
        self.stores=[]
        self.loads=[]
        self.main_return=None
    def commit(self,t,pc,w,args,pipe,rd,val,ex,cause,csr,post,flush):
        s=self.sym
        need(not ex and pc==self.pc and w==instruction(self.words,pc),"an_cpath")
        need(pc not in (s.get("trap_entry"),s.get("handle_trap"),s.get("syscall"),s["_exit"]),"an_trap")
        self.hist[pc]+=1
        self.events.append([t,pc,w,rd,val])
        self.diag["retirements"]+=1
        for n in ("_init","init_tls","main","printf","vprintfmt","exit","tohost_exit"):
            if pc==s[n]:
                self.calls.append(n)
        if pc==s["main"]:
            self.main_return=self.reg[1]
        if pc==self.main_return:
            need(self.reg[10]==0,"an_return")
            self.calls.append("return")
        if pc==s["putchar"]:
            self.bytes.append(self.reg[10])
            self.diag.update(characters=len(self.bytes))
        if pc in (s["exit"],s["tohost_exit"]):
            need(self.reg[10]==0,"an_return")
        op,d,a,b,k=an_decode(w)
        x,y=self.reg[a],self.reg[b]
        seq=pc+(4 if w&3==3 else 2)
        nxt=seq
        if op in ("beq","bne","blt","bge","bltu","bgeu"):
            need(args==[x,y],"an_operands")
            taken=dict(beq=x==y,bne=x!=y,bltu=x<y,bgeu=x>=y,
                       blt=signed(x,32)<signed(y,32),bge=signed(x,32)>=signed(y,32))[op]
            self.cmp.append([op,x,y,taken])
            if taken:
                nxt=pc+k
        elif op in ("jal","jalr"):
            nxt=pc+k if op=="jal" else (x+k)&0xfffffffe
            need(not d or pipe[2:5]==[1,d,seq],"an_link")
        elif op=="lw":
            self.loads.append(((x+k)&MASK32,val,pc))
        elif op=="sw":
            address=(x+k)&MASK32
            size,_=mem_shape(w)
            mask=((1<<size)-1)<<(address&3)
            need(mask<16,"an_cstore")
            self.stores.append((address,mask,(y&((1<<(size*8))-1))<<(8*(address&3)),pc))
        if pipe[2] and pipe[3]:
            need(pipe[3:5]==[rd,val],"an_write")
            self.reg[rd]=val
        self.pc=nxt

    def finish(self,loads,stores):
        s=self.sym
        need(self.calls==["_init","init_tls","main","printf","vprintfmt","return","exit","tohost_exit"],"an_calls")
        need(bytes(self.bytes)==b"0: Hello World !" and self.cmp,"an_format")
        need(len(loads)==len(self.loads)>0 and len(stores)==len(self.stores)>0,"an_cdata")
        for (addr,v,pc),(a,y,c) in zip(loads,self.loads):
            need(pc==c and a==addr and load_bits(instruction(self.words,pc),a,v)==y,"an_cload")
        out=[]
        for (addr,mask,wd,pc),(a,be,v,c) in zip(stores,self.stores):
            actual=wd&sum(255<<(j*8) for j in range(4) if mask>>j&1)
            need((addr,mask,actual,pc)==(a,be,v,c),"an_cstore")
            if s["putchar"]<=pc<s["putchar"]+s["putchar_size"] and be in (1,2,4,8):
                out.append((a,v>>((a&3)*8)))
        need(len(out)==len(self.bytes) and out==[(out[0][0]+j,y) for j,y in enumerate(self.bytes)]
             and self.reg[4]<=out[0][0]<self.reg[4]+128,"an_tls")
        host=[(a,v,p) for a,b,v,p in stores if a==HOST]
        need(len(host)==1 and host[0][:2]==(HOST,1) and s["tohost_exit"]<=host[0][2]<s["tohost_exit"]+s["tohost_exit_size"],"an_exit")
        return dict(passed_body=True,retired=len(self.events),main_pc=s["main"],exit_pc=s["tohost_exit"],
                    comparison_count=len(self.cmp),milestones=self.calls,formatted_bytes=len(out),
                    tls_digest=digest(bytes(self.bytes)),execution_digest=digest(str(self.events).encode()),
                    access_digest=digest(str([loads,stores]).encode()),data_counts=[len(loads),len(stores)])


BENCH=("dhrystone","coremark")

def split_bits(v,widths):
    res=[]
    for width in reversed(widths):
        res.append(v&((1<<width)-1))
        v>>=width
    need(not v,"bm_field")
    return res[::-1]

def core_params(addr,snapshots,final,progress):
    # main owns core_results on its stack. At tohost the frame is already dead.
    def mask(values):
        checks=[values.get(addr+off)==v for off,v in ((0,0),(24,666),(28,1),(32,7))]
        checks.append(values.get(addr+4,0)&65535==0x66)
        return sum(1<<j for j,ok in enumerate(checks) if ok)
    progress["param_masks"]=[mask(s) for s in snapshots]+[mask(final)]
    need(addr%4==0 and len(snapshots)==2 and progress["param_masks"][:2]==[31,31],"bm_params")


def bench(case,spec,image,run,log,bus,cook,status):
    # Fixed-width transaction trace for long executions. No trace subsampling.
    from io import BytesIO
    prefix=("N1 "+run["token"]+" ").encode()
    logstream=BytesIO(log)
    def next_row():
        for line in logstream:
            if line.startswith((b"[obi-probe] ",b"*** ")):
                continue
            need(line.startswith(prefix),"bm_header")
            return line[len(prefix):].decode().split()
        raise ValueError("truncated")
    need(next_row()==["RUN","OBSERVED",TARGET,spec["key"],*run["inputs"],f"{run['pid']:x}",f"{spec['limit']:x}"],"run_header")
    for j in range(10):
        need(next_row()==["RISE",str(j),"0"] and next_row()==["FALL",str(j)]
             and next_row()==["CLOSE",str(j),"0","0","0","0"],"reset")
    stream=BytesIO(bus)
    need(stream.readline().strip()==b"# cycle bus phase we addr be wdata|rdata err","bus_header")
    mem=dict(image)
    sym=spec["_labels"]
    watch={"main","_init","GLOBAL_PATTERN_start","GLOBAL_PATTERN_end","tohost_exit","exit","setStats"}
    watch.update(("Proc_1","Proc_5","Proc_8") if case=="dhrystone" else ("core_bench_list","core_bench_matrix","core_bench_state"))
    labels={sym[k]:k for k in watch if k in sym}
    hits=Counter()
    waits={}
    counts=[0]*5
    queue=[deque() for _ in range(3)]
    progress=spec["_progress"]
    seen_fetch=set()
    recent=deque()
    retired=host=0
    stores={}
    ticks=[]
    snapshots=[]
    window=Counter()
    t=0
    while True:
        row=next_row()
        if row[0]=="STOP":
            break
        need(row[0]=="BENCH" and len(row)==6 and int(row[1],16)==t and t<spec["limit"],"bm_frame")
        valid,ack,drop,ex,pc,rd,data,flags=split_bits(int(row[2],16),(1,1,1,1,32,5,32,5))
        need(not ex and not flags and (not ack or valid and not drop),"bm_exception")
        if ack:
            need((retired or pc==BASE) and pc%2==0 and (pc&~3) in image and (pc&~3) in seen_fetch,"bm_pc")
            w=instruction(image,pc)
            need(w and (w&3!=3 or ((pc+2)&~3) in seen_fetch),"bm_pc")
            retired+=1
            if (w&3==3 and w&127==35) or (w&3!=3 and (w>>13==6 and w&3 in (0,2) or w>>13==4 and not w&3 and w>>10&7 in (2,3))):
                need(len(recent)<32,"bm_store")
                recent.append(pc)
            if pc in labels:
                name=labels[pc]
                hits[name]+=1
                if name in ("GLOBAL_PATTERN_start","GLOBAL_PATTERN_end"):
                    need(name==("GLOBAL_PATTERN_start" if not ticks else "GLOBAL_PATTERN_end") and len(ticks)<2,"bm_window")
                    ticks.append([t,retired])
                    if case=="coremark":
                        snapshots.append(mem.copy())
                elif len(ticks)==1:
                    window[name]+=1
        pending=[[],[],[]]
        pre=counts[:]
        for j,(label,period) in enumerate(zip(("fetch","load","store"),(7,3,5))):
            req,gnt,a,we,be,wd,aid,rv,ready,v,rid,err=split_bits(int(row[3+j],16),(1,1,34,1,4,32,8,1,1,32,8,1))
            q=queue[j]
            need(gnt==int(len(q)<4 and (t+1)%period!=0) and rv==int(bool(q)),"bm_ready")
            for n,on,off,payload,msg in ((0,req,not gnt,(a,we,be,wd,aid),f"W req held, gnt low 0x{a:09x}"),
                                         (1,rv,not ready,(v,rid,err),"V rvalid held, rready low")):
                old=waits.pop((j,n),None)
                need(old is None or on and old==payload,"held_payload")
                if on and off:
                    waits[j,n]=payload
                    counts[3+n]+=1
                    pending[n].append(f"{t} {label} {msg}")
            if req and gnt:
                counts[j]+=1
                need(BASE<=a<BAD and we==(j==2),"bm_range")
                pending[2].append(f"{t} {label} A {'w' if we else 'r'} 0x{a:09x} be={be:04b}"+(f" wdata=0x{wd:08x}" if we else ""))
                before=mem.get(a&~3,0)
                q.append((aid,0 if we else before,a))
                if we:
                    need(be and recent,"bm_store")
                    source=recent.popleft()
                    mask=sum(255<<(8*i) for i in range(4) if be>>i&1)
                    mem[a&~3]=before&~mask|wd&mask
                    if len(ticks)==1:
                        for off in range(4):
                            if be>>off&1:
                                stores[(a&~3)+off]=wd>>(8*off)&255
                    if a&~3==HOST:
                        need(not host and be==15 and wd==1 and len(ticks)==2 and
                             sym["tohost_exit"]<=source<sym["tohost_exit"]+sym["tohost_exit_size"],"bm_host")
                        host=t
                        pending[2].append(f"{t} store tohost raw=0x00000001")
            if rv:
                need((rid,v)==q[0][:2] and not err,"bm_response")
                if ready:
                    _,_,addr=q.popleft()
                    if not j:
                        seen_fetch.add(addr&~3)
                    pending[2].append(f"{t} {label} R "+("" if j==2 else f"rdata=0x{v:08x} ")+"err=0")
        for group in pending:
            for msg in group:
                need(stream.readline().split()==msg.encode().split(),"bm_bus")
        t+=1
        if not t%1024:
            progress.update(cycles=t,retired=retired,markers=len(ticks))
    progress.update(cycles=t,retired=retired,markers=len(ticks),
                    start_hits=hits["GLOBAL_PATTERN_start"],end_hits=hits["GLOBAL_PATTERN_end"],
                    counters=[hits[v] for v in ("main","tohost_exit","setStats","Proc_1","Proc_5","Proc_8",
                                                    "core_bench_list","core_bench_matrix","core_bench_state")])
    need([int(v,16) for v in row[1:]]==[run["pid"],t+10,t,1,1,0,0,0] and not stream.read(1)
         and all(line.startswith(b"*** ") for line in logstream),"bm_stop")
    need(host and not recent and mem[HOST]==1 and not queue[1] and not queue[2] and
         all(not a for a,b in waits) and len(ticks)==2 and ticks[0][0]<ticks[1][0]<host and
         hits["main"]==hits["_init"]==hits["tohost_exit"]==1 and hits["setStats"]==2,"bm_end")
    def check(a,value,n):
        return all(stores.get(a+i)==(value>>(8*i)&255) for i in range(n))
    if case=="dhrystone":
        need(all(window[k]==50 for k in ("Proc_5","Proc_1","Proc_8")),"bm_count")
        wanted={"Int_Glob":(5,4,0),"Bool_Glob":(1,4,0),"Ch_1_Glob":(65,1,0),
                "Ch_2_Glob":(66,1,0),"Arr_1_Glob":(7,4,32),"Arr_2_Glob":(60,4,4*(8*50+7))}
        progress["state_mask"]=sum(1<<j for j,(k,(v,n,off)) in enumerate(wanted.items()) if check(sym[k]+off,v,n))
        need(progress["state_mask"]==63,"bm_state")
        signature={k:v[0] for k,v in wanted.items()}
    else:
        need(window["core_bench_list"]==2 and window["core_bench_matrix"] and window["core_bench_state"],"bm_count")
        # RV32 core_results.crc at +56. Known 2K performance profile, ID 3.
        vals=[0xe714,0x1fd7,0x8e3a]
        bases=[a-58 for a in stores if not a%2 and all(check(a+2*i,v,2) for i,v in enumerate(vals))]
        progress.update(crc_matches=len(bases),crc_fields=[int(any(check(a,x,2) for a in stores if not a%2)) for x in vals])
        need(len(bases)==1,"bm_crc")
        addr=bases[0]
        core_params(addr,snapshots,mem,progress)
        signature=dict(crcs=vals,iterations=1,params=[0,0,102,666,7])
    marker=check_terminal(case,spec,run["rc"],cook,status,1,1,0,t)
    return dict(passed_body=True,retired=retired,main_pc=sym["main"],exit_pc=sym["tohost_exit"],
                comparison_count=len(signature),signature=signature,markers=ticks,inside=dict(window),
                execution_digest=digest(log),marker=marker,cycles=t,requests=counts[:3],pre_counts=pre,
                request_stalls=counts[3],response_stalls=counts[4],raw_tohost=1,decoded=0,err=0,
                data_queues_empty=True,useful_fetch=len(seen_fetch),host_at=host)

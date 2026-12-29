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
WIDTH.update(P_MEM=15, P_SRC=6, SIDE=12, FULL=5, COM=14, ISSUE=16, PIPE=10,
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
         == (2, 243, 1, BASE, 0, 52, 32, 40) and 0 < pn <= 128 and 0 < si < sn <= 1024, "rv32i")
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
    need(any(lo == BASE and fl & 1 and fs >= spec["reference_text"]["bytes"]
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
        need(end >= ix and (sec or info >> 4 == 0), "undefined")
        name = names[ix:end]
        if name in (b"_start", b"tohost"):
            need(name not in syms and 0 < sec < sn, "symbol_duplicate")
            s = sections[sec]
            need(s[2] & 2 and s[3] <= value < s[3]+s[5], "symbol_section")
            syms[name] = value
    need(syms == {b"_start": BASE, b"tohost": HOST} and mem[HOST] == mem[HOST+4] == 0, "symbols")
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
    marker = "SUCCESS" if case == "C1" else "FAILED"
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
    slots, dispatched = Slots(), {}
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
            need(ptr in issued and issued[ptr][0] == pc and issued[ptr][1] < t, "commit_owner")
            addr, start = issued.pop(ptr)
            generation, delivery, original = dispatched.pop((ptr, start))
            need(delivery < start < t, "slot_time")
            need(not drop and not (ack and ex), "retire")
            if ex:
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
                need(valid and pc in words, "retire")
                word = words[pc]
                offset = (pc-BASE)//4
                if offset in compares:
                    need(word & 0x707f == 0x1063 and operands[(ptr, start)] == compares[offset],
                         "compare_operands")
                need(bool(st) == (word & 127 == 35), "store_commit")
                if st:
                    need(stid == ptr, "store_id")
                    authorized.append((pc, t))
                if word & 127 == 3:
                    need((ptr, start) in values and values.pop((ptr, start)) == value
                         and pipe[2:5] == [1, rd, value] and rd == (word >> 7) & 31
                         and rd > 0, "load_writeback")
                retired.append((pc-BASE)//4)
        else:
            need(not st, "orphan_store")
        if flush:
            need(not buffers and not values, "flush_load")
            issued.clear()
            dispatched.clear()
        if kill or flush:
            slots.purge()
        if ia and not (kill or flush):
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
        need(dims == [1, 2, 2, 32] and wi < 2 and ri < 2 and mask < 4 and stale < 4
             and all(x in (0, 1) for x in (wr, rd_en, squashed, ov, oe))
             and mask == sum(1 << x for x in buffers) and
             lsu == [ri, (mask >> ri) & 1, (stale >> ri) & 1, rd_en, ov, oe, rt, ot, lsu[8]]
             and ov == rd_en and oe <= ov and not (squashed and (wr or rd_en or mask)), "buffer")
        if wr:
            need(wt in issued and wi not in buffers and issued[wt][1] < t
                 and words[issued[wt][0]] & 127 == 3, "load_issue")
            buffers[wi] = (wt, issued[wt][1])
        active, failed, exp_pm, seen_fetch = [], [], [], False
        for p, label in zip(PORTS, ("fetch", "load", "store", "amo", "ptw", "zcmt")):
            req, gnt, addr, we, be, wd, aid, rv, ready, val, rid, err, aw, ap, rw, rp = d[p]
            need(all(v in (0, 1) for v in (req, gnt, we, rv, ready, err)) and
                 addr < 1 << 34 and be <= 15 and max(wd, val) < 1 << 32
                 and 0 < aw < 2048 and 0 < rw < 2048 and ap.bit_length() <= aw
                 and rp.bit_length() <= rw and (p in "FLS" or not (req or rv)), "port")
            period = dict(F=7, L=3, S=5).get(p)
            need(gnt == int(len(q[p]) < 4 and (not period or (t+1) % period != 0))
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
                    need(aid in buffers and be == 15 and addr % 4 == 0, "load_id")
                    ident = buffers[aid]
                    need(ident[0] in issued and issued[ident[0]][1] == ident[1], "grant_owner")
                    load_pc = issued[ident[0]][0]
                    if bad:
                        need(load_pc == BASE+4 and ident[1] < t and fault_pc is None, "fault_issue")
                        error_at = t
                        fault_pc = load_pc
                    loads.append((addr, word if not bad else 0, (load_pc-BASE)//4))
                if p == "S":
                    need(authorized and be, "store_owner")
                    store_pc, stime = authorized.popleft()
                    need(stime <= t, "early_store")
                    stores.append((addr, be, wd, (store_pc-BASE)//4))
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
                            need(inflight and fpc == old_addr and fpc % 4 == 0
                                 and ins == val == words.get(fpc, 0), "fetch_word")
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
                            need(data == val and ident not in values, "load_data")
                            values[ident] = val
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
    path = control_path(case)
    if case == "C3b":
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
    else:
        want = [(DATA, 0xc0def00d, 2), (RW, 0x5a5ac3c3, 17)]
        if case == "C1":
            want += [(RW+4, 0x0f1e2d3c, 21), (RW+8, 0x1122a544, 24)]
        need(loads == want and len(stores) == 4 and stores[:2] == [
            (RW, 15, 0x5a5ac3c3, 11), (RW+4, 15, 0x0f1e2d3c, 14)] and
            stores[2][0] == RW+9 and stores[2][1] == 2 and stores[2][2] & 0xff00 == 0xa500
            and stores[2][3] == 16 and mem[RW+8] == 0x1122a544 and
            stores[3] == (HOST, 15, raw_host, path[-1]) and not trap_count, "self_check")
    marker = check_terminal(case, spec, rc, cook, status, *close, t+1)
    return dict(reset_vector_verified=bool(case == "C3b" or regression), max_resident_gap=max_gap, vector_returns=vector_returns, vector_issues=vector_issues,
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
    stats = observe(case, spec, mem, frames(log, run, spec), bus, run["rc"], cook, status, regression=regression)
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

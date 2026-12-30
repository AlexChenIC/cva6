# SPDX-License-Identifier: Apache-2.0
"""04AB. One original test and a distinct canary control. No external I/O."""
import hashlib
import json
import re
import stat
import struct
from pathlib import Path

TARGET = "fpga_linux_cv32a6"
ID = "rv32i/I/I-add-00.S"
NEG = "diagnostic/" + ID
ARCH = "rv32i2p1_zicsr2p0_zifencei2p0"
MARCH = "rv32i_zicsr_zifencei"
MODE = "sim_rtl_verilator_testharness"
BASE = "ba37a75fe0d1b8eeea8af00d10c42f663fd4fd56"
SRC = "6831bc1b0b1fcba604e5c59e94af20aa9e7f30a5d413674534a7e7cd51bd00a3"
SIG = "cd140b5a8c270401bb0a35aa114eab6e9b6d4e54d9b2a30a52e5467c92b9d781"
RESULTS = "c06023f04897a6da6a26cd927fe071bd021016f84c6261a3d5e719be7112be73"


class Reject(Exception):
    pass


def check(ok, reason):
    if not ok:
        raise Reject(reason)


def digest(s):
    return hashlib.sha256(s).hexdigest()


def read(p, limit=16777216, empty=False):
    st = p.lstat()
    check(p.resolve(strict=True) == p.absolute() and stat.S_ISREG(st.st_mode)
          and st.st_nlink == 1 and (empty or st.st_size) and st.st_size <= limit, "unsafe-file")
    blob = p.read_bytes()
    check(len(blob) == st.st_size, "size-drift")
    return blob


def unique(pairs):
    out = {}
    for key, value in pairs:
        check(key not in out, "duplicate-key")
        out[key] = value
    return out


def parse(blob):
    return json.loads(blob, object_pairs_hook=unique)


def source_labels(data):
    check(len(data) == 256478 and digest(data) == SRC, "source-sha")
    labels = re.findall(rb"^(I_add_cg_\w+):\n  add ", data, re.M)
    check(len(set(labels)) == len(labels) == 392 and b"#define SIGUPD_COUNT 402\n" in data
          and b"# MARCH: rv32i_zicsr_zifencei\n" in data, "source-labels")
    triples=re.findall(rb"^  add x(\d+), x(\d+), x(\d+) ", data, re.M)
    check(len(triples)==len(labels),"source-operands")
    return {name.decode("ascii"):0x33|(int(rd)<<7)|(int(a)<<15)|(int(b)<<20)
            for name,(rd,a,b) in zip(labels,triples,strict=True)}


def signature(data, fixed=True):
    check((not fixed or digest(data) == SIG) and re.fullmatch(rb"(?:[a-f0-9]{8}\n)+", data), "sail-signature")
    words = data.decode("ascii").splitlines()
    # B0 framework/src/act/sig_modify.py, XLEN 32. Never use a DUT trace here.
    lines = []
    for i, word in enumerate(words):
        if i == len(words)-1:
            lines.append("sig_end_canary:")
        lines.append(".word 0x" + word)
        if word == "7a110ff5":
            lines.append("final_trap_sig_offset:")
        if word == "d3a91f6c":
            lines.append("trap_sigptr:")
    results = ("\n".join(lines) + "\n").encode()
    check(not fixed or digest(results) == RESULTS, "sail-results")
    return results, b"".join(struct.pack("<I", int(w, 16)) for w in words)


def abi_flags(value):
    # B0 rvtest_setup toggles .option rvc for alignment. C3 supports C.
    check(type(value) is int and value in (0,1), "elf-abi")
    return value


def layout(data, attrs, labels, spec=None):
    # Use the pinned pyelftools only inside the Linux experiment.
    from io import BytesIO
    from elftools.elf.elffile import ELFFile
    e = ELFFile(BytesIO(data))
    check(e.elfclass == 32 and e.little_endian and e["e_machine"] == "EM_RISCV"
          and e["e_type"] == "ET_EXEC" and abi_flags(e["e_flags"]) == e["e_flags"], "elf-header")
    import matrix
    ext=spec is not None and "slot" in spec
    arch=matrix.attributes(attrs,spec)
    loads = []
    for seg in e.iter_segments():
        check(seg["p_type"] not in ("PT_INTERP", "PT_DYNAMIC"), "dynamic-elf")
        if seg["p_type"] != "PT_LOAD":
            continue
        pa, va, sz, fs, off, flags = (seg[x] for x in
            ("p_paddr", "p_vaddr", "p_memsz", "p_filesz", "p_offset", "p_flags"))
        check(0x80000000 <= pa == va < va+sz <= 0xc0000000 and fs <= sz
              and off+fs <= len(data) and all(va+sz <= a or b <= va for a,b,*_ in loads), "elf-load")
        alignment = seg["p_align"]
        check((alignment in (0,1) or (not alignment & (alignment-1) and va%alignment==off%alignment))
              and all(fs==0 or prior_fs==0 or prior_off+prior_fs<=off or off+fs<=prior_off
                      for _,_,prior_fs,prior_off,_ in loads), "elf-align")
        loads.append((va, va+sz, fs, off, flags))
    def offset(address, size, mask):
        hits = [off+address-a for a,_,fs,off,fl in loads
                if a <= address and address+size <= a+fs and fl & mask == mask]
        check(len(hits) == 1, "elf-offset")
        return hits[0]
    sym = e.get_section_by_name(".symtab")
    check(sym is not None, "elf-symtab")
    def symbol(k):
        entries = sym.get_symbol_by_name(k) or []
        check(len(entries) == 1 and isinstance(entries[0]["st_shndx"], int), "elf-symbol")
        return entries[0]["st_value"]
    entry, begin, end, tohost, fromhost = map(symbol, (
        "rvtest_entry_point", "begin_signature", "end_signature", "tohost", "fromhost"))
    check(entry == e["e_entry"] == 0x80000000 and begin == symbol("rvtest_sig_begin")
          and end == symbol("rvtest_sig_end") and entry < begin < end
          and begin % 4 == end % 4 == 0 and tohost % 8 == 0 and fromhost == tohost+8
          and (fromhost+8 <= begin or tohost >= end), "elf-symbol-range")
    offset(entry, 4, 1)
    toff = offset(tohost, 16, 2)
    check(data[toff:toff+16] == bytes(16), "tohost-initial")
    sigoff = offset(begin, end-begin, 2)
    pcs = {}
    for name in labels:
        if spec is not None:
            addr = symbol(name[0])+name[1]
            insn, = struct.unpack_from("<I", data, offset(addr, 4, 1))
            mask,bits=labels[name]
            check(addr not in pcs and insn & mask==bits,"i-opcode")
            pcs[addr]=insn
            continue
        addr = symbol(name)
        insn, = struct.unpack_from("<I", data, offset(addr, 4, 1))
        check(addr not in pcs and insn == labels[name] and insn & 0xfe00707f == 0x33, "elf-add-opcode")
        pcs[addr] = insn
    if not ext:
        check(len(pcs) == (392 if spec is None else spec["checkpoints"]), "elf-add-count")
    return dict(entry=entry, begin=begin, end=end, sigoff=sigoff, tohost=tohost,
                fromhost=fromhost, loads=loads, march=spec["march"] if ext else MARCH,
                arch=arch, abi="ilp32", flags=e['e_flags'],
                **({"bounds":[symbol("rvtest_code_begin"),symbol("rvtest_code_end")]} if ext else {})), pcs


def control(original, meta, expected):
    offset = meta["sigoff"]
    check(len(expected) == meta["end"]-meta["begin"] and len(expected) >= 4
          and original[offset:offset+len(expected)] == expected, "embedded-signature")
    changed = bytearray(original)
    changed[offset] ^= 1
    result = bytes(changed)
    check([i for i,(a,b) in enumerate(zip(original,result)) if a != b] == [offset]
          and len(original) == len(result), "control-delta")
    return result, int.from_bytes(expected[:4], "little")


def launch(log,model,elf,host):
    runs = [s for s in log.splitlines() if "execve(" in s and "Variane_testharness" in s]
    check(len(runs)==1 and "execveat(" not in log,"exec-count")
    m = re.fullmatch(r'(\d+)\s+execve\("([^"]+)", (\[.*\]), .*\)\s+= 0', runs[0])
    check(m is not None and m[2] == str(model), "exec-identity")
    args = parse(m[3])
    check(args[:6] == [str(model), "--seed", "1", "+debug_disable=1", str(elf),
                       "+tb_performance_mode"] and len(args) == 13
          and args[6:8] == ["+UVM_VERBOSITY=UVM_NONE", "+elf_file="+str(elf)]
          and args[8]=="+core_name=cv32a6"
          and args[9:] == ["+signature=signature_output", "+UVM_TESTNAME=uvmt_cva6_firmware_test_c",
                           "+report_file=testharness.log.yaml", f"+tohost_addr={host:x}"], "exec-argv")
    return m,args


def process(log, model, elf, host, code):
    # Only a successfully exec'd exact driver, with the exact loaded file and a normal exit.
    runs = [s for s in log.splitlines() if "execve(" in s and "Variane_testharness" in s]
    check(len(runs) == 1 and "+++ killed by" not in log and "SIGKILL" not in log
          and "SIGALRM" not in log and "SIGTERM" not in log and "execveat(" not in log, "exec-count")
    m,args=launch(log,model,elf,host)
    codes = re.findall("^"+m[1]+r"\s+\+\+\+ exited with (\d+) \+\+\+$", log, re.M)
    check(codes == [str(code)] and re.findall("^"+m[1]+r"\s+exit_group\((\d+)\)", log, re.M) == codes,
          "driver-exit")
    return {"pid":int(m[1]), "driver_rc":int(codes[0]), "core":args[8].split("=")[1]}


def retire(trace, address, pcs, code, dasm, meta, elf_bytes, spec=None):
    writes, retired, entries = [], [], 0
    no_errors(trace)
    lines = trace.splitlines()
    check(len(lines)>2 and len(lines)%2==0 and trace.endswith("\n"),"rvfi-pairs")
    if not code:
        check(isinstance(dasm,str) and dasm,"missing-disassembly")
        no_errors(dasm)
        decoded = [s for s in dasm.splitlines() if not s.startswith("### [SPIKE]")]
        check(len(decoded)==len(lines) and decoded[1::2]==lines[1::2] and
              all(d.startswith(x.split(" DASM(")[0]+" ") and "DASM(" not in d
                  for x,d in zip(lines[::2],decoded[::2])), "incomplete-disassembly")
    else:
        check(dasm is None, "control-unexpected-disassembly")
    cycle = -1
    for i in range(0,len(lines),2):
        line = lines[i+1]
        tag = re.fullmatch(r"\s*(\d+) \| core\s+0: 0x([0-9a-f]+) \(0x([0-9a-f]+)\) DASM\(([0-9a-f]+)\)", lines[i])
        check(tag and int(tag[1])>=cycle and tag[3]==tag[4], "rvfi-order")
        cycle=int(tag[1])
        if line.startswith("3 "):
            m = re.fullmatch(r"([0-3]) 0x([a-f0-9]+) \(0x([a-f0-9]+)\)(.*)", line)
            check(m is not None and re.fullmatch(
                r"(?: x(?: [0-9]|[12][0-9]|3[01]) 0x[a-f0-9]{8}(?: mem 0x[a-f0-9]{8})?"
                r"| mem 0x[a-f0-9]{8} 0x[a-f0-9]{8})?",m[4]), "rvfi-record")
            pc, word = int(m[2],16), int(m[3],16)
            check((pc,word)==(int(tag[2],16),int(tag[3],16)), "rvfi-pc")
            if pc == 0x80000000:
                entries += 1
            if pc in pcs:
                check(word == pcs[pc] and m[1]=="3", "retired-opcode")
                retired.append(pc)
            if " mem " in line:
                w = re.search(r" mem 0x([0-9a-f]+)(.*)$", line)
                check(w is not None, "memory-record")
                if int(w[1],16) == address:
                    check(re.fullmatch(r" 0x[0-9a-f]{8}", w[2]) and word == 0x0012a023
                          and m[1]=="3", "tohost-store")
                    check(i==len(lines)-2, "tohost-not-final")
                    offsets = [off+pc-a for a,_,fs,off,fl in meta["loads"]
                               if fl&1 and a<=pc and pc+4<=a+fs]
                    check(len(offsets)==1 and struct.unpack_from("<I",elf_bytes,offsets[0])[0]==word,
                          "terminal-elf-pc")
                    writes.append(int(w[2],16))
        else:
            raise Reject("mixed-hart-mode")
    check(entries == 1 and len(pcs)==(392 if spec is None else spec["checkpoints"])
          and retired == ([] if code else list(pcs)), "retired-add-set" if spec is None else "i-retire")
    check(writes == [1+code*2] and writes[0] >> 1 == code, "unique-raw-tohost")
    return {"retired_pairs":len(lines)//2, "terminal_cycle":cycle, "terminal_pc":pc,
            "terminal_word":word, "entry_count":entries, "retired_add_labels":len(retired), "terminal_writes":len(writes),
            "tohost_raw":writes[0], "decoded":writes[0] >> 1}


def no_errors(text):
    check(not re.search(r"R Response Errored|[BR]RESP.{0,30}(?:ERR|fail)|[BR] Response Error|"
                        r"UVM_(?:FATAL|ERROR)|%Error|timed? ?out|timeout expired|fatal:|"
                        r"terminate called|assertion failed|segmentation fault|SIMULATION FAILED|"
                        r"\[FAILED\]|Traceback \(most recent", text, re.I), "mixed-or-axi-error")


def banner(log, elf, word, code, filename="I-add-00.S"):
    no_errors(log)
    token = "FAILED" if code else "PASSED"
    summary = f'RVCP-SUMMARY: TEST {token} - Test File "{filename}"'
    check(log.count("RVCP-SUMMARY") == log.count("TestHarness initialized; starting execution")
          == log.count("(tohost") == 1 and summary in log.splitlines(), "uart-unique")
    driver = "FAILED" if code else "SUCCESS"
    match = re.findall("^"+re.escape(str(elf))+r" \*\*\* "+driver+r" \*\*\* \(tohost = "
                       +str(code)+r"\) after ([0-9]+) cycles$",log,re.M)
    check(len(match)==1 and int(match[0])>0 and log.count("***")==2, "driver-banner")
    rvcp = [s for s in log.splitlines() if "RVCP" in s]
    for s in log.splitlines():
        if not s or s in rvcp or s.startswith(str(elf)+" *** "):
            continue
        check(s in ("This emulator compiled with JTAG Remote Bitbang client. To enable, use +jtag_rbb_enable=1.",
                    "No explicit VCD file name supplied, using RTL defaults.",
                    "TestHarness initialized; starting execution")
              or re.fullmatch(r"Listening on port \d+|UVM_INFO\s+@\s+0 ns : ariane_testharness Set "
                              r"UVM_VERBOSITY to UVM_NONE|(?:CPU time used|Wall clock time passed): "
                              r"[0-9.]+ ms",s), "unknown-output")
    if not code:
        check(rvcp==[summary] and not re.search("FAIL|ERROR|canary mismatch", log, re.I), "pass-contamination")
    else:
        check(len(rvcp)==9 and rvcp[:3]==[summary, "RVCP: DEBUG INFORMATION FOLLOWS",
              "RVCP: Test Info: Testcase signature canary mismatch!"] and
              re.fullmatch(r"RVCP: Instruction: 0x[0-9a-f]{8}",rvcp[3]) and
              re.fullmatch(r"RVCP: Approximate address \(failure may be slightly after this\): 0x[0-9a-f]+",rvcp[4])
              and rvcp[5]=="RVCP: Register: x6" and
              rvcp[6:]==[f"RVCP: Bad Value:      0x{word:08x}",f"RVCP: Expected Value: 0x{word^1:08x}",
                         "RVCP: END OF DEBUG INFORMATION"] and log.count("FAILED")==2
              and not re.search("PASSED|SUCCESS|ERROR",re.sub(r"(?m)^Wall clock time passed: [0-9.]+ ms$", "", log),re.I), "canary-diagnosis")
    return {"driver":driver, "uart":token, "cycles":int(match[0]), "rvcp_count":1}


def cook(report, test, rc, code):
    status = "fail" if code else "pass"
    c = report["context"]
    check(type(rc) is int and rc == code and report["recipe"] == "verilator-testharness-run"
          and report["status"] == status and c["target"] == TARGET and c["test_name"] == test
          and c["comp_mode"]=="rtl" and c["tandem_enabled"] is False
          and c["trace_mode"]=="notrace" and c["run_name"] is None
          and report["fail_kind"]==("test" if code else None), "cook-binding")
    summaries=[m for m in report["metrics"] if m["name"]=="Summary"]
    check(len(summaries)==1 and summaries[0]["status"]==status, "cook-summary")
    rows=summaries[0]["data"]
    expected=[("Check prerequisites","pass","Prerequisites OK")]
    if code:
        expected.append(("LAUNCH SIMULATION","fail","Command failed (1)"))
    expected.append(("Run "+test,status,test+(": failure marker(s): *** FAILED ***" if code
                                          else ": TestHarness completed")))
    check([(x["step"],x["status"],x["message"]) for x in rows]==expected,"cook-steps")
    return {"cook_rc":rc, "cook_status":status, "step_status":rows[-1]["status"]}


def finish(cases):
    check(len(cases)==2 and [x["id"] for x in cases]==[ID,NEG],"case-identity")
    pos,neg=cases
    for n,item in enumerate(cases):
        check(item["target"]==TARGET and item["source"]==SRC and item["march"]==MARCH
              and item["raw_status"]==("FAIL" if n else "PASS") and item["cook_rc"]==item["driver_rc"]
              ==item["decoded"]==n and item["tohost_raw"]==1+2*n and item["terminal_writes"]==1
              and item["entry_count"]==item["rvcp_count"]==1 and item["cycles"]>=item["terminal_cycle"]>0 and item["retired_add_labels"]==(0 if n else 392)
              and item["driver"]==("FAILED" if n else "SUCCESS") and item["uart"]==("FAILED" if n else "PASSED")
              and item["cook_status"]==item["step_status"]==("fail" if n else "pass")
              and item["elf"]==item["imported"]==item["after"] and item["model"]==item["model_after"]
              and all(re.fullmatch("[0-9a-f]{64}",item[k]) for k in ("elf","model","rvfi","stdout","process",
                     "report","manifest","cook_output")), "case-incomplete")
    check(pos["model"]==neg["model"] and pos["elf"]!=neg["elf"] and neg["original"]==pos["elf"]
          and neg["mutation"]=="begin_signature[0] xor 1" and neg["diagnostic"]=="EXPECTED_CANARY_FAILURE"
          and pos["sha"]==neg["sha"] and pos["tree"]==neg["tree"] and pos["core"]==neg["core"],"pair-binding")
    return {"positive":"PASS", "negative":"FAIL", "diagnostic":"EXPECTED_CANARY_FAILURE", "original_ids":1,
            "controls":1, "cases":2}

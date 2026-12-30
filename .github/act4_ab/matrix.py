# SPDX-License-Identifier: Apache-2.0
"""One pinned B0 profile. Separate cold and same-guest warm samples."""
import copy
import hashlib
import json
import multiprocessing
import os
import re
import stat
import struct
import subprocess
import time
from pathlib import Path
import suite
import simulate
import build_add
from checks import ID, NEG, TARGET, MODE, MARCH, ARCH, Reject, check, digest, read, no_errors
from profile_emit import HEADER

SOURCES=("generators/testgen/src/","testplans/")
WORKERS=4
REASONS=("an-attributes","an-isa","an-generator","an-member","an-symbol","an-body","an-opcode",
         "an-retire","an-mode","an-trap","an-decode","an-effect","an-terminal","an-raw","an-cache",
         "an-cache-hit","an-missing","an-binding","an-collision","an-source","an-host","an-inventory",
         "an-abort","an-partial","an-budget","an-tool","an-gcc-arch","an-gcc-op","an-gcc-relocation",
         "an-gcc-include","an-gcc-link","an-gcc-other","an-sail-csr","an-sail-config","an-sail-other",
         "an-sail-timeout","an-trace","an-manifest","an-memory","an-absence","an-gen-version",
         "an-dir","an-driver","an-exception","an-axi","an-elf","an-uart",
         "an-deleted","an-selfcheck")
REASONS+=("an-empty-output","an-trace-limit","an-output-limit","an-exec-absent","an-exec-extra",
          "an-signal-abrt","an-signal-segv","an-signal-kill","an-signal-term","an-signal-other",
          "an-exec-variant","an-rc-count","an-rc-value","an-exit-group","an-no-csr-op",
          "an-final-mode","an-final-store","an-final-order","an-final-pc","an-trap-match")
PHASES=("cold","warm")
DENIED={"priv/S/S_scsr_insufficient_priv-00.S":512,"priv/S/S_scsr_insufficient_priv-01.S":511}
DENIED.update({"priv/U/U_ucsr-%02d.S"%i:512 for i in range(6)})
U_REGISTERS=[j for start in (0x100,0x500,0x900,0xd00) for j in range(start,start+0x300)]
HINTS=("none","signal","sim-assert","axi-response","dpi","atomic","terminate","abort","sim-error",
       "sail-config","sail-limit","sail-exit","sail-exception","sail-memory","sail-assert","sail-other")
DISABLED=("rv32i/Zicsr/Zicsr-csrrw-00.S","rv32i/Zicsr/Zicsr-csrrwi-00.S")


def evidence_file(path,limit):
    # A missing, empty or oversized ordinary output fails this ID. Unsafe
    # paths, links or mutations still abort the experiment.
    st=path.lstat()
    check(path.resolve(strict=True)==path.absolute() and stat.S_ISREG(st.st_mode)
          and st.st_nlink==1,"unsafe-file")
    check(st.st_size>0,"an-empty-output")
    check(st.st_size<=limit,"an-trace-limit" if limit==64<<20 else "an-output-limit")
    return read(path,limit)


def process_cause(log,rc):
    calls=[x for x in log.splitlines() if "execve(" in x and "Variane_testharness" in x]
    if not calls:
        return "an-exec-absent"
    if len(calls)!=1:
        return "an-exec-extra"
    if "execveat(" in log:
        return "an-exec-variant"
    for signal,tag in (("SIGABRT","abrt"),("SIGSEGV","segv"),("SIGKILL","kill"),("SIGTERM","term")):
        if signal in log:
            return "an-signal-"+tag
    if "+++ killed by" in log or "SIGALRM" in log:
        return "an-signal-other"
    pid=calls[0].split()[0]
    codes=re.findall("^"+re.escape(pid)+r"\s+\+\+\+ exited with (\d+) \+\+\+$",log,re.M)
    return "an-rc-count" if len(codes)!=1 else "an-rc-value" if int(codes[0])!=rc else "an-exit-group"

TIMES=("host","dependencies","modules_tools","build_model","cache_validation","generate","add_elf",
       "add_dut","batch","reconcile","wall")
TRAPS=("INSTR_ADDR_MISALIGNED","INSTR_ACCESS_FAULT","ILLEGAL_INSTR","BREAKPOINT","LD_ADDR_MISALIGNED",
       "LD_ACCESS_FAULT","ST_ADDR_MISALIGNED","ST_ACCESS_FAULT","ENV_CALL_UMODE","ENV_CALL_SMODE",
       "ENV_CALL_MMODE","INSTR_PAGE_FAULT","LOAD_PAGE_FAULT","STORE_PAGE_FAULT")
MORE_FP=("arch_id","events","witness")
MORE_NUM=("traps","interrupts","mode_mask","hits","elf_ms","exec_ms","check_ms")
EXT_FIELDS=suite.FIELDS|set(MORE_FP+MORE_NUM)|{"trap_counts","instruction","body_pc","probe","hint"}
def now():
    return time.monotonic_ns()//1000000


def plan(lock):
    base=suite.check_plan(lock)
    extra=lock["extended"]
    ids=[x["id"] for x in base+extra]
    check(len(extra)==281 and len(set(ids))==320 and sum(p["generated"] for p in extra)==39
          and sum(p["checkpoints"] for p in base)==9544,"i-plan")
    for pos,p in enumerate(extra):
        name=p["id"]
        check(p["slot"]==pos and name.startswith(("priv/","rv32i/")) and ".." not in name
              and (p["op"] is None)==name.startswith("priv/") and suite.fp(p["source"])
              and p["march"].startswith("rv32") and (p["generated"] or
                  lock["members"]["tests/"+name]==p["source"]),"i-plan")
    return base,extra


def generate(ctx,data,extra,phase):
    from build_add import write_once
    root=ctx.temp/"generator"
    root.mkdir()
    for k,b in data.items():
        if k.startswith(SOURCES):
            check(digest(b)==ctx.lock["members"][k],"an-member")
            write_once(root/k,b)
    extensions=sorted({p["id"].split("/")[1] for p in extra if p["generated"]})
    code="import sys; sys.path.insert(0,'generators/testgen/src'); from testgen.cli import main; main()"
    rc,log=ctx.call("an-generate",[ctx.python,"-SB","-c",code,"testplans","-o","out","-j","1",
                                   "-e",",".join(extensions)],240,cwd=root,expected=None)
    phase.update(generator_rc=rc,generator_log=digest(log.encode()))
    if rc!=0:
        return
    for p in extra:
        if p["generated"]:
            k=p["id"]
            src=root/"out"/k
            if not src.exists():
                continue
            b=read(src)
            check("tests/"+k not in data,"an-source")
            observed=digest(b)
            phase["observed"][k]=observed
            # A different digest is a different input. Keep it outside the
            # trusted source map, record the rejection and never compile it.
            if observed!=p["source"]:
                continue
            data["tests/"+k]=b
            phase["generated"]+=1


def attributes(attrs,spec):
    found=re.findall(r'Tag_RISCV_arch:\s*"([^"]+)"',attrs)
    check(len(found)==1,"an-attributes")
    arch=found[0]
    if spec is None or "slot" not in spec:
        check(arch==ARCH,"elf-attributes")
        return ARCH
    # Linker can expand aliases (M, C, D) but must not switch XLEN/ABI.
    parts=arch.split("_")
    check(parts[0]=="rv32i2p1","an-attributes")
    raw=spec["march"].split("_")
    want=set(raw[0][5:])|set(raw[1:])
    allowed=set(want)
    if "m" in want:
        allowed.add("zmmul")
    if "c" in want:
        allowed.update(("zca","zcd","zcf"))
    if "d" in want:
        allowed.add("f")
    if "zacas" in want:
        allowed.add("zaamo")
    seen=set()
    for part in parts[1:]:
        m=re.fullmatch(r"([a-z][a-z0-9]*?)(\d+)p(\d+)",part)
        check(m is not None and m[1] not in seen and m[1] in allowed,"an-isa")
        seen.add(m[1])
    check(want<=seen,"an-attributes")
    return arch


def locations(ctx,dest,meta,spec):
    # A witness is in the linked test body, never the setup, shutdown or driver.
    obj=ctx.gcc.with_name("riscv64-unknown-elf-objdump")
    start,end=meta["bounds"]
    check(0x80000000<=start<end<=0xc0000000,"an-body")
    dis=ctx.call("an-disasm",[obj,"-d","-M","no-aliases,numeric","--start-address="+hex(start),
                                 "--stop-address="+hex(end),dest],35)
    words={}
    data=read(dest)
    for m in re.finditer(r"^\s*([0-9a-f]+):\s+([0-9a-f]{4}(?:[0-9a-f]{4})?)\s+([.\w]+)",dis,re.M):
        pc=int(m[1],16)
        word=int(m[2],16)
        if not start<=pc<end or m[3].startswith("."):
            continue
        if spec["op"]=="c.nop":
            # The ratified C.NOP encoding also prints as C.ADDI x0,0.
            if word!=0x0001 or len(m[2])!=4:
                continue
        elif spec["op"] and m[3]!=spec["op"]:
            continue
        if not spec["op"] and word in (0x13,1):
            continue
        n=4 if word&3==3 else 2
        if len(m[2])!=2*n:
            continue
        offsets=[off+pc-a for a,_,fs,off,fl in meta["loads"] if fl&1 and a<=pc and pc+n<=a+fs]
        check(len(offsets)==1 and pc not in words and
              int.from_bytes(data[offsets[0]:offsets[0]+n],"little")==word,"an-opcode")
        words[pc]=word
    # B0 may substitute LI under the selected U + Zicntr combination.
    # Run that original, but missing opcodes can never satisfy coverage.
    check(words or spec["id"] in DISABLED,"an-opcode")
    return words


def trace_rows(trace,dasm,meta,elf,pcs,p,code,r):
    from publish import fingerprint
    no_errors(trace)
    check(trace.endswith("\n"),"an-trace")
    raw=trace.splitlines()
    if not code:
        check(dasm,"missing-disassembly")
        no_errors(dasm)
        decoded=[v for v in dasm.splitlines() if not v.startswith("### [SPIKE]")]
        check(len(decoded)==len(raw),"an-decode")
    else:
        check(dasm is None,"control-unexpected-disassembly")
    i=hits=entries=pairs=intr=modes=0
    denied=DENIED.get(p["id"])
    user_denied=p["id"].startswith("priv/U/U_ucsr-")
    faults=[]
    cycle=-1
    stores=[]
    events=[]
    counts=[0]*len(TRAPS)
    witness=hashlib.sha256()
    while i<len(raw):
        line=raw[i]
        exc=re.fullmatch(r"([A-Z_]+) exception @ 0x([0-9a-f]+) \(0x([0-9a-f]+)\)",line)
        if exc:
            check(exc[1] in TRAPS and (code or decoded[i]==line),"an-exception")
            addr,insn=int(exc[2],16),int(exc[3],16)
            mask,bits=(0xff07f,0x2073) if user_denied else (0xfffff,0x022f3)
            if denied and exc[1]=="ILLEGAL_INSTR" and pcs.get(addr)==insn and insn&mask==bits:
                faults.append((addr,insn))
            counts[TRAPS.index(exc[1])]+=1
            events.append(line)
            i+=1
            continue
        tag=re.fullmatch(r"(?:\s*(\d+) \| core\s+|core\s+INTERRUPT )0: 0x([0-9a-f]+) \(0x([0-9a-f]+)\) DASM\(([0-9a-f]+)\)",line)
        check(tag and tag[3]==tag[4] and i+1<len(raw),"an-trace")
        if tag[1]:
            check(int(tag[1])>=cycle,"rvfi-order")
            cycle=int(tag[1])
        else:
            events.append(line)
            intr+=1
        raw2=raw[i+1]
        if not code:
            check(decoded[i].startswith(line.split(" DASM(")[0]+" ") and "DASM(" not in decoded[i]
                  and decoded[i+1]==raw2,"an-decode")
        m=re.fullmatch(r"([013]) 0x([a-f0-9]+) \(0x([a-f0-9]+)\)(.*)",raw2)
        check(m and re.fullmatch(r"(?: [xf](?: [0-9]|[12][0-9]|3[01]) 0x[0-9a-f]{8}(?: mem 0x[0-9a-f]{8})?)?"
              r"(?: mem 0x[0-9a-f]{8} 0x[0-9a-f]{8})?",m[4]),"an-effect")
        mode,pc,word=int(m[1]),int(m[2],16),int(m[3],16)
        modes|=1<<mode
        check(pc==int(tag[2],16) and word==int(tag[3],16)&(0xffffffff if word&3==3 else 0xffff),"rvfi-pc")
        if pc==meta["entry"]:
            entries+=1
        if pc in pcs and word==pcs[pc]:
            if hits==0:
                r.update(body_pc=pc,instruction=word)
            hits+=1
            witness.update(struct.pack("<IIB",pc,word,mode))
        for store in re.finditer(r" mem 0x([0-9a-f]{8}) 0x([0-9a-f]{8})",m[4]):
            if int(store[1],16)==meta["tohost"]:
                check(word==0x0012a023,"an-final-store")
                check(mode==3,"an-final-mode")
                check(i+2==len(raw),"an-final-order")
                offsets=[off+pc-a for a,_,fs,off,fl in meta["loads"] if fl&1 and a<=pc and pc+4<=a+fs]
                check(len(offsets)==1 and struct.unpack_from("<I",elf,offsets[0])[0]==word,"terminal-elf-pc")
                stores.append(int(store[2],16))
        i+=2
        pairs+=1
    if denied and not code:
        # The frozen S and U split files consist of inaccessible higher-mode
        # CSR reads, not ordinary retiring ALU ops. Bind every illegal trap.
        registers=[x for x in range(0x300,0x400)]+[x for x in range(0x700,0x800) if x!=0x7aa]
        registers+=list(range(0xb00,0xc00))+list(range(0xf00,0x1000))
        wanted=registers[:512] if denied==512 else registers[512:]
        if user_denied:
            start=int(p["id"][-4:-2])*512
            wanted=U_REGISTERS[start:start+512]
            check(modes&1,"an-mode")
        check(len(faults)==denied==counts[TRAPS.index("ILLEGAL_INSTR")] and
              len({pc0 for pc0,_ in faults})==denied and
              [insn>>20 for _,insn in faults]==wanted,"an-trap-match")
        witness.update(json.dumps(faults).encode())
        r.update(body_pc=faults[0][0],instruction=faults[0][1])
        hits=len(faults)
    r.update(trap_counts=counts,traps=sum(counts),interrupts=intr,hits=hits,mode_mask=modes,
             events=fingerprint(events),witness=witness.hexdigest(),retired_pairs=pairs,
             terminal_cycle=cycle,terminal_pc=pc,entry_count=entries,terminal_writes=len(stores),terminal_word=word,
             retired_labels=int(hits>0))
    check(entries==1 and stores==[1+2*code],"an-raw")
    r.update(tohost_raw=stores[0],decoded=stores[0]>>1)
    if not code:
        check(pcs or p["id"] not in DISABLED,"an-no-csr-op")
        check(hits>0,"an-retire")
        if p["id"].startswith("priv/Exceptions"):
            check(sum(counts)>0,"an-trap")


def diagnostic(log,elf,filename):
    no_errors(log)
    summary=f'RVCP-SUMMARY: TEST FAILED - Test File "{filename}"'
    match=re.findall("^"+re.escape(str(elf))+r" \*\*\* FAILED \*\*\* \(tohost = 1\) after (\d+) cycles$",log,re.M)
    check(log.count("RVCP-SUMMARY")==log.count("(tohost")==log.count("TestHarness initialized; starting execution")
          ==len(match)==1 and summary in log.splitlines() and "PASSED" not in log and "SUCCESS" not in log
          and log.count("***")==2 and int(match[0])>0,"an-uart")
    return dict(uart="FAILED",driver="FAILED",rvcp_count=1,cycles=int(match[0]))


def sim_hint(data):
    for token,value in ((b"r response errored","axi-response"),(b"b response errored","axi-response"),
                        (b"assert","sim-assert"),(b"atomic","atomic"),(b"dpi","dpi"),
                        (b"terminate called","terminate"),(b"abort","abort"),(b"%error","sim-error")):
        if token in data.lower():
            return value
    return "signal"


def sail_hint(log):
    for token,value in (("config","config"),("instruction limit","limit"),("timeout","limit"),
                        ("assert","assert"),("exception","exception"),("memory","memory"),("exit","exit")):
        if token in log.lower():
            return "sail-"+value
    return "sail-other"


def entry_witness(rec,trace,model,elf,meta):
    # Diagnostic entry proof alone must never validate an abnormal exit.
    code=read(elf)
    stamp=digest(read(model,768<<20))
    check(stamp==rec["model"] and digest(code)==rec["elf"]==rec["imported"],"run-drift")
    rec.update(rvfi=digest(trace),model_after=stamp,after=digest(code))
    entry=meta["entry"]
    offsets=[off+entry-a for a,_,fs,off,fl in meta["loads"] if fl&1 and a<=entry and entry+4<=a+fs]
    check(len(offsets)==1,"an-elf")
    word=struct.unpack_from("<I",code,offsets[0])[0]
    if word&3!=3:
        word&=0xffff
    hits=re.findall(rb"^3 0x([a-f0-9]+) \(0x([a-f0-9]+)\)",trace,re.M)
    if any(int(pc,16)==entry and int(insn,16)==word for pc,insn in hits):
        rec["probe"]="ENTRY"


def gcc_reason(log):
    for token,reason in (("architecture","arch"),("extension","arch"),("unrecognized opcode","op"),
                         ("relocation","relocation"),("no such file","include"),("ld:","link")):
        if token in log.lower():
            return "an-gcc-"+reason
    return "an-gcc-other"


def fixed(p,sha,tree,run):
    return dict(id=p["id"],key="an04-%03d-"%p["slot"]+sha[:12],sha=sha,tree=tree,
                source=p["source"],target=TARGET,march=p["march"],attempt=1,run=run,checkpoints=1)


def validate_extra(r,p,sha,tree,run,model,profile,allowed):
    check(type(r) is dict and set(r)==EXT_FIELDS and r["binding"]==suite.bind(r),"an-binding")
    for k,v in fixed(p,sha,tree,run).items():
        check(type(r[k]) is type(v) and r[k]==v,"an-binding")
    ok=r["state"]=="VERIFIED"
    check(r["probe"] in ("NONE","ARGV","ENTRY") and r["hint"] in HINTS,"an-binding")
    if ok:
        check(r["probe"]=="ENTRY" and r["hint"]=="none","an-binding")
    if r["probe"]=="ENTRY":
        check(all(suite.fp(r[k]) for k in ("process","rvfi","stdout","manifest","imported","elf","model","model_after"))
              and r["model"]==model==r["model_after"] and r["imported"]==r["elf"]==r["after"],"an-binding")
    for k in MORE_FP:
        check(suite.fp(r[k]) or (not ok and r[k] is None),"an-binding")
    for k in MORE_NUM+("instruction","body_pc"):
        check((not ok and r[k] is None) or (type(r[k]) is int and 0<=r[k]<2**32),"an-binding")
    counts=r["trap_counts"]
    check((not ok and counts is None) or (type(counts) is list and len(counts)==len(TRAPS)
          and all(type(n) is int and 0<=n<2**32 for n in counts) and sum(counts)==r["traps"]),"an-trap")
    projected={k:r[k] for k in suite.FIELDS}
    projected["binding"]=suite.bind(projected)
    result=suite.validate_row(projected,p,sha,tree,run,model,profile,HEADER,allowed)
    if result:
        if p["id"] in DENIED:
            user=p["id"].startswith("priv/U/U_ucsr-")
            mask,bits=(0xff07f,0x2073) if user else (0xfffff,0x022f3)
            check(not user or r["mode_mask"]&1,"an-mode")
            check(r["hits"]==counts[TRAPS.index("ILLEGAL_INSTR")]==DENIED[p["id"]]
                  and r["instruction"]&mask==bits,"an-trap-match")
        check(r["hits"]>=1 and r["mode_mask"]&8 and r["mode_mask"]&~11==0 and
              r["entry"]<=r["body_pc"]<0xc0000000 and r["instruction"]>0 and
              (not p["id"].startswith("priv/Exceptions") or r["traps"]>0),"an-retire")
    return result


def single(job):
    from publish import reason, REASONS, fingerprint
    p=job
    ctx,data,template,model=_context
    sub=copy.copy(ctx)
    extended="slot" in p
    sub.temp=ctx.temp/("x%03d"%p["slot"] if extended else "case-"+p["op"])
    sub.temp.mkdir()
    sub.env=dict(ctx.env,TMPDIR=str(sub.temp))
    sub.calls=[]
    sub.record={"model":ctx.record["model"],"cases":[]}
    r=sub.row=dict.fromkeys(EXT_FIELDS if extended else suite.FIELDS)
    run=int(os.environ["RUN_ID"])
    r.update(suite.fixed(p,ctx.sha,ctx.tree,run),phase="start",state="INCOMPLETE",raw_status="INCOMPLETE")
    if extended:
        r.update(probe="NONE",hint="none")
    start=now()
    fatal=False
    try:
        check("tests/"+p["id"] in data,
              "an-source" if p["id"] in ctx.generated_ids else "an-missing")
        check(digest(data["tests/"+p["id"]])==p["source"],"i-source")
        item,meta,points=build_add.build(sub,data,template,p)
        r.update(phase="import")
        if extended:
            r.update(elf_ms=now()-start)
        key=simulate.one(sub,model,item,0,meta,points,None,p)
        check(key==r["key"] and r["raw_status"]=="PASS","i-evidence")
        r.update(phase="verified",state="VERIFIED",cause="none",last_rc=sub.calls[-1]["rc"],ms=now()-start)
        if extended:
            r.update(check_ms=max(0,r["ms"]-r["elf_ms"]-r["exec_ms"]))
        r["binding"]=suite.bind(r)
        args=(r,p,ctx.sha,ctx.tree,run,ctx.record["model"]["sha256"],fingerprint(ctx.lock["profile"]))
        if extended:
            validate_extra(*args,REASONS[1:])
        else:
            suite.validate_row(*args,HEADER,REASONS[1:])
    except Exception as fault:
        code=reason(fault)
        fatal=isinstance(fault,Reject) and str(fault) in ("deadline","tool-drift","unsafe-file",
              "stale-import","model-or-directory","run-drift","input-drift","wrong-import",
              "i-source","i-drift","stale-reference","manifest-readback","exec-identity")
        r.update(state="INCOMPLETE",cause=code,last_rc=sub.calls[-1].get("rc") if sub.calls else None,
                 ms=now()-start)
        if r["phase"]=="verified":
            r["phase"]="evidence"
        if r["raw_status"]=="PASS":
            r["raw_status"]="INCOMPLETE"
        if extended:
            elf_ms=r["elf_ms"] if r["elf_ms"] is not None else r["ms"]
            exec_ms=r["exec_ms"] if r["exec_ms"] is not None else sum(c.get("ms",0) for c in sub.calls if c["step"]=="cook-0")
            r.update(elf_ms=elf_ms,exec_ms=exec_ms,check_ms=max(0,r["ms"]-elf_ms-exec_ms))
        r["binding"]=suite.bind(r)
    bystep={c["step"]:c.get("ms",0) for c in sub.calls}
    return r,fatal,[sum(t for k,t in bystep.items() if not k.startswith("cook-")),bystep.get("cook-0",0)]


def batch(ctx,data,template,model,phase):
    global _context
    _context=(ctx,data,template,model)
    base,extra=plan(ctx.lock)
    rows=ctx.record["rv32i"]=[]
    ctx.step="i-check"
    with multiprocessing.get_context("fork").Pool(WORKERS) as pool:
        for i,(r,fatal,times) in enumerate(pool.imap(single,base[1:]+extra,chunksize=1)):
            (rows if i<38 else phase["extra"]).append(r)
            phase["cpu_wall_ms"].append(times)
            check(not fatal,"an-abort")
    _context=None


def reconcile(ctx,phase,model):
    rows=ctx.record["cases"]+ctx.record["rv32i"]+phase["extra"]
    check(len(rows)==321 and len({r["key"] for r in rows})==321,"an-inventory")
    root=ctx.repo/"build"/TARGET
    expected={r["key"] for r in rows}
    dirs=(root/"compile",root/"simulation"/MODE)
    for folder in dirs:
        names={p.name for p in folder.iterdir()}
        check(names<=expected and all(r["key"] in names for r in rows if r.get("run_manifest")),"an-inventory")
    for r in rows:
        if r.get("imported"):
            copy_path=dirs[0]/r["key"]/(r["key"]+".elf")
            check(digest(read(copy_path))==r["elf"]==r["imported"],"i-drift")
    check(digest(read(model,768<<20))==ctx.record["model"]["sha256"],"i-drift")
    if all(r.get("state")=="VERIFIED" for r in rows[2:]):
        check(len({r["elf"] for r in rows})==321 and
              all({p.name for p in folder.iterdir()}==expected for folder in dirs),"an-inventory")
    if phase["kind"]=="cold":
        save=ctx.temp/"sealed-cold"
        save.mkdir()
        for i,folder in enumerate(dirs):
            folder.rename(save/str(i))


def verify_cache(job,data,model):
    from publish import fingerprint
    pins=job.lock
    incoming=job.temp/"incoming"
    deps={}
    for k in ("wheels","assets","packages"):
        for name,pin in pins[k].items():
            deps[name]=pin["sha256"]
    deps.update({k:v["sha256"] for k,v in pins["cmake"]["packages"].items()})
    for name,want in deps.items():
        check(digest(read(incoming/name,560000000))==job.inputs[name]==want,"an-cache")
    for k,(p,original) in job.actual.items():
        check(p.resolve(strict=True)==original,"an-cache")
        with original.open("rb") as f:
            check(hashlib.file_digest(f,"sha256").hexdigest()==job.tools[k]["file"],"an-cache")
    check(set(job.tools)==set(job.actual) and {k:digest(v) for k,v in data.items()}==pins["members"],"an-cache")
    check(digest(read(model,768<<20))==job.record["model"]["sha256"],"an-cache")
    return fingerprint(dict(sha=job.sha,tree=job.tree,lock=job.record["lock"],site=job.record["runner_image"],
               tools=job.tools,inputs=job.inputs,plan=pins["an_plan"],modules=job.record["git_tree"],
               model=job.record["model"]["sha256"],workers=WORKERS))


def run(job,data,template):
    from publish import project
    job.stage="dut"
    began=now()
    model=simulate.native_model(job)
    job.pre["build_model"]=now()-began
    initial=None
    ok=True
    for kind in PHASES:
        started=job.boot if kind=="cold" else now()
        times=dict.fromkeys(TIMES,0)
        if kind=="cold":
            times.update(job.pre)
        phase=dict(kind=kind,cache=None,hit=False,observed={},generated=0,generator_rc=None,generator_log=None,
                   times=times,extra=[],cpu_wall_ms=[],base=None)
        job.samples.append(phase)
        before=now()
        job.step="i-check"
        phase["cache"]=verify_cache(job,data,model)
        if kind=="warm":
            check(initial==phase["cache"],"an-cache-hit")
            phase["hit"]=True
        else:
            initial=phase["cache"]
        times["cache_validation"]=now()-before
        ctx=copy.copy(job)
        ctx.temp=job.temp/("phase-"+kind)
        ctx.temp.mkdir()
        ctx.env=dict(job.env,TMPDIR=str(ctx.temp))
        ctx.calls=[]
        ctx.record=dict(job.record,commands=ctx.calls)
        source=dict(data)
        before=now()
        generate(ctx,source,plan(job.lock)[1],phase)
        ctx.generated_ids=frozenset(phase["observed"])
        times["generate"]=now()-before
        before=now()
        pair,info,pcs,word=build_add.build(ctx,source,template)
        times["add_elf"]=now()-before
        before=now()
        simulate.simulate(ctx,pair,info,pcs,word,model)
        times["add_dut"]=now()-before
        before=now()
        try:
            batch(ctx,source,template,model,phase)
        finally:
            times["batch"]=now()-before
            if len(ctx.record.get("rv32i",[]))==38:
                ctx.failure_code="an-partial"
                partial=project(ctx,"INCOMPLETE","rejected")
                partial["rv32i"]=ctx.record["rv32i"]
                phase["base"]=partial
                del ctx.failure_code
        before=now()
        reconcile(ctx,phase,model)
        job.verify(final=True)
        ctx.calls.append(job.calls[-1])
        ctx.step=job.step
        good=all(r["state"]=="VERIFIED" for r in ctx.record["rv32i"])
        if good:
            ctx.stage="complete"
        else:
            ctx.failure_code="i-failed"
        report=project(ctx,"MATCH" if good else "INCOMPLETE","none" if good else "rejected")
        report["rv32i"]=ctx.record["rv32i"]
        phase["base"]=report
        ok=ok and good and phase["generated"]==39 and phase["generator_rc"]==0 and all(
             r["state"]=="VERIFIED" for r in phase["extra"])
        times["reconcile"]=now()-before
        times["wall"]=now()-started
    job.step="i-check"
    check(ok,"an-partial")


def validate(d,lock,sha,tree,run,ok):
    from publish import REASONS as allowed, validate_all, fingerprint, number
    check(type(d) is dict and "samples" in d and "plan" in d and "workers" in d and
          d["plan"]==lock["an_plan"] and type(d["workers"]) is int and d["workers"]==WORKERS,"an-binding")
    top={k:v for k,v in d.items() if k not in ("samples","plan","workers")}
    validate_all(top,lock,sha,tree,run,ok)
    samples=d["samples"]
    check(type(samples) is list and len(samples)<=2 and (not ok or len(samples)==2),"an-inventory")
    base,extra=plan(lock)
    previous=None
    for pos,s in enumerate(samples):
        check(type(s) is dict and set(s)=={"kind","cache","hit","generated","generator_rc","generator_log",
              "observed","times","extra","cpu_wall_ms","base"} and s["kind"]==PHASES[pos] and
              type(s["hit"]) is bool and number(s["generated"],0,39),"an-binding")
        check((s["cache"] is None and not ok or suite.fp(s["cache"])) and
              (s["generator_rc"] is None and not ok or number(s["generator_rc"],-127,255)) and
              (s["generator_log"] is None and not ok or suite.fp(s["generator_log"])),"an-binding")
        check(type(s["times"]) is dict and set(s["times"])==set(TIMES) and
              all(number(ms,0,18000000) for ms in s["times"].values()),"an-budget")
        check(type(s["cpu_wall_ms"]) is list and len(s["cpu_wall_ms"])<=319 and all(
              type(v) is list and len(v)==2 and all(number(t,0,18000000) for t in v) for v in s["cpu_wall_ms"]),"an-budget")
        observed=s["observed"]
        wanted={p["id"]:p["source"] for p in extra if p["generated"]}
        check(type(observed) is dict and set(observed)<=set(wanted) and
              all(suite.fp(v) for v in observed.values()) and
              sum(v==wanted[k] for k,v in observed.items())==s["generated"]
              and (not ok or observed==wanted),"an-source")
        x=s["extra"]
        check(type(x) is list and len(x)<=len(extra),"an-inventory")
        inner=s["base"]
        if inner is None:
            check(not ok and pos+1==len(samples),"an-inventory")
            model=d["hashes"]["model"]
            elfs=set()
        else:
            good=inner["status"]=="MATCH"
            validate_all(inner,lock,sha,tree,run,good)
            model=inner["hashes"]["model"]
            check(suite.fp(model) and model==d["hashes"]["model"] and inner["bound"]==d["bound"]
                  and inner["native"]==d["native"] and inner["host_checks"]==d["host_checks"]
                  and inner["tools"]==d["tools"] and all(inner["hashes"][k]==d["hashes"][k] for k in
                  ("lock","workflow","git_trees","licenses","site","environment","supply","build_report","build_cmd"))
                  and len(inner["cases"])==2 and len(inner["rv32i"])==38
                  and len(s["cpu_wall_ms"])==38+len(x) and (len(x)==281 or not ok and not good)
                  and (not ok or good),"an-inventory")
            elfs={r["elf"] for r in inner["cases"]+inner["rv32i"] if r.get("elf")}
            check(s["hit"] is bool(pos) and suite.fp(s["cache"]) and (not pos or s["cache"]==previous),"an-cache-hit")
            check((s["times"]["wall"]>0 or not ok and not good) and s["times"]["batch"]>0 and
                  (not pos or not any(s["times"][k] for k in TIMES[:4])),"an-budget")
            previous=s["cache"]
        for p,r in zip(extra,x):
            passed=validate_extra(r,p,sha,tree,int(run),model,fingerprint(lock["profile"]),allowed[1:])
            if p["generated"] and observed.get(p["id"])!=p["source"]:
                check(not passed and not ok and r["cause"]==("an-source" if p["id"] in observed else "an-missing")
                      and r["phase"]=="start" and all(r[k] is None for k in suite.DIGESTS+suite.CODES),"an-source")
            if passed:
                check(r["elf"] not in elfs,"an-collision")
                elfs.add(r["elf"])
            else:
                check(not ok,"an-partial")
        if ok:
            check(s["generator_rc"]==0 and s["generated"]==39 and len(elfs)==321 and
                  (pos or inner==top),"an-inventory")

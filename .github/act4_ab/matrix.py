# SPDX-License-Identifier: Apache-2.0
"""One pinned B0 profile. AP fresh guest and first execution only."""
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
PHASES=("cold",)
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
    csr=spec["id"].startswith("rv32i/Zicsr/")
    if csr:
        ctx.obs["csr_blocks"]=[start,end,0,0,0,0]
    for m in re.finditer(r"^\s*([0-9a-f]+):\s+([0-9a-f]{4}(?:[0-9a-f]{4})?)\s+([.\w]+)",dis,re.M):
        pc=int(m[1],16)
        word=int(m[2],16)
        if not start<=pc<end or m[3].startswith("."):
            continue
        if csr and len(m[2])==8:
            stats=ctx.obs["csr_blocks"]
            stats[2]+=1
            if word&127==0x73 and (word>>12)&7 in (1,5):
                stats[3 if (word>>12)&7==1 else 4]+=1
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
    if csr:
        ctx.obs["csr_blocks"][5]=len(words)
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
    sub.obs={}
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
    if extended and r["cause"]!="none" and r["stdout"]:
        sub.obs["aq"]=audit_one(sub,r)
    bystep={c["step"]:c.get("ms",0) for c in sub.calls}
    return r,fatal,sub.obs,[sum(t for k,t in bystep.items() if not k.startswith("cook-")),bystep.get("cook-0",0)]


def batch(ctx,data,template,model,phase):
    global _context
    _context=(ctx,data,template,model)
    base,extra=plan(ctx.lock)
    rows=ctx.record["rv32i"]=[]
    ctx.step="i-check"
    with multiprocessing.get_context("fork").Pool(WORKERS) as pool:
        for i,(r,fatal,obs,times) in enumerate(pool.imap(single,base[1:]+subset(ctx.lock,extra),chunksize=1)):
            if i<38:
                rows.append(r)
            else:
                phase["extra"].append(r)
                phase["observations"].append(obs)
            phase["cpu_wall_ms"].append(times)
            check(not fatal,"an-abort")
    _context=None


def reconcile(ctx,phase,model):
    rows=ctx.record["cases"]+ctx.record["rv32i"]+phase["extra"]
    check([r["id"] for r in rows]==ctx.lock["aq_ids"] and len({r["key"] for r in rows})==120,"an-inventory")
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
        check(len({r["elf"] for r in rows})==120 and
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
               tools=job.tools,inputs=job.inputs,plan=pins["aq_plan"],modules=job.record["git_tree"],
               model=job.record["model"]["sha256"],workers=WORKERS))


def run(job,data,template):
    from publish import project
    job.stage="dut"
    began=now()
    model=simulate.native_model(job)
    job.pre["build_model"]=now()-began
    check(not job.samples and job.fresh,"prior-model")
    ok=True
    for kind in PHASES:
        started=job.boot if kind=="cold" else now()
        times=dict.fromkeys(TIMES,0)
        if kind=="cold":
            times.update(job.pre)
        phase=dict(kind=kind,fresh=job.fresh,shadow=[],ar=None,tap=None,caps=None,cache=None,hit=False,observed={},generated=0,generator_rc=None,generator_log=None,
                   times=times,observations=[],extra=[],cpu_wall_ms=[],base=None)
        job.samples.append(phase)
        before=now()
        job.step="i-check"
        phase["cache"]=verify_cache(job,data,model)
        check(kind=="cold" and len(job.samples)==1,"an-cache")
        times["cache_validation"]=now()-before
        ctx=copy.copy(job)
        ctx.temp=job.temp/("phase-"+kind)
        ctx.temp.mkdir()
        ctx.env=dict(job.env,TMPDIR=str(ctx.temp))
        ctx.calls=[]
        ctx.record=dict(job.record,commands=ctx.calls)
        source=dict(data)
        before=now()
        generate(ctx,source,subset(job.lock,plan(job.lock)[1]),phase)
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
        phase["caps"]=sail_caps(job)
        help_record=job.calls[-1]
        job.verify(final=True)
        ctx.calls.append(job.calls[-1])
        ctx.step=job.step
        good=len(ctx.record["rv32i"])==38 and all(r["state"]=="VERIFIED" for r in ctx.record["rv32i"]) and len(ctx.record["cases"])==2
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
        # A separate Sail observation on the same input cannot change any primary row.
        ap_watch(ctx,phase,help_record)
        ar_tap(ctx,phase,model)
        job.verify(final=True)
        times["wall"]=now()-started
    job.step="i-check"
    check(ok,"an-partial")


def validate(d,lock,sha,tree,run,ok):
    from publish import REASONS as allowed, validate_all, fingerprint, number
    check(type(d) is dict and "samples" in d and "plan" in d and "workers" in d and
          d["plan"]==lock["aq_plan"] and type(d["workers"]) is int and d["workers"]==WORKERS,"an-binding")
    top={k:v for k,v in d.items() if k not in ("samples","plan","workers")}
    validate_all(top,lock,sha,tree,run,ok)
    samples=d["samples"]
    check(type(samples) is list and len(samples)<=1 and (not ok or len(samples)==1),"an-inventory")
    base,extra=plan(lock)
    previous=None
    for pos,s in enumerate(samples):
        check(type(s) is dict and set(s)=={"kind","fresh","shadow","ar","tap","caps","cache","hit","generated","generator_rc","generator_log",
              "observed","times","observations","extra","cpu_wall_ms","base"} and s["kind"]==PHASES[pos] and
              s["hit"] is False and s["fresh"] is True and number(s["generated"],0,39),"an-binding")
        check((s["cache"] is None and not ok or suite.fp(s["cache"])) and
              (s["generator_rc"] is None and not ok or number(s["generator_rc"],-127,255)) and
              (s["generator_log"] is None and not ok or suite.fp(s["generator_log"])),"an-binding")
        check(type(s["times"]) is dict and set(s["times"])==set(TIMES) and
              all(number(ms,0,18000000) for ms in s["times"].values()),"an-budget")
        check(type(s["cpu_wall_ms"]) is list and len(s["cpu_wall_ms"])<=319 and all(
              type(v) is list and len(v)==2 and all(number(t,0,18000000) for t in v) for v in s["cpu_wall_ms"]),"an-budget")
        if s["caps"] is not None:
            validate_caps(s["caps"])
        else:
            check(not ok,"an-binding")
        check_shadow(s,lock)
        ar_check(s,lock)
        ar_validate(s,lock)
        observed=s["observed"]
        wanted={p["id"]:p["source"] for p in subset(lock,plan(lock)[1]) if p["generated"]}
        check(type(observed) is dict and set(observed)<=set(wanted) and
              all(suite.fp(v) for v in observed.values()) and
              sum(v==wanted[k] for k,v in observed.items())==s["generated"]
              and (not ok or observed==wanted),"an-source")
        extra=subset(lock,plan(lock)[1])
        x=s["extra"]
        obs=s["observations"]
        check(type(obs) is list and len(obs)==len(x),"an-inventory")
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
                  and len(s["cpu_wall_ms"])==38+len(x) and (len(x)==80 or not ok and not good)
                  and (not ok or good),"an-inventory")
            elfs={r["elf"] for r in inner["cases"]+inner["rv32i"] if r.get("elf")}
            check(s["hit"] is bool(pos) and suite.fp(s["cache"]) and (not pos or s["cache"]==previous),"an-cache-hit")
            check((s["times"]["wall"]>0 or not ok and not good) and s["times"]["batch"]>0 and
                  (not pos or not any(s["times"][k] for k in TIMES[:4])),"an-budget")
            previous=s["cache"]
        for p,r,context in zip(extra,x,obs):
            check(type(context) is dict,"an-binding")
            if "aq" in context:
                v=context["aq"]
                check(type(v) is list and len(v)==17 and all(i is None or number(i,0,2**32-1) for i in v),"an-binding")
            validate_meta(context,r,p["id"] not in lock["ap_boundary"])
            validate_obs({k:v for k,v in context.items() if k not in ("aq","pidset","csr_blocks","long_bytes")},r)
            if "post" in context:
                z=context["post"]
                alias=decode_option(lock,p["id"],p["source"],p["march"],"ilp32",TARGET,MODE,z["binary"])
                check(z["renamed"] is (alias is not None),"an-binding")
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
            check(s["generator_rc"]==0 and s["generated"]==39 and len(elfs)==120 and
                  (pos or inner==top),"an-inventory")


# AO: bounded context only. No observation below can override AN's verdict.
def subset(lock,extra):
    ids=lock["aq_ids"]
    base=suite.check_plan(lock)
    extra=[p for p in extra if p["slot"] in (0, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 100, 102, 103, 125, 126, 127, 128, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 141, 142, 143, 144, 145, 146, 147, 148, 149, 150, 151, 152, 153, 154, 155, 156, 157, 158, 159, 160, 161, 162, 163, 184, 189, 209, 210, 211, 212, 213, 214, 215, 216, 217, 218, 223, 227, 228, 232, 233, 249, 256, 257, 258, 259, 266, 267, 270, 271, 277, 278)]
    check(len(ids)==len(set(ids))==120 and ids==[ID,NEG]+[p["id"] for p in base[1:]+extra]
          and sum(p["generated"] for p in extra)==39 and suite.fp(lock["aq_plan"]),"an-inventory")
    return extra


def image(raw,meta):
    from publish import fingerprint
    # Canonical initialized image: loaded bytes followed by a zero-run.
    # No materialization of sparse virtual memory and no section-name assumptions.
    layout=[]
    written=[]
    for a,b,n,off,flags in sorted(meta["loads"]):
        check(0<=a<=a+n<=b<=2**32 and 0<=off<=off+n<=len(raw),"an-elf")
        layout.append([a,b,n,flags])
        written.append([a,digest(raw[off:off+n]),b-a-n])
    return dict(elf=digest(raw),layout=fingerprint(layout),initial=fingerprint(written),
                segments=len(layout),entry=meta["entry"])


def sail_observe(log,rc,sig):
    low=log.lower()
    tokens=("rvcp-summary","sigrun","fail","error","fatal","pmp","trap","exception","timeout",
            "illegal","limit","unsupported","signature","permission","misalign","memory","abort",
            "assert","exit","htif","tohost","unmapped","access fault","load fault","store fault",
            "not implemented","invalid","mismatch","out of","cycle","warning")
    # Keep a closed bitset and a digest; never include host strings.
    key=next((x for x in low.splitlines() if any(t in x for t in tokens[2:])),None)
    return dict(rc=rc,bytes=len(log.encode()),flags=sum(1<<j for j,t in enumerate(tokens) if t in low),
                first=digest(key.encode()) if key is not None else None,created=sig.exists())


def proc_observe(log,m,output,cooklog,stack):
    lines=log.splitlines()
    pid=m[1]
    direct=[s for s in lines if s.split()[:1]==[pid]]
    text='\n'.join(direct)
    abort='SIGABRT'
    matches=lambda pat:len(re.findall(pat,text,re.M))
    group=re.findall(r"exit_group\((\d+)\)",text)
    codes=re.findall(r"\+\+\+ exited with (\d+) \+\+\+",text)
    names=("abort","raise","assert_fail","vl_fatal","vl_stop","vl_finish","verilated",
           "Variane_testharness","htif","fesvr","libc.so","pthread_kill","std::terminate",
           "axi_riscv_atomics","ariane_testharness","rvfi","_eval","dpi","_unwind","cxa_throw")
    back=[]
    for j,s in enumerate(lines):
        if "tgkill(" in s and abort in s:
            for t in lines[j+1:j+80]:
                if not t.lstrip().startswith(">"):
                    break
                back.append(t.lower())
            break
    tokens=(b"assert",b"fatal",b"%error",b"aborting",b"abort",b"sigabrt",b"terminate",b"dpi",
            b"r response errored",b"b response errored",b"atomic",b"exception",b"timeout",b"failed",
            b"rvcp-summary",b"tohost",b"core dumped",b"error",b"warning",b"initializ",b"starting execution")
    def flags(b):
        b=b.lower()
        return sum(1<<i for i,t in enumerate(tokens) if t in b)
    return dict(stack=stack,driver_abort=abort in text,driver_killed="+++ killed by SIGABRT" in text,
                other_abort=any(abort in s and s.split()[:1]!=[pid] for s in lines),
                self_tgkill=bool(re.search(r"tgkill\("+pid+r", \d+, SIGABRT\)\s+= 0",log)),
                issued=matches(r"--- SIGABRT "),ended=len(codes),groups=len(group),
                exit_rc=int(codes[0]) if len(codes)==1 else None,
                group_rc=int(group[0]) if len(group)==1 else None,partial=matches(r"exit_group\(.*<unfinished"),
                resumed=matches(r"<\.\.\. exit_group resumed>"),depth=len(back),
                frames=sum(1<<i for i,n in enumerate(names) if any(n.lower() in f for f in back)),
                stdout_flags=flags(output),cook_flags=flags(cooklog.encode()),stdout_bytes=len(output))


def trace_observe(trace,pcs):
    # A buffered prefix is not proof of the faulting operation. Record only complete pairs.
    rows=trace.splitlines()
    out=dict(complete=trace.endswith(b"\n"),pairs=0,atoms=0,traps=0,first=None,last=None,
             last_memory=None,first_atom=None,last_atom=None,first_trap=None,last_trap=None)
    tag=re.compile(rb"\s*(\d+) \| core\s+0: 0x([0-9a-f]{1,16}) \(0x([0-9a-f]{1,8})\) DASM\(([0-9a-f]+)\)")
    event=re.compile(rb"([A-Z_]+) exception @ 0x([0-9a-f]{1,16}) \(0x([0-9a-f]{1,8})\)")
    pair=re.compile(rb"([013]) 0x([a-f0-9]+) \(0x([a-f0-9]+)\)(.*)")
    for i,line in enumerate(rows):
        trap=event.fullmatch(line)
        if trap and trap[1].decode() in TRAPS:
            v=[TRAPS.index(trap[1].decode()),int(trap[2],16),int(trap[3],16)]
            out["traps"]+=1
            out["last_trap"]=v
            if out["first_trap"] is None:
                out["first_trap"]=v
        h=tag.fullmatch(line)
        if not h or h[3]!=h[4] or i+1==len(rows):
            continue
        p=pair.fullmatch(rows[i+1])
        pc,word=int(h[2],16),int(h[3],16)
        if not p or pc!=int(p[2],16) or word!=int(p[3],16):
            continue
        addr=re.search(rb" mem 0x([0-9a-f]{1,16})(?: |$)",p[4])
        value=int(addr[1],16) if addr else None
        op=word&127
        width=1<<((word>>12)&3) if op in (3,35,47) and word&3==3 else None
        v=[int(h[1]),pc,word,int(p[1]),int(pcs.get(pc)==word),value,width,
           value%width if value is not None and width else None]
        out["pairs"]+=1
        if not out["first"]:
            out["first"]=v
        out["last"]=v
        if addr:
            out["last_memory"]=v
        if op==47:
            out["atoms"]+=1
            if not out["first_atom"]:
                out["first_atom"]=v
            out["last_atom"]=v
    return out


def validate_obs(ob,r):
    from publish import number
    check(type(ob) is dict and set(ob)<={"intermediate","selfcheck","sail","proc","trace","post",
              "terminal","sail_detail","fragments","exec_shape"},"an-binding")
    for field,length in (("fragments",6),("exec_shape",6)):
        if field in ob:
            vals=ob[field]
            check(type(vals) is list and len(vals)==length and all(number(v,0,65535) for v in vals),"an-binding")
    check_extra_obs(ob,r)
    for mode,key in (("intermediate","intermediate"),("selfcheck","elf")):
        if mode not in ob:
            check(not r.get(key),"an-elf")
            continue
        x=ob[mode]
        check(type(x) is dict and set(x)=={"elf","layout","initial","segments","entry"} and
              all(suite.fp(x[k]) for k in ("elf","layout","initial")) and number(x["segments"],1,65535)
              and x["entry"]==0x80000000 and (not r.get(key) or r[key]==x["elf"]),"an-elf")
    if "sail" in ob:
        x=ob["sail"]
        check(type(x) is dict and set(x)=={"rc","bytes","flags","first","created"}
              and number(x["rc"],-127,255) and x["rc"]==r["sail_rc"] and type(x["created"]) is bool
              and number(x["bytes"],0,128<<20) and number(x["flags"],0,2**31-1)
              and (x["first"] is None or suite.fp(x["first"])),"an-binding")
    if "proc" in ob:
        x=ob["proc"]
        bits={"stack","driver_abort","driver_killed","other_abort","self_tgkill"}
        counts={"issued","ended","groups","partial","resumed","depth","frames","stdout_flags","cook_flags","stdout_bytes"}
        exits={"exit_rc","group_rc"}
        check(type(x) is dict and set(x)==bits|counts|exits and all(type(x[k]) is bool for k in bits)
              and all(number(x[k],0,16<<20) for k in counts)
              and all(x[k] is None or number(x[k],0,255) for k in exits),"an-binding")
        if r["state"]=="VERIFIED":
            check(x["ended"]==x["groups"]==1 and x["exit_rc"]==x["group_rc"]==0
                  and not any(x[k] for k in bits-{"stack"}),"an-binding")
    if "trace" in ob:
        x=ob["trace"]
        fields={"first","last","last_memory","first_atom","last_atom"}
        traps={"first_trap","last_trap"}
        counts={"pairs","atoms","traps"}
        check(type(x) is dict and set(x)==fields|traps|counts|{"complete"} and type(x["complete"]) is bool
              and all(number(x[k],0,64<<20) for k in counts),"an-binding")
        for k in fields|traps:
            v=x[k]
            if v is not None:
                bounds=[len(TRAPS)-1,2**64-1,2**32-1] if k in traps else [
                    2**64-1,2**64-1,2**32-1,3,1,2**64-1,8,7]
                check(type(v) is list and len(v)==len(bounds) and all(
                    (i>=5 and a is None) or number(a,0,bounds[i]) for i,a in enumerate(v)),"an-binding")
    if r["state"]=="VERIFIED":
        check(len(ob)==10 and ob["fragments"][:2]==ob["fragments"][2:4] and not ob["fragments"][5] and ob["trace"]["complete"] and ob["trace"]["pairs"]>0,"an-binding")



# AP: exact cold allowlist. No previous outcome participates in admission.
DECODER="rv32ia_zicsr_zifencei"
BINARY="1bc25ca9ac481db0178bbec2e8009f93528acbb6592b6303fbec94c5e73b097d"
MAPPING_HASH="524556303e3256cc115a57ef8ec453354b2274e3369e5483e9da6d386d66289c"


def decode_option(lock,case,src,march,abi,target,mode,binary):
    from publish import fingerprint
    rules=lock["ap_mapping"]
    check(target==TARGET==lock["target"]=="fpga_linux_cv32a6" and mode==MODE
          and mode=="sim_rtl_verilator_testharness" and abi=="ilp32"
          and len(rules)==13 and fingerprint(rules)==MAPPING_HASH
          and binary==BINARY and case in lock["aq_ids"],"exec-identity")
    if case not in {p["id"] for p in rules}:
        return None
    check(march in ("rv32i_zicsr_zifencei_zaamo","rv32i_zicsr_zifencei_zalrsc")
          and dict(id=case,source=src,march=march,decoder=DECODER,abi=abi,
                   target=target,mode="AXI non-tandem",binary=binary) in rules,"exec-identity")
    return DECODER


HELP_FLAGS=("trace","trace-all","trace-reg","trace-regs","trace-memory","trace-mem","trace-exceptions",
            "trace-exception","trace-registers","trace-instr","trace-instructions","trace-instruction",
            "trace-log","trace-file","trace-format","trace-sail","trace-to","trace-branch","trace-branches",
            "trace-reads","trace-writes","trace-pc","trace-priv","trace-sim","trace-rvfi","trace-exec",
            "trace-log-file","trace-config","verbose","log","log-commits","log-file","print-config",
            "trace-disasm","trace-events","trace-writes-only","trace-enable","trace-output","trace-csr",
            "trace-csrs","trace-arch","trace-platform","trace-start","trace-end","trace-loads","trace-stores",
            "trace-register-writes","trace-memory-writes","trace-mem-writes","trace-reg-writes","trace-without-disassembly",
            "trace-retire","trace-basic","trace-full","trace-htif","trace-info","trace-cache","trace-fetch",
            "trace-isa","trace-level","trace-log-level","trace-instrs","trace-sim-instructions","trace-privilege",
            "trace-step","trace-elf","trace-cycle","trace-cycles","trace-dasm","trace-traps","trace-interrupts",
            "trace-instruction-execution","trace-reg-write","trace-memory-write","trace-commit","trace-commits",
            "trace-start-pc","trace-stop-pc","trace-to-file","trace-execution","trace-gpr","trace-state")


def sail_caps(job):
    rc,log=job.call("sail",[job.sail,"--help"],15,cwd=job.temp,expected=None)
    words=("instruction","write","memory","register","exception","trap","log","file","stdout",
           "stderr","enable","disable","load","store","trace","all","verbose","commit","level")
    out=[]
    for line in log.splitlines():
        m=re.search(r"--([a-z][a-z0-9-]*)(.*)",line)
        if not m or not re.search("trace|verbose|log|debug",line,re.I):
            continue
        key=m[1]
        entry=[HELP_FLAGS.index(key) if key in HELP_FLAGS else -1,
               sum(1<<j for j,t in enumerate(words) if t in line.lower()),
               int(bool(re.match(r"^(?:=|\s+[\[<])",m[2]))),digest(key.encode())]
        if len(out)<64:
            out.append(entry)
    return dict(rc=rc,help_hash=digest(log.encode()),flags=out)


def validate_caps(caps):
    from publish import number
    check(type(caps) is dict and set(caps)=={"rc","help_hash","flags"} and suite.fp(caps["help_hash"])
          and number(caps["rc"],-127,255) and type(caps["flags"]) is list and len(caps["flags"])<=64,
          "an-binding")
    for line in caps["flags"]:
        check(type(line) is list and len(line)==4 and number(line[0],-1,len(HELP_FLAGS)-1)
              and number(line[1],0,2**19-1) and number(line[2],0,1) and suite.fp(line[3]),"an-binding")


def post_tokens(data):
    terms=("unsupported","unknown","invalid","bad --isa","extension","zaamo","zalrsc","zabha","zacas",
           "isa","option","assertion","failed","abort","unrecognized","not supported","requires",
           "conflict","illegal","exception","terminate","error","disasm","spike","dasm","unimplemented")
    low=data.lower()
    return sum(1<<j for j,t in enumerate(terms) if t in low)


def post_observe(log,exe,march,actual,driver,raw,stamp,obs=None):
    # The signal must be attributable to this exact child after the driver exited.
    lines=log.splitlines()
    starts=[(idx,line) for idx,line in enumerate(lines) if "execve(" in line and "spike-dasm" in line]
    d=dict(binary=stamp,renamed=actual!=march,count=len(starts),exact=False,after_driver=False,
           abort=False,killed=False,clean=False,exit_code=None,log=digest(raw),size=len(raw),
           flags=post_tokens(raw.decode("utf8","replace")),isa_rejected=False)
    if obs is not None:
        obs["exec_shape"]=[len(starts),0,0,0,0,0]
    if len(starts)!=1:
        return d
    idx,line=starts[0]
    v=re.fullmatch(r'(\d+)\s+execve\("([^"]+)", (\[.*\]), .*\)\s+= 0',line)
    if obs is not None:
        obs["exec_shape"]=[1,int(v is not None),int(bool(v and v[2]==str(exe))),
                           int(bool(v and v[1]!=driver)),int("<unfinished" in line),int(line.endswith("= 0"))]
    check(v is not None and v[2]==str(exe) and v[1]!=driver and json.loads(v[3])==[str(exe),"--isa="+actual],
          "exec-identity")
    d["exact"]=True
    d["after_driver"]=any(re.fullmatch(driver+r"\s+\+\+\+ exited with 0 \+\+\+",s) for s in lines[:idx])
    proc="\n".join(s for s in lines[idx+1:] if s.split()[:1]==[v[1]])
    d["abort"]=bool(re.search(r"--- SIGABRT ",proc))
    d["killed"]="+++ killed by SIGABRT" in proc
    codes=re.findall(r"\+\+\+ exited with (\d+) \+\+\+",proc)
    d["exit_code"]=int(codes[0]) if len(codes)==1 else None
    d["clean"]=codes==["0"] and "killed by" not in proc and "SIGABRT" not in proc
    if "_zaamo" in march and actual==march:
        part=march.split("_")[3]
        for s in raw.decode("utf8","replace").lower().splitlines():
            if (part in s and ("unsupported" in s or "unknown" in s or "not supported" in s or
                               "unrecognized" in s or "bad --isa" in s or "invalid extension" in s)
                    and ("extension" in s or "isa" in s)):
                d["isa_rejected"]=True
    return d


def terminal(raw,trace,elf,filename,addr):
    # Raw DUT observations only. Never feed into process(), cook() or the grade.
    from checks import banner
    try:
        ok=banner(raw.decode(),elf,None,0,filename)["uart"]=="PASSED"
    except (Reject,UnicodeError):
        ok=False
    hits=re.findall(rb" mem 0x"+("%08x"%addr).encode()+rb" 0x([0-9a-f]{8})(?:$| )",trace,re.M)
    return dict(banner_ok=ok,writes=len(hits),word=int(hits[0],16) if len(hits)==1 else None)


def check_extra_obs(ob,r):
    from publish import number
    if "post" in ob:
        a=ob["post"]
        flags={"renamed","exact","after_driver","abort","killed","clean","isa_rejected"}
        check(type(a) is dict and set(a)==flags|{"binary","log","size","flags","count","exit_code"} and
              all(type(a[k]) is bool for k in flags) and suite.fp(a["log"]) and suite.fp(a["binary"]) and
              number(a["size"],0,64<<20) and number(a["flags"],0,2**26-1) and number(a["count"],0,32)
              and (a["exit_code"] is None or number(a["exit_code"],0,255)),"an-binding")
        if r["state"]=="VERIFIED":
            check(a["count"]==1 and a["exact"] and a["after_driver"] and a["clean"] and
                  a["exit_code"]==0 and a["log"]==r["dasm"] and not a["abort"] and not a["killed"],
                  "an-binding")
    if "terminal" in ob:
        a=ob["terminal"]
        check(type(a) is dict and set(a)=={"banner_ok","writes","word"} and type(a["banner_ok"]) is bool
              and number(a["writes"],0,64<<20) and (a["word"] is None or number(a["word"])),"an-binding")
        if r["state"]=="VERIFIED":
            check(a["banner_ok"] and a["writes"]==a["word"]==1,"an-binding")
    if "sail_detail" in ob:
        a=ob["sail_detail"]
        check(type(a) is dict and set(a)=={"overflow","summary_fail","sigrun","end","trap_hint","abort","htif"}
              and all(number(n,0,128<<20) for n in a.values()),"an-binding")


def syscalls(raw,obs):
    # strace -f serializes events from multiple PIDs into one stream. Only
    # join paired fragments of the same syscall and PID; no inferred returns.
    # Preserve the raw hash, signal records, other lines and all grade checks.
    lines=raw.splitlines(keepends=True)
    begun={}
    pieces=obs["fragments"]=[0,0,0,0,0,0]
    for i,line in enumerate(lines):
        a=re.fullmatch(r"(\d+)(\s+)(execve|exit_group)\(([^\n]*) <unfinished \.\.\.>\n",line)
        b=re.fullmatch(r"(\d+)\s+<\.\.\. (execve|exit_group) resumed>([^\n]*)\n",line)
        pid=line.split(maxsplit=1)[0] if line.strip() else ""
        if a:
            check(a[1] not in begun,"exec-identity")
            begun[a[1]]=(i,a)
            pieces[int(a[3]=="exit_group")]+=1
        elif b:
            check(b[1] in begun,"exec-identity")
            j,t=begun.pop(b[1])
            check(t[3]==b[2] and i>j,"exec-identity")
            # Only the closing delimiter/return may remain. Arguments must
            # already be present in their entirety in the original event.
            ret=b[3].lstrip()
            valid=r"\)?\s*=\s*0" if t[3]=="execve" else r"\)?\s*=\s*\?"
            check(re.fullmatch(valid,ret) and not (t[4].endswith(")") == ret.startswith(")")),
                  "exec-identity")
            args=t[4].removesuffix(")")
            if t[3]=="exit_group":
                check(re.fullmatch(r"\d+",args),"exec-identity")
            lines[j]=t[1]+t[2]+t[3]+"("+t[4]+(" " if ret.startswith("=") else "")+ret+"\n"
            lines[i]=""
            pieces[2+int(t[3]=="exit_group")]+=1
        elif pid in begun:
            raise Reject("exec-identity")
    check(not begun,"exec-identity")
    cooked="".join(lines)
    pieces[4]=int(cooked!=raw)
    pieces[5]=int("execveat(" in raw)
    return cooked


# AP observation only. Executed after the primary batch. No value flows back to an ELF or a grade.
SYMBOLS=("rvtest_code_begin","rvtest_code_end","begin_signature","trap_sigptr","sig_end_canary",
         "end_signature","trap_sig_overflow","scratch","TEST_FOR_EXECUTION_0","TEST_FOR_EXECUTION","RETURN_INSTRUCTION")
SAIL_EXECUTABLE="b83c230eb252d31648dd805be2fc5e1ab5951c57992d7df30818b0cd8a6c6f05"
LR=0x100424af


def regions(raw):
    from io import BytesIO
    from elftools.elf.elffile import ELFFile
    e=ELFFile(BytesIO(raw))
    sections=[]
    for p in e.iter_segments():
        if p["p_type"]=="PT_LOAD":
            sections.append((p["p_vaddr"],p.data(),bool(p["p_flags"]&1)))
    sym=e.get_section_by_name(".symtab")
    names=[]
    for key in SYMBOLS:
        hits=sym.get_symbol_by_name(key) or []
        names.append(hits[0]["st_value"] if len(hits)==1 else None)
    return names,sections


def op_at(sections,pc,*,include_data=False):
    if pc is not None:
        for start,b,*perm in sections:
            if perm and not perm[0] and not include_data:
                continue
            i=pc-start
            if 0<=i<=len(b)-2:
                return int.from_bytes(b[i:i+(4 if b[i]&3==3 else 2)],"little")
    return None


def lr_dut(log,trace,segments):
    out=[]
    for key in (b"Expected value:",b"Actual value:",b"Current MEPC:"):
        values=re.findall(rb"RVCP: "+key+rb"[ \t]*(?:0x)?([0-9a-fA-F]{1,8})\b",log)
        out.append(int(values[0],16) if len(values)==1 else None)
    out.extend([log.count(b"RVCP: Mismatching field:"),log.count(b"Mismatching field: XCAUSE")])
    v={}
    mode=pc=last=me=None
    n=0
    trap=[None]*9
    for line in trace.splitlines():
        t=re.fullmatch(rb"([A-Z_]+) exception @ 0x([0-9a-f]{1,16}) \(0x([0-9a-f]{1,8})\)",line)
        if t and t[1].decode() in TRAPS and trap[0] is None:
            epc,ins=int(t[2],16),int(t[3],16)
            trap=[TRAPS.index(t[1].decode()),epc,ins,op_at(segments,epc),mode,pc,n,v.get(8),v.get(9)]
        z=re.fullmatch(rb"([013]) 0x([a-f0-9]+) \(0x([a-f0-9]+)\)(.*)",line)
        if z:
            mode,pc,last=int(z[1]),int(z[2],16),int(z[3],16)
            n+=int(last==LR)
            reg=re.search(rb"\bx\s*(\d{1,2})\s+0x([0-9a-f]{1,16})",z[4])
            if reg:
                val=int(reg[2],16)&0xffffffff
                v[int(reg[1])]=val
                if me is None and trap[0] is not None and last&0xfffff07f==0x34202073:
                    me=val
    return out+trap+[me]


def keep(a,x,n=4):
    a.append(x)
    if len(a)>2*n:
        del a[n]


def op_class(w):
    # Only instruction classes, not data bytes from the linked region.
    return (None,0,0x13,1,0x8067,0x8082).index(w) if w in (None,0,0x13,1,0x8067,0x8082) else 6


def project_trace(log,names,segments,observer=None):
    from collections import Counter,deque
    # Match the simulator's architectural records, not disassembler words from diagnostic text.
    instant=re.compile(r"(?i)\b(?:0x)?(?:00000000)?([0-9a-f]{8})\b\s*[: ]?\s*[\[(]?(?:0x)?(?:00000000)?([0-9a-f]{4,8})\b")
    mode=re.compile(r"(?i)(?:[\[(]|\s)([MSU])(?:[\]) :]|$)")
    update=re.compile(r"(?i)\bx\s*\[?\s*(\d{1,2})\]?\s*(?:<-|:=|=|:|write|->|<=|<--|<-)\s*(?:0x)?([0-9a-f]{1,16})\b")
    csrw=re.compile(r"(?i)\b([ms])(cause|tval|epc)\b[^0-9\n]{1,16}0x([a-f0-9]{1,16})")
    region=names[8] if len(names)>8 else None
    if region is None and len(names)>9 and names[9] is not None:
        region=names[9]-16
    transfers=[]
    region_ops=[]
    attempts=[]
    walks=[]
    prefix=[]
    stats=[0]*13
    regs={0:0}
    recent=deque(maxlen=128)
    control=[]
    lr=[]
    status=[]
    fmt=Counter()
    rcs=Counter()
    pos=Counter()
    stores=[]
    ptrs=[]
    sequence=[]
    traps=[]
    sig,end=names[3:5]
    previous=None
    cur=None
    pending=None
    import io
    for line in io.StringIO(log):
        stats[0]+=1
        if len(line)>1024:
            stats[1]+=1
            continue
        low=line.lower()
        m=instant.search(line)
        g=update.search(line)
        j=csrw.search(line)
        if '0x8' in low or 'cause' in low or 'x8' in low:
            code=sum(1<<n for n,t in enumerate(('0x8','(0x','[m]','[s]','[u]','<-','->','write',
                'csr','cause','tval','epc','x8','x[','pc','mem','trap','=','inst',':','0x000000008')) if t in low)
            fmt[code]+=1
        if j:
            stats[2]+=1
            keep(status,[stats[3],3 if j[1].lower()=='m' else 1,('cause','epc','tval').index(j[2].lower()),int(j[3],16)&0xffffffff],9)
        if m:
            pc,w=int(m[1],16),int(m[2],16)
            mx=mode.search(line[:m.start()])
            priv={"M":3,"S":1,"U":0}.get(mx[1].upper()) if mx else None
            if priv is None:
                continue
            if observer is not None:
                observer.ins(pc,w,priv)
            linked=op_at(segments,pc)
            stats[3]+=1
            stats[4]+=int(linked==w)
            stats[5]+=int(priv is not None)
            if previous in (0x30200073,0x10200073):
                stats[6]+=1
                keep(control,[stats[3],previous,pc,priv],5)
                if cur is not None and cur[8] is None:
                    cur[8:10]=[pc,priv]
            if region is not None:
                if w&0x707f==0x67:
                    base=regs.get(w>>15&31)
                    imm=(w>>20)-(4096 if w>>31 else 0)
                    if base is not None and region<=base+imm<region+128:
                        keep(transfers,[stats[3],pc,w,priv,(base+imm)&0xfffffffe,regs.get(1)],16)
                if region<=pc<region+128 and len(region_ops)<32:
                    region_ops.append([stats[3],pc,priv,op_class(w),op_class(op_at(segments,pc,include_data=True)),regs.get(1)])
            previous=w
            recent.append((pc,w,priv,regs.get(8),regs.get(9)))
            if w==LR:
                keep(lr,[stats[3],pc,w,linked,priv,regs.get(8),regs.get(9)])
            if pc==names[6]:
                stats[7]+=1
            pending=None
            if w&0x000ff07f==0x2073:
                csr=w>>20
                rd=w>>7&31
                if csr in (0x342,0x142) and rd==14:
                    cur=[stats[3],pc,priv,None,None,None,None,None,None,None,None,None,None,None,None]
                    traps.append(cur)
                    pending=(rd,3)
                elif cur is not None and csr in (0x341,0x141,0x343,0x143,0x300,0x100) and rd==8:
                    pending=(rd,{0x41:4,0x43:5,0:10}[csr&255])
            if cur is not None and (w&0x1fff07f) in (0x946063,0x947063,0x84e063,0x84f063):
                a,limit=regs.get(9),regs.get(8)
                if limit==end and end is not None:
                    cur[11:14]=[pc,regs.get(6),a]
                    stats[8]+=1
                    keep(ptrs,[stats[3],pc,w,regs.get(6),regs.get(7),limit,a])
            if region is not None and w&127==35 and len(attempts)<32:
                v=regs.get(w>>15&31)
                off=(w>>25<<5)|(w>>7&31)
                if v is not None:
                    v+=off-(4096 if off>=2048 else 0)
                    if region<=v<region+128:
                        attempts.append([stats[3],pc,priv,v,1<<((w>>12)&3),op_class(regs.get(w>>20&31))])
            if w&0x707f==0x2023 and sig is not None and end is not None:
                addr=regs.get(w>>15&31)
                off=(w>>25<<5)|(w>>7&31)
                val=regs.get(w>>20&31)
                if addr is not None:
                    addr=(addr+off-(4096 if off>=2048 else 0))&0xffffffff
                    if sig<=addr<end:
                        stats[9]+=1
                        keep(stores,[stats[3],pc,addr,val],6)
                        pos[addr]+=1
        if g:
            stats[10]+=1
            idx=int(g[1])
            val=int(g[2],16)&0xffffffff
            if 0<idx<32:
                if observer is not None:
                    observer.write(idx,val)
                regs[idx]=val
                if pending and idx==pending[0] and cur is not None:
                    field=pending[1]
                    pending=None
                    if cur[field] is None:
                        cur[field]=val
                        if field==4:
                            prior=next((x for x in reversed(recent) if x[0]==val),None)
                            if prior:
                                cur[6:8]=prior[1:3]
                            cur[14]=op_at(segments,val)
        stats[11]+=int("trap signature overflow" in low)
        stats[12]+=int("x14" in low)
    hist=Counter()
    last=None
    pcs=set()
    mode_changes=Counter()
    position=0
    progress=0
    for t in traps:
        if t[11] is not None:
            position+=1
            if len(prefix)<32:
                prefix.append([position,t[0],t[2],t[3],t[4],t[5],t[7],t[8],t[9]])
            hist[t[3],t[7],t[9]]+=1
            pcs.add(t[4])
            progress+=int(t[12]==sig+16*(position-1) and t[13]==sig+16*position)
            if t[3]==2 and t[6]==0 and t[4] is not None:
                if last is None or t[4]!=last[4]+2 or last[8]!=t[4] or t[7]!=last[9]:
                    walks.append([position,position,t[4],t[4],t[7],0])
                walks[-1][1]=position
                walks[-1][3]=t[4]
                walks[-1][5]+=int(t[8]==t[4]+2 and t[9]==t[7])
                last=t
            else:
                last=None
            keep(sequence,t,5)
            rcs[tuple(t[3:8]+t[8:10])]+=1
    for t in traps:
        mode_changes[t[2],t[9],t[11] is not None]+=1
    return dict(count=stats,lr=lr,csr=status,returns=control,bounds=ptrs,sw=stores,
                prefix=prefix,transfers=transfers,region_ops=region_ops,attempts=attempts,
                walk_count=[len(walks),len(pcs),progress,len(hist),len(mode_changes)],
                walks=walks[:8],hist=[[*k,v] for k,v in hist.most_common(24)],
                switches=[[a,b,int(c),n] for (a,b,c),n in mode_changes.most_common(16)],
                addresses=[len(pos),min(pos,default=None),max(pos,default=None)],
                traps=[len(traps),sum(rcs.values()),len(rcs)],edge=sequence,
                hot=[[*k,v] for k,v in rcs.most_common(5)],shape=[[a,b] for a,b in fmt.most_common(16)])

OBS_ARGS=["--trace-instr","--trace-gpr","--trace-csr","--trace-exception","--trace-mem"]
FLAG_HASH="9871bb1dafce8713b4ea84a86750213af84adc83abfc4a27b6fafbd524868648"
SAIL_VERSION="82526503d51e2bc1964b180753ad02a7465227ae94c41752649d369faa203eab"


def compatible(caps):
    return caps["rc"]==0 and digest(json.dumps(caps["flags"],separators=(",",":")).encode())==FLAG_HASH


def observed_run(ctx,key):
    check(re.fullmatch(r"an04-139-[a-f0-9]{12}",key) and key.endswith(ctx.sha[:12]),"an-binding")
    return ctx.temp/"sealed-cold"/"1"/key


def ap_watch(ctx,phase,raw_help):
    # Independent shadow, not a second primary attempt; no DUT, no build, no replacement.
    from checks import signature
    if not (compatible(phase["caps"]) and raw_help["step"]=="sail" and raw_help["rc"]==0
            and raw_help["log"]==phase["caps"]["help_hash"]
            and ctx.tools["sail"]==dict(file=SAIL_EXECUTABLE,version=SAIL_VERSION)):
        return
    cases={p["id"]:p for p in plan(ctx.lock)[1]}
    for r in phase["extra"]:
        k=r["id"]
        if (k not in ctx.lock["aq_observe"] or r["sail_rc"]!=0 or not r["signature"]
                or not r["elf"] or not r["rvfi"] or not r["stdout"]):
            continue
        p=cases[k]
        m=p["slot"]
        primary=ctx.temp/("x%03d"%m)
        name=Path(k).stem
        mid=primary/"act"/(name+".sig.elf")
        profile=primary/"profile"/"sail.json"
        original=primary/"act"/(name+".sig")
        sub=copy.copy(ctx)
        sub.temp=ctx.temp/("shadow-%03d"%m)
        sub.temp.mkdir()
        sub.calls=[]
        sub.env=dict(ctx.env,TMPDIR=str(sub.temp))
        new=sub.temp/(name+".sig")
        def invariant():
            check(digest(read(mid))==r["intermediate"] and digest(read(profile))==ctx.lock["profile"]["sail.json"]
                  and ctx.sail.resolve(strict=True)==ctx.actual["sail"][1] and
                  digest(read(ctx.actual["sail"][1],512<<20))==SAIL_EXECUTABLE and
                  (digest(read(original)) if original.exists() else None)==r["signature"],"input-drift")
        invariant()
        names,mem=regions(read(mid))
        alt=None
        uart=None
        reference=Trail(names,mem)
        sig=None
        if r["signature"] and r["elf"]:
            final=read(primary/"act"/(name+".elf"))
            check(digest(final)==r["elf"],"input-drift")
            alt,exec_mem=regions(final)
            before=signature(read(original),False)[1]
            if names[3] is not None and names[2] is not None:
                i=names[3]-names[2]
                if 0<=i<=len(before)-16:
                    sig=list(struct.unpack_from("<4I",before,i))
                    off=r["sigoff"]+i
                    check(before[i:i+16]==final[off:off+16],"input-drift")
            check(r["key"]=="an04-%03d-%s"%(m,ctx.sha[:12]),"an-binding")
            root=ctx.temp/"sealed-cold"/"1"/r["key"]
            uart_log=evidence_file(root/"testharness.log",16<<20)
            trace=evidence_file(root/"trace_rvfi_hart_00.dasm",64<<20)
            check(digest(uart_log)==r["stdout"] and digest(trace)==r["rvfi"],"input-drift")
            execution=Trail(alt,exec_mem)
            tail=inspect_dut(trace,r,execution)
            if k.startswith("priv/ExceptionsZalrsc/"):
                uart=lr_dut(uart_log,trace,exec_mem)
        detail=sub.temp/"sail.trace"
        args=[ctx.sail,"--config",profile,"--test-signature="+str(new),"--signature-granularity","4",*OBS_ARGS,"--trace-output="+str(detail),mid]
        rc,log=sub.call("sail",args,100,cwd=sub.temp,expected=None)
        invariant()
        rec=sub.calls[0]
        raw=read(detail,128<<20,empty=True) if detail.exists() else b""
        view=raw.decode("utf-8","replace")+"\n"+log
        # Select the window from this same execution only. A second parse of the
        # sealed bytes must preserve the first match and raw terminal projection.
        other=Trail(alt,exec_mem)
        for obj in (reference,other):
            obj.slot=m
            if execution.compare:
                obj.focus_addr=execution.compare[5]
                obj.focus_pc=execution.compare[4]
            if m==159:
                obj.focus_pc=0x80002b64
        check(inspect_dut(trace,r,other)==tail and other.compare==execution.compare,"an-binding")
        events=project_trace(view,names,mem,reference)
        pair=paired(reference,execution,tail,uart_log)
        phase["shadow"].append(dict(slot=m,scope="DIAGNOSTIC_ONLY",paired=pair,
            window_ref=sampled_window(reference),window_dut=sampled_window(other),help=raw_help["log"],input=r["intermediate"],file=digest(raw),size=len(raw),log=rec["log"],argv=rec["argv"],
            config=ctx.lock["profile"]["sail.json"],binary=SAIL_EXECUTABLE,ms=rec["ms"],rc=rc,
            sig=digest(read(new,empty=True)) if new.exists() else None,
            linked=names,execution=alt,trap_words=sig,rvfi=uart,events=events))


def check_shadow(s,lock):
    from publish import number
    def vec(x,n):
        check(type(x) is list and len(x)==n and all(v is None or number(v,0,0xffffffff) for v in x),"an-binding")
    sizes={"walk_count":5,"count":13,"addresses":3,"traps":3}
    shapes={"prefix":(32,9),"transfers":(32,6),"region_ops":(32,6),"attempts":(32,6),
            "walks":(8,6),"hist":(24,4),"switches":(16,4),"lr":(8,7),"csr":(18,4),"returns":(10,4),"bounds":(8,7),"sw":(12,4),
            "edge":(10,15),"hot":(5,8),"shape":(16,2)}
    arr=s["shadow"]
    check(type(arr) is list and len(arr)<=31,"an-binding")
    index={p["slot"]:p["id"] for p in lock["extended"] if p["id"] in lock["aq_observe"]}
    seen=set()
    for rec in arr:
        check(type(rec) is dict and set(rec)==set("slot scope paired window_ref window_dut help input file size log argv config binary ms rc sig linked execution trap_words rvfi events".split()),"an-binding")
        check(rec["scope"]=="DIAGNOSTIC_ONLY","an-binding")
        check_pair(rec["paired"])
        check_window(rec["window_ref"])
        check_window(rec["window_dut"])
        n=rec["slot"]
        check(type(n) is int and n in index and n not in seen and compatible(s["caps"]) and rec["help"]==s["caps"]["help_hash"],"an-binding")
        seen.add(n)
        row,=[r for r in s["extra"] if r["id"]==index[n]]
        check(rec["input"]==row["intermediate"] and suite.fp(rec["input"]) and rec["binary"]==SAIL_EXECUTABLE and
              rec["config"]==lock["profile"]["sail.json"] and suite.fp(rec["file"]) and number(rec["size"],0,128<<20) and number(rec["ms"],0,18000000)
              and number(rec["rc"],-127,255) and suite.fp(rec["log"]) and suite.fp(rec["argv"]) and
              (rec["sig"] is None or suite.fp(rec["sig"])),"an-binding")
        check(row["rvfi"] and row["stdout"] and row["sail_rc"]==0 and row["signature"] and row["elf"],"an-binding")
        vec(rec["linked"],11)
        for key,width in (("execution",11),("trap_words",4),("rvfi",15)):
            if rec[key] is not None:
                vec(rec[key],width)
                check(row["elf"] is not None and (key!="rvfi" or index[n].startswith("priv/ExceptionsZalrsc/")),"an-binding")
        u=rec["events"]
        check(type(u) is dict and set(u)==set(sizes)|set(shapes),"an-binding")
        for key,width in sizes.items():
            vec(u[key],width)
        for key,(limit,width) in shapes.items():
            check(type(u[key]) is list and len(u[key])<=limit,"an-binding")
            for val in u[key]:
                vec(val,width)


def audit_one(ctx,r):
    # Fixed fields only. Missing UART diagnostics never substitute for the primary verdict.
    root=ctx.repo/"build"/TARGET/"simulation"/MODE/r["key"]
    raw=evidence_file(root/"testharness.log",16<<20)
    check(digest(raw)==r["stdout"],"run-drift")
    names=(b"XCAUSE",b"XEPC",b"XTVAL",b"Vector+Mode",b"XIP",b"XINTID")
    v=[sum(1<<i for i,n in enumerate(names) if b"Mismatching field: "+n in raw)]
    for title in (b"Expected value:",b"Actual value:",b"Current MEPC:",b"Expected:",b"Actual:"):
        values=re.findall(rb"RVCP: "+title+rb"[ \t]*(?:0x)?([0-9a-fA-F]{1,8})\b",raw)
        v.append(int(values[0],16) if len(values)==1 else None)
    v.extend([raw.count(b"RVCP: Mismatching field:"),raw.count(b"RVCP-SUMMARY")])
    v.extend([None]*9)
    if r.get("rvfi"):
        trace=evidence_file(root/"trace_rvfi_hart_00.dasm",64<<20)
        check(digest(trace)==r["rvfi"],"run-drift")
        last=None
        for line in trace.splitlines():
            if b" exception @ " in line and v[8] is None:
                v[8]=last
            z=re.fullmatch(rb"([013]) 0x([a-f0-9]+) \(0x([a-f0-9]+)\)(.*)",line)
            if z:
                last=int(z[1])
                ins=int(z[3],16)
                if v[9] is None and v[8] is not None and ins&0xfffff07f in (0x34202073,0x14202073):
                    g=re.search(rb"\bx\s*(\d{1,2})\s+0x([0-9a-f]{1,16})",z[4])
                    if g and int(g[1])==(ins>>7)&31:
                        v[9:12]=[ins>>20,int(g[2],16)&0xffffffff,int(z[2],16)&0xffffffff]
                if ins&0x7f==0x73 and (ins>>12)&7 in (1,5):
                    v[12 if (ins>>12)&7==1 else 13]=(v[12 if (ins>>12)&7==1 else 13] or 0)+1
                if b" mem 0x%08x "%r["tohost"] in z[4]:
                    v[14:17]=[last,int(z[2],16)&0xffffffff,ins&0xffffffff]
    return v


def pid_records(shards):
    # -ff streams are ordered by PID-local timestamp and sequence. No reconstruction
    # of missing records. The overall bound also covers the timestamped originals.
    limit=16<<20
    check(0<len(shards)<=4096 and 0<sum(map(len,shards.values()))<=limit,"an-output-limit")
    events=[]
    for pid,block in shards.items():
        check(re.fullmatch(rb"[1-9]\d{0,8}",pid) and block.endswith(b"\n"),"exec-identity")
        prev=0
        for seq,row in enumerate(block.splitlines()):
            fields=re.fullmatch(rb"(\d{10})\.(\d{6}) +(.+)",row)
            check(fields is not None,"exec-identity")
            stamp=int(fields[1])*1000000+int(fields[2])
            check(stamp>=prev,"exec-identity")
            prev=stamp
            events.append((stamp,pid,seq,fields[3]))
    check(events,"exec-identity")
    events.sort()
    body=b"".join(pid+b" "+line+b"\n" for _,pid,_,line in events)
    check(len(body)<=limit,"an-output-limit")
    driver=[pid for _,pid,_,line in events if b"execve(" in line and b"Variane_testharness" in line]
    if len(driver)==1:
        exits=[t for t,pid,_,line in events if pid==driver[0] and line.startswith(b"+++ exited with ")]
        post=[t for t,_,_,line in events if b"execve(" in line and b"spike-dasm" in line]
        if post and exits:
            check(max(exits)<min(post),"exec-identity")
    return body


def collect_pids(root,obs):
    check(root.resolve(strict=True)==root and root.is_dir(),"unsafe-file")
    shards={}
    total=0
    h=hashlib.sha256()
    for path in sorted(root.iterdir()):
        x=re.fullmatch(r"events\.([1-9]\d{0,8})",path.name)
        check(x and len(shards)<4096,"exec-identity")
        pid=x[1].encode()
        raw=evidence_file(path,(16<<20)-total)
        total+=len(raw)
        shards[pid]=raw
        h.update(pid+b":"+digest(raw).encode()+b"\n")
    body=pid_records(shards)
    obs["pidset"]=[len(shards),total,h.hexdigest(),digest(body)]
    return body


def validate_meta(ob,r,required):
    from publish import number
    if "pidset" in ob:
        a=ob["pidset"]
        check(type(a) is list and len(a)==4 and number(a[0],1,4096) and number(a[1],1,16<<20)
              and suite.fp(a[2]) and suite.fp(a[3]) and a[3]==r["process"],"an-binding")
    elif required and r["state"]=="VERIFIED":
        raise Reject("an-binding")
    for key,n in (("csr_blocks",6),("long_bytes",1)):
        if key in ob:
            x=ob[key]
            check(type(x) is list and len(x)==n and all(number(v,0,2**40-1) for v in x),"an-binding")
    if "csr_blocks" in ob:
        check(r["id"].startswith("rv32i/Zicsr/"),"an-binding")

# DIAGNOSTIC_ONLY. Read sealed first executions; no edits to guest inputs or scores.
class Trail:
    def __init__(self,names,segments):
        from collections import deque
        self.names=names
        self.sections=segments
        self.reg={0:0}
        self.origin={}
        self.recent=deque(maxlen=192)
        self.writes=deque(maxlen=6)
        self.eps=[]
        self.sys=[]
        self.ops=[]
        self.pmp=[]
        self.body=[]
        self.low=[]
        self.irq=[]
        self.pos=0
        self.current=self.pending=None
        self.lastload=None
        self.compare=[]
        self.ret=[]
        self.snap=[]
        self.excess=0
        self.slot=self.focus_addr=self.focus_pc=self.window_row=None
        self.windowed=[]
        self.matches=[]
        self.irqs=[]
        self.fetch=[]
        self.focus_csr=[]

    def window(self,pc,w,mode,address,width,fault):
        # Sparse event indices around the observed guest comparison, never a new oracle.
        scope=self.slot
        rs1=w>>15&31
        rs2=w>>20&31
        v=self.reg.get(rs1)
        child=None
        if w&0x707f==0x67 and v is not None:
            child=(v+(w>>20)-(4096 if w>>31 else 0))&0xfffffffe
        def region(a):
            return a is not None and (0x80009000<=a<0x80009440 or 0x80005000<=a<0x80005040 or a==0)
        if scope is not None and scope>=220 and len(self.fetch)<24 and (region(pc) or region(child) or region(address)):
            self.fetch.append([self.pos,pc,w if child is not None or width else op_class(w),mode,fault,child,address,width,op_class(op_at(self.sections,pc,include_data=True))])
        if scope in (145,146) and len(self.irqs)<32 and w&0xfffff07f in (0x34202073,0x14202073) and w>>7&31==14:
            self.irqs.append([self.pos,pc,mode,None])
        self.window_row=None
        if self.focus_pc is not None and self.focus_pc-40<=pc<=self.focus_pc and w&127 in (0x73,0x33,3,35) and len(self.windowed)<24:
            a=v if w&127 in (0x73,0x33) else None
            b=self.reg.get(rs2) if w&127==0x33 else None
            self.window_row=[self.pos,pc,w,mode,fault,a,b,None]
            self.windowed.append(self.window_row)
        if self.focus_addr is not None and address==self.focus_addr and len(self.matches)<3 and w&127 in (3,35):
            self.matches.append([self.pos,pc,w,mode,address,self.reg.get(rs2) if w&127==35 else None,len(self.eps)])
        if scope in (145,146,158,159,184) and len(self.focus_csr)<16 and self.focus_pc is not None:
            if self.focus_pc-128<=pc<=self.focus_pc and w&127==0x73 and w&0x7000:
                self.focus_csr.append([self.pos,pc,w,mode,fault,rs1 if w>>14&1 else v,None])


    def ins(self,pc,w,mode,fault=None):
        self.pos+=1
        self.pending=None
        self.current=(pc,w,mode)
        rs=w>>15&31
        a=self.reg.get(rs)
        imm=(w>>20) if w&127==3 else (w>>25<<5|w>>7&31) if w&127==35 else 0
        if imm>2047:
            imm-=4096
        if w&127 not in (3,35,47):
            address=width=None
        else:
            address=(a+imm)&0xffffffff if a is not None else None
            width=1<<(w>>12&3)
        seen=[self.pos,pc,w,mode,address,width,op_at(self.sections,pc),fault]
        self.recent.append(seen)
        self.window(pc,w,mode,address,width,fault)
        if None not in self.names[:2] and self.names[0]<=pc<self.names[1]:
            if width and len(self.body)<4096:
                self.body.append(seen)
            if w&127==35 and address in (0x02000000,0x02004000,0x02004004,0x0c200004) and len(self.low)<12:
                self.low.append([self.pos,pc,w,mode,address,self.reg.get(w>>20&31)])
        if w&127==47 and len(self.ops)<16:
            self.ops.append(seen)
        if fault is not None or mode is None:
            return
        if w in (0x10200073,0x30200073) and len(self.ret)<8:
            self.ret.append([self.pos,pc,w,mode])
        if w&0x707f in (0x63,0x1063) and self.lastload and not self.compare:
            pos,load,addr,rd,value=self.lastload
            pair=[rs,w>>20&31]
            if rd in pair and self.pos-pos<=5 and self.reg.get(rd)==value:
                reg=pair[1-pair.index(rd)]
                other=self.reg.get(reg)
                if other is not None and value!=other:
                    self.compare=[self.pos,pc,w,mode,load,addr,rd,value,reg,other,*self.origin.get(reg,[None,None])]
        if w&127!=0x73 or not w&0x7000:
            return
        csr=w>>20
        funct=w>>12&7
        src=rs if funct&4 else a
        rd=w>>7&31
        if (0x3a0<=csr<0x3f0 or csr in (0x300,0x100,0x180,0x304,0x344,0x303,0x302)) and (funct&3==1 or rs):
            # Requested CSR operand; no assumption about WARL, locked entries or effective access.
            self.writes.append([self.pos,pc,w,mode,src])
            if 0x3a0<=csr<0x3f0 and len(self.pmp)<128:
                self.pmp.append([self.pos,pc,w,mode,src])
        if self.names[0] is not None and self.names[1] is not None and self.names[0]<=pc<self.names[1]:
            if len(self.sys)<2048:
                row=[self.pos,pc,w,mode,src,None]
                self.sys.append(row)
                self.pending=(rd,row,5)
            else:
                self.excess|=1
        if w&0xff07f==0x2073:
            if csr in (0x342,0x142) and rd==14:
                if len(self.eps)>=4096:
                    self.excess|=2
                    return
                self.eps.append([self.pos,pc,mode,None,None,None,None]+[None]*8)
                self.snap.append(list(self.writes))
                self.pending=(rd,self.eps[-1],3)
            elif csr in (0x341,0x141,0x343,0x143,0x300,0x100) and rd==8 and self.eps:
                field={0x41:4,0x43:5,0:6}[csr&255]
                if self.eps[-1][field] is None:
                    self.pending=(rd,self.eps[-1],field)

    def write(self,rd,v,address=None):
        if not self.current or rd not in range(1,32):
            return
        pc,w,mode=self.current
        if self.window_row is not None and rd==w>>7&31:
            self.window_row[7]=v
        for seq in (self.irqs,self.focus_csr):
            if seq and seq[-1][0]==self.pos and rd==w>>7&31:
                seq[-1][-1]=v
        if self.matches and self.matches[-1][0]==self.pos and w&127==3 and rd==w>>7&31:
            self.matches[-1][5]=v
        self.reg[rd]=v
        self.origin[rd]=[pc,w]
        if address is not None and None not in self.names[2:3]+self.names[5:6] and self.names[2]<=address<self.names[5]:
            self.lastload=(self.pos,pc,address,rd,v)
        if self.pending and rd==self.pending[0]:
            _,row,i=self.pending
            self.pending=None
            row[i]=v
            if i==4 and len(row)==15:
                item=next((x for x in reversed(self.recent) if x[1]==v),None)
                if item:
                    row[7:]=item

def inspect_dut(trace,r,trail):
    rows=trace.splitlines()
    addr=r["tohost"]
    count=0
    tail=[0]+[None]*10
    last=None
    for i,line in enumerate(rows):
        if line.startswith(b"core INTERRUPT ") and len(trail.irq)<8:
            trail.irq.append([i,trail.pos,last])
        t=re.fullmatch(rb"([A-Z_]+) exception @ 0x([0-9a-f]{1,16}) \(0x([0-9a-f]{1,8})\)",line)
        if t and t[1].decode() in TRAPS:
            trail.ins(int(t[2],16)&0xffffffff,int(t[3],16),last,TRAPS.index(t[1].decode()))
        m=re.fullmatch(rb"([013]) 0x([a-f0-9]+) \(0x([a-f0-9]+)\)(.*)",line)
        if not m:
            continue
        last,pc,w=int(m[1]),int(m[2],16)&0xffffffff,int(m[3],16)&0xffffffff
        trail.ins(pc,w,last)
        g=re.search(rb"\bx\s*(\d{1,2})\s+0x([0-9a-f]{1,8})(?: mem 0x([0-9a-f]{8}))?",m[4])
        if g:
            trail.write(int(g[1]),int(g[2],16),int(g[3],16) if g[3] else None)
        store=re.search(rb" mem 0x([0-9a-f]{8}) 0x([0-9a-f]{8})",m[4])
        if store and int(store[1],16)==addr:
            count+=1
            if count==1:
                val=int(store[2],16)
                later=[l for l in rows[i+1:] if l.strip()]
                tail=[1,last,pc,w,val,val>>1,len(later),sum(b" exception @ " in l for l in later),
                      sum(l.startswith(b"core INTERRUPT") for l in later),
                      sum(b" DASM(" in l for l in later),sum(l[:2] in (b"3 ",b"1 ",b"0 ") for l in later)]
    tail[0]=count
    return tail

def paired(ref,dut,tail,log):
    # Compare ordered handler reads. A row is comparable only after checking
    # handler identity, instruction layout and trial-specific signature equality.
    def delta(a,b,start,end):
        for i in range(min(len(a),len(b))):
            if a[i][start:end]!=b[i][start:end]:
                return i
        return min(len(a),len(b)) if len(a)!=len(b) else None
    d=delta(ref.eps,dut.eps,2,6)
    c=delta(ref.sys,dut.sys,1,6)
    def around(x,index):
        return sorted(i for i in {0,1,len(x)-1,*range((index or 0)-2,(index or 0)+3)} if 0<=i<len(x))
    body={"tail":[tail],"summary":[[d,c]],"compare":[dut.compare] if dut.compare else []}
    for name,obj in (("ref",ref),("dut",dut)):
        body["summary"][0].extend([len(obj.eps),len(obj.sys),obj.pos,obj.excess])
        body[name+"_events"]=[[n,*obj.eps[n]] for n in around(obj.eps,d)]
        body[name+"_csr"]=[[n,*obj.sys[n]] for n in around(obj.sys,c)]
        j=min(d or 0,len(obj.snap)-1)
        body[name+"_requests"]=obj.snap[j] if j>=0 else []
        body[name+"_atomic"]=obj.ops
        body[name+"_return"]=obj.ret
        body[name+"_io"]=obj.low
        pos=obj.eps[j][0] if j>=0 else obj.pos
        body[name+"_pmp"]=[v for v in obj.pmp if v[0]<=pos][-8:]
        k=delta(ref.body,dut.body,1,6)
        body[name+"_mem"]=[[n,*obj.body[n]] for n in around(obj.body,k)]
    body["irq"]=dut.irq
    # Numeric fields only. Values are advisory, even if a tohost store is found.
    tokens=(b"Expected",b"Actual",b"MEPC",b"Mismatch",b"Signature",b"Address",b"Value",b"Cause",b"Test case")
    body["lines"]=[]
    for line in log.splitlines():
        if line.startswith(b"RVCP:") and len(body["lines"])<12:
            mask=sum(1<<i for i,k in enumerate(tokens) if k.lower() in line.lower())
            vals=[int(v,16) for v in re.findall(rb"(?i)\b0x([0-9a-f]{1,8})\b",line)] if mask else []
            body["lines"].append([mask,len(vals),*(vals+[None,None])[:2]])
    return body

def check_pair(x):
    from publish import number
    sizes={"summary":(1,10),"compare":(1,12),"tail":(1,11),"irq":(8,3),"lines":(12,4)}
    for side in ("ref","dut"):
        for key,z in (("events",(8,16)),("csr",(8,7)),("requests",(6,5)),("atomic",(16,8)),("return",(8,4)),("io",(12,6)),("pmp",(8,5)),("mem",(8,9))):
            sizes[side+"_"+key]=z
    check(type(x) is dict and set(x)==set(sizes),"an-binding")
    for k,(limit,width) in sizes.items():
        check(type(x[k]) is list and len(x[k])<=limit and (k not in ("summary","tail") or len(x[k])==1),"an-binding")
        for a in x[k]:
            check(type(a) is list and len(a)==width and all(v is None or number(v,0,0xffffffff) for v in a),"an-binding")

def sampled_window(obj):
    # Return the exact comparison-address store/load and nearby dynamic trap reads.
    j=obj.matches[0][-1]-1 if obj.matches else -1
    k=[n for n in range(j-2,j+2) if 0<=n<len(obj.eps)]
    ins=obj.windowed
    if obj.matches and not ins:
        ins=[]
    return dict(fetch=obj.fetch,point=obj.matches,steps=ins,csr=obj.focus_csr,
                near=[[n,*obj.eps[n][:7]] for n in k],interrupt=obj.irqs)

def check_window(z):
    from publish import number
    sizes={"fetch":(24,9),"point":(3,7),"steps":(24,8),"csr":(16,7),"near":(4,8),"interrupt":(32,4)}
    check(type(z) is dict and set(z)==set(sizes),"an-binding")
    for key,(n,width) in sizes.items():
        check(type(z[key]) is list and len(z[key])<=n,"an-binding")
        for a in z[key]:
            check(type(a) is list and len(a)==width and all(v is None or number(v,0,0xffffffff) for v in a),"an-binding")

# Separate reference diagnostics, read-only with respect to the primary.
def ar_config(raw,rule):
    cfg=json.loads(raw)
    if rule["field"]:
        obj=cfg
        names=rule["field"].split(".")
        for part in names[:-1]:
            obj=obj[part]
        check(obj[names[-1]]==rule["was"],"input-drift")
        obj[names[-1]]=rule["value"]
    out=(json.dumps(cfg,sort_keys=True,separators=(",",":"))+"\n").encode()
    check(digest(out)==rule["config"],"input-drift")
    return out


def ar_cli(ctx,args):
    started=len(ctx.calls)
    code,msg=ctx.call("sail",[ctx.sail,*args],100,cwd=ctx.temp,expected=None)
    rec=ctx.calls[started]
    low=msg.lower()
    flags=sum(1<<j for j,k in enumerate(("unsupported","unknown","invalid","disabled",
          "requires","error","fatal","rv32","zicntr","sv32","user mode","supervisor","schema",
          "overflow","exception","access fault","ext_u","ext_s","trap signature")) if k in low)
    return [rec["argv"],rec["log"],code,rec["ms"],flags],msg


def ar_inspect(msg):
    # Fixed scalar fields only; no simulator text leaves the private directory.
    try:
        obj=json.loads(msg)
    except ValueError:
        obj=None
    vals=[]
    for field in ("base.xlen","memory.physaddr_bits","base.mtvec.direct.base_alignment",
                  "platform.instructions_per_tick","platform.wfi_available_to_user_mode",
                  "extensions.Zicntr.supported","extensions.U.supported","extensions.Sv32.supported",
                  "memory.pmp.grain","memory.pmp.usable_count","memory.misaligned.exceptions.lrsc",
                  "memory.misaligned.exceptions.amo.Some"):
        v=obj
        for key in field.split("."):
            v=v.get(key) if type(v) is dict else None
        vals.append(int(v) if type(v) in (bool,int) and 0<=v<=0xffffffff else
                    1 if v=="AccessFault" else 2 if v=="AlignmentException" else None)
    return [int(type(obj) is dict),*vals]


def ar_run(ctx,phase):
    from build_add import write_once
    from checks import signature
    lock=ctx.lock
    plan=lock["ar_rules"]
    cfg_hash=lock["profile"]["sail.json"]
    def tool():
        check(ctx.sail.resolve(strict=True)==ctx.actual["sail"][1] and
              digest(read(ctx.actual["sail"][1],512<<20))==SAIL_EXECUTABLE,"tool-drift")
    tool()
    check(compatible(phase["caps"]),"an-binding")
    folders=ctx.temp/"ar-independent"
    folders.mkdir()
    def work(path):
        sub=copy.copy(ctx)
        sub.temp=folders/path
        sub.temp.mkdir()
        sub.calls=[]
        sub.env=dict(ctx.env,TMPDIR=str(sub.temp))
        return sub
    rows={r["id"]:r for r in phase["extra"]}
    shadows={z["slot"]:z for z in phase["shadow"]}
    probe=work("capabilities")
    orig=read(ctx.temp/"x184"/"profile"/"sail.json")
    check(digest(orig)==cfg_hash,"input-drift")
    original=probe.temp/"primary.json"
    write_once(original,orig)
    commands=[]
    scalars=[ar_inspect(orig.decode())]
    for args in (["--rv32","--print-default-config"],["--print-config-schema"],["--config",original,"--print-isa-string"]):
        cli,msg=ar_cli(probe,args)
        commands.append(cli)
        if len(commands)==1:
            scalars.append(ar_inspect(msg))
        if len(commands)==2:
            fields=("asid","asid_width","time_csr","time_csr_implemented","mpp","mpp_warl","physaddr_bits",
                    "wfi_available_to_user_mode","zicntr","lrsc","amo","sv32","instructions_per_tick","base_alignment")
            present=sum(1<<i for i,k in enumerate(fields) if '"'+k+'"' in msg.lower())
    result=dict(scope="DIAGNOSTIC_ONLY",binary=SAIL_EXECUTABLE,primary=cfg_hash,calls=commands,
                config=scalars,schema_mask=present,variants=[])
    for rule in plan:
        idx=rule["index"]
        tmp=work("variant-%02d"%idx)
        f=tmp.temp/"variant.json"
        variant=ar_config(orig,rule)
        write_once(f,variant)
        validate,_=ar_cli(tmp,["--config",f,"--print-isa-string"])
        rec=dict(index=idx,config=digest(variant),check=validate,rows=[])
        result["variants"].append(rec)
        check(read(f)==variant,"input-drift")
        if validate[2]!=0:
            continue
        for slot in rule["slots"]:
            if slot not in shadows:
                continue
            spec=lock["extended"][slot]
            r=rows[spec["id"]]
            sh=shadows[slot]
            check(r["signature"]==sh["sig"] and sh["rc"]==r["sail_rc"]==0 and
                  sh["input"]==r["intermediate"] and sh["config"]==cfg_hash and
                  r["source"]==spec["source"],"an-binding")
            child=work("b-%02d-%03d"%(idx,slot))
            cfg=child.temp/"sail.json"
            write_once(cfg,variant)
            root=ctx.temp/("x%03d"%slot)
            name=Path(spec["id"]).stem
            mid=root/"act"/(name+".sig.elf")
            baseline=root/"act"/(name+".sig")
            def invariant():
                check(digest(read(mid))==r["intermediate"] and digest(read(baseline))==r["signature"]
                      and read(root/"profile"/"sail.json")==orig and read(cfg)==variant,"input-drift")
            tool()
            invariant()
            dst=child.temp/(name+".sig")
            trace=child.temp/"trace"
            args=["--config",cfg,"--test-signature="+str(dst),"--signature-granularity","4",*OBS_ARGS,"--trace-output="+str(trace),mid]
            cmd,msg=ar_cli(child,args)
            invariant()
            tool()
            raw=read(trace,128<<20,empty=True) if trace.exists() else b""
            names,mem=regions(read(mid))
            obs=Trail(names,mem)
            obs.slot=slot
            found=sh["paired"]["compare"]
            if found:
                obs.focus_addr=found[0][5]
                obs.focus_pc=0x80002b64 if slot==159 else found[0][4]
            t=project_trace(raw.decode("utf-8","replace")+"\n"+msg,names,mem,obs)
            offsets=[]
            sig=read(dst,empty=True) if dst.exists() else None
            if sig and cmd[2]==0:
                old=signature(read(baseline),False)[1]
                new=signature(sig,False)[1]
                offsets=[len(old),len(new),sum(a!=b for a,b in zip(old,new))]
                for j in range(0,min(len(new),len(old)),4):
                    if old[j:j+4]!=new[j:j+4]:
                        offsets.extend([j,int.from_bytes(old[j:j+4],"little"),int.from_bytes(new[j:j+4],"little")])
                        break
                if found:
                    off=obs.focus_addr-names[2]
                    if 0<=off<=min(len(new),len(old))-4:
                        offsets.extend([off,int.from_bytes(old[off:off+4],"little"),int.from_bytes(new[off:off+4],"little")])
            rec["rows"].append(dict(slot=slot,input=r["intermediate"],original=r["signature"],
                   sig=digest(sig) if sig is not None else None,cmd=cmd,size=len(raw),trace=digest(raw),
                   summary=t["count"],diff=offsets,eps=obs.eps[:8],csr=obs.sys[:4],
                   point=sampled_window(obs),atoms=obs.ops,returns=obs.ret))
    check(read(original)==orig,"input-drift")
    tool()
    phase["ar"]=result


def ar_check(phase,lock):
    from publish import number
    def need(z):
        check(z,"an-binding")
    def vec(a,w):
        need(type(a) is list and len(a)==w and all(v is None or number(v,0,0xffffffff) for v in a))
    def cmd(a):
        need(type(a) is list and len(a)==5 and suite.fp(a[0]) and suite.fp(a[1]) and
             number(a[2],-127,255) and number(a[3],0,18000000) and number(a[4],0,2**19-1))
    v=phase["ar"]
    if v is None:
        return
    need(type(v) is dict and set(v)==set("scope binary primary calls config schema_mask variants".split())
         and v["scope"]=="DIAGNOSTIC_ONLY" and v["binary"]==SAIL_EXECUTABLE
         and v["primary"]==lock["profile"]["sail.json"] and number(v["schema_mask"],0,16383)
         and type(v["config"]) is list and len(v["config"])==2 and type(v["calls"]) is list and len(v["calls"])==3)
    for a in v["config"]:
        vec(a,13)
    for a in v["calls"]:
        cmd(a)
    rules=lock["ar_rules"]
    need(type(v["variants"]) is list and len(v["variants"])==len(rules))
    seen={z["slot"]:z for z in phase["shadow"]}
    for p,r in zip(rules,v["variants"]):
        need(type(r) is dict and set(r)=={"index","config","check","rows"} and type(r["index"]) is int
             and p["index"]==r["index"] and p["config"]==r["config"] and type(r["rows"]) is list)
        cmd(r["check"])
        expected=[s for s in p["slots"] if s in seen] if r["check"][2]==0 else []
        need(len(r["rows"])==len(expected))
        for slot,z in zip(expected,r["rows"]):
            s=seen[slot]
            need(type(z) is dict and set(z)==set("slot input original sig cmd size trace summary diff eps csr point atoms returns".split()))
            need(type(z["slot"]) is int and slot==z["slot"] and z["input"]==s["input"] and z["original"]==s["sig"]
                 and s["rc"]==0 and suite.fp(z["original"]) and suite.fp(z["trace"])
                 and (z["sig"] is None or suite.fp(z["sig"])) and number(z["size"],0,128<<20))
            cmd(z["cmd"])
            check_window(z["point"])
            vec(z["summary"],13)
            need(type(z["diff"]) is list and len(z["diff"]) in (0,3,6,9))
            vec(z["diff"],len(z["diff"]))
            for key,limit,width in (("eps",8,15),("csr",4,6),("atoms",16,8),("returns",8,4)):
                need(type(z[key]) is list and len(z[key])<=limit)
                for a in z[key]:
                    vec(a,width)

# Read-only observation. Bind separate instruments only in a second elaboration.
# Nothing from this path is consulted by Cook, the scorer or the original model.
def ar_channels():
    a="csr_regfile"
    b="load_store_unit"
    c="pmp_data_if"
    bus="cva6"
    priv="priv_lvl_o ld_st_priv_lvl_o mprv mstatus_q.mpp en_translation_o en_ld_st_translation_o"
    pending="mip_q mie_q mideleg_q mstatus_q.mie mstatus_q.sie mstatus_q.tw ipi_i time_irq_i irq_i wfi_q"
    pmp=" ".join("pmpcfg_i[%d] pmpaddr_i[%d]"%(j,j) for j in range(8))
    return [
        (a,"ex_i.valid","pc_i ex_i.cause ex_i.tval "+priv+" "+pending+" satp_q"),
        (a,"(pc_i>=32'h80000340 && pc_i<=32'h8000034c) || (pc_i>=32'h80002584 && pc_i<=32'h80002590) || pc_i==32'h80002b64 || pc_i==32'h80002200 || pc_i==32'h80000d28",
         "pc_i commit_ack_i ex_i.valid ex_i.cause csr_addr_i csr_we csr_read csr_wdata_i csr_wdata csr_rdata_o satp_q satp_d mstatus_q.mpp mstatus_d.mpp "+priv.split(" mstatus_q")[0]+" "+pending),
        (a,"1'b1","pc_i "+pending+" priv_lvl_o mstatus_q.mpp"),
        (b,"lsu_ctrl.valid && (lsu_ctrl.vaddr==0 || lsu_ctrl.vaddr==32'h90409002 || lsu_ctrl.vaddr==32'h80008001 || misaligned_exception.valid)",
         "lsu_ctrl.vaddr lsu_ctrl.operation lsu_ctrl_is_lr translation_req mmu_is_store priv_lvl_i ld_st_priv_lvl_i en_ld_st_translation_i misaligned_exception.valid misaligned_exception.cause pmp_translation_valid"),
        (c,"lsu_valid_i && (lsu_vaddr_i==0 || lsu_vaddr_i==32'h90409002 || lsu_vaddr_i==32'h80008001 || lsu_exception_o.valid)",
         "lsu_vaddr_i lsu_paddr_i lsu_is_store_i priv_lvl_i ld_st_priv_lvl_i data_allow_o lsu_exception_i.valid lsu_exception_i.cause lsu_exception_o.valid lsu_exception_o.cause i_pmp_data.gen_pmp.match "+pmp),
        (c,"icache_areq_i.fetch_valid && (@@icache_areq_i.fetch_paddr@@ || @@icache_fetch_vaddr_i@@ || icache_areq_o.fetch_exception.valid)",
         "icache_fetch_vaddr_i icache_areq_i.fetch_paddr priv_lvl_i pmp_if_allow match_any_execute_region icache_areq_i.fetch_exception.valid icache_areq_i.fetch_exception.cause icache_areq_o.fetch_exception.valid icache_areq_o.fetch_exception.cause i_pmp_if.gen_pmp.match "+pmp),
        ("frontend","(arsp_i.fetch_valid && (@@arsp_i.fetch_paddr@@ || arsp_i.fetch_exception.valid)) || (fetch_valid_q && @@fetch_vaddr_q@@) || (rvalid && @@vaddr_rvalid@@)",
         "areq_o.fetch_req areq_o.fetch_vaddr vaddr_q arsp_i.fetch_valid arsp_i.fetch_paddr ex_s1 data_req data_rvalid kill_s2 rvalid vaddr_rvalid ex_rvalid fetch_valid_q fetch_vaddr_q fetch_ex_valid_q flush_i"),
        (bus,"noc_req_o.aw_valid && noc_resp_i.aw_ready && noc_req_o.aw.addr<4096",
         "noc_req_o.aw.addr noc_req_o.aw.id noc_req_o.aw.size noc_req_o.aw.len noc_req_o.w_valid noc_resp_i.w_ready"),
        (bus,"noc_resp_i.b_valid && noc_req_o.b_ready","noc_resp_i.b.id noc_resp_i.b.resp"),
        (bus,"noc_req_o.ar_valid && noc_resp_i.ar_ready && noc_req_o.ar.addr<4096",
         "noc_req_o.ar.addr noc_req_o.ar.id noc_req_o.ar.size noc_req_o.ar.len"),
        (bus,"noc_resp_i.r_valid && noc_req_o.r_ready && noc_resp_i.r.resp!=0","noc_resp_i.r.id noc_resp_i.r.resp"),
    ]


def ar_source():
    text=[]
    def match(m):
        v=m[1]
        return "("+" || ".join("(%s>='h%x && %s<'h%x)"%(v,n,v,n+64)
                               for n in (0x80009000,0x80009400,0x80005000)) + ")"
    for j,(target,enable,ports) in enumerate(ar_channels()):
        enable=re.sub(r"@@([a-z0-9._]+)@@",match,enable)
        fields=ports.split()
        names=["v%d"%i for i in range(len(fields))]
        pins=", ".join(".%s(64'($unsigned(%s)))"%(k,v) for k,v in zip(names,fields))
        vec="{"+",".join(names[1:])+"}"
        gate="seen!="+vec if j==2 else "1'b1"
        text.append(f"""
module ar_sampler{j}(input logic ck, rn, qualified, input logic [63:0] {','.join(names)});
  integer fd;
  integer unsigned t = 0;
  integer unsigned n = 0;
  logic [{64*(len(names)-1)-1}:0] seen = '0;
  initial fd=$fopen("channel{j}.hex","w");
  always @(posedge ck) begin
    t <= t+1;
    seen <= {vec};
    if (rn && qualified && ({gate}) && n<4096) begin
      n <= n+1;
      $fdisplay(fd,"%0h{' %0h'*len(names)}",t,{','.join(names)});
      $fflush(fd);
    end
  end
  final begin
    $fclose(fd);
  end
endmodule
bind {target} ar_sampler{j} i_observe_ar{j}(.ck(clk_i),.rn(rst_ni),.qualified({enable}),{pins});
""")
    return "".join(text).encode()


def ar_select(j,rows,slot):
    if j in (7,8,9,10) and slot not in (232,233):
        return []
    if j in (5,6) and slot<227 or j in (3,4) and slot>=145 and slot not in (232,233):
        return []
    if j==2 and slot not in (145,146):
        return []
    if j==1:
        return [r for r in rows if r[1] in {
            158:(0x80002584,0x80002588,0x8000258c,0x80002590),
            159:(0x80002b64,),184:(0x80000340,0x80000344,0x80000348,0x8000034c),
            145:(0x80002200,),146:(0x80000d28,)}.get(slot,())][:36]
    if j in (5,6):
        base=0x80009400 if slot==256 else 0x80005000 if slot in (277,278) else 0x80009000
        win=[i for i,r in enumerate(rows) if any(base<=r[k]<base+64 for k in
             ((1,2) if j==5 else (3,5,11,14))) and (r[9] if j==5 else r[6] or r[15])]
        if win:
            x=win[0]
            return rows[max(0,x-10):x+54]
        return rows[:12]
    if j==0 and slot not in (145,146):
        addr={131:0x80000530,132:0x30000658,133:0x004006ac,134:0x800003d0,135:0x30000438,
              136:0x004004ac,139:0x8000018c,159:0x80002b64,233:0}
        which=[i for i,r in enumerate(rows) if r[1]==addr.get(slot,-1) or
               (slot>=227 and r[2]==1 and 0x80005000<=r[1]<0x8000a000)]
        x=which[0] if which else 0
        return rows[max(0,x-4):x+10]
    if j in (3,4):
        which=[i for i,r in enumerate(rows) if r[1] in ((0,) if slot>=227 else (0x90409002,0x80008001))]
        x=which[0] if which else 0
        return rows[max(0,x-4):x+10]
    return rows[:(256 if j==2 else 72)]


def ar_parse(blob,width):
    check(not blob or blob.endswith(b"\n"),"an-binding")
    rows=[]
    for line in blob.splitlines():
        toks=line.split(b" ")
        check(len(toks)==width and all(re.fullmatch(rb"[a-fA-F0-9]{1,16}",t) for t in toks),"an-binding")
        row=[int(t,16) for t in toks]
        check(not rows or row[0]>rows[-1][0],"an-binding")
        rows.append(row)
    check(len(rows)<=4096,"an-binding")
    return rows


def ar_codes(log):
    return sum(1<<j for j,k in enumerate(("%Error","PINNOTFOUND","PINMISSING","IMPLICIT",
        "Can't find definition","Can't find variable","Unsupported","syntax error","undefined reference",
        "No such file","assertion","Killed","permission denied","make: ***","error:","%Warning")) if k.lower() in log.lower())


def ar_call(ctx,cmd,limit,cwd):
    code,log=ctx.call("build-axi",cmd,limit,cwd=cwd,expected=None)
    rec=ctx.calls[-1]
    return [rec["argv"],rec["log"],code,rec["ms"],ar_codes(log)]


def ar_tap(ctx,phase,primary):
    import shlex
    pins=ctx.lock
    source=ar_source()
    check(digest(source)==pins["ar_probe"],"an-binding")
    meta=ctx.record["model"]
    sub=copy.copy(ctx)
    sub.calls=[]
    sub.temp=ctx.temp/"passive"
    sub.temp.mkdir(mode=0o700)
    isolated=dict(ctx.env,TMPDIR=str(sub.temp))
    sub.env=dict(isolated,CVA6_REPO_DIR=str(ctx.repo),TARGET_CFG=TARGET,
                 HPDCACHE_DIR=str(ctx.repo/"core/cache_subsystem/hpdcache"),
                 SPIKE_INSTALL_DIR=str(ctx.repo/"tools/spike"),SPIKE_TANDEM="")
    sub.record={}
    root=sub.temp/"obj"
    observed=root/primary.name
    sv=sub.temp/"ar_probe.sv"
    vbin=Path(ctx.env["VERILATOR_ROOT"])/"bin"/"verilator_bin"
    check(not root.exists(),"an-binding")
    build_add.write_once(sv,source)
    script=primary.parent/"compilation.command"
    def identity():
        check(digest(read(primary,768<<20))==meta["sha256"] and read(sv)==source
              and digest(read(script))==meta["compile_command"] and
              digest(read(vbin,512<<20))==ctx.inputs["verilator_bin"] and
              digest(read(ctx.actual["verilator"][1]))==ctx.tools["verilator"]["file"],"an-binding")
    identity()
    cmd=shlex.split(read(script).decode())
    check(Path(cmd[0]).resolve(strict=True)==ctx.actual["verilator"][1] and cmd[1:5]==["--build","-j","3","--no-timing"]
          and cmd.count("--exe")==cmd.count("--Mdir")==cmd.count("--top-module")==1
          and cmd[cmd.index("--top-module")+1]=="ariane_testharness"
          and cmd[cmd.index("--Mdir")+1]==str(primary.parent)
          and all(x not in cmd for x in ("--no-assert","--noassert","--trace","--trace-fst")),"an-binding")
    cmd[cmd.index("--Mdir")+1]=str(root)
    cmd.insert(cmd.index("--exe"),str(sv))
    result=dict(scope="DIAGNOSTIC_ONLY",source=digest(source),origin=meta["sha256"],
                command=meta["compile_command"],model=None,build=None,rows=[],stage=1,final=False,info=ar_info(ctx))
    phase["tap"]=result
    result["build"]=ar_call(sub,cmd,900,ctx.repo)
    identity()
    if result["build"][2]!=0:
        return
    sub.env=isolated
    result["stage"]=2
    measured=digest(read(observed,768<<20))
    check(measured!=meta["sha256"],"an-binding")
    result["model"]=measured
    records={p["id"]:p for p in phase["extra"]}
    keys={p["id"]:p for p in plan(pins)[1]}
    for k in pins["aq_observe"]:
        r=records[k]
        slot=keys[k]["slot"]
        if r["driver_rc"] not in (0,1) or not r["rvfi"]:
            continue
        result["stage"]=3
        folder=sub.temp/("case-%03d"%slot)
        folder.mkdir(mode=0o700)
        name=r["key"]+".elf"
        original=ctx.temp/"sealed-cold"/"0"/r["key"]/name
        oldrv=ctx.temp/"sealed-cold"/"1"/r["key"]/"trace_rvfi_hart_00.dasm"
        data=read(original)
        check(digest(data)==r["elf"]==r["imported"] and r["model"]==meta["sha256"]
              and r["source"]==keys[k]["source"] and digest(read(oldrv,64<<20))==r["rvfi"],"an-binding")
        elf=folder/name
        build_add.write_once(elf,data)
        check(digest(read(observed,768<<20))==measured,"an-binding")
        args=[observed,"--seed","1","+debug_disable=1",elf,"+tb_performance_mode",
              "+UVM_VERBOSITY=UVM_NONE","+elf_file="+str(elf),"+core_name=cv32a6",
              "+signature=signature_output","+UVM_TESTNAME=uvmt_cva6_firmware_test_c",
              "+report_file=testharness.log.yaml","+tohost_addr=%x"%r["tohost"]]
        result["stage"]=4
        call=ar_call(sub,args,530,folder)
        check(read(original)==read(elf)==data and digest(read(observed,768<<20))==measured
              and digest(read(oldrv,64<<20))==r["rvfi"],"an-binding")
        result["stage"]=5
        local=folder/"trace_rvfi_hart_00.dasm"
        fingerprint=digest(read(local,64<<20)) if local.is_file() else None
        same=fingerprint==r["rvfi"] and call[2]==r["driver_rc"]
        row=dict(slot=slot,elf=digest(data),base=r["rvfi"],rvfi=fingerprint,call=call,same=same,channels=[])
        shadow=next(a for a in phase["shadow"] if a["slot"]==slot)
        prior_trace=read(ctx.temp/("shadow-%03d"%slot)/"sail.trace",128<<20)
        check(digest(prior_trace)==shadow["file"] and shadow["input"]==r["intermediate"]
              and shadow["rc"]==0 and shadow["sig"]==r["signature"],"an-binding")
        row["reference"]=ar_history(prior_trace,slot)
        if same:
            aw=[]
            for j,(_,_,fields) in enumerate(ar_channels()):
                raw=read(folder/("channel%d.hex"%j),16<<20,empty=True)
                seq=ar_parse(raw,1+len(fields.split()))
                if j==7:
                    aw=[r[0] for r in seq if r[1]==0]
                view=ar_select(j,seq,slot)
                if j==8 and slot in (232,233) and aw:
                    view=[r for r in seq if any(0<=r[0]-x<=256 for x in aw[:24])][:72]
                row["channels"].append([digest(raw),len(seq),view])
        result["rows"].append(row)
    result["stage"]=6
    identity()
    check(digest(read(observed,768<<20))==measured,"an-binding")
    result["final"]=len(result["rows"])==len(pins["aq_observe"])


def ar_validate(phase,pins):
    from publish import number
    def need(z):
        check(z,"an-binding")
    def command(a):
        need(type(a) is list and len(a)==5 and suite.fp(a[0]) and suite.fp(a[1]) and
             number(a[2],-127,255) and number(a[3],0,18000000) and number(a[4],0,65535))
    v=phase["tap"]
    if v is None:
        return
    need(type(v) is dict and set(v)==set("scope source origin command model build rows stage final info".split())
         and v["scope"]=="DIAGNOSTIC_ONLY" and v["source"]==pins["ar_probe"]==digest(ar_source())
         and suite.fp(v["origin"]) and suite.fp(v["command"])
         and v["origin"]==phase["base"]["hashes"]["model"] and v["command"]==phase["base"]["hashes"]["build_cmd"]
         and type(v["rows"]) is list and number(v["stage"],1,6) and type(v["final"]) is bool)
    info=v["info"]
    need(type(info) is list and len(info)==5 and type(info[3]) is list and len(info[3])==15
         and all(x is None or number(x) for x in info[3]) and type(info[4]) is list and len(info[4])==7
         and all(t is None or type(t) is list and len(t)==3 and all(number(x,0,99999) for x in t) for t in info[4]))
    for rec in info[:3]:
        command(rec)
    if v["build"] is not None:
        command(v["build"])
    if v["model"] is None:
        need(not v["rows"] and not v["final"] and v["stage"]<=2)
        return
    need(suite.fp(v["model"]) and v["model"]!=v["origin"] and v["build"][2]==0 and v["stage"]>=2)
    byid={r["id"]:r for r in phase["extra"]}
    keys={r["id"]:r for r in plan(pins)[1]}
    wanted=[k for k in pins["aq_observe"] if byid[k]["driver_rc"] in (0,1) and byid[k]["rvfi"]]
    need(len(v["rows"])<=len(wanted) and (not v["final"] or
         len(v["rows"])==len(wanted)==len(pins["aq_observe"]) and v["stage"]==6))
    for k,r in zip(wanted,v["rows"]):
        src=byid[k]
        need(type(r) is dict and set(r)==set("slot elf base rvfi call same channels reference".split())
             and type(r["slot"]) is int and r["slot"]==keys[k]["slot"]
             and r["elf"]==src["elf"]==src["imported"] and r["base"]==src["rvfi"]
             and src["model"]==v["origin"] and src["source"]==keys[k]["source"]
             and type(r["channels"]) is list and (r["rvfi"] is None or suite.fp(r["rvfi"])))
        command(r["call"])
        ref=r["reference"]
        sh=next(q for q in phase["shadow"] if q["slot"]==r["slot"])
        need(type(ref) is list and len(ref)==4 and ref[0]==sh["file"] and sh["rc"]==0
             and sh["sig"]==src["signature"] and sh["input"]==src["intermediate"]
             and number(ref[1]) and number(ref[2]) and type(ref[3]) is list and len(ref[3])<=12)
        for z in ref[3]:
            need(type(z) is list and len(z)==37 and all(i is None or number(i) for i in z)
                 and all(number(i) for i in z[:5]) and z[4] in (0,1,3)
                 and all((z[i] is None and z[i+1] is None) or (number(z[i],1,z[0]-1)
                     and number(z[i+1])) for i in range(5,37,2)))
        need(r["same"] is (r["rvfi"]==r["base"] and r["call"][2]==src["driver_rc"])
             and len(r["channels"])==(len(ar_channels()) if r["same"] else 0))
        for j,c in enumerate(r["channels"]):
            need(type(c) is list and len(c)==3 and suite.fp(c[0]) and number(c[1],0,4096)
                 and type(c[2]) is list and len(c[2])<=min(c[1],256 if j==2 else 72))
            prev=-1
            for z in c[2]:
                need(type(z) is list and len(z)==1+len(ar_channels()[j][2].split()) and
                     all(number(i,0,2**64-1) for i in z) and prev<z[0]<=0xffffffff)
                prev=z[0]

def ar_history(raw,slot):
    import io
    # Last explicit CSR write BEFORE each selected instruction; no inferred reset values.
    instant=re.compile(r"(?i)\b(?:0x)?(?:00000000)?([0-9a-f]{8})\b\s*[: ]?\s*[\[(]?(?:0x)?(?:00000000)?([0-9a-f]{4,8})\b")
    mode=re.compile(r"(?i)(?:[\[(]|\s)([MSU])(?:[\]) :]|$)")
    csr=re.compile(r"CSR \S+ \(0x([a-fA-F0-9]{3})\) <- 0x([a-fA-F0-9]{1,16})")
    names=[0x300,0x100,0x180,0x344,0x304,0x303,0x3a0,0x3a1,*range(0x3b0,0x3b8)]
    last={}
    pos=hits=0
    rows=[]
    for n,line in enumerate(io.StringIO(raw.decode("utf-8","replace")),1):
        if len(line)>1024:
            continue
        j=csr.fullmatch(line.strip())
        if j:
            hits+=1
            key=int(j[1],16)
            if key in names:
                last[key]=[n,int(j[2],16)&0xffffffff]
            continue
        m=instant.search(line)
        if not m:
            continue
        p=mode.search(line[:m.start()])
        if not p:
            continue
        pc,w=int(m[1],16),int(m[2],16)
        pos+=1
        if len(rows)>=12:
            continue
        if ((slot<=139 and w&127==47) or (slot==233 and pc==0x80000360) or
            (slot>=227 and (0x80009000<=pc<0x80009010 or 0x80009418<=pc<0x80009428 or 0x80005010<=pc<0x80005020))
            or pc in {145:(0x80002200,),146:(0x80000d28,),184:(0x80000340,0x80000344),
                       158:(0x80002588,0x8000258c),159:(0x80002b64,)}.get(slot,())):
            rows.append([n,pos,pc,w,{"M":3,"S":1,"U":0}[p[1].upper()],
                         *[i for c in names for i in last.get(c,[None,None])]])
    return [digest(raw),pos,hits,rows]

def ar_jsonc(text):
    # Remove comments outside quoted strings. Require a single complete JSON object.
    tokens=re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*.*?\*/',re.S)
    stripped=tokens.sub(lambda m:" " if m[0].startswith("/") else m[0],text)
    direct=ar_inspect(text)
    plain=ar_inspect(stripped)
    return [int(stripped!=text),direct[0],*plain]


def ar_info(ctx):
    sub=copy.copy(ctx)
    sub.calls=[]
    sub.temp=ctx.temp/"metadata"
    sub.temp.mkdir(mode=0o700)
    sub.env=dict(ctx.env,TMPDIR=str(sub.temp))
    check(ctx.sail.resolve(strict=True)==ctx.actual["sail"][1] and
          digest(read(ctx.actual["sail"][1],512<<20))==SAIL_EXECUTABLE,"tool-drift")
    stamp,data=ar_cli(sub,["--rv32","--print-default-config"])
    note,cli=ar_cli(sub,["--build-info"])
    validity,_=ar_cli(sub,["--rv32","--validate-config"])
    mask=[]
    for field in ("Sail RISC-V release","Sail","C++ compiler","CLI11","ELFIO","JSONCONS","ASIO"):
        line=next((x for x in cli.splitlines() if x.startswith(field+":")),None)
        ver=re.search(r"(?<!\d)(\d{1,5})\.(\d{1,5})(?:\.(\d{1,5}))?(?!\d)",line or "")
        mask.append([int(v or 0) for v in ver.groups()] if ver else None)
    check(digest(read(ctx.actual["sail"][1],512<<20))==SAIL_EXECUTABLE,"tool-drift")
    return [stamp,note,validity,ar_jsonc(data),mask]

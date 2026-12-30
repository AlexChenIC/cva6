# SPDX-License-Identifier: Apache-2.0
"""Bounded RV32I extension. The original ADD and its separate control remain the joint gate."""
import copy
import re
import subprocess
import time
from pathlib import Path
from checks import ID, MARCH, NEG, TARGET, MODE, Reject, check, digest, read

BRANCH=("beq","bne",None,None,"blt","bge","bltu","bgeu")
LOAD=("lb","lh","lw",None,"lbu","lhu")
STORE=("sb","sh","sw")
ALU=("add","sll","slt","sltu","xor","srl","or","and")
OPS=set(ALU)|{("sltiu" if k=="sltu" else k+"i") for k in ALU}|set(BRANCH)|set(LOAD)|set(STORE)|{
    "sub","sra","srai","lui","auipc","jal","jalr","fence","nop"}
OPS.remove(None)
FENCE=(0x0ff0000f,0x0330000f,0x8330000f,0x0331000f,0x0330008f,0x1330000f,
       0x8110000f,0x0031000f,0x0301000f,0x0030008f,0x0300008f,0x0020000f,0x0200000f)


def check_plan(lock):
    plan=lock["rv32i"]
    check(len(plan)==39 and plan[0]["id"]==ID and {v["op"] for v in plan}==OPS,"i-plan")
    for p in plan:
        check(p["id"]=="rv32i/I/I-"+p["op"]+"-00.S" and p["checkpoints"]>0
              and p["applicable"] is True and lock["members"]["tests/"+p["id"]]==p["source"],"i-plan")
    check({n for n in lock["members"] if n.startswith("tests/rv32i/I/")}==
          {"tests/"+p["id"] for p in plan},"i-plan")
    return plan


def encoding(op,line):
    # Compare operand bits too. For PC-relative transfers, the linker resolves the
    # displacement; retirement must match the entire linked word at that exact PC.
    line=re.sub(r"^\d+:\s*","",line.strip().split("#")[0]).strip()
    if op=="nop":
        check(line=="nop","i-asm")
        return 0xffffffff,0x13
    check(line.startswith(op+" "),"i-asm")
    args=line[len(op):].strip()
    def reg(x):
        check(re.fullmatch(r"x(?:[0-9]|[12][0-9]|3[01])",x),"i-reg")
        return int(x[1:])
    a=[x.strip() for x in args.split(",")]
    first=reg(a[0])
    if op=="jal":
        return 0xfff,0x6f|first<<7
    if op in BRANCH:
        return 0x1fff07f,0x63|BRANCH.index(op)<<12|first<<15|reg(a[1])<<20
    if op in LOAD+STORE:
        m=re.fullmatch(r"(-?\d+)\((x\d+)\)",a[1])
        check(m is not None,"i-asm")
        imm=int(m[1]) & 4095
        rs=reg(m[2])<<15
        if op in LOAD:
            word=3|first<<7|LOAD.index(op)<<12|rs|imm<<20
        else:
            word=0x23|(imm&31)<<7|STORE.index(op)<<12|rs|first<<20|(imm>>5)<<25
    elif op in ("lui","auipc"):
        word=(0x37 if op=="lui" else 0x17)|first<<7|(int(a[1],0)&0xfffff)<<12
    else:
        regop=op in ALU+("sub","sra")
        funct=0 if op=="jalr" else 3 if op=="sltiu" else ALU.index({"sra":"srl","sub":"add"}.get(op if regop else op[:-1],op if regop else op[:-1]))
        value=reg(a[2]) if regop else int(a[2],0)&4095
        high=0x40000000 if op in ("sub","sra","srai") else 0
        word=(0x33 if regop else 0x67 if op=="jalr" else 0x13)|first<<7|funct<<12|reg(a[1])<<15|value<<20|high
    return 0xffffffff,word


def labels(data,p):
    check(len(data)==p["bytes"] and digest(data)==p["source"],"i-source")
    body=data.decode("utf8").split("RVTEST_CODE_END")[0]
    check("# REQUIRED_EXTENSIONS: ['I']\n# params:\n#   MXLEN: 32\n# MARCH: "+MARCH+"\n" in body
          and "#define SIGUPD_COUNT "+str(p["sigupd"])+"\n" in body,"i-config")
    op=p["op"]
    names=list(re.finditer(r"^(I_"+op+r"_cg_\w+):\n",body,re.M))
    need=[m[1] for m in names]
    check(len(set(need))==len(names)==p["labels"] and
          digest(("\n".join(need)+"\n").encode())==p["label_digest"],"i-labels")
    points={}
    for i,m in enumerate(names):
        if op=="fence":
            start,end=(0,1,2,3,7,13)[i:i+2]
            for j in range(start,end):
                points[m[1],4*(j-start)]=(0xffffffff,FENCE[j])
        else:
            line=next(x for x in body[m.end():].splitlines() if x.strip() and not x.lstrip().startswith("#"))
            points[m[1],0]=encoding(op,line)
    check(len(points)==p["checkpoints"],"i-checkpoints")
    return points


def case_key(op,sha):
    return "al04-"+op+"-"+sha[:12]


def fp(s):
    return type(s) is str and bool(re.fullmatch("[a-f0-9]{64}",s))


DIGESTS=("elf","model","imported","after","manifest","model_after","run_manifest","process","stdout",
         "rvfi","dasm","cook_output","report","intermediate","sail_log","signature","results","pc_map","header","profile")
NUMBERS=("words","begin","end","tohost","fromhost","entry","flags","sigoff","retired_pairs","terminal_cycle",
         "terminal_pc","cycles","terminal_writes","entry_count","rvcp_count","retired_labels","terminal_word","ms")
CODES=("sail_rc","driver_rc","cook_rc","decoded","tohost_raw","last_rc")
TAGS={"raw_status":("INCOMPLETE","PASS","FAIL"),"step_status":("pass","fail"),"uart":("PASSED","FAILED"),
      "cook_status":("pass","fail"),"observed_cook_status":("pass","fail","UNKNOWN"),"driver":("SUCCESS","FAILED"),
      "phase":("start","intermediate","sail","selfcheck","import","cook","evidence","verified"),
      "state":("INCOMPLETE","VERIFIED"),"core":("cv32a6",)}
ERRORS=("i-source","i-labels","i-config","i-asm","i-reg","i-checkpoints","i-opcode","i-pc","i-symbol",
        "i-retire","i-signature","i-reference","i-row","i-reconcile","i-plan","i-failed","i-inventory",
        "i-mapping","i-terminal","i-evidence","i-drift","i-profile","i-duplicate","i-incomplete","i-signature-size",
        "signature-bounds","stale-reference","selfcheck-address","input-drift","elf-add-opcode","elf-add-count",
        "driver-exit","driver-banner","second-channel","rvfi-pairs","incomplete-disassembly","rvfi-pc",
        "mixed-hart-mode","retired-opcode","memory-record","tohost-not-final","tohost-store","simulation-manifest",
        "pass-contamination","abnormal-tool-exit","wrong-import","run-drift","manifest-readback","stale-import",
        "model-or-directory","stale-exec","host-error","unknown")
FIXED=("id","key","sha","tree","source","target","march","attempt","run","checkpoints")
FIELDS=set(DIGESTS+NUMBERS+CODES+FIXED+("cause","binding"))|set(TAGS)


def fixed(p,sha,tree,run):
    if "slot" in p:
        import matrix
        return matrix.fixed(p,sha,tree,run)
    return dict(id=p["id"],key=case_key(p["op"],sha),sha=sha,tree=tree,source=p["source"],target=TARGET,
                march=MARCH,attempt=1,run=run,checkpoints=p["checkpoints"])


def bind(r):
    from publish import fingerprint
    return fingerprint({k:v for k,v in r.items() if k!="binding"})


def validate_row(r,p,sha,tree,run,model,profile,header,allowed):
    check(type(r) is dict and set(r)==FIELDS and r["binding"]==bind(r),"i-row")
    for k,v in fixed(p,sha,tree,run).items():
        check(type(r[k]) is type(v) and r[k]==v,"i-row")
    ok=r["state"]=="VERIFIED"
    check(r["state"] in TAGS["state"] and r["phase"] in TAGS["phase"] and r["raw_status"] in TAGS["raw_status"]
          and (r["phase"]=="verified")==ok and r["cause"] in (("none",) if ok else allowed)
          and (r["raw_status"]=="PASS")==ok,"i-row")
    for k in DIGESTS:
        check(fp(r[k]) or (not ok and r[k] is None),"i-row")
    for k in NUMBERS+CODES:
        check((not ok and r[k] is None) or (type(r[k]) is int and (-255 if k in CODES else 0)<=r[k]<=0xffffffff),"i-row")
    for k,v in TAGS.items():
        check((not ok and r[k] is None) or r[k] in v,"i-row")
    if not ok:
        return False
    check(r["model"]==model==r["model_after"] and r["imported"]==r["elf"]==r["after"]
          and r["elf"]!=r["intermediate"] and r["profile"]==profile and r["header"]==header,"i-profile")
    check(r["sail_rc"]==0 and r["words"]>0 and r["flags"] in (0,1)
          and r["entry"]==0x80000000<r["begin"]<r["end"]<=r["tohost"]<r["fromhost"]<0xc0000000
          and r["tohost"]+8==r["fromhost"] and r["end"]-r["begin"]==4*r["words"] and r["sigoff"]>0,
          "i-reference")
    check(r["entry_count"]==r["rvcp_count"]==r["terminal_writes"]==r["tohost_raw"]==1
          and r["decoded"]==r["driver_rc"]==r["cook_rc"]==r["last_rc"]==0 and r["driver"]=="SUCCESS"
          and r["uart"]=="PASSED" and r["observed_cook_status"]==r["cook_status"]==r["step_status"]=="pass"
          and r["core"]=="cv32a6" and r["terminal_word"]==0x0012a023 and r["terminal_pc"]>=r["entry"]
          and r["cycles"]>=r["terminal_cycle"]>0 and r["retired_pairs"]>=r["retired_labels"]==r["checkpoints"],
          "i-evidence")
    return True


def verify_extension(d,lock,ok,allowed):
    plan=check_plan(lock)
    rows=d["rv32i"]
    check(type(rows) is list and len(rows)<=38 and (not ok or len(rows)==38),"i-reconcile")
    if not rows:
        return
    from profile_emit import HEADER
    from publish import fingerprint
    model=d["hashes"]["model"]
    check(fp(model) and len(d["cases"])==2 and d["stage"] in ("dut","post","complete"),"i-incomplete")
    from checks import finish
    finish(d["cases"])
    elfs={r["elf"] for r in d["cases"]}
    for p,r in zip(plan[1:],rows):
        result=validate_row(r,p,d["sha"],d["tree"],d["run"],model,fingerprint(lock["profile"]),HEADER,allowed)
        if result:
            check(r["elf"] not in elfs,"i-duplicate")
            elfs.add(r["elf"])
        check(result or not ok,"i-incomplete")
    if ok:
        check(len(elfs)==40,"i-inventory")


def run(ctx,data,template):
    import os
    from build_add import build
    from simulate import one
    from publish import reason, REASONS, fingerprint
    from profile_emit import HEADER
    plan=check_plan(ctx.lock)
    base=ctx.repo/"build"/TARGET
    model=base/"elab"/MODE/"Variane_testharness"
    keys=[r["key"] for r in ctx.record["cases"]]
    records=ctx.record["rv32i"]=[]
    run_id=int(os.environ["RUN_ID"])
    failed=False
    for p in plan[1:]:
        sub=copy.copy(ctx)
        sub.temp=ctx.temp/("case-"+p["op"])
        sub.temp.mkdir()
        sub.record={"model":ctx.record["model"],"cases":[]}
        row=dict.fromkeys(FIELDS)
        row.update(fixed(p,ctx.sha,ctx.tree,run_id),phase="start",state="INCOMPLETE",raw_status="INCOMPLETE")
        records.append(row)
        sub.row=row
        before=time.monotonic()
        try:
            item,meta,points=build(sub,data,template,p)
            row.update(phase="import")
            key=one(sub,model,item,0,meta,points,None,p)
            keys.append(key)
            check(row["raw_status"]=="PASS","i-evidence")
            row.update(phase="verified",state="VERIFIED",cause="none",last_rc=sub.calls[-1]["rc"],
                       ms=int((time.monotonic()-before)*1000))
            row["binding"]=bind(row)
            validate_row(row,p,ctx.sha,ctx.tree,run_id,ctx.record["model"]["sha256"],
                         fingerprint(ctx.lock["profile"]),HEADER,REASONS[1:])
        except Exception as fault:
            failed=True
            row.update(state="INCOMPLETE",cause=reason(fault),last_rc=sub.calls[-1].get("rc"),
                       ms=int((time.monotonic()-before)*1000))
            if row["phase"]=="verified":
                row.update(phase="evidence")
            if row["raw_status"]=="PASS":
                row["raw_status"]="INCOMPLETE"
            row["binding"]=bind(row)
            if isinstance(fault,(TimeoutError,subprocess.TimeoutExpired)) or str(fault)=="deadline":
                raise
    ctx.step="i-check"
    check(not failed,"i-failed")
    check(len(set(keys))==len(keys)==40 and len(records)==38,"i-inventory")
    for folder in (base/"compile",base/"simulation"/MODE):
        check(sorted(x.name for x in folder.iterdir())==sorted(keys),"i-inventory")
    for row in ctx.record["cases"]+records:
        copied=base/"compile"/row["key"]/(row["key"]+".elf")
        check(digest(read(copied))==row["elf"],"i-drift")
    check(digest(read(model,768<<20))==ctx.record["model"]["sha256"],"i-drift")

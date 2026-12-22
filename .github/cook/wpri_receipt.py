# SPDX-License-Identifier: Apache-2.0
"""Only a canonical typed receipt may cross the runner boundary."""
import json
import os
from pathlib import Path
import re
import stat
import sys
sys.path.insert(0,str(Path(__file__).resolve().parent))
import wpri_diag as w

need=w.require
H="sha256"
STAGES=("HOST","MODULES","SYSTEM","PYTHON","PATCHES","GCC13","GCC15","VERILATOR",
        "SPIKE","CONFIG","MODEL","CASES","FINAL")
REASONS=("NONE","TOOLS","TIMEOUT","IDENTITY","COMPILE","ELF","RUNTIME","TRACE",
         "COOK","MISSING","INCONSISTENT","EXCEPTION")
SCOPE="ENGINEERING_DIAGNOSTIC"
TOOLS=("model","config","cook","compiler","crt","verilator","spike","build","link","elab",
       "objects","submodules","packages","tools","spec","testlist","system","prepared")
FILES={"input":"input.S","elf":str(w.TEST+"/"+w.ELF.name),"rvfi":"single/"+w.RAW,
       "runner":"single/testharness.log","single":"single/cook_report.yml",
       "batch":"group/cook_report.yml","unit":w.TEST+"/cook_report.yml",
       "list":w.GROUP.name+"/cook_report.yml","before":"before.json","after":"after.json",
       "trace":"trace.json","seal":"sealed.json"}
for phase in ("batch","compile"):
    for ext in ("argv.json","exit.json","stdout","stderr"):
        FILES[phase+"_"+ext.split(".")[0]]=phase+"."+ext
STREAMS={k for k in FILES if k.endswith(("_stdout","_stderr"))}
SIZE=65536
EMPTY=w.sha(b"")


def integer(x,n=0,m=2**32-1):
    need(type(x) is int and n<=x<=m,"integer")


def token(x,allowed):
    need(type(x) is str and x in allowed,"enum")


def hexd(x,length=64):
    need(type(x) is str and re.fullmatch("[a-f0-9]{"+str(length)+"}",x) and len(set(x))>1,"hex")


def exact(obj,keys):
    need(type(obj) is dict and set(obj)==set(keys),"keys")


def encode(obj):
    return json.dumps(obj,sort_keys=True,allow_nan=False,separators=(",",":")).encode("ascii")


def validate(r):
    exact(r,"schema scope run attempt launcher launcher_tree dut tree target id stage status reason exit "
          "tools evidence_sha256 disk_start disk_min cases".split())
    w.fields(r,schema=1,scope=SCOPE,attempt=1,dut=w.D,tree=w.TREE,target=w.TARGET,id=w.CASE)
    integer(r["run"],1,2**63-1)
    hexd(r["launcher"],40)
    hexd(r["launcher_tree"],40)
    need(r["launcher"]!=w.D and r["launcher_tree"]!=w.TREE,"launcher")
    token(r["stage"],STAGES)
    token(r["reason"],REASONS)
    token(r["status"],("COMPLETE","INCOMPLETE"))
    integer(r["exit"],0,255)
    for k in ("disk_min","disk_start"):
        if r[k] is not None:
            integer(r[k],0,2**53-1)
    if r["tools"] is not None:
        exact(r["tools"],TOOLS)
        for h in r["tools"].values():
            hexd(h)
        need(r["tools"]["testlist"]==w.LIST_HASH,"testlist")
    if r["evidence_sha256"] is not None:
        hexd(r["evidence_sha256"])
    exact(r["cases"],"ABN")
    stopped=False
    elfs=set()
    for c in "ABN":
        q=r["cases"][c]
        exact(q,("phase","program","diagnostic","decoded","cycles","cook","process","files","trace"))
        token(q["phase"],("NOT_RUN","PREPARE","COMPILE","RUN","CHECK","OBSERVED","UNKNOWN"))
        token(q["program"],("NOT_RUN","FAILED","SUCCESS","UNKNOWN"))
        token(q["diagnostic"],("UNVERIFIED","EXPECTED"))
        for k,m in (("cycles",2**63-1),("decoded",2**32-1),("cook",255),("process",255)):
            if q[k] is not None:
                integer(q[k],1 if k=="cycles" else 0,m)
        if stopped:
            need(q["phase"]=="NOT_RUN","nonserial")
        if q["phase"]!="OBSERVED":
            stopped=True
            need(q["diagnostic"]=="UNVERIFIED" and q["files"] is None and q["trace"] is None,"partial")
            if q["phase"] in ("NOT_RUN","PREPARE","COMPILE"):
                need(q["program"]=="NOT_RUN" and all(q[k] is None for k in ("cycles","decoded","cook","process")),"not_run")
            if q["program"] in ("SUCCESS","FAILED"):
                need(q["decoded"] is not None and q["cycles"] is not None,"terminal")
            continue
        need(r["tools"] and r["evidence_sha256"],"missing_common")
        fail=c!="B"
        w.fields(q,diagnostic="EXPECTED",program="FAILED" if fail else "SUCCESS",
                 decoded=dict(A=1337,B=0,N=1)[c],cook=int(fail),process=dict(A=57,B=None,N=1)[c])
        integer(q["cycles"],1,2**63-1)
        need(c!="A" or q["cycles"]==1952,"cycles")
        exact(q["files"],FILES)
        for k,item in q["files"].items():
            exact(item,("bytes",H))
            integer(item["bytes"],0 if k in STREAMS else 1,2**40)
            hexd(item[H])
            need((item["bytes"]==0)==(item[H]==EMPTY),"empty")
        f=q["files"]
        need(f["input"][H]==w.INPUT[c] and f["before"]==f["after"],"changed")
        need(c!="A" or (f["elf"][H]==w.ORIGINAL and f["elf"]["bytes"]==50488),"A_ELF")
        need(f["elf"][H] not in elfs,"reused")
        elfs.add(f["elf"][H])
        t=q["trace"]
        exact(t,("before","after","first","raw","decoded","return_value","masks","traps","negative_taken"))
        for k in ("before","after","masks"):
            need(type(t[k]) is list and len(t[k])==(1 if k=="masks" and c=="N" else 2),"registers")
            for number in t[k]:
                integer(number)
        integer(t["first"])
        w.fields(t,raw=q["decoded"]*2+1,decoded=q["decoded"],return_value=int(c=="N"),
                 masks=[0] if c=="N" else [0,0],negative_taken=c=="N")
        if c=="A":
            need(t["before"]!=t["after"] and t["after"]==[0,0] and t["first"]==0xffffffe4
                 and encode(t["traps"])==encode([[19,0x80003860]]),"fault")
        else:
            need(t["before"]==t["after"] and t["first"]==((t["before"][0]-28)&0xffffffff)
                 and t["traps"]==[],"saved")
    if r["status"]=="COMPLETE":
        need(not stopped and r["stage"]=="FINAL" and r["reason"]=="NONE" and r["exit"]==0
             and r["disk_start"] and r["disk_min"] is not None,"false_completion")
    else:
        need(r["reason"]!="NONE" and r["exit"]!=0,"false_success")


def checked(data):
    need(type(data) is bytes and 0<len(data)<=SIZE,"size")
    w.privacy(data)
    obj=json.loads(data)
    need(encode(obj)==data,"noncanonical")
    validate(obj)
    return obj


def bare(phase="NOT_RUN",program="NOT_RUN"):
    return dict(phase=phase,program=program,diagnostic="UNVERIFIED",decoded=None,cycles=None,
                cook=None,process=None,files=None,trace=None)


def stable(path):
    need(path.is_file() and not path.is_symlink() and path.stat().st_nlink==1,"unsafe_file")
    return w.read(path)


def project(folder,row,c):
    out=bare(row["phase"],row["program"])
    out.update(decoded=row.get("decoded"),cycles=row.get("cycles"),cook=row.get("batch_exit"),
               process=row.get("process"))
    if row["phase"]!="OBSERVED":
        return out
    w.fields(row,diagnostic="EXPECTED",evidence="CAPTURED_LOCAL")
    snap=w.inventory(folder)
    del snap["sealed.json"]
    need(json.loads(stable(folder/"sealed.json"))==snap,"seal")
    files={}
    for k,v in FILES.items():
        b=w.stream(folder/v) if k in STREAMS else stable(folder/v)
        files[k]={H:w.sha(b),"bytes":len(b)}
    for phase in ("compile","batch"):
        code=json.loads(stable(folder/(phase+".exit.json")))["code"]
        need(type(code) is int and code==(0 if phase=="compile" else row["cook"]),"exit_code")
    need(files["elf"][H]==row["elf"] and row["batch_exit"]==row["cook"],"elf_or_exit")
    for p,dst in (("single",w.SIM),("group",w.BATCH),(w.TEST,w.COMP),(w.GROUP.name,w.GROUP)):
        need(w.inventory(folder/p)==w.inventory(folder/"original"/dst),"changed")
    tr=w.trace(c,stable(folder/FILES["rvfi"]).decode())
    need(encode(tr)==encode(json.loads(stable(folder/"trace.json"))),"trace")
    out.update(files=files,trace=json.loads(encode(tr)),diagnostic="EXPECTED")
    return out


def common(out,root,provenance):
    fixed=json.loads(stable(out/"objects.json"))
    need(w.objects(root)==fixed,"object_change")
    refs={"model":w.MODEL,"config":"ci-results/cook-config/environment.yml","cook":"cook.py",
          "compiler":"tools/gcc15/bin/riscv-none-elf-gcc","crt":"verif/tests/custom/common/crt.S",
          "verilator":"tools/verilator-5.050/bin/verilator_bin","spike":"tools/spike/bin/spike-dasm",
          "build":"tools/gcc15/BUILD-INFO.json","link":f"config/target/{w.TARGET}/link.ld",
          "elab":w.ELAB/"cook_report.yml","testlist":w.LIST}
    tools={k:fixed[str(v)] for k,v in refs.items()}
    tools["objects"]=w.digest(out/"objects.json")
    for k,n in dict(submodules="submodules",packages="pip.txt",tools="tools.sha256",spec="spec.json",
                    system="system.tsv",prepared="prepared.diff.sha256").items():
        tools[k]=w.sha(stable(provenance/n))
    return tools


def build(rc):
    env=os.environ
    root=Path("dut")
    launch=Path("launcher")
    out=Path("private/evidence")
    prov=Path("private/provenance")
    L=w.git(launch,"rev-parse","HEAD")
    w.identity(env["GITHUB_REPOSITORY"],env["GITHUB_REF"],env["GITHUB_ACTOR"],env["GITHUB_EVENT_NAME"],
               env["GITHUB_RUN_ATTEMPT"],L,env["WF_SHA"],env["SELECTED"],
               w.git(launch,"show","-s","--format=%P","HEAD"),w.git(root,"rev-parse","HEAD^{tree}"))
    need(L==env["GITHUB_SHA"] and w.git(root,"rev-parse","HEAD")==w.D,"version")
    stage=stable(Path("private/stage")).decode().strip()
    token(stage,STAGES)
    r=dict(schema=1,scope=SCOPE,run=int(env["GITHUB_RUN_ID"]),attempt=1,launcher=L,
           launcher_tree=w.git(launch,"rev-parse","HEAD^{tree}"),dut=w.D,tree=w.TREE,target=w.TARGET,id=w.CASE,
           stage=stage,status="INCOMPLETE",reason="TOOLS",exit=rc,tools=None,evidence_sha256=None,
           disk_start=None,disk_min=None,cases={c:bare() for c in "ABN"})
    disk=prov/"available.tsv"
    if disk.is_file():
        free=[int(x.split()[1]) for x in stable(disk).decode().splitlines() if len(x.split())==2]
        if free:
            r.update(disk_start=free[0],disk_min=min(free))
    if rc in (124,137):
        r.update(reason="TIMEOUT")
    if not (out/"diagnostic.json").exists():
        need(rc!=0,"missing_record")
        if stage in ("MODEL","CASES","FINAL"):
            r["cases"]["A"]=bare("UNKNOWN","UNKNOWN")
        return r
    record=json.loads(stable(out/"diagnostic.json"))
    w.fields(record,scope=SCOPE,case=w.CASE,launcher=L,run=str(r["run"]),attempt="1",
             dut=w.D,tree=w.TREE,launcher_tree=r["launcher_tree"])
    real=w.inventory(out)
    del real["manifest.json"]
    need(real==json.loads(stable(out/"manifest.json")),"private_manifest")
    r["evidence_sha256"]=w.digest(out/"manifest.json")
    if (out/"objects.json").is_file():
        r["tools"]=common(out,root,prov)
    exact(record["results"],"ABN")
    for c in "ABN":
        r["cases"][c]=project(out/c,record["results"][c],c)
    if not rc:
        w.fields(record,status="INDEPENDENT_REVIEW_REQUIRED")
        r.update(reason="NONE",status="COMPLETE")
    elif r["reason"]!="TIMEOUT":
        err=record.get("stop")
        r["reason"]={"original_elf":"ELF","elf_format":"ELF","compile":"COMPILE",
                     "TimeoutExpired":"TIMEOUT","FileNotFoundError":"MISSING","empty_or_special":"MISSING",
                     "missing_stream":"MISSING","missing_trace":"TRACE","partial_trace":"TRACE",
                     "terminal":"RUNTIME","infrastructure":"RUNTIME","cook_infrastructure":"COOK",
                     "batch_exit":"COOK","build":"TOOLS","original_fault":"TRACE","callee_save":"TRACE",
                     "negative_branch":"TRACE","raw_host":"TRACE","checkout":"IDENTITY",
                     "subprocess":"TOOLS"}.get(err,"INCONSISTENT")
    return r


def emit(folder,r):
    data=encode(r)
    checked(data)
    folder.mkdir(mode=0o700)
    path=folder/"receipt.json"
    with path.open("xb") as f:
        f.write(data)
    need(not folder.is_symlink() and list(folder.iterdir())==[path],"export_set")
    need(stable(path)==data and checked(data)==r,"readback")


if __name__=="__main__":
    emit(Path("release"),build(int(sys.argv[1])))

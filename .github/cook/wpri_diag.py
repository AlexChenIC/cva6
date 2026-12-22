# SPDX-License-Identifier: Apache-2.0
"""Single-target engineering experiment. Nothing here issues acceptance."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

D = "12a9aeaf78a0fed077862faf6b1aadd7a7b6bd14"
TREE = "cd75e2d44df62a3547e5e6c630a1708df01ce0f4"
TARGET = "fpga_linux_cv32a6"
TEST = "mstatus_wpri_0"
ISA = "rv32imac_zicsr_zbkb_zifencei"
CASE = TARGET + "/base_csr/mstatus_wpri/0"
BRANCH = "refs/heads/jchen/ci/stage3-p01-axi24-wpri-diagnostics"
FLOW = ".github/workflows/cook-axi24-hello.yml"
SOURCE = Path("verif/tests/custom/CSR/mstatus_wpri.S")
LIST = Path("ci-results", "thales-"+TARGET, "testlists/base_csr-diagnostic.yaml")
BASE = Path("build", TARGET)
MODE = "sim_rtl_verilator_testharness"
ELAB = BASE/"elab"/MODE
MODEL = ELAB/"Variane_testharness"
COMP = BASE/"compile"/TEST
ELF = COMP/(TEST+".elf")
SIM = BASE/"simulation"/MODE/TEST
BATCH = BASE/"simulation"/"testharness_verilator_base_csr-diagnostic"
GROUP = BASE/"compile"/LIST.stem
RAW = "trace_rvfi_hart_00.dasm"
INPUT = {
    "A":"b77d2193a07a734396751ab925ec3fb15ff8d8af563934abd1d5b92be4c73208",
    "B":"6a06b0064c8c2ea7baf72ec50f4996d28580ded526e1306bc0419cb8b202da68",
    "N":"e4aaa97055969dc75db7bcdd280c6c767634f3829efa24b177152057e83aa589",
}
ORIGINAL = "7172eb6e954a05f5274c096ac9af23219b4f49bbe7ddab11ff048237206c8e05"
LIST_HASH = "eb7af9fda176d7328e92ab5111f7caa0fc8212ecb3b352f83be8afa4b0322ba0"
LIMIT = 16 * 1024**2
BAD = re.compile(r"timed out|\btime[- ]?out\b|segmentation fault|aborted|traceback|failed to (?:open|load)|cannot (?:open|load)|no such file|killed|%error|assertion failed|fatal|UVM_ERROR|core dumped",re.I)


def require(ok, code):
    if not ok:
        raise ValueError(code)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    require(stat.S_ISREG(path.lstat().st_mode) and path.stat().st_size>0,"empty_or_special")
    return path.read_bytes()


def digest(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size,"file")
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def save(p, data):
    with p.open("x") as f:
        json.dump(data,f,sort_keys=True,indent=2)


def identity(repo, ref, actor, event, attempt, launcher, workflow, target, parent, tree):
    require((repo,ref,actor,event,attempt,target)==
            ("AlexChenIC/cva6",BRANCH,"AlexChenIC","workflow_dispatch","1",TARGET),"dispatch")
    require(re.fullmatch("[0-9a-f]{40}",launcher) and launcher==workflow and launcher!=D,"launcher")
    require(parent==D and tree==TREE,"parent_tree")


def derive(a):
    require(sha(a)==INPUT["A"],"original_source")
    b=a
    for old,new in ((b"csrr s0, mstatus",b"csrr a2, mstatus"),
                    (b"csrw mstatus, s0",b"csrw mstatus, a2"),
                    (b"csrr s1, mstatush",b"csrr a3, mstatush"),
                    (b"csrw mstatush, s1",b"csrw mstatush, a3")):
        require(b.count(old)==1,"source_anchor")
        b=b.replace(old,new)
    branch=b"    bnez t1, fail_mstatus\n"
    require(b.count(branch)==1,"negative_anchor")
    n=b.replace(branch,b"    xori t1, t1, 1   # NEGATIVE ONLY: require masked result 1 instead of 0\n"+branch)
    result=dict(A=a,B=b,N=n)
    require({k:sha(v) for k,v in result.items()}==INPUT,"variant")
    return result


def privacy(data):
    require(0<len(data)<=LIMIT,"size")
    require(not re.search(rb"(?:^|[\0\s\"'=:(])/(?:[A-Za-z0-9_.-]+/)+|[A-Za-z]:[\\/]|-----BEGIN |gh[pousr]_|github_pat_|authorization:|bearer |x-access-token|AKIA[0-9A-Z]{16}",data,re.I),"sensitive")
    # Necessary only. Passing a scan never authorizes publication.


def trace(case, data):
    require(data.endswith("\n"),"partial_trace")
    regs, pcs, faults, hosts, masks={},{},[],[],[]
    entry=leave=first=ret=None
    order=[]
    csrs=[]
    writes=[]
    resume=None
    pair=None
    last=-1
    for line in data.splitlines():
        h=re.fullmatch(r"\s*(\d+) \| core\s+0: 0x(\w+) \(0x(\w+)\) DASM\((\w+)\)",line)
        if h:
            require(pair is None and int(h[1])>=last and h[3]==h[4],"cycle_pair")
            last=int(h[1])
            pair=(int(h[2],16),int(h[3],16))
            continue
        trap=re.fullmatch(r"(\w*) exception @ 0x(\w+) \(0x(\w+)\)",line)
        if trap:
            require(pair is None and leave is not None and first is not None,"trap_order")
            # The tracer has no textual label for cause 19. Require the CRT CSR reads.
            require(not trap[1] and int(trap[3],16)==0xfe842703 and not hosts,"trap_cause")
            faults.append(int(trap[2],16))
            continue
        ins=re.fullmatch(r"3 0x([0-9a-fA-F]+) \(0x([0-9a-fA-F]+)\)(.*)",line)
        require(ins and pair,"trace_line")
        pc=int(ins[1],16)
        mask=65535 if len(ins[2])==4 else 0xffffffff
        require(pc==pair[0] and int(ins[2],16)==pair[1]&mask,"pc_instruction")
        pair=None
        if pc==0x80003000:
            require(entry is None,"second_entry")
            entry=[regs[8],regs[9]]
            resume=regs.get(1)
        if entry and leave is None and not 0x80003000<=pc<0x80003060:
            require(resume==pc,"return_pc")
            leave=[regs[8],regs[9]]
            ret=regs[10]
        wr=re.search(r" x\s*(\d+) 0x(\w+)",ins[3])
        if wr:
            regs[int(wr[1])]=int(wr[2],16)
            if faults and int(ins[2],16) in (0x34202573,0x341025f3):
                csrs.append((int(ins[2],16),int(wr[1]),int(wr[2],16)))
        if entry and leave is None:
            order.append(pc)
            if pc==0x80003000 or (pc==0x80003022 and case!="N"):
                index=0 if pc==0x80003000 else 1
                rd=(8 if case=="A" else 12)+index
                require(wr and int(wr[1])==rd and int(ins[2],16)==
                        (0x30002073+(index<<24)+(rd<<7)),"csr_destination")
            if case=="N" and pc==0x8000301e:
                require(wr and int(wr[1])==6 and int(ins[2],16)==0x00134313,"invert_instruction")
            pcs[pc]=regs.get(6)
            if pc in (0x8000301a,0x80003040):
                require(wr and int(wr[1])==6,"mask_write")
                masks.append(regs[6])
        store=re.search(r" mem 0x(\w+) 0x(\w+)$",ins[3])
        if store:
            addr,value=int(store[1],16),int(store[2],16)
            if leave and first is None:
                require(pc==resume and int(ins[2],16)==0xfea42223 and value==ret,"first_store")
                first=addr
            if leave and not faults:
                writes.append(addr)
            if addr==0x80001000:
                require(leave is not None,"early_host")
                require(not faults or len(csrs)==2,"host_order")
                hosts.append(value)
    neg=case=="N"
    require(pair is None and entry and leave and first is not None,"missing_trace")
    require(ret==int(neg) and masks==([0] if neg else [0,0]),"masked_result")
    require(hosts==[{"A":0xa73,"B":1,"N":3}[case]],"raw_host")
    require(writes[:3]==[(entry[0]-x)&0xffffffff for x in (28,20,24)] if case!="A"
            else writes==[0xffffffe4,0xffffffec,0xffffffe8],"stack_writes")
    if case=="A":
        require(entry!=leave and leave==[0,0] and first==0xffffffe4 and
                faults==[0x80003860] and csrs==[(0x34202573,10,19),(0x341025f3,11,0x80003860)],"original_fault")
    else:
        require(entry==leave and first==(entry[0]-28)&0xffffffff and not faults,"callee_save")
    if neg:
        require(order[-5:]==[0x8000301a,0x8000301e,0x80003022,0x80003050,0x80003052]
                and pcs[0x8000301e]==1,"negative_branch")
    return dict(before=entry,after=leave,first=first,raw=hosts[0],decoded=hosts[0]>>1,
                return_value=ret,masks=masks,traps=[[csrs[0][2],csrs[1][2]]] if csrs else [],negative_taken=neg)


def fields(obj, **want):
    for k,v in want.items():
        require(k in obj and type(obj[k]) is type(v) and obj[k]==v,"field_"+k)


def metrics(report):
    rows=report["metrics"]
    out={m["name"]:m for m in rows}
    require(len(rows)==len(out),"duplicate_metric")
    return out


def verdict(case, root, text, sim, batch, rc):
    fail=case!="B"
    state="fail" if fail else "pass"
    word="FAILED" if fail else "SUCCESS"
    decoded={"A":1337,"B":0,"N":1}[case]
    code={"A":57,"N":1,"B":None}[case]
    require(type(rc) is int and rc==int(fail),"batch_exit")
    require(not BAD.search(text+json.dumps([sim,batch])),"infrastructure")
    start="TestHarness initialized; starting execution"
    require(text.count(start)==1 and text.index(start)<text.find("***") and text.count("***")==2
            and text.count("tohost =")==1,"terminal_count")
    end=re.search("^"+re.escape(str(root/ELF))+r" \*\*\* "+word+r" \*\*\* \(tohost = (\d+)\) after (\d+) cycles$",text,re.M)
    require(end and int(end[1])==decoded and int(end[2])>0,"terminal")
    cycles=int(end[2])
    require(case!="A" or cycles==1952,"A_cycles")
    require(re.findall(r"([BR]) Response Errored",text)==(["B","B","B","R"] if case=="A" else []),"response")
    context=dict(target=TARGET,trace_mode="notrace",comp_mode="rtl",tandem_enabled=False)
    for rep in [sim,batch]:
        fields(rep,status=state,fail_kind="test" if fail else None)
        fields(rep["context"],**context)
    fields(sim,recipe="verilator-testharness-run",label="FAIL" if fail else f"{cycles/1000:.2f} kCycles")
    fields(batch,recipe="testharness-run-testlist",label=f"{int(not fail)}/1 PASS")
    fields(sim["context"],test_name=TEST,sim_timeout=500,interactive_gui=False,run_name=None)
    fields(batch["context"],simulator="verilator",testlist=str(root/LIST))
    s,b=metrics(sim),metrics(batch)
    require(set(s)=={"Summary","Generated files","Details"} and set(b)=={"Summary","Test results"},"metrics")
    run="Run "+TEST
    expected=[dict(step="Check prerequisites",message="Prerequisites OK",status="pass")]
    if fail:
        expected.append(dict(step="LAUNCH SIMULATION",message=f"Command failed ({code})",status="fail"))
    marker="failure marker(s): *** FAILED ***" if fail else "TestHarness completed"
    expected.append(dict(step=run,message=TEST+": "+marker,status=state))
    fields(s["Summary"],kind="rows",status=state,data=expected)
    group=[dict(step="Read the testlist",message="1 test(s) to run",status="pass")]
    if fail:
        group.append(dict(step=run,message=TEST+": Returned error",status="fail"))
    group.append(dict(step=run,message="1 test(s) "+("failed" if fail else "passed"),status=state))
    fields(b["Summary"],kind="rows",status=state,data=group)
    fields(b["Test results"],kind="rows",status=state,data=[dict(report=str(root/SIM),status=state,test=TEST)])
    names=[str(SIM/k) for k in ["testharness.log",RAW]]
    if not fail:
        names.append(str(SIM/"spike_dasm.log"))
    fields(s["Generated files"],kind="log",status="pass",data=names)
    details=s["Details"]
    fields(details,status="pass",kind="log")
    tag="[LAUNCH SIMULATION] "
    launch=[l[len(tag):] for l in details["data"] if l.startswith(tag)]
    args=f"{root/MODEL} --seed 1 +debug_disable=1 {root/ELF} +tb_performance_mode +UVM_VERBOSITY=UVM_NONE +elf_file={root/ELF} +core_name=cv32a6 +signature=signature_output +UVM_TESTNAME=uvmt_cva6_firmware_test_c +report_file=testharness.log.yaml +tohost_addr=80001000"
    require(launch==["Set current working directory:",str(root/SIM),"Command launched:",args,"Stdin: Not used"],"launch")
    require(not re.search(r"Command failed|failure marker|TestHarness completed|\*\*\*|timed out",str(details["data"])),"conflict")
    require(("simulation did not pass" in str(details["data"]))==fail,"disassembly")
    if not fail:
        require(details["data"].count(f"[Disassemble rvfi trace] {root}/tools/spike/bin/spike-dasm --isa={ISA}")==1,"dasm_command")
    return dict(program=word,cycles=cycles,decoded=decoded,process=code,cook=rc)


def report(path):
    import yaml
    class Single(yaml.SafeLoader):
        def construct_mapping(self,node,deep=False):
            mapping=super().construct_mapping(node,deep)
            require(len(mapping)==len(node.value),"duplicate_yaml_key")
            return mapping
    return yaml.load(read(path),Loader=Single)


def testlist(root):
    # Reproduce the pinned single-entry serializer without accepting arbitrary YAML.
    raw=read(root/"verif/tests/base_csr.yaml")
    require(sha(raw)=="01fb06f2cf8609a1c30d5e1e31a6a4a225afd00222f0e935c0fd63bccb4b795a","base_csr")
    config,unit=raw.decode().split("testlist:\n")
    lines=config.split("custom_test_config: &custom_test_config\n")[1].splitlines()
    result=["testlist:","- "+lines[0].strip()]
    for option in lines[1:3]:
        result.append(option.replace('"',"").replace(" <path_var>/custom/common/crt.S",
                      "\n    <path_var>/custom/common/crt.S").replace(" -lgcc","\n    -lgcc"))
    result.extend(line[2:].replace("- test:","  test:") for line in unit.splitlines() if "<<:" not in line)
    result.extend(["  march: "+ISA,"  mabi: ilp32",""])
    data="\n".join(result).encode()
    require(sha(data)==LIST_HASH,"list_hash")
    return data


def inventory(folder):
    require(folder.is_dir() and not folder.is_symlink(),"link")
    result={}
    for path in sorted(folder.rglob("*")):
        require(not path.is_symlink(),"link")
        if not path.is_dir():
            require(path.is_file(),"special_file")
            result[str(path.relative_to(folder))]=[path.stat().st_size,sha(path.read_bytes())]
    require(result,"missing_files")
    return result


def retain(folder, dest):
    before=inventory(folder)
    shutil.copytree(folder,dest)
    require(before==inventory(dest)==inventory(folder),"copy_mismatch")
    for rel in before:
        require((folder/rel).read_bytes()==(dest/rel).read_bytes(),"not_identical")


def git(base,*args):
    return subprocess.check_output(["git","-C",str(base),*args],text=True).strip()


def objects(root):
    paths=[MODEL,ELAB/"cook_report.yml",ELAB/"cook_manifest.yml",Path("cook.py"),
           Path("ci-results/cook-config/environment.yml"),Path("ci-results/cook-config/compiler.yml"),
           Path("tools/gcc15/BUILD-INFO.json"),Path("tools/verilator-5.050/bin/verilator_bin"),
           Path("tools/spike/bin/spike-dasm"),Path("config/target")/TARGET/"link.ld",LIST,
           Path("verif/tests/custom/common/crt.S"),Path("verif/tests/custom/common/syscalls.c"),
           Path("verif/tests/custom/common/util.h"),Path("verif/tests/custom/env/encoding.h")]
    paths.extend(Path("tools/gcc15/bin/riscv-none-elf-"+n) for n in ("gcc","objdump","nm","ld","as"))
    return {str(k):digest(root/k) for k in paths}


def compilation(root,unit,multi):
    fields(unit,recipe="sw-compile",status="pass")
    fields(unit["context"],target=TARGET,test_name=TEST,march=ISA,mabi="ilp32",
           compiler_version="riscv-none-elf-gcc (GCC) 15.2.0",TOOLS_PATH=str(root/"tools/gcc15"),
           src_files=[str(SOURCE),"verif/tests/custom/common/syscalls.c","verif/tests/custom/common/crt.S"])
    fields(unit["context"],toolchain="default_toolchain",linker_file=str(root/"config/target"/TARGET/"link.ld"),
           inc_dirs=["verif/tests/custom/env","verif/tests/custom/common"],
           options=["static","mcmodel=medany","fvisibility=hidden","nostdlib","nostartfiles","lgcc"])
    command=(f"{root}/tools/gcc15/bin/riscv-none-elf-gcc {SOURCE} verif/tests/custom/common/syscalls.c "
             "verif/tests/custom/common/crt.S -Iverif/tests/custom/env -Iverif/tests/custom/common "
             f"-T{root}/config/target/{TARGET}/link.ld -static -mcmodel=medany -fvisibility=hidden "
             f"-nostdlib -nostartfiles -lgcc -march={ISA} -mabi=ilp32 -o {root/ELF}")
    details=metrics(unit)["Details"]["data"]
    launches=[line for line in details if line.startswith("[Compilation] ") and "riscv-none-elf-gcc" in line]
    require(launches==["[Compilation] "+command],"compile_argv")
    fields(multi,recipe="sw-compile-testlist",label="1/1 PASS",status="pass")
    fields(multi["context"],target=TARGET,testlist=str(root/LIST),toolchain="default_toolchain")
    fields(metrics(multi)["Compilation results"],status="pass",data=[
        dict(test=TEST,status="pass",report=str(root/COMP/"cook_report.yml"))])


def compile_check(root,case):
    compilation(root,report(root/COMP/"cook_report.yml"),report(root/GROUP/"cook_report.yml"))
    binary=read(root/ELF)
    require(binary.startswith(b"\x7fELF\x01\x01") and binary[18:20]==b"\xf3\x00","elf_format")
    require(case!="A" or sha(binary)==ORIGINAL,"original_elf")
    return sha(binary)


def stream(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink==1,"missing_stream")
    return path.read_bytes()


def cook(root,d,name,argv,timeout):
    cmd=[sys.executable,"cook.py",*argv]
    save(d/(name+".argv.json"),cmd)
    start=time.monotonic()
    with (d/(name+".stdout")).open("xb") as out,(d/(name+".stderr")).open("xb") as err:
        result=subprocess.run(cmd,cwd=root,stdout=out,stderr=err,timeout=timeout,check=False)
    save(d/(name+".exit.json"),dict(code=result.returncode,seconds=time.monotonic()-start))
    for ext in (".stdout",".stderr"):
        # --quiet may legitimately leave a redirect empty. Cook reports are mandatory.
        require(not BAD.search(stream(d/(name+ext)).decode()),"cook_infrastructure")
    return result.returncode


def experiment(root,out,results):
    variants=derive(read(root/SOURCE))
    listing=testlist(root)
    (root/LIST).parent.mkdir(parents=True,exist_ok=True)
    with (root/LIST).open("xb") as f:
        f.write(listing)
    require(not (root/ELAB).exists(),"stale_build")
    code=cook(root,out,"elab",["verilator-testharness-comp","-t",TARGET,"--trace-mode",
                               "notrace","--quiet","--jobs","2"],1200)
    require(code==0,"build")
    elab=report(root/ELAB/"cook_report.yml")
    fields(elab,recipe="verilator-testharness-comp",status="pass")
    fields(elab["context"],target=TARGET,comp_mode="rtl",trace_mode="notrace",
           tandem_enabled=False,cva6_hier="axi",jobs=2)
    fields(report(root/ELAB/"cook_manifest.yml")["options"],target=TARGET,comp_mode="rtl",
           trace_mode="notrace",tandem_enabled=False)
    fixed=objects(root)
    save(out/"objects.json",fixed)
    for k in [ELAB/"cook_report.yml",ELAB/"cook_manifest.yml",Path("ci-results/cook-config/environment.yml"),
              Path("ci-results/cook-config/compiler.yml"),Path("tools/gcc15/BUILD-INFO.json"),LIST]:
        shutil.copyfile(root/k,out/k.name)
    Path("private/stage").write_text("CASES")
    previous=set()
    for c in "ABN":
        row=results[c]
        row.update(phase="PREPARE",evidence="INCOMPLETE")
        d=out/c
        d.mkdir()
        for k in (COMP,GROUP,SIM,BATCH):
            require(not (root/k).exists() and not (root/k).is_symlink(),"stale_case")
        path=root/SOURCE
        require(not path.is_symlink() and path.stat().st_nlink==1,"unsafe_source")
        if c!="A":
            path.write_bytes(variants[c])
        require(digest(path)==INPUT[c] and objects(root)==fixed,"before_compile")
        (d/"input.S").write_bytes(read(path))
        row["phase"]="COMPILE"
        rc=cook(root,d,"compile",["sw-compile-testlist","-t",TARGET,"-c","default_toolchain",
                                   "-l",str(root/LIST),"--quiet"],240)
        require(rc==0,"compile")
        binary=compile_check(root,c)
        require(binary not in previous,"elf_reuse")
        previous.add(binary)
        row["elf"]=binary
        for k in (COMP,GROUP):
            retain(root/k,d/k.name)
        require(objects(root)==fixed and digest(path)==INPUT[c],"before_run")
        save(d/"before.json",dict(case=c,source=digest(path),elf=binary,objects=fixed))
        require(digest(d/TEST/ELF.name)==binary,"elf_copy")
        row.update(phase="RUN",program="UNKNOWN")
        rc=cook(root,d,"batch",["testharness-run-testlist","--simulator","verilator",
                                "-t",TARGET,"-l",str(root/LIST),"--trace-mode","notrace","--quiet"],720)
        row["batch_exit"]=rc
        retain(root/SIM,d/"single")
        retain(root/BATCH,d/"group")
        after=objects(root)
        save(d/"after.json",dict(case=c,source=digest(path),elf=digest(root/ELF),objects=after))
        require(read(d/"before.json")==read(d/"after.json"),"drift")
        row["phase"]="CHECK"
        text=read(d/"single/testharness.log").decode()
        terms=re.findall("^"+re.escape(str(root/ELF))+r" \*\*\* (FAILED|SUCCESS) \*\*\* \(tohost = (\d+)\) after (\d+) cycles$",text,re.M)
        if len(terms)==1:
            row.update(program=terms[0][0],decoded=int(terms[0][1]),cycles=int(terms[0][2]))
        verdict_row=verdict(c,root,text,
                            report(d/"single/cook_report.yml"),report(d/"group/cook_report.yml"),rc)
        row.update(verdict_row)
        evidence=trace(c,read(d/"single"/RAW).decode())
        require(evidence["decoded"]==verdict_row["decoded"],"host_conflict")
        save(d/"trace.json",evidence)
        save(d/"files.json",inventory(d))
        for k in (COMP,GROUP,SIM,BATCH):
            original=d/"original"/k
            original.parent.mkdir(exist_ok=True,parents=True)
            (root/k).rename(original)
        require(inventory(d/"single")==inventory(d/"original"/SIM),"trace_copy")
        require(inventory(d/"group")==inventory(d/"original"/BATCH),"batch_copy")
        require(inventory(d/TEST)==inventory(d/"original"/COMP),"compile_copy")
        require(inventory(d/GROUP.name)==inventory(d/"original"/GROUP),"list_copy")
        save(d/"sealed.json",inventory(d))
        row.update(evidence="CAPTURED_LOCAL",phase="OBSERVED",diagnostic="EXPECTED")


def main():
    env=os.environ
    root=Path("dut").resolve()
    launch=Path("launcher")
    out=Path("private/evidence")
    out.mkdir()
    results={c:dict(program="NOT_RUN",phase="NOT_RUN",diagnostic="UNVERIFIED") for c in "ABN"}
    record=dict(scope="ENGINEERING_DIAGNOSTIC",case=CASE,results=results,status="INCOMPLETE",
                launcher=env["GITHUB_SHA"],run=env["GITHUB_RUN_ID"],attempt=env["GITHUB_RUN_ATTEMPT"])
    try:
        identity(env["GITHUB_REPOSITORY"],env["GITHUB_REF"],env["GITHUB_ACTOR"],env["GITHUB_EVENT_NAME"],
                 record["attempt"],record["launcher"],env["WF_SHA"],env["SELECTED"],
                 git(launch,"show","-s","--format=%P","HEAD"),git(root,"rev-parse","HEAD^{tree}"))
        require(git(launch,"rev-parse","HEAD")==record["launcher"] and git(root,"rev-parse","HEAD")==D,"checkout")
        record.update(dut=D,tree=TREE,launcher_tree=git(launch,"rev-parse","HEAD^{tree}"))
        require(git(root,"diff","--name-only","--ignore-submodules","HEAD")=="","dut_dirty")
        experiment(root,out,results)
        record["status"]="INDEPENDENT_REVIEW_REQUIRED"
    except Exception as exc:
        record["stop"]=str(exc) if type(exc) is ValueError else type(exc).__name__
        raise
    finally:
        save(out/"diagnostic.json",record)
        save(out/"manifest.json",inventory(out))


if __name__=="__main__":
    main()

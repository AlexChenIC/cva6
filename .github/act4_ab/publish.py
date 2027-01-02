# SPDX-License-Identifier: Apache-2.0
"""Only export a strictly typed summary. Keep logs, binaries and traces in the guest."""
import json
import os
import re
import stat
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from checks import (ID, NEG, ARCH, SRC, MARCH, TARGET, BASE, SIG, RESULTS, digest,
                    read, check, parse, finish)
from profile_emit import HEADER
import engineering
import suite
import matrix
import supply
from supply import HOST_PHASES, HOST_KEYS, HOST_REASONS, CM_HOST, MODE_BITS

HASH="[a-f0-9]{64}"
OID="[a-f0-9]{40}"
STAGES=("identity","host","sources","python","packages","cross","compile","modules","tools",
        "dut","post","complete")
FIELDS=("id","key","target","sha","tree","source","elf","manifest","imported","after","march",
        "model","model_after","report","run_manifest","process","stdout","rvfi","dasm","cook_output",
        "raw_status","diagnostic","original","mutation","observed_cook_status","cook_status","step_status",
        "uart","rvcp_count","driver","driver_rc","cook_rc","decoded","cycles","core","retired_add_labels",
        "entry_count","terminal_writes","tohost_raw","retired_pairs","terminal_cycle","terminal_pc",
        "terminal_word")
HASH_FIELDS=("source","elf","manifest","imported","after","model","model_after","report","run_manifest",
             "process","stdout","rvfi","dasm","cook_output","original")
TAGS={"raw_status":("PASS","FAIL","INCOMPLETE"),"diagnostic":("EXPECTED_CANARY_FAILURE",),
      "mutation":("begin_signature[0] xor 1",),"observed_cook_status":("pass","fail","UNKNOWN"),
      "cook_status":("pass","fail"),"step_status":("pass","fail"),"uart":("FAILED","PASSED"),
      "driver":("FAILED","SUCCESS"),"core":("cv32a6",)}
DIRECT=("host-files","startup","cook-packages","deb-info","deb-extract","trace-preflight","dpkg-query",
        "gcc-intermediate","attributes-intermediate","sail","gcc-selfcheck","attributes-selfcheck",
        "attributes-control","cook-patches","verilator-autoconf","verilator-configure","verilator-build",
        "spike-configure","spike-yaml-cpp-static","spike-yaml-cpp","spike-build","spike-install",
        "build-axi","cook-0","cook-1","evidence-0","evidence-1",
        "cmake-host","cmake-compare","cmake-info","cmake-extract","cmake-notices","cmake-owners",
        "cmake-files","cmake-configure","cmake-bind","cmake-compile","cmake-archive",
        "cmake-symbol","cmake-before-spike","cmake-after-spike","cmake-prerequisites")
TOOLS=("cmake","gcc","sail","as","ld","readelf","objdump","verilator","strace","dtc","host-python3","host-git",
       "host-gcc","host-g++","host-autoconf","host-make","host-flex","host-bison","host-perl","host-dpkg-deb")
GIT=("cat-file","rev-parse","rev-list","diff","ls-tree","init","fetch","checkout","status")
PHASES=("intermediate","selfcheck")
PROOF=("workflow","lock","environment","supply","tools","model","build_report","build_cmd","source",
       "header","profile","intermediate","selfcheck","signature","results","control","sail_log","commands",
       "git_trees","licenses","site")


REASONS=("none","other","missing-file","timeout","tool-exit","malformed","os-error",
         "asset-pin","asset-host","asset-http","asset-digest","asset-length","release-redirect",
         "host-path","host-mode","host-drift","tool-drift","platform","module-url","module-patch-scope",
         "module-route","module-head","module-dirty","module-root","gitlink","wheel-version","wheel-meta",
         "wheel-contents","wheel-index","wheel-record","wheel-directory-index","wheel-empty",
         "elf-header","elf-abi","elf-attributes","elf-load","elf-offset","elf-symbol","elf-symbol-range",
         "sail-signature","sail-verdict","sail-elf-map","sail-results","embedded-signature",
         "control-delta","native-build-report","build-config","mixed-or-axi-error","unknown-output",
         "uart-unique","driver-banner","driver-exit","exec-identity","exec-argv","exec-count",
         "rvfi-order","rvfi-record","unique-raw-tohost","terminal-elf-pc","retired-add-set",
         "cook-binding","cook-steps","cook-summary","canary-diagnosis","case-incomplete","pair-binding",
         "tool-copy-source","tool-copy-write","tool-copy-readback","archive-link-size",
         "archive-path","tool-link","tool-path","linear-chain","tree",
         "unsafe-file","empty-output","deb-license","deb-version","tool-archive","binary-link",
         "bad-input","deadline","checkout-sha","tracked-change","change-scope","job-identity",
         "cmake-host","cmake-deps","cmake-package","cmake-notice","cmake-binary","cmake-modules",
         "cmake-library","cmake-path","cmake-version","cmake-load","cmake-cache","cmake-archive",
         "cmake-jobs","cmake-source","cmake-bind","lock-binding","abi-internal","abi-order")+tuple("abi-"+r for r in HOST_REASONS)


DIRECT+=("i-check","an-generate","an-disasm")
REASONS+=suite.ERRORS+matrix.REASONS
DIRECT+=engineering.STEPS+("spike-headers",)
REASONS+=engineering.REASONS+("spike-header",)


def native_status(rows):
    if any(v!="ok" for row in rows for v in row["checks"].values()):
        return "REJECTED"
    return "VERIFIED" if len(rows)==len(HOST_PHASES) else "INCOMPLETE"


def reason(fault):
    # Never export exception text or paths. Return a member of this fixed set.
    import subprocess
    from checks import Reject
    if isinstance(fault,Reject):
        code=str(fault)
        return ("tool-exit" if code=="nonzero-exit" else
                code if code in REASONS[6:] else "bad-input")
    if isinstance(fault,(TimeoutError,subprocess.TimeoutExpired)):
        return "timeout"
    if isinstance(fault,FileNotFoundError):
        return "missing-file"
    if isinstance(fault,OSError):
        return "os-error"
    if isinstance(fault,(ValueError,TypeError,KeyError)):
        return "malformed"
    return "other"


def fingerprint(obj):
    return digest(json.dumps(obj,sort_keys=True,separators=(",",":"),allow_nan=False).encode())


def project(job,status,failure):
    d=job.record
    pair=d.get("registered",[])
    info=d.get("selfcheck",{})
    model=d.get("model",{})
    ref=d.get("sail_reference",{})
    src=d.get("source",{})
    command=job.calls[-1] if job.calls else {}
    hashes=dict(workflow=d.get("workflow"),lock=d.get("lock"),environment=d.get("installed"),
                supply=fingerprint(job.inputs),tools=fingerprint(job.tools),model=model.get("sha256"),
                build_report=model.get("report"),build_cmd=model.get("compile_command"),
                source=src.get("sha256"),header=src.get("header"),profile=fingerprint(src.get("profile")),
                intermediate=d.get("intermediate",{}).get("sha256"),selfcheck=info.get("sha256"),
                signature=ref.get("signature"),results=ref.get("results"),
                control=pair[1]["sha256"] if len(pair)==2 else None,sail_log=ref.get("output"),
                commands=fingerprint(job.calls),git_trees=fingerprint(d.get("git_tree")),
                licenses=fingerprint(d.get("deb_licenses")),site=fingerprint(d.get("runner_image")))
    return dict(schema="AB04-1",status=status,stage=job.stage,error=failure,step=job.step,
                cause=getattr(job,"failure_code","none"),build_hint=d.get("build_hint"),
                last_rc=command.get("rc"),last_log=command.get("log"),attempt=1,run=int(os.environ["RUN_ID"]),
                repo="AlexChenIC/cva6",base=BASE,sha=job.sha,tree=job.tree,target=TARGET,
                original=ID,control=NEG,mode="AXI non-tandem",march=MARCH,arch=ARCH,mabi="ilp32",
                hashes=hashes,versions={k:v["version"] for k,v in job.lock["assets"].items()},
                host_checks=d.get("host_checks",[]),bound=d.get("bound",[]),ring=d.get("ring","NOT_OBSERVED"),
                scope="ENGINEERING_ONLY",release_credit=False,native=native_status(d.get("host_checks",[])),
                dut=("MATCH" if status=="MATCH" else "INCOMPLETE" if job.stage in ("dut","post") else "NOT_RUN"),
                cmake=d.get("cmake"),tools=job.tools,elapsed_ms=int(1000*(time.monotonic()-job.start)),
                elf={k:info.get(k) for k in ("begin","end","sigoff","tohost","fromhost","entry","flags")},
                signature_words=ref.get("words"),module_count=len(d.get("git_tree",{})),
                cases=[{k:item.get(k) for k in FIELDS} for item in d.get("cases",[])],
                candidate_only=True,full_udb_validation=False)


def number(n,lo=0,hi=2**32-1):
    return type(n) is int and lo<=n<=hi


def fp(value,fmt=HASH):
    return type(value) is str and bool(re.fullmatch(fmt,value))


def validate_modes(codes,modes):
    check(type(modes) is dict and set(modes)=={k for k in codes if codes[k]=="mode"},"proof-mode-set")
    for key,detail in modes.items():
        doc=key.startswith("notice-")
        root="doc-root" if doc else "abi-root"
        levels=(root,"leaf","target-dir","target-leaf")+(("package-dir",) if doc else ())
        check(type(detail) is dict and set(detail)=={"level","point","bits"},"proof-mode-fields")
        level,point,bits=detail["level"],detail["point"],detail["bits"]
        check(type(level) is str and level in levels and type(point) is str and
              point in ("lookup","opened","recheck-lookup","recheck-opened") and
              (level!=root or point in ("opened","recheck-opened")) and
              (level not in ("leaf","target-leaf") or point!="recheck-opened"),"proof-mode-location")
        check(type(bits) is list and 1<=len(bits)<=4 and
              bits==[name for _,name in MODE_BITS if name in bits],"proof-mode-bits")


def validate_host(d,ok,lock=None):
    rows=d["host_checks"]
    check(type(rows) is list and len(rows)<=len(HOST_PHASES) and
          (not ok or len(rows)==len(HOST_PHASES)),"proof-host-count")
    bound=d.get("bound",[])
    check(type(bound) is list and len(bound)<=len(rows),"proof-bound")
    for pos,row in enumerate(rows):
        check(type(row) is dict and set(row)=={"phase","checks","versions","verified","modes","packages"}
              and row["phase"]==HOST_PHASES[pos] and fp(row["versions"]),"proof-host-phase")
        codes=row["checks"]
        verified=row["verified"]
        packages=row["packages"]
        check(type(packages) is dict and set(packages)==set(CM_HOST) and
              all(fp(v) for v in packages.values()) and len(set(packages.values()))==len(CM_HOST)
              and packages==rows[0]["packages"],"proof-host-packages")
        check(type(codes) is dict and set(codes)==set(HOST_KEYS)
              and all(type(x) is str and x in ("ok",)+HOST_REASONS for x in codes.values()),
              "proof-host-checks")
        validate_modes(codes,row["modes"])
        if pos<len(bound):
            ev=bound[pos]
            check(engineering.eligible(row) and type(ev) is dict and
                  set(ev)=={"phase","packages","pin","authority","licenses","abi","shared","archives"} and
                  ev["phase"]==row["phase"] and type(ev["shared"]) is int and ev["shared"]==2
                  and type(ev["archives"]) is int and ev["archives"]==5
                  and ev["abi"]==verified and fp(ev["packages"]) and fp(ev["authority"])
                  and ev["pin"]==engineering.fp(lock["engineering"])
                  and type(ev["licenses"]) is dict and set(ev["licenses"])==set(CM_HOST)
                  and all(fp(v) for v in ev["licenses"].values())
                  and ev["licenses"]["libgcc-s1"]==ev["licenses"]["libstdc++6"]
                  and dict(ev,phase="early")==bound[0],"proof-engineering")
        elif row["modes"]:
            check(d["stage"]==("host" if pos==0 else "tools") and d["cases"]==[] and
                  (pos!=0 or (d["cmake"] is None and d["module_count"]==0 and
                              d["signature_words"] is None and all(x is None for x in d["elf"].values())
                              and all(d["hashes"][k] is None for k in ("source","intermediate","selfcheck",
                                      "signature","results","control","model","build_cmd","build_report")))),
                  "proof-host-order")
        check(type(verified) is dict and set(verified)=={k for k in codes if codes[k]=="ok"}
              and all(fp(v) for v in verified.values()),"proof-host-digest")
        if pos:
            check(row["versions"]==rows[0]["versions"]
                  and all(rows[0]["verified"].get(k)==v for k,v in verified.items()),"proof-host-drift")
        failed=[codes[k] for k in HOST_KEYS if codes[k]!="ok"]
        if pos<len(bound):
            check(failed and (pos!=len(rows)-1 or d["step"]!="host-files"
                              or d["cause"] not in {"abi-"+r for r in HOST_REASONS}),"proof-bound-result")
        elif failed and d["step"] in engineering.STEPS:
            check(not ok and pos==len(rows)-1==len(bound) and engineering.eligible(row) and
                  d["cause"] not in {"abi-"+r for r in HOST_REASONS},"proof-eng-stop")
        elif failed:
            check(not ok and pos==len(rows)-1 and d["step"]=="host-files"
                  and d["error"]=="rejected" and d["cause"]=="abi-"+failed[0],"proof-host-result")
        elif pos==len(rows)-1:
            check(not (d["step"]=="host-files" and d["cause"] in {"abi-"+r for r in HOST_REASONS}),
                  "proof-host-claim")
    if bound and len(bound)<len(rows):
        check(not ok and len(rows)==len(bound)+1 and d["stage"]=="tools" and d["cases"]==[]
              and (d["step"] in engineering.STEPS or d["step"]=="host-files"),"proof-eng-tail")
    if d["step"]=="host-files" and d["cause"] in {"abi-"+r for r in HOST_REASONS}:
        check(bool(rows),"proof-host-missing")


def validate(d,lock,sha,tree,run,ok):
    fixed={"schema":"AB04-1","attempt":1,"repo":"AlexChenIC/cva6","base":BASE,
           "sha":sha,"target":TARGET,"original":ID,"control":NEG,"mode":"AXI non-tandem",
           "march":MARCH,"arch":ARCH,"mabi":"ilp32","candidate_only":True,"full_udb_validation":False,
           "versions":{k:v["version"] for k,v in lock["assets"].items()}}
    check(type(d) is dict and set(d)==set(fixed)|{"run","tree","status","stage","step","error","cause","build_hint","last_rc",
          "last_log","hashes","cmake","host_checks","bound","ring","scope","release_credit","dut","native","tools","elapsed_ms","elf","signature_words","module_count","cases"},"proof-keys")
    for k,v in fixed.items():
        check(type(d[k]) is type(v) and d[k]==v,"proof-fixed")
    check(fp(sha,OID) and fp(tree,OID) and number(d["run"],1,2**63-1) and str(d["run"])==run
          and (d["tree"]==tree or (not ok and d["tree"] is None)), "proof-run")
    inputs=set(lock["wheels"]) | set(lock["assets"]) | set(lock["packages"]) | set(lock["cmake"]["packages"])
    versions={prefix+k for prefix in ("version-pre-","version-","version-post-") for k in TOOLS}
    steps=set(DIRECT)|{"input-"+k for k in inputs}|versions|{"git-"+k for k in GIT}
    check(d["stage"] in STAGES and d["step"] in steps and d["status"]==("MATCH" if ok else "INCOMPLETE")
          and (d["stage"]=="complete")==ok, "proof-stage")
    check(d["cause"] in (("none",) if ok else REASONS[1:]),"proof-cause")
    check(d["error"] in (("none",) if ok else ("timeout","tool-or-input","rejected"))
          and number(d["elapsed_ms"],0,18000000) and number(d["module_count"],0,12)
          and (d["last_rc"] is None or number(d["last_rc"],-127,255))
          and (d["last_log"] is None or fp(d["last_log"])),"proof-time")
    hint=d["build_hint"]
    if hint is not None:
        check(not ok and d["stage"]=="tools" and d["step"] in supply.SPIKE_TOOLS
              and d["cause"]=="tool-exit" and d["last_rc"] not in (0,None)
              and type(hint) is dict and set(hint)=={"kind","part","unit"}
              and hint["kind"] in supply.SPIKE_KINDS and hint["part"] in supply.SPIKE_PARTS
              and hint["unit"] in supply.SPIKE_FILES,"proof-build-hint")
    hashes=d["hashes"]
    check(isinstance(hashes,dict) and set(hashes)==set(PROOF)
          and all(fp(v) or (not ok and v is None) for v in hashes.values()),"proof-hashes")
    check(type(d["tools"]) is dict and set(d["tools"])<=set(TOOLS),"proof-tool")
    for t in d["tools"].values():
        check(type(t) is dict and set(t)=={"file","version"} and all(fp(v) for v in t.values()),"proof-tool-pin")
    validate_host(d,ok,lock)
    ring=d["ring"]
    check(ring in ("NOT_OBSERVED","HOST_VERIFIED","REJECTED_BOTH")
          and (ring=="NOT_OBSERVED" or (d["host_checks"] and engineering.eligible(d["host_checks"][0])))
          and (not d["bound"] or ring!="NOT_OBSERVED"),"proof-ring")
    check(d["release_credit"] is False and d["scope"]=="ENGINEERING_ONLY"
          and d["native"]==native_status(d["host_checks"])
          and d["dut"]==("MATCH" if ok else "INCOMPLETE" if d["stage"] in ("dut","post") else "NOT_RUN"),
          "proof-separation")
    if ok or d["stage"] in ("dut","post") or d["cases"]:
        check(len(d["host_checks"])==len(HOST_PHASES)
              and (d["native"]=="VERIFIED" or len(d["bound"])==len(HOST_PHASES)),"proof-all-phases")
    cm=d["cmake"]
    spec=lock["cmake"]
    check(cm is not None or not ok,"proof-cmake")
    if cm is not None:
        check(type(cm) is dict and set(cm)=={"version","modules","private","host","mapped",
              "platform","archive","jobs"} and cm["version"]==spec["packages"]["cmake"]["version"]
              and cm["modules"]==spec["module_tree"]
              and all(type(cm[k]) is int and cm[k]==value for k,value in
                      (("private",40),("host",6),("jobs",3)))
              and all(fp(cm[k]) for k in ("mapped","platform","archive")),"proof-cmake")
    if ok:
        check(d["tools"].get("cmake",{}).get("file")==spec["executable"]["sha256"]
              and hashes["workflow"]==lock["workflow_sha256"] and hashes["lock"]=="e02af5f325eb83f6b3a70f66f4ec94198df850f7fac72bbcbd2af592efe5a482",
              "proof-cmake-binding")
    info=d["elf"]
    check(type(info) is dict and set(info)=={"begin","end","sigoff","tohost","fromhost","entry","flags"}
          and all(number(v) or (not ok and v is None) for v in info.values()), "proof-elf")
    check(number(d["signature_words"]) or (not ok and d["signature_words"] is None), "proof-size")
    cases=d["cases"]
    check(type(cases) is list and len(cases)<=2, "proof-count")
    for i,rec in enumerate(cases):
        check(type(rec) is dict and set(rec)==set(FIELDS) and rec["id"]==[ID,NEG][i]
              and rec["key"]=="ab04-"+["original-","canary-"][i]+sha[:12] and rec["sha"]==sha
              and rec["tree"]==tree and rec["target"]==TARGET and rec["march"]==MARCH
              and rec["source"]==SRC,"proof-case-id")
        for field,v in rec.items():
            if field in ("id","target","march","sha","tree","key"):
                continue
            if v is None and (not ok or (i==0 and field in ("diagnostic","mutation","original"))
                              or (i==1 and field=="dasm")):
                continue
            if field in HASH_FIELDS:
                check(fp(v),"proof-digest")
            elif field in TAGS:
                check(v in TAGS[field],"proof-value")
            else:
                check(number(v,-127 if field.endswith("_rc") else 0), "proof-integer")
    if ok:
        check(d["last_rc"]==0 and fp(d["last_log"]) and set(d["tools"])==set(TOOLS)
              and d["module_count"]==12 and d["signature_words"]==15408,"completion")
        check(hashes["source"]==SRC and hashes["header"]==HEADER and hashes["signature"]==SIG
              and hashes["results"]==RESULTS and hashes["profile"]==fingerprint(lock["profile"]),
              "reference")
        check(info["flags"] in (0,1) and info["entry"]==0x80000000
              and info["entry"]<info["begin"]<info["end"]<=info["tohost"]<info["fromhost"]<0xc0000000
              and info["fromhost"]==info["tohost"]+8 and info["end"]-info["begin"]==4*d["signature_words"],
              "symbol-range")
        finish(cases)
        for i,rec in enumerate(cases):
            check(rec["observed_cook_status"]==rec["cook_status"] and rec["model"]==hashes["model"]
                  and rec["elf"]==hashes[["selfcheck","control"][i]] and rec["terminal_word"]==0x0012a023
                  and rec["retired_pairs"]>0 and rec["terminal_pc"]>=info["entry"],"proof-pair")
        check(cases[0]["dasm"] and cases[1]["dasm"] is None and
              all(cases[0][k] is None for k in ("diagnostic","mutation","original")), "proof-control")


def validate_all(d,lock,sha,tree,run,ok):
    check(type(d) is dict and "rv32i" in d,"i-reconcile")
    validate({k:v for k,v in d.items() if k!="rv32i"},lock,sha,tree,run,ok)
    suite.verify_extension(d,lock,ok,REASONS[1:])


def emit():
    root=Path(os.environ["AB_TEMP"])
    stage=root/"ab04-stage"
    out=root/"ab04-public"
    for folder in (stage,out):
        check(folder.resolve(strict=True)==folder and folder.is_dir() and folder.stat().st_uid==os.getuid()
              and stat.S_IMODE(folder.stat().st_mode)==0o700, "proof-directory")
    check(sorted(p.name for p in stage.iterdir())==["proof.json"] and not list(out.iterdir()),"proof-scope")
    body=read(stage/"proof.json",3600000)
    d=parse(body)
    check(body==(json.dumps(d,ensure_ascii=True,allow_nan=False,sort_keys=True)+"\n").encode(),"proof-canonical")
    lock=read(Path(__file__).resolve().parent/"lock.json")
    wf=read(Path.cwd()/".github/workflows/cambridge-act4-fpga32.yml")
    pins=parse(lock)
    check(digest(lock)=="e02af5f325eb83f6b3a70f66f4ec94198df850f7fac72bbcbd2af592efe5a482"
          and digest(read(Path(__file__).resolve().parent/"engineering.py"))==pins["engineering_source"]
          and digest(read(Path(__file__).resolve().parent/"matrix.py"))==pins["matrix_source"]
          and digest(read(Path(__file__).resolve().parent/"suite.py"))==pins["suite_source"]
          and digest(wf)==pins["workflow_sha256"]
          and digest(read(Path.cwd()/pins["side_file"]))==pins["side"]
          and digest(read(Path(__file__).resolve().parent/"runner.py"))==
          "b592cc185454f41e9b87292706d7eee54c99073c30b063a9fba62971d113a0d7","proof-code")
    outcome=os.environ["OUTCOME"]
    check(outcome in ("success","failure"),"proof-outcome")
    ok=outcome=="success"
    matrix.validate(d,parse(lock),os.environ["JOB_SHA"],os.environ["JOB_TREE"],os.environ["JOB_ID"],ok)
    for k,raw in (("lock",lock),("workflow",wf)):
        check(d["hashes"][k]==digest(raw) or (not ok and d["hashes"][k] is None),"proof-recheck")
    dst=out/"proof.json"
    with dst.open("xb") as f:
        check(f.write(body)==len(body),"proof-write")
    check(list(out.iterdir())==[dst] and read(dst,3600000)==body,"proof-final")


if __name__=="__main__":
    emit()

# SPDX-License-Identifier: Apache-2.0
"""Consume the exact Cook processes and files, retaining the control's raw failure."""
from pathlib import Path
import datetime
import json
import re
from checks import (ID, NEG, ARCH, SRC, MARCH, TARGET, MODE, Reject, check,
                    digest, read, unique, process, retire, banner, no_errors, cook, finish)
from build_add import write_once


def yaml_doc(path):
    import yaml
    class Single(yaml.SafeLoader):
        def construct_mapping(self,node,deep=False):
            return unique(self.construct_pairs(node,deep=deep))
    raw = read(path)
    doc = yaml.load(raw, Loader=Single)
    check(type(doc) is dict, "yaml-shape")
    return doc, digest(raw)


def native_model(ctx):
    parent = ctx.repo/"build"/TARGET
    elab = parent/"elab"/MODE
    model = elab/"Variane_testharness"
    check(not parent.exists(),"prior-model")
    cmd = ["cook.py","verilator-testharness-comp","-t",TARGET,"--jobs","3","--quiet"]
    ctx.call("build-axi",[ctx.python,"-SB",*cmd],900)
    rep,rhash = yaml_doc(elab/"cook_report.yml")
    mf,mhash = yaml_doc(elab/"cook_manifest.yml")
    check(rep["recipe"]==mf["recipe"]=="verilator-testharness-comp" and rep["status"]=="pass"
          and rep["fail_kind"] is None and rep["context"]["cva6_hier"]=="axi"
          and rep["context"]["jobs"]==3, "native-build-report")
    for options in (rep["context"],mf["options"]):
        check(options["target"]==TARGET and options["comp_mode"]=="rtl" and
              options["trace_mode"]=="notrace" and options["tandem_enabled"] is False,"build-config")
    cmdlog=read(elab/"compilation.command")
    check(b"ariane_testharness" in cmdlog and b"SPIKE_TANDEM=1" not in cmdlog
          and b"--no-assert" not in cmdlog and b"--noassert" not in cmdlog,"elaboration")
    body=read(model, 768<<20)
    check(body.startswith(b"\x7fELF\x02\x01"),"native-executable")
    ctx.record["model"]=dict(target=TARGET,sha256=digest(body),report=rhash,manifest=mhash,
         compile_command=digest(cmdlog),bytes=len(body),build_log=digest(read(elab/"compilation.log",128<<20)),
         hierarchy="axi",mode=MODE,tandem=False)
    return model


def external(ctx, idx, test, source, meta, decoder=None):
    path = ctx.repo/"build"/TARGET/"compile"/test
    check(not path.exists(), "stale-import")
    elf=path/(test+".elf")
    data=read(source)
    sd=digest(data)
    check(sd==ctx.record["registered"][idx]["sha256"],"wrong-import")
    write_once(elf,data)
    options=dict(target=TARGET,test_name=test,toolchain=None,pk_dir=None,
                 imported_from=str(source),imported_sha256=sd,elf_arch_attribute=meta["arch"],
                 march=meta["march"],mabi="ilp32",symbols={"tohost":format(meta["tohost"],"x")})
    if decoder is not None:
        # Non-tandem Cook uses this field only for its post-run disassembler.
        # Keep the actual assembler ISA and original ELF attribute explicit.
        import matrix
        check(decoder==matrix.decode_option(ctx.lock,ctx.row["id"],ctx.row["source"],meta["march"],
                                              meta["abi"],TARGET,MODE,ctx.inputs["spike-dasm"]),"exec-identity")
        options.update(assembler_march=meta["march"],march=decoder,decoder_only=True)
    manifest=dict(recipe="external-elf-import",
                  date=datetime.datetime.now(datetime.timezone.utc).isoformat(),options=options)
    f = path/"cook_manifest.yml"
    write_once(f,(json.dumps(manifest,sort_keys=True)+"\n").encode())
    observed,md=yaml_doc(f)
    check(observed==manifest and read(elf)==data, "manifest-readback")
    return elf,md


def one(ctx, model, item, idx, meta, pcs, word, spec=None):
    import matrix
    ext=spec is not None and "slot" in spec
    case,source=item
    test = "ab04-" + ("canary-" if idx else "original-") + ctx.sha[:12]
    if spec is not None:
        import suite
        check(idx==0 and case==spec["id"] and case!=ID,"i-row")
        test=suite.fixed(spec,ctx.sha,ctx.tree,int(ctx.row["run"]))["key"]
    path = ctx.repo/"build"/TARGET/"simulation"/MODE/test
    rec = dict(id=case,target=TARGET,key=test,sha=ctx.sha,tree=ctx.tree,march=MARCH,source=SRC,
               raw_status="INCOMPLETE",elf=digest(read(source)),model=digest(read(model,768<<20)))
    if spec is not None:
        check(ctx.row["elf"]==rec["elf"],"i-drift")
        rec=ctx.row
        rec.update(model=digest(read(model,768<<20)))
    ctx.record["cases"].append(rec)
    check(rec["model"]==ctx.record["model"]["sha256"] and not path.exists(), "model-or-directory")
    decoder=None
    if ext:
        exe=ctx.repo/"tools"/"spike"/"bin"/"spike-dasm"
        stamp=digest(read(exe,256<<20))
        check(stamp==ctx.inputs["spike-dasm"],"tool-drift")
        check(spec["source"]==rec["source"] and spec["march"]==meta["march"]
              and case==spec["id"]==rec["id"],"exec-identity")
        decoder=matrix.decode_option(ctx.lock,case,rec["source"],meta["march"],meta["abi"],TARGET,MODE,stamp)
    elf,md = external(ctx,idx,test,source,meta,decoder)
    rec.update(imported=digest(read(elf)),manifest=md)
    pf=ctx.temp/("exec-"+str(idx))
    check(not pf.exists(),"stale-exec")
    stack=bool(ext and ctx.can_stack and case in ctx.lock["ap_boundary"])
    opts=["-k"] if stack else []
    calls="trace=execve,execveat,exit_group"+(",tgkill" if ext else "")
    separate=ext and case not in ctx.lock["ap_boundary"]
    if separate:
        pf.mkdir(mode=0o700)
    mode_args=["-ff","-ttt"] if separate else ["-f"]
    cmd=[ctx.strace,*mode_args,*opts,"-s","4096","-e",calls,"-o",pf/"events" if separate else pf,ctx.python,
         "-SB","cook.py","verilator-testharness-run","-t",TARGET,"-n",test,"--quiet"]
    if spec is not None:
        rec["phase"]="cook"
    rc,log=ctx.call("cook-"+str(idx),cmd,530,expected=None)
    if ext:
        rec.update(exec_ms=ctx.calls[-1]["ms"])
    rec.update(cook_rc=rc,cook_output=digest(log.encode()))
    check(rc in (0,1), "abnormal-tool-exit")
    if spec is not None:
        rec["phase"]="evidence"
    ctx.step="evidence-"+str(idx)
    no_errors(log)
    check(not re.search(r"RVCP-SUMMARY|\*\*\* (?:SUCCESS|FAILED) \*\*\*",log), "second-channel")
    rep,rhash=yaml_doc(path/"cook_report.yml")
    run_mf,rmd=yaml_doc(path/"cook_manifest.yml")
    opts = run_mf["options"]
    check(run_mf["recipe"]=="verilator-testharness-run" and opts["target"]==TARGET
          and opts["test_name"]==test and opts["tandem_enabled"] is False
          and opts["comp_mode"]=="rtl" and opts["trace_mode"]=="notrace" and opts["spike_config"] is None
          and opts["run_name"] is None and opts["interactive_gui"] is False, "simulation-manifest")
    rec.update(report=rhash,run_manifest=rmd,observed_cook_status=rep["status"] if rep.get("status")
               in ("fail","pass") else "UNKNOWN")
    output=matrix.evidence_file if ext else read
    ps=matrix.collect_pids(pf,ctx.obs) if separate else output(pf,16<<20)
    rec.update(process=digest(ps))
    data=output(path/"testharness.log",16<<20)
    rec.update(stdout=digest(data))
    if ext:
        from checks import launch
        stream=matrix.syscalls(ps.decode(),ctx.obs)
        m,_=launch(stream,model,elf,meta["tohost"])
        ctx.obs["proc"]=matrix.proc_observe(stream,m,data,log,stack)
        if stream!=ps.decode():
            original=matrix.proc_observe(ps.decode(),m,data,log,stack)
            for key in ("partial","resumed"):
                ctx.obs["proc"][key]=original[key]
        dasm=path/"spike_dasm.log"
        raw=read(dasm,64<<20,empty=True) if dasm.exists() else b""
        check(digest(read(exe,256<<20))==stamp,"tool-drift")
        ctx.obs["post"]=matrix.post_observe(stream,exe,meta["march"],decoder or meta["march"],m[1],raw,stamp,ctx.obs)
        rec["probe"]="ARGV"
        try:
            actual=process(stream,model,elf,meta["tohost"],rc)
        except Reject as err:
            if str(err) in ("exec-count","driver-exit"):
                rec["hint"]=matrix.sim_hint(data)
                trace=output(path/"trace_rvfi_hart_00.dasm",64<<20)
                matrix.entry_witness(rec,trace,model,elf,meta)
                ctx.obs["trace"]=matrix.trace_observe(trace,pcs)
                ctx.obs["terminal"]=matrix.terminal(data,trace,elf,Path(case).name,meta["tohost"])
                raise Reject(matrix.process_cause(ps.decode(),rc)) from err
            raise
        rec.update(driver_rc=actual["driver_rc"],core=actual["core"])
    if ext and case.startswith("priv/SvZicbo/"):
        ctx.obs["long_bytes"]=[(path/"trace_rvfi_hart_00.dasm").lstat().st_size]
    trace=output(path/"trace_rvfi_hart_00.dasm",64<<20)
    rec.update(rvfi=digest(trace))
    if ext:
        matrix.entry_witness(rec,trace,model,elf,meta)
        ctx.obs["trace"]=matrix.trace_observe(trace,pcs)
        ctx.obs["terminal"]=matrix.terminal(data,trace,elf,Path(case).name,meta["tohost"])
        if rc==0:
            post=ctx.obs["post"]
            check(post["exact"] and post["clean"] and post["after_driver"],"an-driver")
    if spec is None:
        rec.update(process(ps.decode(),model,elf,meta["tohost"],idx))
    else:
        if not ext:
            actual=process(ps.decode(),model,elf,meta["tohost"],rc)
            rec.update(driver_rc=actual["driver_rc"],core=actual["core"])
        if rc==1 and rec["observed_cook_status"]=="fail":
            rec["raw_status"]="FAIL"
        if not ext:
            check(rc==0,"i-terminal")
    if ext and rc==1:
        rec.update(matrix.diagnostic(data.decode(),elf,Path(case).name))
    else:
        rec.update(banner(data.decode(),elf,word,idx,Path(case).name))
    dasm=path/"spike_dasm.log"
    if idx==0 and not (ext and rc):
        body=output(dasm,64<<20)
        rec["dasm"]=digest(body)
        decoded=body.decode()
    else:
        check(not dasm.exists(), "negative-dasm")
        decoded=None
    if ext:
        rec.update(cook(rep,test,rc,rc))
        matrix.trace_rows(trace.decode(),decoded,meta,read(elf),pcs,spec,rc,rec)
    else:
        retired=retire(trace.decode(),meta["tohost"],pcs,idx,decoded,meta,read(elf),spec)
        if spec is not None:
            retired["retired_labels"]=retired.pop("retired_add_labels")
        rec.update(retired)
        rec.update(cook(rep,test,rc,idx))
    rec.update(after=digest(read(elf)),model_after=digest(read(model,768<<20)))
    check(rec["elf"]==rec["after"]==digest(read(source)) and rec["model"]==rec["model_after"]
          and rec["manifest"]==digest(read(elf.parent/"cook_manifest.yml")),"run-drift")
    check(not ext or rc==0,"an-selfcheck")
    rec["raw_status"]="FAIL" if idx else "PASS"
    if idx:
        rec.update(diagnostic="EXPECTED_CANARY_FAILURE",mutation="begin_signature[0] xor 1",
                   original=ctx.record["selfcheck"]["sha256"])
    return test


def simulate(ctx,pair,meta,pcs,word,model=None):
    check([k for k,_ in pair]==[ID,NEG] and [r["id"] for r in ctx.record["registered"]]==[ID,NEG],
          "selection")
    if model is None:
        model=native_model(ctx)
    ctx.record["cases"]=[]
    keys=[]
    for i,case in enumerate(pair):
        keys.append(one(ctx,model,case,i,meta,pcs,word))
    base=ctx.repo/"build"/TARGET
    for d in (base/"compile",base/"simulation"/MODE):
        check(sorted(x.name for x in d.iterdir())==sorted(keys) and len(set(keys))==2,"extra-case")
    for rec,(_,path) in zip(ctx.record["cases"],pair,strict=True):
        copied=base/"compile"/rec["key"]/(rec["key"]+".elf")
        check(digest(read(path))==digest(read(copied))==rec["elf"], "post-run-elf")
    ctx.record["result"]=finish(ctx.record["cases"])

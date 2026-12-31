# SPDX-License-Identifier: Apache-2.0
"""Per-file adaptation of B0 build_plan.py. Real Sail first, always."""
import re
from pathlib import Path
from checks import (ID, NEG, ARCH, SRC, MARCH, TARGET, check, digest, read, parse,
                    source_labels, signature, control, layout)
from profile_emit import profiles, config_header, HEADER


def write_once(path, data):
    check(len(data)>0,"empty-output")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        check(f.write(data)==len(data), "write")
    check(read(path)==data, "readback")


def build(ctx, source, udbtext, spec=None):
    from suite import labels as suite_labels
    from publish import fingerprint
    testcase=ID if spec is None else spec["id"]
    expected_source=SRC if spec is None else spec["source"]
    filename=Path(testcase).name
    stem=Path(testcase).stem
    profile = ctx.temp/"profile"
    envdir = ctx.temp/"tests"/"env"
    work = ctx.temp/"act"
    cc, sail = ctx.gcc, ctx.sail
    recipe = parse(read(ctx.code/"profile_recipe.json"))
    cfg = profiles(recipe,source,ctx.lock["profile"])
    for name,value in cfg.items():
        write_once(profile/name,value)
    for k,data in source.items():
        if k.startswith("tests/env/") and k.endswith(".h"):
            write_once(envdir/Path(k).name,data)
    program = ctx.temp/"tests"/testcase
    write_once(program,source["tests/"+testcase])
    import matrix
    ext=spec is not None and "slot" in spec
    march=spec["march"] if ext else MARCH
    labels = {} if ext else source_labels(read(program)) if spec is None else suite_labels(read(program),spec)
    head = config_header(recipe,udbtext)
    write_once(work/"rvtest_config.h",head)
    ctx.record["source"] = dict(id=testcase,bytes=program.stat().st_size,sha256=expected_source,
        label_count=len(labels),profile={n:digest(read(profile/n)) for n in cfg},
        header=digest(head),config_method="fixed-UDB-header-reconstruction",full_udb_validation=False)
    devices = parse(cfg["sail.json"])["platform"]
    flags = []
    for k in ("clint","simple_interrupt_generator"):
        device = devices[k]
        check(device["supported"] is True and type(device["base"]) is int,"sail-platform")
        flags.append("-DSAIL_"+k.upper()+"_BASE_ADDRESS="+hex(device["base"]))
    intermediate = work/(stem+".sig.elf")
    sig = work/(stem+".sig")
    result = work/(stem+".results")
    final = work/(stem+".elf")
    negative = work/"control.elf"
    prefix = [cc,"-Wl,--no-warn-rwx-segments","-I"+str(profile),"-T"+str(profile/"link.ld"),
              "-O0","-g","-mcmodel=medany","-nostdlib","-I"+str(envdir),"-I"+str(work)]
    isa = ["-march=rv32i","-Xassembler","-march="+march,"-mabi=ilp32"]
    suffix = ["-DTEST_FLEN=32",f'-DTEST_FILE="{filename}"',program]
    readelf = cc.with_name("riscv64-unknown-elf-readelf")
    def compile_elf(dest,mode,extra):
        if spec is not None:
            ctx.row["phase"]=mode
        check(not dest.exists() and digest(read(program))==expected_source, "fresh-build")
        args=prefix+["-o",dest]+isa+extra+suffix
        if ext:
            rc,log=ctx.call("gcc-"+mode,args,60,cwd=work,expected=None)
            check(rc==0,matrix.gcc_reason(log))
        else:
            ctx.call("gcc-"+mode,args,60,cwd=work)
        attrs = ctx.call("attributes-"+mode,[readelf,"-A",dest],15,cwd=work)
        info,pcs = layout(read(dest),attrs,labels,spec)
        ctx.record[mode] = dict(sha256=digest(read(dest)),bytes=dest.stat().st_size,
                                assembly=march,**info)
        if ext:
            ctx.obs[mode]=matrix.image(read(dest),info)
        return info,pcs
    mid,_ = compile_elf(intermediate,"intermediate",["-DSIGNATURE",*flags])
    if spec is not None:
        ctx.row.update(phase="sail",intermediate=digest(read(intermediate)),header=digest(head),
                       profile=fingerprint(ctx.record["source"]["profile"]))
    check(not sig.exists() and not result.exists(), "stale-reference")
    cmd=[sail,"--config",profile/"sail.json","--test-signature="+str(sig),
         "--signature-granularity","4",intermediate]
    if ext:
        rc,output=ctx.call("sail",cmd,100,cwd=work,expected=None)
        ctx.obs["sail"]=matrix.sail_observe(output,rc,sig)
        ctx.obs["sail_detail"]=dict(
            summary_fail=output.count(f'RVCP-SUMMARY: TEST FAILED - Test File "{filename}"'),
            sigrun=output.count(f'RVCP-SUMMARY: TEST SIGRUN - Test File "{filename}"'),
            overflow=output.count("RVCP: Trap signature overflow in sig mode. Increase TRAP_SIGUPD_COUNT for this test."),
            end=output.count("RVCP: END OF DEBUG INFORMATION"),
            trap_hint=output.lower().count("trap signature"),abort=output.count("The trap handler aborted"),
            htif=output.lower().count("htif"))
        ctx.row.update(sail_rc=rc,sail_log=digest(output.encode()))
        if rc!=0:
            ctx.row["hint"]=matrix.sail_hint(output)
            check(False,"nonzero-exit")
    else:
        output=ctx.call("sail",cmd,100,cwd=work)
    banner = f'RVCP-SUMMARY: TEST SIGRUN - Test File "{filename}"'
    check(output.count("RVCP-SUMMARY")==1 and banner in output.splitlines()
          and output.splitlines().count("SUCCESS")==1
          and not re.search("FAILED|fatal|error|timeout|TEST PASSED",output,re.I), "sail-verdict")
    for field, key in [("HTIF located at","tohost"),("begin_signature:","begin"),
                       ("end_signature:","end"),("Entry point:","entry")]:
        values = re.findall("^"+field+r"\s+(0x[0-9a-fA-F]+)$",output,re.M)
        check(len(values)==1 and int(values[0],16)==mid[key], "sail-elf-map")
    sigdata = read(sig)
    asm,expected = signature(sigdata,spec is None)
    check(len(expected)==mid["end"]-mid["begin"], "signature-bounds")
    write_once(result,asm)
    ctx.record["sail_reference"] = dict(signature=digest(sigdata),results=digest(asm),
        words=len(expected)//4,entry=mid["entry"],output=digest(output.encode()),rc=0)
    if spec is not None:
        ctx.row.update(sail_rc=0,sail_log=digest(output.encode()),words=len(expected)//4,
                       signature=digest(sigdata),results=digest(asm))
    meta,pcs = compile_elf(final,"selfcheck",["-DRVTEST_SELFCHECK",
                   '-DSIGNATURE_FILE="'+str(result)+'"',"-DXLEN=32"])
    for key in ("entry","begin","end","tohost","fromhost"):
        check(meta[key]==mid[key], "selfcheck-address")
    if ext:
        check(mid["arch"]==meta["arch"],"an-attributes")
        ctx.row["arch_id"]=digest(meta["arch"].encode())
        pcs=matrix.locations(ctx,final,meta,spec)
    original = read(final)
    if spec is not None:
        off=meta["sigoff"]
        check(len(expected)==meta["end"]-meta["begin"] and len(expected)>=4
              and original[off:off+len(expected)]==expected,"embedded-signature")
        check(read(program)==source["tests/"+testcase] and digest(read(work/"rvtest_config.h"))==HEADER
              and read(sig)==sigdata and read(result)==asm and all(read(profile/n)==v for n,v in cfg.items()),
              "input-drift")
        ctx.record["registered"]=[dict(id=testcase,sha256=digest(original),expected="PASS",march=march,abi="ilp32")]
        ctx.row.update(elf=digest(original),pc_map=fingerprint(list(pcs.items())),
                       **{k:meta[k] for k in ("begin","end","tohost","fromhost","entry","sigoff","flags")})
        return (testcase,final),meta,pcs
    changed, word = control(original,meta,expected)
    write_once(negative,changed)
    attrs = ctx.call("attributes-control",[readelf,"-A",negative],15,cwd=work)
    check(layout(read(negative),attrs,labels)==(meta,pcs) and read(final)==original
          and read(program)==source["tests/"+testcase] and digest(read(work/"rvtest_config.h"))==HEADER
          and read(sig)==sigdata and read(result)==asm
          and all(read(profile/n)==v for n,v in cfg.items()),"input-drift")
    ctx.record["registered"] = [
        dict(id=ID,sha256=digest(original),expected="PASS",march=MARCH,abi="ilp32"),
        dict(id=NEG,sha256=digest(changed),expected="FAIL",diagnostic="canary",
             address=meta["begin"],offset=meta["sigoff"],delta_bytes=1,bit=0,
             original_word=word,control_word=word^1,march=MARCH,abi="ilp32")]
    return [(ID,final),(NEG,negative)],meta,pcs,word

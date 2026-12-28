# SPDX-License-Identifier: Apache-2.0
"""Single-test adaptation of B0 build_plan.py. Real Sail first, always."""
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


def build(ctx, source, udbtext):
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
    program = ctx.temp/"tests"/ID
    write_once(program,source["tests/"+ID])
    labels = source_labels(read(program))
    head = config_header(recipe,udbtext)
    write_once(work/"rvtest_config.h",head)
    ctx.record["source"] = dict(id=ID,bytes=program.stat().st_size,sha256=SRC,
        label_count=len(labels),profile={n:digest(read(profile/n)) for n in cfg},
        header=digest(head),config_method="fixed-UDB-header-reconstruction",full_udb_validation=False)
    devices = parse(cfg["sail.json"])["platform"]
    flags = []
    for k in ("clint","simple_interrupt_generator"):
        device = devices[k]
        check(device["supported"] is True and type(device["base"]) is int,"sail-platform")
        flags.append("-DSAIL_"+k.upper()+"_BASE_ADDRESS="+hex(device["base"]))
    intermediate = work/"I-add-00.sig.elf"
    sig = work/"I-add-00.sig"
    result = work/"I-add-00.results"
    final = work/"I-add-00.elf"
    negative = work/"control.elf"
    prefix = [cc,"-Wl,--no-warn-rwx-segments","-I"+str(profile),"-T"+str(profile/"link.ld"),
              "-O0","-g","-mcmodel=medany","-nostdlib","-I"+str(envdir),"-I"+str(work)]
    isa = ["-march=rv32i","-Xassembler","-march="+MARCH,"-mabi=ilp32"]
    suffix = ["-DTEST_FLEN=32",'-DTEST_FILE="I-add-00.S"',program]
    readelf = cc.with_name("riscv64-unknown-elf-readelf")
    def compile_elf(dest,mode,extra):
        check(not dest.exists() and digest(read(program))==SRC, "fresh-build")
        ctx.call("gcc-"+mode,prefix+["-o",dest]+isa+extra+suffix,60,cwd=work)
        attrs = ctx.call("attributes-"+mode,[readelf,"-A",dest],15,cwd=work)
        info,pcs = layout(read(dest),attrs,labels)
        ctx.record[mode] = dict(sha256=digest(read(dest)),bytes=dest.stat().st_size,
                                assembly=MARCH,**info)
        return info,pcs
    mid,_ = compile_elf(intermediate,"intermediate",["-DSIGNATURE",*flags])
    check(not sig.exists() and not result.exists(), "stale-reference")
    output = ctx.call("sail",[sail,"--config",profile/"sail.json","--test-signature="+str(sig),
                      "--signature-granularity","4",intermediate],100,cwd=work)
    banner = 'RVCP-SUMMARY: TEST SIGRUN - Test File "I-add-00.S"'
    check(output.count("RVCP-SUMMARY")==1 and banner in output.splitlines()
          and output.splitlines().count("SUCCESS")==1
          and not re.search("FAILED|fatal|error|timeout|TEST PASSED",output,re.I), "sail-verdict")
    for field, key in [("HTIF located at","tohost"),("begin_signature:","begin"),
                       ("end_signature:","end"),("Entry point:","entry")]:
        values = re.findall("^"+field+r"\s+(0x[0-9a-fA-F]+)$",output,re.M)
        check(len(values)==1 and int(values[0],16)==mid[key], "sail-elf-map")
    sigdata = read(sig)
    asm,expected = signature(sigdata)
    check(len(expected)==mid["end"]-mid["begin"], "signature-bounds")
    write_once(result,asm)
    ctx.record["sail_reference"] = dict(signature=digest(sigdata),results=digest(asm),
        words=len(expected)//4,entry=mid["entry"],output=digest(output.encode()),rc=0)
    meta,pcs = compile_elf(final,"selfcheck",["-DRVTEST_SELFCHECK",
                   '-DSIGNATURE_FILE="'+str(result)+'"',"-DXLEN=32"])
    for key in ("entry","begin","end","tohost","fromhost"):
        check(meta[key]==mid[key], "selfcheck-address")
    original = read(final)
    changed, word = control(original,meta,expected)
    write_once(negative,changed)
    attrs = ctx.call("attributes-control",[readelf,"-A",negative],15,cwd=work)
    check(layout(read(negative),attrs,labels)==(meta,pcs) and read(final)==original
          and read(program)==source["tests/"+ID] and digest(read(work/"rvtest_config.h"))==HEADER
          and read(sig)==sigdata and read(result)==asm
          and all(read(profile/n)==v for n,v in cfg.items()),"input-drift")
    ctx.record["registered"] = [
        dict(id=ID,sha256=digest(original),expected="PASS",march=MARCH,abi="ilp32"),
        dict(id=NEG,sha256=digest(changed),expected="FAIL",diagnostic="canary",
             address=meta["begin"],offset=meta["sigoff"],delta_bytes=1,bit=0,
             original_word=word,control_word=word^1,march=MARCH,abi="ilp32")]
    return [(ID,final),(NEG,negative)],meta,pcs,word

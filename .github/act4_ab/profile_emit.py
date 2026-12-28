# SPDX-License-Identifier: Apache-2.0
"""Recreate the exact F research profile from licensed B0 templates and C3 inputs.
The restricted C-header renderer covers one fully specified configuration only.
This is not a general UDB schema validator.
"""
import json
import re
from checks import check, digest, parse

CFG = "c3_fpga_linux_cv32a6"
ROOT = "config/cores/cva6/"
HEADER = "442304391245337f38fb94d9f973f1e25f4786241ab38e7a8d3ab759b2de53b3"


def profiles(recipe, blobs, checksums):
    def patch(name, edits):
        lines = blobs[ROOT+name].decode("utf-8").splitlines()
        end = len(lines)
        for start, stop, replace in reversed(edits):
            check(0 <= start <= stop <= end, "template-hunk")
            lines[start:stop] = replace
            end = start
        return ("\n".join(lines)+"\n").encode()
    params = dict(recipe["params"])
    exts = dict(recipe["extensions"])
    check(len(exts)==len(recipe["extensions"])==30 and len(params)==len(recipe["params"])==88,
          "profile-size")
    check(exts["I"]=="2.1" and "Sm" in exts and "S" in exts and "U" in exts and
          params["NUM_USABLE_PMP_ENTRIES"]=="8" and params["MXLEN"]=="32"
          and params["TIME_CSR_IMPLEMENTED"]=="false", "c3-selection")
    config = ["$schema: config_schema.json#", "kind: architecture configuration", "type: fully configured",
              "name: "+CFG, "description: Local C3 research projection, not a certified profile",
              "implemented_extensions:"]
    for name,ver in exts.items():
        config += ["- name: "+name,"  version: = "+ver]
    config.append("params:")
    for key,value in params.items():
        config.append("  "+key+":"+(" "+value if type(value) is str else ""))
        if isinstance(value,list):
            config.extend("  - "+v for v in value)
    testconfig = ["name: "+CFG, "compiler_exe: riscv64-unknown-elf-gcc",
                  "objdump_exe: riscv64-unknown-elf-objdump","ref_model_exe: sail_riscv_sim",
                  "udb_config: "+CFG+".yaml","linker_script: link.ld","dut_include_dir: .",
                  "include_priv_tests: true"]
    generated = {
        CFG+".yaml": ("\n".join(config)+"\n").encode(),
        "link.ld": blobs[ROOT+"link.ld"],
        "test_config.yaml": ("\n".join(testconfig)+"\n").encode(),
        "rvmodel_macros.h": patch("rvmodel_macros.h",recipe["device_lines"]),
        "sail.json": patch("cv32a65x/sail.json",recipe["sail_lines"]),
    }
    check({n:digest(x) for n,x in generated.items()}==checksums, "five-profile-digests")
    check(parse(generated["sail.json"])["base"]["xlen"]==32, "sail-xlen")
    return generated


def config_header(recipe, generator_text):
    # Read only fixed template strings, never evaluate Ruby. udb-gen 0.1.15,
    # lib/udb-gen/cfg_header_base.rb and generators/cfg_c_header/generator.rb.
    text = generator_text.split("convention_lines = [",1)[1].split("\n      ]",1)[0]
    comments = re.findall(r'^\s*"([^"]*)",?$', text, re.M)
    check(len(comments)==13, "udb-template")
    guard = "UDB_CFG_"+CFG.upper()+"_H"
    header = ["/*"]
    for s in comments:
        s = s.replace("#{command_name}","cfg-c-header").replace("#{cfg_arch.name}",CFG)
        s = s.replace("#{define_directive}","#define")
        check("#{" not in s, "template-field")
        header.append(" * "+s if s else " *")
    header += [" */","","#ifndef "+guard,"#define "+guard,"","/* Implemented extensions */"]
    def emit(field):
        header.append("#define "+field)
    for name,ver in sorted(recipe["extensions"],key=lambda kv:kv[0].upper()):
        emit(name.upper()+"_SUPPORTED")
        emit(name.upper()+ver.replace(".","P")+"_SUPPORTED")
    header += ["","/* Configuration parameters */"]
    def identifier(s):
        return re.sub("[^A-Z0-9]+","_",s.upper()).strip("_")
    for name,val in sorted(recipe["params"]):
        k = "UDB_"+name
        if isinstance(val,list):
            if all(x in ("true","false") for x in val):
                for i,x in enumerate(val):
                    if x=="true":
                        emit(k+"_"+str(i))
            elif all(x.isdecimal() for x in val):
                for i in sorted(set(map(int,val))):
                    emit(k+"_"+str(i))
            else:
                for s in sorted(set(map(identifier,val))):
                    emit(k+"_"+s)
        elif val=="true":
            emit(k)
        elif val=="false":
            continue
        elif val.isdecimal():
            emit(k+" "+val)
            emit(k+"_"+val)
        else:
            emit(k+"_"+identifier(val))
    header += ["","#endif /* "+guard+" */",""]
    result = "\n".join(header).encode()
    check(digest(result) == HEADER, "udb-header")
    return result

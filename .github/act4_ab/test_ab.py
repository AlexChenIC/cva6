# SPDX-License-Identifier: Apache-2.0
"""Offline synthetic controls. No model, historical binaries or external programs."""
import base64
import copy
import io
import stat
import zipfile
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parent))
import checks as c
import publish as p
import supply

rejected=[]


def refuse(name,fn,*args):
    try:
        fn(*args)
    except (c.Reject,KeyError,ValueError,TypeError):
        rejected.append(name)
        return
    raise AssertionError(name)


def mock_trace(negative):
    base,host=0x80000000,0x80030000
    pcs={base+4*(i+1):0x00b50533 for i in range(392)}
    terminal=base+2048
    words=[(base,0x13,"")]
    if not negative:
        words += [(pc,w,"") for pc,w in pcs.items()]
    words += [(terminal,0x0012a023,f" mem 0x{host:08x} 0x{1+2*negative:08x}")]
    lines=[]
    for i,(pc,op,extra) in enumerate(words):
        lines.extend([f" {1+i//2} | core   0: 0x{pc:016x} (0x{op:08x}) DASM({op:08x})",
                      f"3 0x{pc:016x} (0x{op:08x})"+extra])
    text="\n".join(lines)+"\n"
    dis=None if negative else text.replace("DASM(","op(")
    stub=bytes(2048)+bytes.fromhex("23a01200")
    meta=dict(loads=[[base,base+len(stub),len(stub),0,5]])
    return [text,host,pcs,negative,dis,meta,stub]


def mock_case(i,sha,tree):
    fp=lambda j: c.digest(str(j).encode())
    case={"id":[c.ID,c.NEG][i],"target":c.TARGET,"key":"ab04-"+["original-","canary-"][i]+sha[:12],
          "sha":sha,"tree":tree,"march":c.MARCH,"source":c.SRC,"model":fp(0),"model_after":fp(0),
          "raw_status":["PASS","FAIL"][i],"elf":fp(i+1),"manifest":fp(31+i),"imported":fp(i+1),
          "after":fp(i+1),"report":fp(i+3),"run_manifest":fp(i+5),"stdout":fp(i+7),
          "process":fp(i+9),"rvfi":fp(i+11),"cook_output":fp(18+i),"core":"cv32a6",
          "observed_cook_status":["pass","fail"][i],"cook_status":["pass","fail"][i],
          "step_status":["pass","fail"][i],"cook_rc":i,"driver_rc":i,"cycles":500,
          "driver":["SUCCESS","FAILED"][i],"uart":["PASSED","FAILED"][i],"rvcp_count":1}
    if i:
        case.update(diagnostic="EXPECTED_CANARY_FAILURE",mutation="begin_signature[0] xor 1",original=fp(1))
    else:
        case.update(dasm=fp(25))
    case.update(c.retire(*mock_trace(i)))
    return case


def fixture(lock):
    sha="a"*40
    tree="b"*40
    fp=lambda j: c.digest(str(j).encode())
    rec={"workflow":fp(7),"lock":fp(8),"installed":fp(9),"source":{"sha256":c.SRC,"header":p.HEADER,
          "profile":lock["profile"]},"model":{"sha256":fp(0),"report":fp(3),"compile_command":fp(4)},
          "intermediate":{"sha256":fp(5)},"selfcheck":{"sha256":fp(1),"begin":0x80008000,
          "end":0x80008000+61632,"tohost":0x80030000,"fromhost":0x80030008,"entry":0x80000000,
          "flags":1,"sigoff":32768},"registered":[{"sha256":fp(1)},{"sha256":fp(2)}],
          "sail_reference":{"signature":c.SIG,"results":c.RESULTS,"output":fp(28),"words":15408},
          "cases":[mock_case(i,sha,tree) for i in (0,1)],"git_tree":dict.fromkeys(range(12),"d"*40)}
    tools={k:{"file":fp(7),"version":fp(12)} for k in p.TOOLS}
    job=SimpleNamespace(record=rec,sha=sha,tree=tree,lock=lock,start=time.monotonic(),
               stage="complete",step="git-rev-parse",calls=[dict(log=fp(21),rc=0)],tools=tools,inputs={})
    os.environ["RUN_ID"]="345"
    return p.project(job,"MATCH","none")


def mock_wheel(variant):
    # A zip of inert in-memory text only. Never import or install its contents.
    raw=io.BytesIO()
    rd="demo_pkg-1.dist-info/"
    data={"demo_pkg/test.txt":b"example",rd+"METADATA":b"Name: Demo_Pkg\nVersion: 1\n\n"}
    data["demo_pkg/py.typed"]=b""
    if variant=="path":
        data["../file"]=b"outside"
    if variant=="prefix":
        data["demo_pkg"]=b"shadow"
    if variant=="hook":
        data["a.pth"]=b"bad"
    record=rd+"RECORD"
    index=[record+",,\n"]
    with zipfile.ZipFile(raw,"w") as z:
        if variant!="implicit":
            z.writestr("demo_pkg/",b"bad" if variant=="not-empty" else b"")
        for path,value in data.items():
            entry=zipfile.ZipInfo(path)
            if variant=="link":
                entry.external_attr=(stat.S_IFLNK|0o777)<<16
            z.writestr(entry,value)
            h=base64.urlsafe_b64encode(c.hashlib.sha256(value).digest()).decode().rstrip("=")
            index.append(f"{path},sha256={h},{len(value)}\n")
        if variant=="missing":
            index.pop(1)
        if variant=="empty-missing":
            index.pop()
        if variant=="empty-length":
            index[-1]=index[-1].replace(",0",",1")
        if variant=="empty-hash":
            index[-1]=index[-1].replace("sha256=4","sha256=5")
        if variant=="extra":
            index.append("extra,,\n")
        z.writestr(record,"".join(index).replace("sha256=","sha384=" if variant=="hash" else "sha256="))
    with zipfile.ZipFile(raw) as z:
        got=dict(supply.wheel_data(z,"bad" if variant=="name" else "demo-pkg",
                                   {"version":"2" if variant=="version" else "1"}))
        assert set(got)==set(data)|{record}


def test():
    mock_wheel("implicit")
    mock_wheel("explicit")
    for v in ("path","prefix","hook","not-empty","link","missing","extra","hash","name","version",
              "empty-missing","empty-length","empty-hash"):
        refuse("wheel-"+v,mock_wheel,v)
    refuse("empty-elf",supply.write_once,None,b"")
    lock=c.parse(c.read(Path(__file__).resolve().parent/"lock.json"))
    for value in (0,1):
        assert c.abi_flags(value)==value
    for value in (2,3,4,8,16,128,True):
        refuse("flags-"+str(value),c.abi_flags,value)
    for i in (0,1):
        args=mock_trace(i)
        raw=args[0]
        for kind,bad in [("none",""),("suffix",raw+"garbage\n"),("truncated",raw.rsplit("\n",3)[0]+"\n"),
                         ("extra",raw+raw),("after",raw+"\n".join(raw.splitlines()[:2])+"\n"),
                         ("pc",raw.replace("0000000080000000","0000000080000004",1)),
                         ("store",raw.replace("0012a023","0022a023")),
                         ("two-mem",raw.replace(" mem "," mem 0x00000000 0x00000000 mem ")),
                         ("bad-comment",raw.replace(" mem "," mixed mem ")),
                         ("axi-response",raw.replace(" mem "," R Response Errored mem ")),
                         ("mode",raw.replace("3 0x","1 0x",1)),
                         ("early",raw.replace("1 | core","9900 | core",1))]:
            refuse("trace"+str(i)+kind,c.retire,bad,*args[1:])
        for j,value in ((1,0x80030004),(2,{}),(3,1-i),(4,""),(6,bytes(2052))):
            a=args.copy()
            a[j]=value
            refuse(f"evidence-{i}-{j}",c.retire,*a)
    orig=bytes(range(16))
    ctl,word=c.control(orig,dict(sigoff=4,begin=4,end=12),orig[4:12])
    assert word==0x07060504 and ctl[4]==5 and orig[4]==4
    refuse("bad-sig",c.control,orig,dict(sigoff=4,begin=4,end=12),orig[:8])
    refuse("dup-json",c.parse,b'{"id":1,"id":2}')
    good=fixture(lock)
    validate=lambda data:p.validate(data,lock,"a"*40,"b"*40,"345",True)
    validate(good)
    for i in (0,1):
        for key,bad in [("id",c.NEG if not i else c.ID),("model","7"*64),("elf","7"*64),("sha","d"*40),
                        ("tree","c"*40),("driver_rc",1-i),("cook_rc",1-i),("cook_rc",True),("march","rv32i"),
                        ("tohost_raw",0),("terminal_writes",2),("rvcp_count",0),("uart",None),("core","fake"),
                        ("retired_add_labels",1),("entry_count",0),("dasm","raw"),("report","extra"),
                        ("rvfi",""),("source",""),("unknown",1),("raw_status","PASS" if i else "FAIL")]:
            mutant=copy.deepcopy(good)
            mutant["cases"][i][key]=bad
            refuse(f"case-{i}-{key}-{bad}",validate,mutant)
    for key,bad in [("cases",[]),("cases",good["cases"][:1]),("cases",good["cases"]*2),
                    ("attempt",True),("run",0),("status","FAIL"),("step","raw text"),
                    ("stolen",{}),("tools",{}),("signature_words",0),("elapsed_ms",None)]:
        refuse("root-"+key,validate,{**good,key:bad})
    for key in ("header","signature","results","profile","source","model","selfcheck","control"):
        refuse("hash-"+key,validate,{**good,"hashes":{**good["hashes"],key:"a"*64}})
    fail={**good,"cases":[],"status":"INCOMPLETE","stage":"host","error":"timeout","cause":"timeout","tools":{}}
    p.validate(fail,lock,"a"*40,"b"*40,"345",False)
    refuse("incomplete",validate,fail)
    assert p.reason(c.Reject("nonzero-exit"))=="tool-exit"
    assert p.reason(c.Reject("/secret/unknown"))=="bad-input"
    assert p.reason(c.Reject("mixed-or-axi-error"))=="mixed-or-axi-error"
    assert p.reason(FileNotFoundError("/private-log"))=="missing-file"
    for cause in ("/untrusted","none",True,None):
        refuse("failure-cause-"+str(cause),p.validate,{**fail,"cause":cause},
               lock,"a"*40,"b"*40,"345",False)
    print(c.json.dumps({"mode":"local-synthetic-only","rejected":len(rejected),"cases":rejected}))


if __name__=="__main__":
    test()

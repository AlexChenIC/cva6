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
    rec["host_checks"]=[dict(phase=phase,checks=dict.fromkeys(supply.HOST_KEYS,"ok"),
                             modes={},packages={k:c.digest(k.encode()) for k in supply.CM_HOST},
                             versions=fp(12),verified=dict.fromkeys(supply.HOST_KEYS,fp(8)))
                        for phase in supply.HOST_PHASES]
    rec["workflow"]=lock["workflow_sha256"]
    rec["lock"]=c.digest(c.read(Path(__file__).resolve().parent/"lock.json"))
    rec["cmake"]={"version":supply.CM_VERSION,"modules":lock["cmake"]["module_tree"],"archive":fp(50),
                  "private":40,"host":6,"mapped":fp(51),"platform":fp(52),"jobs":3}
    tools["cmake"]["file"]=lock["cmake"]["executable"]["sha256"]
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
    fail={**good,"cases":[],"status":"INCOMPLETE","dut":"NOT_RUN","stage":"host","error":"timeout","cause":"timeout","tools":{}}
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


def copy_tests():
    import tarfile
    import tempfile
    from unittest.mock import patch
    import runner

    failed=[]
    passed=[]

    def denied(name,expected,fn,*args):
        try:
            fn(*args)
        except c.Reject as fault:
            assert str(fault)==expected,(name,str(fault))
            assert p.reason(fault)==expected
            failed.append(name)
            return
        raise AssertionError(name)

    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp).resolve()
        folder=root/"pkg-gcc"
        folder.mkdir()
        src=folder/"src"
        src.write_bytes(b"test")

        def copy(key="copy",link="src",used=4):
            info=tarfile.TarInfo(key)
            info.type=tarfile.LNKTYPE
            info.linkname=link
            return supply._copy_tool(folder,info,{"src","dir","soft","many",key},used)

        for length in (1<<24,(1<<24)+1,21018992,20991312):
            data=b"X"*(length-1)+b"!"
            src.write_bytes(data)
            src.chmod(0o755)
            dest=folder/("bin/tool-"+str(length))
            assert copy(dest.relative_to(folder).as_posix(),used=length)==2*length
            assert c.read(dest,length)==data and c.digest(data)==c.digest(dest.read_bytes())
            assert dest.stat().st_nlink==src.stat().st_nlink==1 and not dest.samefile(src)
            assert dest.stat().st_mode & 0o777==0o755
            passed.append(length)
            generic=root/("normal-"+str(length))
            if length==1<<24:
                supply.write_once(generic,data)
            else:
                denied("ordinary-"+str(length),"unsafe-file",supply.write_once,generic,data)

        src.write_bytes(b"")
        denied("empty","tool-copy-source",copy)
        with src.open("wb") as f:
            f.truncate((300<<20)+1)  # sparse, rejected before the payload is read
        denied("over-300","tool-copy-source",copy)
        src.write_bytes(b"data")
        denied("quota","archive-link-size",copy,"copy","src",6500000000-4)
        assert not (folder/"copy").exists()
        assert copy("edge","src",6500000000-5)==6499999999
        denied("exists","tool-copy-write",copy,"edge")
        assert (folder/"edge").read_bytes()==b"data"
        (folder/"dir").mkdir()
        denied("directory","tool-copy-source",copy,"copy","dir")
        (folder/"soft").symlink_to(src)
        denied("symlink-source","tool-copy-source",copy,"copy","soft")
        os.link(src,folder/"many")
        denied("multi-link","tool-copy-source",copy,"copy","many")
        (folder/"many").unlink()
        denied("outside-dest","archive-path",copy,"../out")
        denied("outside-source","archive-path",copy,"copy","../outside")
        denied("unlisted","tool-link",copy,"copy","other")
        (folder/"jump").symlink_to(root,target_is_directory=True)
        try:
            copy("jump/out")
        except (tarfile.FilterError,c.Reject):
            failed.append("indirect-parent")
        else:
            raise AssertionError("indirect-parent")
        assert not (root/"out").exists()
        for key,bad in (("badbytes",b"Data"),("short",b"dat"),("long",b"data!")):
            def drift(path,limit):
                value=c.read(path,limit)
                return value if path==src else bad
            with patch.object(supply,"read",drift):
                denied(key,"tool-copy-readback",copy,key)

        ctx=SimpleNamespace(temp=root,tools={},call=lambda *a:"version")
        runner.Job.tool(ctx,"gcc",src,["--version"])
        assert ctx.tools["gcc"]["file"]==c.digest(b"data")
        def changed(*args):
            src.write_bytes(b"Data")
            return "version"
        ctx.call=changed
        denied("tool-drift","tool-drift",runner.Job.tool,ctx,"gcc",src,["--version"])
        assert ctx.step=="version-post-gcc"
        src.write_bytes(b"")
        denied("tool-pre","unsafe-file",runner.Job.tool,ctx,"gcc",src,["--version"])
        assert ctx.step=="version-pre-gcc"

        # Both ingress and extraction are local fixtures. Use the actual streamed
        # tar handler with a synthetic regular member and a GNU hardlink.
        ctx.temp=root/"second"
        ctx.temp.mkdir()
        ctx.lock={"assets":{"gcc":{},"sail":{},"verilator":{}}}
        streams={}
        for name,fmt in (("gcc","xz"),("sail","gz"),("verilator","gz")):
            tar=root/(name+".tar."+fmt)
            with tarfile.open(tar,"w:"+fmt) as f:
                obj=tarfile.TarInfo("bin/real")
                obj.size=len(data)
                f.addfile(obj,io.BytesIO(data))
                link=tarfile.TarInfo("bin/copy")
                link.type=tarfile.LNKTYPE
                link.linkname=obj.name
                f.addfile(link)
            with patch.object(supply,"fetch",return_value=tar) as fetch:
                expanded=supply.unpack(ctx,name,fmt)
                fetch.assert_called_once_with(ctx,name,ctx.lock["assets"][name])
                assert c.read(expanded/"bin/copy",len(data))==data
                streams[name]=fmt
        with patch.object(supply,"fetch") as fetch:
            denied("not-tool","tool-archive",supply.unpack,ctx,"arch","gz")
            denied("wrong-format","tool-archive",supply.unpack,ctx,"verilator","xz")
            fetch.assert_not_called()
        lib=root/"markers"
        lib.mkdir()
        with patch.object(supply,"wheel_data",return_value=[("demo/py.typed",b"")]):
            supply.materialize_wheel(None,"demo",{},lib)
        assert c.read(lib/"demo/py.typed",empty=True)==b""
        denied("ordinary-empty","unsafe-file",c.read,lib/"demo/py.typed")

    lock=c.parse(c.read(Path(__file__).resolve().parent/"lock.json"))
    fail={**fixture(lock),"status":"INCOMPLETE","dut":"NOT_RUN","cases":[],"stage":"cross","error":"rejected","tools":{}}
    for code in ("tool-copy-source","tool-copy-write","tool-copy-readback","archive-link-size",
                 "tool-link","unsafe-file","tool-drift"):
        for step in ("input-gcc","version-pre-gcc","version-gcc","version-post-gcc"):
            p.validate({**fail,"cause":code,"step":step},lock,"a"*40,"b"*40,"345",False)
    for k in ("step","cause"):
        try:
            p.validate({**fail,"step":"input-gcc","cause":"tool-copy-source",k:"untrusted /path"},
                       lock,"a"*40,"b"*40,"345",False)
        except c.Reject:
            failed.append("not-public-"+k)
        else:
            raise AssertionError(k)
    print(c.json.dumps({"mode":"local-synthetic-AD","copies":passed,"refused":failed,
                        "streams":streams,"streamed_tar":len(data),"marker":True,"failure_receipts":28}))


def cmake_tests():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    import runner
    lock=c.parse(c.read(Path(__file__).resolve().parent/"lock.json"))
    spec=lock["cmake"]
    failed=[]
    def denied(name,reason,fn,*args):
        try:
            fn(*args)
        except c.Reject as ex:
            assert str(ex)==reason,(name,str(ex))
            failed.append(name)
        else:
            raise AssertionError(name)

    pkg=spec["packages"]["cmake"]
    ident="|".join(("cmake",pkg["version"],"amd64",pkg["depends"]))
    supply._pkg_identity("cmake",pkg,ident)
    for k in ("amd64",pkg["version"],"libcurl4t64","cmake|"):
        denied("bad-"+k,"cmake-package",supply._pkg_identity,"cmake",pkg,ident.replace(k,"bad",1))
    host=dict.fromkeys(supply.CM_HOST,"1")
    edges=list(supply._version_edges(spec,host))
    assert len(edges)>70
    for key in ("cmake","cmake-data"):
        changed=copy.deepcopy(spec)
        changed["packages"][key]["version"]="0"
        denied("pin-"+key,"cmake-package",list,supply._version_edges(changed,host))
    denied("unknown-dep","cmake-deps",list,supply._version_edges({**spec,"aliases":{}},host))
    template="\tmake -C $(YAMLDIR)/build -j $(NUM_JOBS)\n\tmake -C $(YAMLDIR)/build install -j $(NUM_JOBS)\n"*2
    supply._makefile(template)
    for j in ("","0","4"):
        denied("unbounded-"+j,"cmake-jobs",supply._makefile,template.replace("$(NUM_JOBS)",j))
    for target in ("yaml-cpp-static","yaml-cpp","","install"):
        assert supply._spike_make(target)==["make","-j3","NUM_JOBS=3"]+([target] if target else [])
    denied("other-target","cmake-jobs",supply._spike_make,"all")
    with TemporaryDirectory() as tmp:
        base=Path(tmp).resolve()
        root=base/"cmake-root"
        root.mkdir()
        ctx=SimpleNamespace(temp=base,repo=base,calls=[],start=time.monotonic(),
               env=dict(PATH=str(base/"deb/usr/bin")+":/usr/bin:/bin",
                        LD_LIBRARY_PATH=str(base/"deb"/supply.CM_LIB)))
        orig=ctx.env.copy()
        sample=b"not an executable\n"
        binary=root/"usr/bin/cmake"
        supply.write_once(binary,sample)
        binary.chmod(0o700)
        fake=copy.deepcopy(spec)
        for pin in [fake["executable"],*fake["libraries"].values()]:
            pin.update(bytes=len(sample),sha256=c.digest(sample))
        ctx.cm_system={}
        for name in fake["platform"]:
            path=base/name
            supply.write_once(path,sample)
            ctx.cm_system[name]=(path,c.digest(sample),"version")
        for name,entry in fake["libraries"].items():
            file=root/entry["path"]
            supply.write_once(file,sample)
            if name!=file.name:
                (file.parent/name).symlink_to(file.name)
        denied("empty-data","cmake-modules",supply._module_check,root,spec)
        supply.write_once(root/"usr/share/cmake-3.28/Modules/CMake.cmake",b"modified")
        denied("missing-modules","cmake-modules",supply._module_check,root,spec)
        denied("bad-exe","cmake-binary",supply._private_bytes,root,spec["executable"],"cmake-binary")
        ctx.host_versions=dict.fromkeys(supply.CM_HOST,"version")
        ctx.host_snapshot={"abi-"+supply.ABI[n][1]:v[:2] for n,v in ctx.cm_system.items()}
        with supply._cmake_environment(ctx,root):
            cmd,files=supply._cmake_paths(ctx,root,fake)
            assert cmd==binary and len(files)==47 and ctx.env["NUM_JOBS"]=="3"
            for key in ("PATH","LD_LIBRARY_PATH","CXX","CC"):
                with patch.dict(ctx.env,{key:"/unapproved"}):
                    denied("wrong-"+key,"cmake-path",supply._cmake_paths,ctx,root,fake)
            def line(path):
                st=path.stat()
                return "0-1 r-xp 0 %x:%x %d %s\n"%(os.major(st.st_dev),os.minor(st.st_dev),st.st_ino,path)
            memory="".join(map(line,files))
            supply._observed(memory,files)
            denied("no-load","cmake-load",supply._observed,"",files)
            denied("missing-load","cmake-load",supply._observed,memory.split("\n",1)[1],files)
            denied("system-fallback","cmake-load",supply._observed,memory.replace(str(binary),"/bin/cmake"),files)
            denied("wrong-inode","cmake-load",supply._observed,memory.replace(str(binary.stat().st_ino)+" ", "0 ",1),files)
            item=root/fake["libraries"]["libcurl.so.4"]["path"]
            item.unlink()
            denied("missing-lib","cmake-library",supply._cmake_paths,ctx,root,fake)
            supply.write_once(item,b"altered")
            denied("bad-lib","cmake-library",supply._cmake_paths,ctx,root,fake)
        assert orig==ctx.env
        for key in ("PATH","LD_LIBRARY_PATH"):
            with patch.dict(ctx.env,{key:"/usr/local/bin:"+ctx.env[key]}):
                denied("unapproved-"+key,"cmake-path",supply._cmake_environment(ctx,root).__enter__)
        with patch.object(runner.subprocess,"Popen") as process:
            process.return_value.wait.return_value=2
            denied("nonzero","nonzero-exit",runner.Job.call,ctx,"cmake-compile",["false"],15)
            assert ctx.calls[-1]["rc"]==2
        class Body:
            def __init__(self):
                self.b=io.BytesIO(sample)
            def read(self,n):
                return self.b.read(n)
        for i,key in enumerate(("size","sha256")):
            mod={**pkg,"size":len(sample),"sha256":c.digest(sample)}
            mod[key]=1 if key=="size" else "0"*64
            with patch.object(supply.http.client,"HTTPSConnection") as factory:
                response=factory.return_value.getresponse.return_value
                response.status=200
                response.getheader.return_value="identity"
                response.read.side_effect=Body().read
                denied("invalid-"+key,("asset-length" if key=="size" else "asset-digest"),
                       supply.fetch,ctx,"synthetic"+str(i),mod)
    good=fixture(lock)
    for k,v in (("host",0),("private",True),("archive","wrong"),("modules","a"*64),
                ("version","3.27"),("jobs",4),("path","extra")):
        bad={**good,"cmake":{**good["cmake"],k:v}}
        denied("receipt-"+k,"proof-cmake",p.validate,bad,lock,"a"*40,"b"*40,"345",True)
    denied("missing-result","proof-cmake",p.validate,{**good,"cmake":None},lock,"a"*40,"b"*40,"345",True)
    bad=copy.deepcopy(good)
    bad["tools"]["cmake"]["file"]="0"*64
    denied("receipt-exe","proof-cmake-binding",p.validate,bad,lock,"a"*40,"b"*40,"345",True)
    print(c.json.dumps({"mode":"local-synthetic-AE","refused":failed,"edges":len(edges),
                       "fake_maps":47,"restored":True,"executed":False}))


def host_tests():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    lock=c.parse(c.read(Path(__file__).resolve().parent/"lock.json"))
    spec=lock["cmake"]
    rejected_af=[]
    def denied(name,code,fn,*args):
        try:
            fn(*args)
        except c.Reject as ex:
            assert str(ex)==code,(name,str(ex))
            rejected_af.append(name)
        else:
            raise AssertionError(name)
    def attrs(mode,uid=0,size=8):
        return SimpleNamespace(st_uid=uid,st_mode=stat.S_IFREG|mode,st_size=size)
    supply._leaf(attrs(0o644))
    for label,field,expected in [("nonroot",attrs(0o644,42),"owner"),("group",attrs(0o664),"mode"),
            ("world",attrs(0o646),"mode"),("setuid",attrs(0o4644),"mode"),
            ("setgid",attrs(0o2644),"mode"),("oversize",attrs(0o644,size=(64<<20)+1),"oversize")]:
        denied(label,expected,supply._leaf,field)
    before=(1,2,0,0,0o644,5,1,7,8)
    for i in range(len(before)):
        after=list(before)
        after[i]+=1
        denied("change-"+str(i),"object" if i<2 else "changed",supply._same,before,tuple(after))

    class Guest:
        def __init__(self):
            self.record={}
            self.version="10"
            self.omit=None
            self.owner=True
            self.steps=[]
        def call(self,step,args,seconds):
            self.step=step
            self.steps.append(step)
            if step=="cmake-host":
                return "\n".join(f"{k}|amd64|{self.version}|installed" for k in supply.CM_HOST if k!=self.omit)
            if step=="cmake-owners":
                return "\n".join(str(abi/k) for k,(pkg,_) in supply.ABI.items()
                                 if pkg==args[-1] and self.owner)
            assert step=="cmake-compare"
            return ""
    original=supply._root_owned
    def owned(st,*where):
        # The local test directory is owned by this test process.
        assert st.st_uid==os.getuid()
        original(SimpleNamespace(st_mode=st.st_mode,st_uid=0),*where)
    with TemporaryDirectory() as tmp:
        base=Path(tmp).resolve()
        docs=base/"docs"
        abi=base/"abi"
        abi.mkdir()
        for k in supply.CM_HOST:
            supply.write_once(docs/k/"copyright",b"license\n")
        for k in supply.ABI:
            supply.write_once(abi/k,b"library\n")
        with patch.object(supply,"DOCROOT",docs),patch.object(supply,"ABIROOT",abi),\
             patch.object(supply,"_root_owned",owned):
            (docs/"alias").symlink_to("libc6")
            (docs/"escape").symlink_to("../abi")
            (docs/"cycle").symlink_to("cycle")
            (docs/"bad").touch()
            (docs/"absolute").symlink_to(base/"abi")
            (docs/"broken").symlink_to("absent")
            assert supply._host_data(docs,Path("alias/copyright"))[0]==docs/"libc6/copyright"
            for rel,reason in (("bad","empty"),("absent","missing"),("cycle","link"),
                     ("broken","missing"),("escape","boundary"),("absolute","boundary"),
                     ("libc6","type"),("bad/leaf","directory")):
                assert supply._observe(docs,Path(rel),None,None)==(reason,None)
                rejected_af.append(rel)
            guest=Guest()
            supply.host_evidence(guest,spec,"early")
            for phase in supply.HOST_PHASES[1:]:
                supply.host_evidence(guest,spec,phase)
            assert len(guest.cm_system)==6 and len(guest.record["deb_licenses"])==4
            denied("repeat","abi-order",supply.host_evidence,guest,spec,"installed")
            guest=Guest()
            guest.omit="procps"
            denied("absent-pkg","abi-package",supply.host_evidence,guest,spec,"early")
            guest.omit=None
            guest.version="!"
            denied("bad-version","abi-version",supply.host_evidence,guest,spec,"early")
            guest=Guest()
            guest.owner=False
            denied("ownership","abi-package",supply.host_evidence,guest,spec,"early")
            guest=Guest()
            supply.host_evidence(guest,spec,"early")
            guest.version="12"
            denied("version-drift","abi-version",supply.host_evidence,guest,spec,"probe")
            guest=Guest()
            supply.host_evidence(guest,spec,"early")
            target=abi/"libc.so.6"
            target.rename(abi/"former")
            supply.write_once(target,b"library\n")
            denied("replaced-ABI","abi-object",supply.host_evidence,guest,spec,"probe")
            guest=Guest()
            supply.host_evidence(guest,spec,"early")
            target.write_bytes(b"edited")
            denied("in-place-ABI","abi-changed",supply.host_evidence,guest,spec,"probe")
            guest=Guest()
            (docs/"libc6/copyright").write_bytes(b"")
            denied("zero-first","abi-empty",supply.host_evidence,guest,spec,"early")
            codes=guest.record["host_checks"][0]["checks"]
            assert codes["notice-libc6"]=="empty" and list(codes.values()).count("ok")==9
    good=fixture(lock)
    validate=lambda d:p.validate(d,lock,"a"*40,"b"*40,"345",True)
    validate(good)
    fail={**good,"native":"REJECTED","host_checks":guest.record["host_checks"],"cases":[],"status":"INCOMPLETE","dut":"NOT_RUN",
          "step":"host-files","stage":"host","cause":"abi-empty","error":"rejected","cmake":None}
    p.validate(fail,lock,"a"*40,"b"*40,"345",False)
    for tag in supply.HOST_REASONS:
        assert p.reason(c.Reject("abi-"+tag))=="abi-"+tag
    for key in ("checks","verified","versions","phase"):
        bad=copy.deepcopy(good)
        bad["host_checks"][0][key]="untrusted"
        try:
            validate(bad)
        except c.Reject:
            rejected_af.append("bad-"+key)
        else:
            raise AssertionError(key)
    denied("none-on-success","proof-host-count",validate,{**good,"host_checks":[]})
    denied("incomplete-on-success","proof-host-count",validate,{**good,"host_checks":fail["host_checks"]})
    bad=copy.deepcopy(good)
    bad["host_checks"][-1]["verified"]["abi-c"]="9"*64
    denied("late-drift","proof-host-drift",validate,bad)
    denied("wrong-cause","proof-host-result",p.validate,{**fail,"cause":"abi-type"},
           lock,"a"*40,"b"*40,"345",False)
    print(c.json.dumps({"mode":"local-synthetic-AF","refused":rejected_af,"phases":len(supply.HOST_PHASES),
                         "checks":len(supply.HOST_KEYS),"model_executed":False}))


def mode_tests():
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    import runner
    lock=c.parse(c.read(Path(__file__).resolve().parent/"lock.json"))
    spec=lock["cmake"]
    seq=[]
    def reject(tag,fn,*args):
        try:
            fn(*args)
        except c.Reject as ex:
            seq.append([tag,str(ex)])
            return str(ex)
        raise AssertionError(tag)
    class StopHere(Exception):
        pass
    class Guest:
        def __init__(self):
            self.record={}
            self.lock=lock
        def call(self,step,args,seconds):
            if step=="cmake-host":
                return "\n".join(f"{k}|amd64|1:2.3-4~test|installed" for k in supply.CM_HOST)
            if step=="cmake-owners":
                return "\n".join(str(abi/k) for k,(pkg,_) in supply.ABI.items() if pkg==args[-1])
            assert step in ("dpkg-query","cmake-compare")
            return ""
        def verify(self):
            pass
        def tool(self,*args):
            pass
    with TemporaryDirectory() as tmp:
        base=Path(tmp).resolve()
        docs,abi=base/"docs",base/"abi"
        abi.mkdir()
        for k in supply.CM_HOST:
            supply.write_once(docs/k/"copyright",b"license\n")
        for k in supply.ABI:
            supply.write_once(abi/k,b"library\n")
        real=supply._root_owned
        def scenario(label,level,point,affected,mask,owner=0):
            guest=Guest()
            calls=[]
            def owned(st,where,when):
                hit=where==level and when==point and st.st_ino in affected
                calls.append((where,when,hit))
                real(SimpleNamespace(st_mode=st.st_mode | (mask if hit else 0),
                                     st_uid=owner if hit else 0),where,when)
            with patch.object(supply,"DOCROOT",docs),patch.object(supply,"ABIROOT",abi),\
                 patch.object(supply,"_root_owned",owned),\
                 patch.object(supply,"act_inputs",side_effect=StopHere) as next_stage:
                if label=="clean":
                    try:
                        runner.Job.execute(guest)
                    except StopHere:
                        assert guest.stage=="sources" and next_stage.call_count==1
                    else:
                        raise AssertionError(label)
                    for phase in supply.HOST_PHASES[1:]:
                        supply.host_evidence(guest,spec,phase)
                    p.validate_host(dict(**guest.record,step=None,cause=None),True)
                    assert all(not x["modes"] for x in guest.record["host_checks"])
                    return
                why=reject(label,runner.Job.execute,guest)
                next_stage.assert_not_called()
                assert why==("abi-owner" if owner else "abi-mode") and guest.stage=="host"
                assert guest.step=="host-files" and "deb_licenses" not in guest.record
                p.validate_host(dict(**guest.record,stage="host",cases=[],cmake=None,module_count=0,
                                     signature_words=None,elf={},hashes=dict.fromkeys((
                                         "source","intermediate","selfcheck","signature","results",
                                         "control","model","build_cmd","build_report")),
                                     cause=why,error="rejected",step="host-files"),False)
                row,=guest.record["host_checks"]
                if not owner:
                    names=[b for a,b in supply.MODE_BITS if a & mask]
                    assert row["modes"] and all(z==dict(level=level,point=point,bits=names)
                                                for z in row["modes"].values())
                else:
                    assert not row["modes"]
                assert all(k not in row["verified"] for k in row["modes"])
                if level=="doc-root":
                    assert not any(w=="package-dir" for w,_,_ in calls)
                assert str(tmp) not in c.json.dumps(row) and "1:2.3-4~test" not in c.json.dumps(row)
                return row
        inode=lambda p:p.stat().st_ino
        scenario("clean","", "",set(),0)
        first=scenario("root","doc-root","opened",{inode(docs)},0o002)
        ends=scenario("leaves","leaf","lookup",{inode(docs/k/"copyright") for k in supply.CM_HOST},0o002)
        assert first["checks"]==ends["checks"] and first["modes"]!=ends["modes"]
        assert list(first["checks"].values()).count("mode")==4 and len(first["verified"])==6
        pkg={inode(docs/"procps")}
        leaf={inode(docs/"procps/copyright")}
        multi=scenario("package","package-dir","lookup",pkg,0o6022)
        assert multi["modes"]["notice-procps"]["bits"]==["setuid","setgid","group-write","other-write"]
        scenario("pkg-opened","package-dir","opened",pkg,0o020)
        scenario("pkg-recheck","package-dir","recheck-opened",pkg,0o020)
        scenario("opened","leaf","opened",leaf,0o4000)
        scenario("leaf-again","leaf","recheck-lookup",leaf,0o2000)
        scenario("owner-first","leaf","lookup",leaf,0o6022,42)
        scenario("abi-root","abi-root","opened",{inode(abi)},0o020)
        one=scenario("abi-leaf","leaf","lookup",{inode(abi/"libc.so.6")},0o002)
        assert list(one["modes"])==["abi-c"] and len(one["verified"])==9
        (docs/"procps").rename(docs/"destination")
        (docs/"procps").symlink_to("destination")
        scenario("link-dir","target-dir","lookup",pkg,0o020)
        scenario("link-leaf","target-leaf","opened",leaf,0o020)
        scenario("link-again","target-leaf","recheck-lookup",leaf,0o002)
        # Simulate different directory and file identities between lstat and fd access.
        original=supply._root_owned
        def same_owner(st,*where):
            original(SimpleNamespace(st_mode=st.st_mode,st_uid=0),*where)
        with patch.object(supply,"DOCROOT",docs),patch.object(supply,"_root_owned",same_owner):
            with patch.object(os.path,"samestat",return_value=False):
                assert reject("directory-replaced",supply._host_data,docs,Path("libc6/copyright"))=="object"
            orig=supply._stamp
            def swap(st):
                stamp=orig(st)
                if stat.S_ISREG(st.st_mode):
                    stamp=stamp[:1]+(stamp[1]+swap.i,)+stamp[2:]
                    swap.i+=1
                return stamp
            swap.i=0
            with patch.object(supply,"_stamp",swap):
                assert reject("file-replaced",supply._host_data,docs,Path("libc6/copyright"))=="object"
        for label in ("raw","mixed","repeat","out-of-order","empty","bad-level","bad-point","root-mismatch",
                      "impossible","extra","missing","ok-with-mode","relabel","short","free","package","old"):
            row=copy.deepcopy(first)
            key="notice-libc6"
            value=row["modes"][key]
            if label=="raw":value["bits"]=0o002
            if label=="mixed":value["bits"]=["other-write","unlisted"]
            if label=="repeat":value["bits"]*=2
            if label=="out-of-order":value["bits"]=["other-write","group-write"]
            if label=="empty":value["bits"]=[]
            if label=="bad-level":value["level"]="/path"
            if label=="bad-point":value["point"]="str"
            if label=="root-mismatch":value["level"]="abi-root"
            if label=="impossible":value["point"]="lookup"
            if label=="extra":value["text"]="unlisted"
            if label=="missing":del row["modes"][key]
            if label=="ok-with-mode":row["modes"]["abi-c"]=value
            if label=="relabel":row["checks"][key]="empty"
            if label=="short":row["packages"]["libc6"]="abcd"
            if label=="free":row["packages"]["procps"]="1:2.3-4~test"
            if label=="package":row["packages"]["new"]="0"*64
            if label=="old":del row["modes"]
            reject(label,p.validate_host,dict(host_checks=[row],cause="abi-mode",error="rejected",step="host-files"),False)
        changed=fixture(lock)
        changed["host_checks"][-1]["packages"]["procps"]="f"*64
        reject("changed-package",p.validate_host,changed,True)
        print(c.json.dumps(dict(mode="local-synthetic-AG",refused=seq,clean_to_sources=True,
                                root=first["modes"],leaves=ends["modes"],multiple=multi["modes"],
                                confirmed_no_download=True,model_executed=False)))



def engineering_tests():
    import copy
    import engineering as e
    lock=c.parse(c.read(Path(__file__).resolve().parent/"lock.json"))
    good=fixture(lock)
    good.update(native="REJECTED",ring="REJECTED_BOTH")
    for row in good["host_checks"]:
        for name in supply.CM_HOST:
            k="notice-"+name
            row["checks"][k]="mode"
            row["modes"][k]=dict(e.REJECTION)
            del row["verified"][k]
        assert e.eligible(row)
        good["bound"].append(dict(phase=row["phase"],pin=e.fp(lock["engineering"]),
            authority="a"*64,packages="b"*64,archives=5,shared=2,
            licenses=dict.fromkeys(supply.CM_HOST,"c"*64),abi=dict(row["verified"])))
    def validate(d):
        p.validate(d,lock,"a"*40,"b"*40,"345",True)
    validate(good)
    rejected=[]
    for k in ("native","scope","credit","empty","drift","bits","location","point",
              "one","one-abi","coexist","license","authority","alias","count","dut","ring-missing","ring-false","ring-leak"):
        d=copy.deepcopy(good)
        row=d["host_checks"][0]
        ev=d["bound"][0]
        key="notice-libc6"
        if k=="native": d["native"]="VERIFIED"
        if k=="scope": d["scope"]="RELEASE"
        if k=="credit": d["release_credit"]=True
        if k=="empty": d["bound"].clear()
        if k=="drift": d["bound"][-1]["authority"]="d"*64
        if k=="bits": row["modes"][key]["bits"]=["group-write"]
        if k=="location": row["modes"][key]["level"]="leaf"
        if k=="point": row["modes"][key]["point"]="recheck-opened"
        if k=="one": row["checks"][key]="ok"
        if k=="one-abi": ev["abi"]["abi-c"]="a"*64
        if k=="coexist": row["checks"]["abi-c"]="link"
        if k=="license": del ev["licenses"]["procps"]
        if k=="authority": ev["authority"]="/untrusted"
        if k=="alias": ev["licenses"]["libgcc-s1"]="a"*64
        if k=="count": ev["archives"]=4
        if k=="dut": d["dut"]="NOT_RUN"
        if k=="ring-missing": del d["ring"]
        if k=="ring-false": d["ring"]="NOT_OBSERVED"
        if k=="ring-leak": d["ring"]="/untrusted"
        try:
            validate(d)
        except c.Reject as ex:
            rejected.append([k,str(ex)])
        else:
            raise AssertionError(k)
    print(c.json.dumps({"mode":"local-synthetic-AI6","refused":rejected,
                        "native":"REJECTED","release_credit":False,"model_executed":False}))


if __name__=="__main__":
    test()
    copy_tests()
    cmake_tests()
    host_tests()
    mode_tests()
    engineering_tests()

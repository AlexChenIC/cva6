# SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
"""Offline invariants only. Nothing here builds, downloads, launches or credits a DUT."""
import copy
import json
from pathlib import Path
import sys
import tempfile

HERE=Path(__file__).absolute().parent
sys.path.insert(0,str(HERE))
import runner as ab
import evidence as ev



def trace_fixture(case, contract, mutation="ok"):
    # In-memory syscall records only. No shell, external command, file open or ELF execution.
    import struct
    root=Path("/fixture-09ab/check")
    work=root.parent
    obj=str(work/(Path(contract["source"]).stem+"-test.o"))
    clang="/usr/lib/llvm-18/bin/clang"
    def args(tag):
        return [s.replace("<ROOT>",str(root)) for s in contract[tag]]
    def invocation(path, argv, reply="0"):
        return 'execve('+json.dumps(path)+', '+json.dumps(argv)+', 0x1000 /* 18 vars */) = '+reply
    def close(t,rc=0):
        return [(t,"exit_group(%d) = ?"%rc),(t+1,"+++ exited with %d +++"%rc)]
    def add(pid,ppid,start,stop,lines,rc=0,wait=True):
        records[ppid].append((start-1,"clone(child_stack=NULL, flags=SIGCHLD) = %d"%pid))
        records[pid]=[(start+j,line) for j,line in enumerate(lines)]+close(stop,rc)
        if wait:
            records[ppid].append((stop+2,"wait4(%d, [{WIFEXITED(s) && WEXITSTATUS(s) == %d}], 0, NULL) = %d"%(pid,rc,pid)))
    records={100:[(0,invocation(ab.CP,args("cook")))]}
    specs=[("verif/core-v-verif","b137fd2518df92b5101c9229a59aee9d7bdf1e92"),
           ("core/cache_subsystem/hpdcache","84793b6b6729e889f042b9f96d8a3df907843029")]
    missing="-1 ENOENT (No such file or directory)"
    for index in range(6):
        path,gitlink=specs[index//3]
        merge=index%3==2
        cwd=str(root/path if merge else root)
        argv=["git","merge-base",gitlink,"HEAD"] if merge else ["git","ls-tree","HEAD","--",path]
        bad=index==2
        if bad and mutation=="missing":
            continue
        if bad and mutation=="cwd":
            cwd=str(root)
        if bad and mutation=="gitlink":
            argv[2]="f"*40
        exe="/usr/bin/git"
        if bad and mutation=="substitute":
            exe="/tmp/else/git"
        lines=['chdir("'+cwd+'") = 0']
        if bad and mutation=="fchdir":
            lines=["fchdir(8) = 0"]
        if bad and mutation=="no_chdir":
            lines=[]
        if mutation!="direct":
            lines.append(invocation("/usr/lib/llvm-18/bin/git",argv,
                                    "-1 EACCES (Permission denied)" if bad and mutation=="denied" else missing))
        lines.append(invocation(exe,argv))
        if bad and mutation=="twice":
            lines.append(invocation(exe,argv))
        if bad and mutation=="hidden_exec":
            lines.append('execveat(6, "", ["git"], NULL, AT_EMPTY_PATH) = 0')
        if bad and mutation=="signal":
            lines.append('--- SIGUSR1 {si_signo=SIGUSR1, si_code=SI_USER} ---')
        if bad and mutation=="late":
            lines.append('chdir("/tmp") = 0')
        else:
            lines.append('chdir(".") = 0')
        t=10+24*index
        if bad and mutation=="reorder":
            t=160
        add(101+index,100,t,t+10,lines,int(bad and mutation=="nonzero"),not(bad and mutation=="missing_wait"))
    add(120,100,170,181,[invocation(clang,args("version"))])
    add(121,100,190,201,[invocation(clang,args("query")),'write(1, "\\n", 1) = 1'])
    objects=[str(work/(Path(n).stem+"-test.o")) for n in contract.get("units",[contract["source"]])]
    add(122,100,210,270,[invocation(clang,args("driver")),'openat(AT_FDCWD, "'+obj+'", O_RDWR|O_CREAT, 0600) = 4'])
    for j,v in enumerate(objects[1:]):
        records[122].append((212+j,'openat(AT_FDCWD, "'+v+'", O_RDWR|O_CREAT, 0600) = 4'))
    link="/usr/lib/llvm-18/bin/ld.lld"
    link_args=[link,"-m","elf32lriscv","-X","-T"+ab.LINK,"-o",contract["elf"].replace("<ROOT>",str(root)),*objects]
    if case=="coremark":
        link_args.append("-gc-sections")
    add(123,122,230,252,[invocation(link,link_args),'openat(AT_FDCWD, "'+obj+'", O_RDONLY) = 5'])
    for j,v in enumerate(objects[1:]):
        records[123].append((234+j,'openat(AT_FDCWD, "'+v+'", O_RDONLY) = 5'))
    add(124,100,280,291,[invocation(args("objdump")[0],args("objdump"))])
    add(125,100,300,311,[invocation("/usr/lib/llvm-18/bin/size",args("size"),missing),
                         invocation("/usr/bin/size",args("size"))])
    add(126,100,320,331,[invocation(args("nm")[0],args("nm"))])
    if mutation=="wrong_parent":
        cmds=[v for v in records[100] if v[1].startswith("clone(") and v[1].endswith("= 103")]
        assert len(cmds)==1
        records[100].remove(cmds[0])
        w,=[v for v in records[100] if v[1].startswith("wait4(103,")]
        records[100].remove(w)
        records[102][-2:]=close(72)
        records[102].extend([cmds[0],w])
    if mutation=="bad_compile":
        records[122][-2:]=close(270,2)
    if mutation=="bad_link":
        records[123][-2:]=close(252,1)
    if mutation=="missing_root_wait":
        records[100]=[v for v in records[100] if not v[1].startswith("wait4(122,")]
    for j,path in enumerate(contract.get("input_set",[])):
        records[122].append((215+j,'openat(AT_FDCWD, "'+(path if case in ev.AN else ab.TESTROOT+'/'+path)+'", O_RDONLY|O_CLOEXEC) = 7'))
    records[100]+=close(360)
    stream={p:"".join("1000.%06d %s\n"%x for x in sorted(rows)).encode() for p,rows in records.items()}
    # A structural ET_REL test vector with no instructions or program entry point.
    vec=bytearray(148)
    vec[:7]=b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HHI",vec,16,1,243,1)
    struct.pack_into("<I",vec,32,52)
    vec[36]=int(case in ev.ORIGINALS)
    struct.pack_into("<HH",vec,46,40,2)
    struct.pack_into("<10I",vec,92,0,2,0,0,132,16,0,0,4,16)
    return ab.trace_sources(stream,contract,root,{} if mutation=="no_input" else {n:bytes(vec) for n in objects},ev.digest(b""))


def trace_cases(trial,lock):
    for case in ab.IDS:
        def execute(key):
            report=trace_fixture(case,lock["host_contract"]["commands"][case],key)
            assert report["git_prefix"]["count"]==6 and report["git_prefix"]["misses"]==(0 if key=="direct" else 6)
            assert report["all_zero"] and report["processes_with_prefix"]==14
        for key in ("ok","direct"):
            trial(case+"_native_"+key,lambda:execute(key))
        for key,expected in {"missing":"git_prefix_count","gitlink":"git_prefix_exec",
                            "reorder":"git_prefix_exec","wrong_parent":"git_prefix_parent",
                            "cwd":"git_prefix_cwd","no_chdir":"git_prefix_cwd","late":"git_prefix_cwd",
                            "fchdir":"git_prefix_event","hidden_exec":"unsupported_exec","signal":"git_prefix_event","missing_wait":"git_prefix_parent",
                            "nonzero":"compiler_wait","twice":"git_prefix_exec","denied":"git_prefix_miss",
                            "substitute":"git_prefix_exec","bad_compile":"compiler_exit",
                            "bad_link":"compiler_exit","missing_root_wait":"compiler_wait",
                            "no_input":"object_missing"}.items():
            trial(case+"_reject_"+key,lambda:execute(key),expected)



def identity_cases(trial,lock):
    for path, (origin,number,transport,oid,tree) in ab.TRANSPORTS.items():
        spec=lock["inputs"][path]
        slug=path.split("/")[-1]
        trial("declared_"+slug,lambda:ab.route_spec(path,origin,spec))
        trial("wrong_declaration_"+slug,lambda:ab.route_spec(path,origin+"/",spec),"source_pin")
        for field in ("url","head","tree"):
            trial("wrong_"+slug+field,lambda:ab.route_spec(path,origin,{**spec,field:"0"*40}),"source_pin")
        if number is None:
            assert origin==transport
            trial("unexpected_identity",lambda:ab.compare_repo(path,b"{}"),"source_identity")
            continue
        name=transport.split("github.com/")[1][:-4]
        sample=dict(id=number,full_name=name,clone_url=transport,name=name.split("/")[1],
                    html_url=transport[:-4],url="https://api.github.com/repos/"+name,
                    private=False,visibility="public",fork=False,disabled=False,archived=False,
                    owner={"login":name.split("/")[0],"type":"Organization"})
        def check(value):
            receipt=ab.compare_repo(path,json.dumps(value).encode())
            assert receipt["id"]==number and receipt["approved_by_observation"] is False
        trial("metadata_"+slug,lambda:check(sample))
        for field in sample:
            bad={"id":True,"clone_url":origin,"owner":{"type":"User","login":"other"},
                 "html_url":origin,"private":0,"fork":True}.get(field,None)
            trial("invalid_"+slug+field,lambda:check({**sample,field:bad}),"source_identity")
    trial("other_repo",lambda:ab.route_spec("else","x",{}),"undeclared")


def main():
    matches = []
    def trial(name, action, error=None):
        if name in matches:
            raise AssertionError(name)
        try:
            action()
        except ValueError as exc:
            if error is None or str(exc)!=error:
                raise
        else:
            if error is not None:
                raise AssertionError(name)
        matches.append(name)

    lock=ev.parse((HERE/"lock.json").read_bytes())
    trace_cases(trial,lock)
    identity_cases(trial,lock)
    head="a"*40
    env=dict(GITHUB_EVENT_NAME="push",GITHUB_REPOSITORY=ab.REPO,GITHUB_REF=ab.REF,
             GITHUB_REPOSITORY_ID=ab.REPO_ID,GITHUB_RUN_ATTEMPT="1",AB_RUNNER="github-hosted",
             RUNNER_OS="Linux",RUNNER_ARCH="X64",GITHUB_ACTIONS="true",
             GITHUB_SHA=head,AB_AFTER=head,AB_LAUNCHER=head,GITHUB_RUN_ID="7501",
             AB_WORKFLOW=f"{ab.REPO}/{ab.WF}@{ab.REF}",
             AB_CREATED="true" if ab.IS_FIRST else "false",
             AB_BEFORE=ab.ZERO if ab.IS_FIRST else ab.PREVIOUS)
    trial("route",lambda:ab.identity(env))
    for k in env:
        trial("reject_"+k,lambda:ab.identity({**env,k:"other"}),
              "identity" if k in ("GITHUB_RUN_ID","GITHUB_SHA","AB_AFTER","AB_LAUNCHER") else "route")
    for case in ab.IDS:
        spec=lock["controls"][case]
        end=spec["terminal"]
        args=[end[k] for k in ("driver_rc","cook_rc","cook_status","done","raw","tb_errors")]
        args.append(end.get("cycles",120))
        trial(case,lambda:ev.check_terminal(case,spec,*args))
        for i,k in enumerate(("driver","cook","status","done","raw","errors","cycles")):
            other=args.copy()
            other[i]=(-1 if i!=2 else "missing")
            trial(case+"_"+k,lambda:ev.check_terminal(case,spec,*other),
                  "duration" if k=="cycles" else "raw_result")
        trial(case+"_bool",lambda:ev.check_terminal(case,spec,False,*args[1:]),"raw_result")
        trial(case+"_other",lambda:ev.check_terminal(case,spec,*args[:4],
              (5 if case=="C1" or case in ev.ORIGINALS else 1),*args[5:]),"raw_result")
        contract=lock["host_contract"]["commands"][case]
        assert contract["cook"] == [ab.CP,"-BSs","./cook.py",*ab.control_args(spec)]
        assert contract["run"] == [ab.CP,"-BSs","./cook.py",*ab.run_args(spec)]
    trial("duplicate_json",lambda:ev.parse('{"a":1,"a":2}'),"duplicate_key")
    body=b"\x7fELFsample"
    report=dict(recipe=ev.COMP,status="pass",context=dict(target=ev.TARGET))
    manifest=dict(recipe=ev.COMP,options=dict(target=ev.TARGET,top=ev.TOP,binary_sha256=ev.digest(body)))
    for rc,model,log,reason,name in [(0,body,b"ok",None,"bound"),(1,body,b"ok","build_failure","nonzero"),
              (0,body+b"x",b"ok","model_digest","drift"),(0,body,b"%Error","build_failure","fatal")]:
        trial("model_"+name,lambda:ev.check_build(rc,report,manifest,model,log),reason)
    with tempfile.TemporaryDirectory() as name:
        d=Path(name).resolve(strict=True)
        s=d.stat()
        key=(s.st_dev,s.st_ino)
        doc=dict(source_sha=head,run_id=7501)
        (d/".owner").write_text(f"{head} 7501 1 {s.st_dev} {s.st_ino}\n")
        trial("owner",lambda:ab.verify_owner(d,key,doc))
        trial("wrong-owner",lambda:ab.verify_owner(d,key,{**doc,"run_id":1}),"private_owner")
        trial("reused-output",lambda:ev.plain(d,d/".owner",True),"not_fresh")
        trial("outside",lambda:ev.plain(d,d.parent/"output",True),"path")
        trial("dot-dot",lambda:ev.plain(d,d/"bad"/".."/"fresh",True),"path")
    doc=ab.initial()
    doc.update(actual_checkout=head,launcher_sha=head,source_sha=head,dut_sha=head,
               run_id=7501,attempt=1,tree="b"*40,model_sha256="c"*64)
    for i,row in enumerate(doc["cases"]):
        row.update(source_sha=head,run_id=7501,attempt=1,tree=doc["tree"],executed=True,
                   elf_sha256=ev.digest(bytes([i])),model_sha256=doc["model_sha256"])
    hello,stall=[r for r in doc["cases"] if r["id"] in ev.HELLO]
    for j,item in enumerate((hello,stall)):
        item.update(elf_sha256=hello["elf_sha256"],capture_sha256=ev.digest(bytes([j])),
                    hex_sha256="1"*64,readback_sha256="2"*64,preprocessed_sha256="3"*64)
    for k in ("elf_sha256","hex_sha256","readback_sha256","preprocessed_sha256","capture_sha256"):
        old=stall[k]
        stall[k]=hello[k] if k=="capture_sha256" else "f"*64
        trial("stall_"+k,lambda:ab.batch(doc),"an_pair")
        stall[k]=old
    class Quota:
        status=403
        def __init__(self,val):
            self.val=val
        def getheader(self,k):
            return {"X-RateLimit-Remaining":"0","X-RateLimit-Reset":self.val}.get(k)
    import time
    for seconds,label in [(240,"le5"),(500,"le15"),(901+10,"le30"),(2500,"le60"),(7200,"later")]:
        z=ab.metadata_failure(Quota(str(int(time.time())+seconds)))
        assert z["refused"]==z["exhausted"]==z["reset_"+label]==1 and not z["ok"]
        trial("quota_"+label,lambda:ev.need(ab.metadata_view(z)==z,"quota"))
    for j,value in enumerate(("never",None,"000",True,"9999999999999999")):
        x=ab.metadata_failure(Quota(value))
        trial("no_reset_"+str(j),lambda:ev.need(x["reset_unavailable"]==1 and value not in (str(x),),"quota"))
    checklink=lock["host_contract"]["commands"]["coremark"]
    trial("omit_gc",lambda:ab.link_command(["ld"],checklink,Path("/tmp/fixture")),"link_input")
    trial("dup_gc",lambda:ab.link_command(["ld","-gc-sections","-gc-sections"],checklink,Path("/tmp/fixture")),"link_input")
    trial("foreign_gc",lambda:ab.link_command(["ld","-gc-sections"],lock["host_contract"]["commands"]["ADD"],Path("/tmp/fixture")),"link_input")
    live={0:0,4:102,24:666,28:1,32:7}
    trial("expired_frame",lambda:ev.core_params(0,[live,live],{},{}))
    for j in (0,1):
        for off in live:
            pair=[live.copy(),live.copy()]
            pair[j][off]^=1
            trial(f"params_{j}_{off}",lambda:ev.core_params(0,pair,live,{}),"bm_params")
    trial("params_absent",lambda:ev.core_params(0,[live],live,{}),"bm_params")
    trial("params_alignment",lambda:ev.core_params(1,[live,live],live,{}),"bm_params")
    trial("same",lambda:ab.batch(doc))
    for k in ("tree","source_sha","model_sha256","run_id","attempt"):
        other=copy.deepcopy(doc)
        other["cases"][1][k]=None
        trial("mixed_"+k,lambda:ab.batch(other),"mixed_identity")
    other=copy.deepcopy(doc)
    other["cases"][2]["elf_sha256"]=doc["cases"][0]["elf_sha256"]
    trial("duplicate_elf",lambda:ab.batch(other),"duplicate_elf")
    trial("missing_case",lambda:ab.batch({**doc,"cases":doc["cases"][:2]}),"selection")
    trial("no_aggregate_credit",lambda:ab.finish_controls(doc),"incomplete")
    incomplete=ab.initial()
    ab.stop(incomplete,ValueError("archive"))
    ab.stop(incomplete,ValueError("cleanup_unconfirmed"))
    assert incomplete["first_error"]["code"]=="archive"
    assert all(r["raw_verdict"]=="NOT_RUN" for r in ab.project(incomplete)["cases"])
    for value in ("true", "1.0", "0", "1"):
        attempt=json.loads(value)
        trial("attempt_"+value,lambda:ab.identity({**env,"GITHUB_RUN_ATTEMPT":attempt}),"route")
    print(json.dumps(dict(origin="AB_SYNTHETIC_ONLY",count=len(matches),cases=matches,
                          real_DUT=0,release_credit=False)))


if __name__=="__main__":
    main()

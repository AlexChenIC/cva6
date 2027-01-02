# SPDX-License-Identifier: Apache-2.0
"""Entrypoint of one AB04 job, run in a clean Ubuntu guest. No dispatch capability."""
import datetime
import hashlib
import json
import os
import platform
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

CODE=Path(__file__).resolve().parent
sys.path.insert(0,str(CODE))
from checks import BASE, ID, TARGET, check, digest, parse, read, Reject
import supply
import matrix
import build_add
import simulate
from publish import project, reason


ANCESTORS=(
    ("d66c3333dec4321a68807655421f54b3eae476f9","fc2e575429cd50bdf97e20017e70b956313a4343"),
    ("72ca087afab1429bffc8e6dfbbefdfe7848dd8fd","8f2928667a57e4077fc4a730afdae7f98e3692c7"),
    ("870adbc8bd8777ab819fc2719af3a54f0dc07ce4","dea71d716ea96c7f91d6014b45a713274cf186b8"),
    ("162fb0b1cebf3ee84bb722a2e1b5f14ba83e3d63","2d7b4848472842fcc15d5e5e208d60fe3111f295"),
    ("dc36a9b646201f2839e0d04238a3c0241eb384a4","5c7eeb24cd59f85cedf9d1620d535116fa4c2d9e"),
    ("297c52a255f1f9940565f03076c9257623767391","e8116622606e77259cb63346f317b4065ff10222"),
    ("4c31eb48ab38c955122224010e46926cd8ebe86c","138d51d19bcbf12c83fb7adf5ee62a7e78bac1f6"),
    ("74cb842b02642eb5d1cb165f16672de7a962cb19","f8adbd2c32e29ceadad6f1455a8d6c73dc96d110"),
    ("58e4b47b67dbc584a496f4b274160ef881f154d8","36d3957d0afa8f6c3d407241f343331e11bbde3f"),
    ("00ccf5034f0112228e1f277c6358be5f1b86f1ba","cf73acb5068a09827a8b7cd6f0fd15d3cfb4ade3"),
    ("b4849900269773671c9239a0d5496603ab56c8c3","8407866cc27e7380bd94efaddaad9c2516f58e66"),
    ("da8e34d9f20c5cad90c98b32636fd908392c75e6","0d794b252abd67d9c73903b3faf012da360511f2"),
    ("4296522a71166d96ca5359a33de881cdc6a01aba","d0c6453861bfb223c09b8e9765bb88ab2d4314d6"),
    ("37b9e52e7f9a19b04104747084ea088f92ace887","ff49fec400df15265459efd9daca7988b8de4a15"),
    ("5335d8420a53fc8b33b0ca88962794ce57cb9bdd","577d21f35691ec15f1e1625efd1d59b38d7e73e6"),
    ("825188554c81bbc946a6712fd7a924d296f77e51","390f4a22249da77ad10856ba73f3d28a5eddb8fd"),
    ("4c922a4caec897e74adf63fcd0e95070f50f047b","1a0871a929731c5d0ae4e6facdc1c203e88d42d9"),
    ("3b08207314c21649ea47dcdacea116d28042272e","af38e49a1ea1165da6921ee2fe7d70112f06f543"),
    ("47ccfc52a1c4a9c20a81a22d5be0b8e427051af5","99eb2c2adc520d0780febd1da643672cdf6d0ab4"),
    ("b8d31cf057d54c97923067332328175cd4f4d9a6","6ea979deb00941dbaa8a6c4dc239bba8f7abb9e3"),
    ("27384dea1b42db42edc75f51f4142cad20419820","00876a0dc928c2fcf6194ce217897509034f0f8b"),
    ("a78b56d6f717c854b68bedfd5030d5bacc554e63","ed1acf6d842b59f9067b4b291bc1ec9d0263bcf0"),
    ("8298cf59b912a8ffd54b43f289905d532dcd90c4","c57ec871e96b1a3572cddfb2bfdfd0c5d180f95a"),
    ("41183005e3b69faecf3efa3c68e81a89d888ffa5","4058cbd2ca744678840890ae07f1df0b164c307c"),
    ("059c1fa3b7df232c955c50d183e1e96e356a82f7","8386080521aa44a8ca27733bc8a660aacb5cd667"),
    ("b7437a0c18a45f077bb8b92e090b80f1a370628a","6fb18cff3df7cdb918ccdc8e6466943115fb7ef2"),
    ("ceab6b4c70bafdf97bfe182cf0345f7130bd6b48","0277080c7bf9d04d4dc2ff44669d6e65b280c518"),
    ("a06272054f17f67a9d973b42d84b5ced3a944bf6","41b93a98cb315849af215e100118fbc51f421fd7"),
    ("ba37a75fe0d1b8eeea8af00d10c42f663fd4fd56","973f97346803f78aa280593a24e951cf0c690717"),
)
PREVIOUS,PREVIOUS_TREE=ANCESTORS[0]


def system_binary(path):
    # Ubuntu can ship multiple hard links for one root-managed executable.
    # This is separate from the single-link checks for inputs, logs and outputs.
    check(path.parent==Path("/usr/bin") and path.resolve(strict=True)==path,"host-path")
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),"rb") as f:
        st=os.fstat(f.fileno())
        check(stat.S_ISREG(st.st_mode) and st.st_uid==0 and not st.st_mode & 0o6022
              and st.st_mode & 0o111 and 0<st.st_size<=512<<20,"host-mode")
        fp=hashlib.file_digest(f,"sha256").hexdigest()
        after=path.stat(follow_symlinks=False)
        check((st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns)==
              (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns),"host-drift")
        return fp


class Job:
    def __init__(self):
        self.boot=matrix.now()
        self.samples=[]
        self.actual={}
        self.repo=Path.cwd()
        self.code=CODE
        self.temp=Path(os.environ["TMPDIR"])
        self.python=Path("/usr/bin/python3")
        self.env={k:os.environ[k] for k in ("PATH","LANG","LC_ALL","HOME","TMPDIR")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL="/dev/null",
                        GIT_TERMINAL_PROMPT="0",GIT_ALLOW_PROTOCOL="https",GIT_NO_LAZY_FETCH="1",
                        GIT_NO_REPLACE_OBJECTS="1",GIT_LFS_SKIP_SMUDGE="1",GIT_OPTIONAL_LOCKS="0",
                        PYTHONNOUSERSITE="1",PYTHONDONTWRITEBYTECODE="1",NO_COLOR="1")
        self.sha=os.environ["RUN_SHA"]
        self.tree=None
        self.start=time.monotonic()
        self.stage="identity"
        self.step="startup"
        self.calls=[]
        self.inputs={}
        self.tools={}
        self.record={"inputs":self.inputs, "tools":self.tools,"commands":self.calls}
        self.lock=parse(read(CODE/"lock.json"))
        self.clock=0
        self.engineering_only=True

    def call(self, step, args, timeout, cwd=None, expected=0):
        self.step=step
        started=time.monotonic()
        seconds=min(timeout,16200-(started-self.start))
        check(seconds>1,"deadline")
        args=list(map(str,args))
        path=self.temp/("command-%04d.log"%len(self.calls))
        result={"step":step,"argv":digest(json.dumps(args).encode()),"rc":None}
        self.calls.append(result)
        with path.open("xb") as f:
            p=subprocess.Popen(args,cwd=cwd or self.repo,env=self.env,stdin=subprocess.DEVNULL,
                  stdout=f,stderr=subprocess.STDOUT,close_fds=True,start_new_session=True)
            try:
                code=p.wait(timeout=seconds)
            except BaseException:
                try:
                    os.killpg(p.pid,signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait(timeout=5)
                raise
        result.update(rc=code,ms=round(1000*(time.monotonic()-started)))
        data=read(path,128<<20,empty=True)
        result["log"]=digest(data)
        if expected is not None:
            if code!=expected and step in supply.SPIKE_TOOLS:
                self.record["build_hint"]=supply.spike_reason(data)
            check(code==expected,"nonzero-exit")
        text=data.decode("utf-8","replace")
        return (code,text) if expected is None else text

    def git(self,path,*args):
        return self.call("git-"+args[0],["/usr/bin/git","-c","core.hooksPath=/dev/null",
                "-c","http.followRedirects=false","-c","gc.auto=0","-c","transfer.fsckObjects=true",
                "-c","fetch.fsckObjects=true","-c","protocol.file.allow=never",
                "-c","protocol.ext.allow=never","-C",path,*args],125)

    def tool(self,key,path,version_args):
        self.step="version-pre-"+key
        real=path.resolve(strict=True)
        host=key.startswith("host-")
        check((host and path==Path("/usr/bin")/key[5:]) or
              (not host and real.is_relative_to(self.temp)),"tool-path")
        measure=lambda:system_binary(real) if host else digest(read(real,512<<20))
        before=real.stat()
        initial=measure()
        version=self.call("version-"+key,[path,*version_args],20)
        self.step="version-post-"+key
        check(version.strip() and path.resolve(strict=True)==real and
              os.path.samestat(before,real.stat()) and initial==measure(),"tool-drift")
        vars(self).setdefault("actual",{})[key]=(path,real)
        self.tools[key]={"file":initial,"version":digest(version.encode())}
        return version

    def verify(self,final=False):
        if not final:
            home=self.temp/"home"
            console=self.temp/"console"
            self.fresh=(set(self.temp.iterdir())=={home,console} and home.resolve(strict=True)==home
                        and stat.S_ISREG(console.lstat().st_mode) and console.stat().st_nlink==1
                        and os.path.samestat(console.stat(),os.fstat(1))
                        and not list(home.iterdir()) and not self.samples
                        and not os.path.lexists(self.repo/"build"/TARGET)
                        and not os.path.lexists(self.repo/"tools"/"spike"))
            check(self.fresh,"prior-model")
        root=self.repo
        t=self.lock
        check(os.geteuid()!=0 and self.temp.resolve()==self.temp and self.temp.is_dir()
              and self.temp.name.startswith("ab04.") and self.code==root/".github/act4_ab"
              and sys.platform=="linux" and platform.machine()=="x86_64"
              and sys.version_info[:2]==(3,12) and platform.freedesktop_os_release()["VERSION_ID"]=="24.04"
              and platform.freedesktop_os_release()["ID"]=="ubuntu","platform")
        check(digest(read(CODE/"lock.json"))=="f998fa446eff4146d066b78a37a27f154758525005586a373c3ca669f5cdbc8c"
              and digest(read(CODE/"matrix.py"))==t["matrix_source"]
              and digest(read(CODE/"suite.py"))==t["suite_source"]
              and digest(read(CODE/"engineering.py"))==t["engineering_source"]
              and digest(read(root/t["identity"]["workflow"]))==t["workflow_sha256"],"lock-binding")
        check(t["base"]==BASE and t["target"]==TARGET and t["source"]==ID
              and os.environ["JOB_REF"]==t["identity"]["ref"]=="refs/heads/jchen/ci/stage3-p02-act4-fpga32-smoke"
              and os.environ["RUN_ATTEMPT"]=="1" and re.fullmatch("[1-9][0-9]+",os.environ["RUN_ID"])
              and re.fullmatch("[a-f0-9]{40}",self.sha),"job-identity")
        check(self.git(root,"rev-parse","HEAD").strip()==self.sha,"checkout-sha")
        tree=self.git(root,"rev-parse","HEAD^{tree}").strip()
        check(self.tree in (None,tree) and re.fullmatch("[0-9a-f]{40}",tree)
              and self.git(root,"rev-parse",BASE+"^{tree}").strip()==t["tree"], "tree")
        self.tree=tree
        steps=self.git(root,"rev-list","--parents",BASE+"..HEAD").splitlines()
        chain=((self.sha,tree),)+ANCESTORS
        edges=list(zip(chain,chain[1:]))
        check(ANCESTORS[-1]==(BASE,t["tree"]) and [x.split() for x in steps]==
              [[a[0],b[0]] for a,b in edges],"linear-chain")
        for (child,want),(parent,ptree) in edges:
            headers=self.git(root,"cat-file","commit",child).split("\n\n",1)[0].splitlines()
            check([x for x in headers if x.startswith("parent ")]==["parent "+parent]
                  and [x for x in headers if x.startswith("tree ")]==["tree "+want]
                  and self.git(root,"rev-parse",parent+"^{tree}").strip()==ptree,"linear-chain")
        direct=self.git(root,"diff","--name-only","--no-renames",PREVIOUS,"HEAD").splitlines()
        scope={
            ".github/act4_ab/lock.json",
            ".github/act4_ab/matrix.py",
            ".github/act4_ab/publish.py",
            ".github/act4_ab/runner.py",
            ".github/workflows/cambridge-act4-fpga32.yml",
        }
        check(set(direct)==scope and len(direct)==len(scope),"change-scope")
        changed=self.git(root,"diff","--name-only","--no-renames",BASE,"HEAD").splitlines()
        permitted={t["identity"]["workflow"],t["side_file"]}
        permitted.add(".github/act4_ab/matrix.py")
        permitted.add(".github/act4_ab/suite.py")
        permitted.update(".github/act4_ab/"+n for n in
          ("runner.py","checks.py","supply.py","profile_emit.py","profile_recipe.json","build_add.py",
           "publish.py","simulate.py","engineering.py","lock.json","README.md","test_ab.py"))
        check(set(changed)==permitted and len(changed)==len(permitted),"change-scope")
        for path,fp in {**t["c3"],t["side_file"]:t["side"]}.items():
            check(digest(read(root/path))==fp, "base-files")
        check(not self.git(root,"diff","--name-only","HEAD","--ignore-submodules=all").strip(),
              "tracked-change")
        self.record.update(sha=self.sha,tree=tree,base=BASE,runner_image=os.environ["IMAGE_VERSION"],
                           workflow=digest(read(root/t["identity"]["workflow"])),lock=digest(read(CODE/"lock.json")))
        if final:
            for path,pin in t["modules"].items():
                check(self.git(root/path,"rev-parse","HEAD").strip()==pin["commit"],"module-drift")

    def execute(self):
        self.verify()
        self.stage="host"
        self.record["installed"]=digest(self.call("dpkg-query",["dpkg-query","-W"],25).encode())
        for name in ("python3","git","gcc","g++","autoconf","make","flex","bison","perl","dpkg-deb"):
            self.tool("host-"+name,Path("/usr/bin")/name,["--version"])
        supply.host_evidence(self,self.lock["cmake"],"early")
        self.pre={"host":matrix.now()-getattr(self,"boot",matrix.now())}
        before=matrix.now()
        self.stage="sources"
        data,template=supply.act_inputs(self)
        self.stage="python"
        supply.wheels(self)
        self.stage="packages"
        supply.system_libraries(self)
        self.stage="cross"
        supply.binaries(self)
        self.pre["dependencies"]=matrix.now()-before
        before=matrix.now()
        self.stage="modules"
        supply.modules(self)
        self.stage="tools"
        supply.native_tools(self)
        self.pre["modules_tools"]=matrix.now()-before
        matrix.run(self,data,template)
        self.stage="complete"


def alarm(*_):
    raise TimeoutError("deadline")


def main():
    job=Job()
    status="INCOMPLETE"
    failure="none"
    signal.signal(signal.SIGALRM,alarm)
    signal.alarm(16230)
    try:
        job.execute()
        status="MATCH"
    except Exception as fault:
        failure=("timeout" if isinstance(fault,(TimeoutError,subprocess.TimeoutExpired)) else
                 "rejected" if isinstance(fault,Reject) else "tool-or-input")
        job.failure_code=reason(fault)
        print(type(fault).__name__,job.step,file=sys.stderr)
    finally:
        signal.alarm(0)
    if status=="MATCH":
        payload=dict(job.samples[0]["base"])
    else:
        payload=project(job,status,failure)
        payload["rv32i"]=[]
    payload.update(samples=job.samples,workers=matrix.WORKERS,plan=job.lock["aq_plan"])
    target=Path(os.environ["STAGED_REPORT"])
    check(target.parent.resolve()==target.parent and target.name=="proof.json"
          and not list(target.parent.iterdir()),"receipt-dir")
    with target.open("x", encoding="ascii") as f:
        json.dump(payload,f,ensure_ascii=True,allow_nan=False,sort_keys=True)
        f.write("\n")
    return 0 if status=="MATCH" else 1


if __name__=="__main__":
    sys.exit(main())

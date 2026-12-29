# SPDX-License-Identifier: Apache-2.0
"""Fixed AB04 inputs only. No package manager, user cache, or automatic redirects."""
import base64
import configparser
import csv
from email.parser import BytesHeaderParser
import hashlib
import http.client
import io
import os
import re
import stat
import sys
import tarfile
import urllib.parse
import zipfile
from pathlib import Path
from checks import check, digest, read, unique, ID, SRC, Reject
from build_add import write_once


def fetch(ctx, name, pin):
    ctx.step="input-"+name
    url=pin["url"]
    dest=ctx.temp/"incoming"/name
    dest.parent.mkdir(exist_ok=True)
    check(re.fullmatch(r"[a-z0-9._+-]+",name) and pin["license"] and
          re.fullmatch("[0-9a-f]{64}",pin["sha256"]) and 0<pin["size"]<=560000000,"asset-pin")
    for hop in range(2):
        u=urllib.parse.urlsplit(url)
        allowed={"codeload.github.com","rubygems.org","archive.ubuntu.com","files.pythonhosted.org"}
        if name in ("gcc","sail"):
            allowed={"github.com"} if not hop else {"release-assets.githubusercontent.com"}
        check(u.scheme=="https" and u.netloc in allowed and not u.fragment and
              u.path.startswith("/") and (hop or not u.query),"asset-host")
        conn=http.client.HTTPSConnection(u.netloc,timeout=45)
        try:
            conn.request("GET",u.path+("?"+u.query if u.query else ""),
                         headers={"User-Agent":"AB04-public-input","Accept-Encoding":"identity"})
            reply=conn.getresponse()
            if hop==0 and name in ("gcc","sail") and reply.status in (302,303,307):
                url=reply.getheader("Location")
                check(url and url.startswith("https://release-assets.githubusercontent.com/github-production-release-asset/"),
                      "release-redirect")
                continue
            check(reply.status==200 and reply.getheader("Content-Encoding","identity")=="identity",
                  "asset-http")
            left=pin["size"]
            stamp=hashlib.sha256()
            with dest.open("xb") as f:
                while True:
                    block=reply.read(min(1<<20,left+1))
                    if not block:
                        break
                    left-=len(block)
                    check(left>=0 and f.write(block)==len(block),"asset-length")
                    stamp.update(block)
            check(not left and stamp.hexdigest()==pin["sha256"],"asset-digest")
            ctx.inputs[name]=stamp.hexdigest()
            return dest
        finally:
            conn.close()
    raise ValueError("unapproved transfer")


def path_ok(s):
    check(s and "\\" not in s and "\x00" not in s and not s.startswith("/")
          and all(p not in ("",".","..") for p in s.split("/")),"archive-path")


def act_inputs(ctx):
    arch=fetch(ctx,"arch",ctx.lock["assets"]["arch"])
    prefix="riscv-arch-test-"+ctx.lock["b0"]+"/"
    records={}
    with tarfile.open(arch,"r|gz") as t:
        for entry in t:
            if not entry.name.startswith(prefix):
                check(entry.name==prefix[:-1] and entry.isdir(),"arch-root")
                continue
            key=entry.name[len(prefix):]
            path_ok(key)
            if key not in ctx.lock["members"]:
                continue
            check(entry.isfile() and not entry.issparse() and entry.size<=2097152
                  and key not in records,"arch-member")
            data=t.extractfile(entry).read()
            check(digest(data)==ctx.lock["members"][key],"arch-hash")
            records[key]=data
        check(t.pax_headers.get("comment")==ctx.lock["b0"],"b0-id")
    check(set(records)==set(ctx.lock["members"]) and digest(records["tests/"+ID])==SRC,"arch-closure")
    pin=ctx.lock["assets"]["udb"]
    check(("udb-gen (0.1.15) sha256="+pin["sha256"]) in
          records["framework/src/act/data/Gemfile.lock"].decode().split("CHECKSUMS")[1],"gem-lock")
    gem=fetch(ctx,"udb",pin)
    with tarfile.open(gem) as tf:
        data,=[x for x in tf if x.name=="data.tar.gz" and x.isfile() and x.size<100000]
        body=tf.extractfile(data).read()
    with tarfile.open(fileobj=io.BytesIO(body),mode="r:gz") as tf:
        member,=[x for x in tf if x.name=="lib/udb-gen/cfg_header_base.rb" and x.isfile() and x.size<50000]
        txt=tf.extractfile(member).read()
    check(digest(txt)==ctx.lock["udb_source"],"template-pin")
    return records,txt.decode()


def wheel_data(z,name,pin):
    info=z.infolist()
    check(len(set(z.namelist()))==len(info) and 0<len(info)<60000 and
          sum(i.file_size for i in info)<128<<20,"wheel-contents")
    dirs=set()
    files=set()
    for obj in info:
        key=obj.filename
        kind=stat.S_IFMT(obj.external_attr>>16)
        check(key==obj.orig_filename and not obj.flag_bits&1,"wheel-name")
        if obj.is_dir():
            path_ok(key[:-1])
            check(kind in (0,stat.S_IFDIR) and obj.file_size==0,"wheel-dir")
            dirs.add(key)
            continue
        path_ok(key)
        check(kind in (0,stat.S_IFREG) and not key.endswith((".pth",".pyc")),"wheel-member")
        files.add(key)
    parents={k[:i+1] for k in files for i,x in enumerate(k) if x=="/"}
    check(dirs<=parents and not any(k+"/" in parents for k in files),"wheel-parent")
    record,=[k for k in files if k.endswith(".dist-info/RECORD")]
    rows=unique((k,(h,size)) for k,h,size in csv.reader(io.StringIO(z.read(record).decode())))
    check(files<=set(rows)<=files|dirs and rows[record]==("",""), "wheel-index")
    for key in dirs&set(rows):
        empty=base64.urlsafe_b64encode(hashlib.sha256(b"").digest()).decode().rstrip("=")
        check(rows[key] in (("",""),("sha256="+empty,"0")),"wheel-directory-index")
    metadata=record.rsplit("/",1)[0]+"/METADATA"
    check(metadata in files and [k for k in files if k.endswith(".dist-info/METADATA")]==[metadata],
          "wheel-meta")
    headers=BytesHeaderParser().parsebytes(z.read(metadata))
    check([re.sub("[-_.]+","-",n.lower()) for n in headers.get_all("Name",[])]==[name]
          and headers.get_all("Version",[])==[pin["version"]],"wheel-version")
    for key in sorted(files):
        value=z.read(key)
        if key!=record:
            actual=base64.urlsafe_b64encode(hashlib.sha256(value).digest()).decode().rstrip("=")
            check(rows[key]==("sha256="+actual,str(len(value))),"wheel-record")
        if ".data/" in key:
            check(".data/scripts/" in key or ".data/data/" in key,"wheel-relocation")
            continue
        yield key,value


def materialize_wheel(z,name,pin,lib):
    # Only wheel_data yields pinned members whose RECORD hash and length have
    # already matched. py.typed and package markers may have zero bytes.
    for key,value in wheel_data(z,name,pin):
        if value:
            write_once(lib/key,value)
            continue
        dest=lib/key
        check(not key.endswith((".elf",".log",".sig",".results")),"wheel-marker")
        dest.parent.mkdir(parents=True,exist_ok=True)
        check(dest.parent.resolve(strict=True)==dest.parent and
              dest.parent.is_relative_to(lib),"wheel-parent")
        with dest.open("xb") as f:
            check(f.write(value)==0,"wheel-empty")
        check(read(dest,empty=True)==value,"wheel-empty")


def wheels(ctx):
    lib=ctx.temp/"wheels"
    lib.mkdir()
    for name,pin in ctx.lock["wheels"].items():
        package=fetch(ctx,name,pin)
        with zipfile.ZipFile(package) as z:
            materialize_wheel(z,name,pin,lib)
    ctx.env["PYTHONPATH"]=str(lib)
    sys.path.insert(1,str(lib))
    ctx.call("cook-packages",[ctx.python,"-SB","-c",
              "import yaml, rich, typer, plotly, elftools, jinja2"],20)


def system_libraries(ctx):
    root=ctx.temp/"deb"
    root.mkdir()
    docs={}
    for name,dep in ctx.lock["packages"].items():
        file=fetch(ctx,name,dep)
        info=ctx.call("deb-info",["dpkg-deb","--show","--showformat="+chr(36)+"{Package} "+chr(36)+"{Version}",file],20)
        check(info.strip()==name+" "+dep["version"],"deb-version")
        ctx.call("deb-extract",["dpkg-deb","--extract",file,root],30)
    for name,d in ctx.lock["packages"].items():
        lic=(root/d["license"]).resolve(strict=True)
        check(lic.is_relative_to(root) and lic.is_file(),"deb-license")
        docs[name]=digest(lic.read_bytes())
    ctx.record["deb_licenses"]=docs
    lib=root/"usr/lib/x86_64-linux-gnu"
    ctx.strace=root/"usr/bin/strace"
    ctx.env.update(PATH=str(root/"usr/bin")+":/usr/bin:/bin",LD_LIBRARY_PATH=str(lib),
                   CPLUS_INCLUDE_PATH=str(root/"usr/include"),LIBRARY_PATH=str(lib),
                   BOOST_INSTALL_DIR=str(root/"usr"),BOOST_LIBDIR=str(lib))
    for k in ("strace","dtc"):
        ctx.tool(k,root/"usr/bin"/k,["--version"] if k=="strace" else ["-v"])
    ctx.call("trace-preflight",[ctx.strace,"-f","-e","trace=execve,exit_group","/usr/bin/true"],15)


def _copy_tool(folder, member, names, used):
    # Only for a verified tool tar's hardlink to an earlier regular file.
    # No extra allowance for build_add.write_once, ELF or wheel members.
    k=member.name.removeprefix("./")
    link=member.linkname.removeprefix("./")
    path_ok(k)
    path_ok(link)
    check(member.islnk() and k in names and link in names and link!=k and
          folder.resolve(strict=True)==folder and folder.is_dir() and
          tarfile.data_filter(member,folder) is not None, "tool-link")
    ancestor=folder/link
    dest=folder/k
    check(dest.parent.resolve()==dest.parent and dest.parent.is_relative_to(folder), "tool-link")
    phase="tool-copy-source"
    try:
        # read rejects empty, nonregular, indirect and multi-link sources.
        value=read(ancestor,300<<20)
        mode=ancestor.stat().st_mode & 0o755
        size=len(value)
        fingerprint=digest(value)
        check(0<size<=300<<20,phase)
        check(0<=used<6500000000-size,"archive-link-size")
        phase="tool-copy-write"
        dest.parent.mkdir(parents=True,exist_ok=True)
        check(dest.parent.resolve(strict=True)==dest.parent,phase)
        with dest.open("xb") as f:
            check(f.write(value)==size,phase)
        phase="tool-copy-readback"
        copy=read(dest,size)
        check(len(copy)==size and copy==value and digest(copy)==fingerprint,phase)
        dest.chmod(mode)
        return used+size
    except TimeoutError:
        raise
    except (Reject,OSError,RuntimeError) as fault:
        if isinstance(fault,Reject) and str(fault)=="archive-link-size":
            raise
        raise Reject(phase) from None


def unpack(ctx,name,fmt):
    check((name,fmt) in (("gcc","xz"),("sail","gz"),("verilator","gz")),"tool-archive")
    pin=ctx.lock["assets"][name]
    arc=fetch(ctx,name,pin)
    folder=ctx.temp/("pkg-"+name)
    folder.mkdir()
    used=0
    names=set()
    with tarfile.open(arc,"r|"+fmt) as f:
        for member in f:
            k=member.name.removeprefix("./")
            if k in ("",".") and member.isdir():
                continue
            path_ok(k)
            check(k not in names and not member.issparse()
                  and (member.isfile() or member.isdir() or member.issym() or member.islnk()),
                  "tool-archive")
            used+=member.size
            names.add(k)
            check(used<6500000000 and len(names)<300000,"archive-limit")
            # tarfile data filter rejects special files, links and writes outside folder.
            if member.islnk():
                # GNU toolchains sometimes hardlink the binutils names. Materialise a copy
                # of the preceding, already confined plain member in the isolated guest.
                used=_copy_tool(folder,member,names,used)
            else:
                f.extract(member,folder,filter="data")
    return folder


def binaries(ctx):
    for name,binary,fmt in [("gcc","riscv64-unknown-elf-gcc","xz"),("sail","sail_riscv_sim","gz")]:
        folder=unpack(ctx,name,fmt)
        found,=[p for p in folder.rglob(binary) if p.parent.name=="bin" and p.is_file()]
        check(found.resolve(strict=True).is_relative_to(folder),"binary-link")
        setattr(ctx,name,found)
        ctx.env["PATH"]=str(found.parent)+":"+ctx.env["PATH"]
        ctx.tool(name,found,["--version"])
    for suffix in ("ld","as","readelf","objdump"):
        p=ctx.gcc.with_name("riscv64-unknown-elf-"+suffix)
        check(p.resolve(strict=True).is_relative_to(ctx.temp/"pkg-gcc"),"gnu-tool")
        ctx.tool(suffix,p,["--version"])


def modules(ctx):
    pins=ctx.lock["modules"]
    checkout={}
    for path,pin in pins.items():
        path_ok(path)
        root=ctx.repo/pin["relative_to"]
        part=Path(path).relative_to(pin["relative_to"] or ".").as_posix()
        check(root.resolve(strict=True)==root and root.is_relative_to(ctx.repo), "module-root")
        origin=configparser.RawConfigParser()
        origin.read_string(read(root/".gitmodules").decode())
        url,=[s["url"] for s in origin.values() if s.get("path")==part]
        check(url==pin["declared"],"module-url")
        expected="160000 commit "+pin["commit"]+"\t"+part
        check(ctx.git(root,"ls-tree","HEAD","--",part).strip()==expected,"gitlink")
        target=ctx.repo/path
        check(not target.is_symlink() and (not target.exists() or not list(target.iterdir())), "module-dirty")
        target.mkdir(parents=True,exist_ok=True)
        check(target.resolve()==target and re.fullmatch(
              r"https://github\.com/(?:openhwfoundation|pulp-platform|jbeder)/[a-zA-Z0-9_.-]+\.git",
              pin["url"]) and re.fullmatch("[a-f0-9]{40}",pin["commit"]), "module-route")
        ctx.git(target,"init","--template=","--initial-branch=ab04-local","--quiet")
        ctx.git(target,"fetch","--quiet","--no-tags","--no-recurse-submodules","--depth=1",pin["url"],pin["commit"])
        ctx.git(target,"checkout","--quiet","--detach",pin["commit"])
        check(ctx.git(target,"rev-parse","HEAD").strip()==pin["commit"] and
              not ctx.git(target,"status","--porcelain","--untracked-files=no").strip(),"module-head")
        checkout[path]=ctx.git(target,"rev-parse","HEAD^{tree}").strip()
    ctx.record["git_tree"]=checkout
    # C3 lacks --submodules-only. Use its own whole patch routine. No fabricated
    # witness. cook.py independently enforces the gate for build and both runs.
    ctx.call("cook-patches",[ctx.python,"-SB","-c",(
        "from pathlib import Path\n"
        "from flows.recipes.git_dependencies import _patch_submodules, submodule_patch_series, patches_applied\n"
        "from flows.utils.recipe_report import RecipeReport\n"
        "r=RecipeReport('git-dependencies',quiet=True)\n"
        "p=Path.cwd()\n"
        "s=submodule_patch_series(p)\n"
        "if {k:len(v) for k,v in s.items()}!={'core/cache_subsystem/hpdcache':1,'verif/core-v-verif':7}: raise SystemExit(2)\n"
        "if not _patch_submodules(r,p) or r.failed: raise SystemExit(3)\n"
        "if not all(patches_applied(p,k,v,r) for k,v in s.items()) or r.failed: raise SystemExit(4)\n")],80)
    for path in pins:
        target=ctx.repo/path
        delta=set(ctx.git(target,"diff","--name-only","--no-renames","--ignore-submodules=all").splitlines())
        files=set()
        for key in ctx.lock["c3"]:
            if key.startswith("verif/patches/") and path in ("verif/core-v-verif","core/cache_subsystem/hpdcache"):
                if ("hpdcache" in path)==("hpdcache" in key):
                    files.update(re.findall(r"^\+\+\+ b/([^\t\n]+)",read(ctx.repo/key).decode(),re.M))
        check(delta==(files|{".gitignore"} if files else set()),"module-patch-scope")
        for item in delta:
            path_ok(item)
            ctx.inputs[path+"/"+item]=digest(read(target/item))
    check(ctx.git(ctx.repo,"diff","--name-only","--ignore-submodules=all").strip()=="","checkout-drift")


def native_tools(ctx):
    source=unpack(ctx,"verilator","gz")
    d=source/("verilator-"+ctx.lock["assets"]["verilator"]["commit"])
    for k,fp in ctx.lock["assets"]["verilator"]["license_files"].items():
        check(digest(read(d/k))==fp,"verilator-license")
    ctx.call("verilator-autoconf",["autoconf"],60,cwd=d)
    ctx.call("verilator-configure",["/bin/sh","./configure","--prefix="+str(ctx.temp/"verilator")],90,cwd=d)
    ctx.call("verilator-build",["make","-C","src","-j3","opt"],650,cwd=d)
    ctx.env.update(PATH=str(d/"bin")+":"+ctx.env["PATH"],VERILATOR_ROOT=str(d))
    version=ctx.tool("verilator",d/"bin/verilator",["--version"])
    check(re.match(r"^Verilator 5\.050\b",version),"verilator-version")
    ctx.inputs["verilator_bin"]=digest(read(d/"bin/verilator_bin",512<<20))
    # Build the pinned vendored Spike, including the native yaml-cpp submodule.
    vendor=ctx.repo/"verif/core-v-verif/vendor/riscv/riscv-isa-sim"
    prefix=ctx.repo/"tools/spike"
    check(not prefix.exists() and not (vendor/"build").exists(),"prebuilt-spike")
    work=vendor/"build"
    work.mkdir()
    ctx.env["SPIKE_INSTALL_DIR"]=str(prefix)
    ctx.call("spike-configure",["../configure","--prefix="+str(prefix),
             "--with-boost="+ctx.env["BOOST_INSTALL_DIR"],"--with-boost-libdir="+ctx.env["BOOST_LIBDIR"]],
             120,cwd=work)
    for target in ("yaml-cpp-static","yaml-cpp","","install"):
        ctx.call("spike-"+(target or "build"),["make","-j3"]+([target] if target else []),840,cwd=work)
    for lib in ("fesvr","riscv","disasm","yaml-cpp"):
        files=[x for ext in (".a",".so") if (x:=prefix/"lib"/("lib"+lib+ext)).is_file()]
        check(files,"spike-lib")
        for f in files:
            actual=f.resolve(strict=True)
            check(actual.is_relative_to(prefix),"spike-link")
            ctx.inputs[f.name]=digest(read(actual,1024<<20))
    ctx.env["PATH"]=str(prefix/"bin")+":"+ctx.env["PATH"]
    ctx.env["LD_LIBRARY_PATH"]=str(prefix/"lib")+":"+ctx.env["LD_LIBRARY_PATH"]
    ctx.inputs["spike-dasm"]=digest(read(prefix/"bin/spike-dasm",256<<20))

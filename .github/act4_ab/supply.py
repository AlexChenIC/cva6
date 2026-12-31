# SPDX-License-Identifier: Apache-2.0
"""Fixed AB04 inputs only. No package manager, user cache, or automatic redirects."""
import base64
import configparser
import contextlib
import json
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
    ctx.record["deb_licenses"].update(docs)
    lib=root/"usr/lib/x86_64-linux-gnu"
    ctx.strace=root/"usr/bin/strace"
    ctx.env.update(PATH=str(root/"usr/bin")+":/usr/bin:/bin",LD_LIBRARY_PATH=str(lib),
                   CPLUS_INCLUDE_PATH=str(root/"usr/include"),LIBRARY_PATH=str(lib),
                   BOOST_INSTALL_DIR=str(root/"usr"),BOOST_LIBDIR=str(lib))
    for k in ("strace","dtc"):
        info=ctx.tool(k,root/"usr/bin"/k,["--version"] if k=="strace" else ["-v"])
        if k=="strace":
            ctx.can_stack="stack-trace=lib" in info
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


CM_LIB="usr/lib/x86_64-linux-gnu"
CM_HOST=("libc6","libgcc-s1","libstdc++6","procps")
CM_VERSION="3.28.3-1build7"


def _pkg_identity(key,pin,metadata):
    path_ok(pin["license"])
    check(pin["url"].startswith("https://archive.ubuntu.com/ubuntu/pool/main/") and
          pin["arch"] in ("amd64","all") and pin["license"]=="usr/share/doc/"+key+"/copyright"
          and metadata.strip()=="|".join((key,pin["version"],pin["arch"],pin["depends"])),
          "cmake-package")


def _version_edges(spec,host):
    pkgs=spec["packages"]
    check(set(host)==set(CM_HOST) and len(pkgs)==41 and not set(pkgs)&set(host)
          and pkgs["cmake"]["version"]==pkgs["cmake-data"]["version"]==CM_VERSION,"cmake-package")
    versions={**host,**{k:p["version"] for k,p in pkgs.items()}}
    reached=set()
    todo=["cmake"]
    while todo:
        key=todo.pop()
        if key in reached:
            continue
        reached.add(key)
        if key in host:
            continue
        deps=pkgs[key]["depends"]
        for atom in deps.split(", ") if deps else ():
            match=re.fullmatch(r"([a-z0-9+.-]+)(?: \((>=|=) ([0-9A-Za-z:+.~_-]+)\))?",atom)
            check(match,"cmake-deps")
            name,op,version=match.groups()
            name=spec["aliases"].get(name,name)
            check(name in versions,"cmake-deps")
            todo.append(name)
            if op:
                yield versions[name],("ge" if op==">=" else "eq"),version
    check(reached==set(versions),"cmake-deps")


ABI={"libresolv.so.2":("libc6","resolve"),"libc.so.6":("libc6","c"),
     "libm.so.6":("libc6","math"),"ld-linux-x86-64.so.2":("libc6","loader"),
     "libgcc_s.so.1":("libgcc-s1","gcc"),"libstdc++.so.6":("libstdc++6","cpp")}
HOST_KEYS=tuple("notice-"+k for k in CM_HOST)+tuple("abi-"+v[1] for v in ABI.values())
HOST_PHASES=("early","probe","loaded","compiled","spike","installed")
HOST_REASONS=("root","boundary","link","missing","denied","owner","directory","type","mode",
              "empty","oversize","object","short","changed","io","package","digest","version")
DOCROOT=Path("/usr/share/doc")
ABIROOT=Path("/")/CM_LIB


def _stamp(st):
    return (st.st_dev,st.st_ino,st.st_uid,st.st_gid,st.st_mode,st.st_size,
            st.st_nlink,st.st_mtime_ns,st.st_ctime_ns)


MODE_BITS=((0o4000,"setuid"),(0o2000,"setgid"),(0o020,"group-write"),(0o002,"other-write"))


def _root_owned(st,level,point):
    check(st.st_uid==0,"owner")
    if not stat.S_ISLNK(st.st_mode) and st.st_mode & 0o6022:
        error=Reject("mode")
        error.detail=dict(level=level,point=point,
                          bits=[name for mask,name in MODE_BITS if st.st_mode & mask])
        raise error


def _leaf(st,level="leaf",point="lookup"):
    _root_owned(st,level,point)
    check(stat.S_ISREG(st.st_mode),"type")
    check(st.st_size>0,"empty")
    check(st.st_size<=64<<20,"oversize")


def _same(before,after):
    check(before[:2]==after[:2],"object")
    check(before==after,"changed")


@contextlib.contextmanager
def _at(root,relative,*,recheck=False):
    # Walk from the trusted root with directory FDs. Never follow a kernel
    # symlink implicitly. A link may only name another member under this root.
    check(root in (DOCROOT,ABIROOT) and root.is_absolute() and root.resolve(strict=True)==root,"root")
    flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_DIRECTORY
    with contextlib.ExitStack() as stack:
        point="recheck-" if recheck else ""
        def folder(name,level,fd=None):
            handle=os.open(name,flags,dir_fd=fd)
            stack.callback(os.close,handle)
            info=os.fstat(handle)
            try:
                _root_owned(info,level,point+"opened")
            except Reject as err:
                if level=="doc-root":
                    err.observed=_stamp(info)
                raise
            return handle
        top=folder(root,"doc-root" if root==DOCROOT else "abi-root")
        parent=top
        route=[]
        done=[]
        todo=list(relative.parts)
        links=0
        while todo:
            name=todo.pop(0)
            check(name not in ("",".","..","/") and "/" not in name,"boundary")
            st=os.stat(name,dir_fd=parent,follow_symlinks=False)
            if todo:
                level="target-dir" if route or root==ABIROOT else "package-dir"
            else:
                level="target-leaf" if route else "leaf"
            _root_owned(st,level,point+"lookup")
            if stat.S_ISLNK(st.st_mode):
                links+=1
                check(links<=8,"link")
                target=Path(os.readlink(name,dir_fd=parent))
                route.append((name,_stamp(st),str(target)))
                if target.is_absolute():
                    check(target.is_relative_to(root),"boundary")
                    items=list(target.relative_to(root).parts)
                else:
                    items=done+list(target.parts)
                check(".." not in items,"boundary")
                todo=items+todo
                done=[]
                parent=top
            elif todo:
                check(stat.S_ISDIR(st.st_mode),"directory")
                parent=folder(name,level,parent)
                check(os.path.samestat(st,os.fstat(parent)),"object")
                done.append(name)
            else:
                _leaf(st,level,point+"lookup")
                actual=root.joinpath(*done,name)
                check(actual.is_relative_to(root) and (root!=ABIROOT or actual.parent==root),"boundary")
                yield parent,name,actual,_stamp(st),tuple(route)
                return
        raise Reject("link")


def _host_data(root,relative):
    with _at(root,relative) as (parent,key,path,before,route):
        flags=os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK
        with os.fdopen(os.open(key,flags,dir_fd=parent),"rb") as f:
            start=os.fstat(f.fileno())
            _leaf(start,"target-leaf" if route else "leaf","opened")
            _same(before,_stamp(start))
            content=f.read(start.st_size+1)
            check(len(content)==start.st_size,"short")
            fp=digest(content)
            _same(before,_stamp(os.fstat(f.fileno())))
            _same(before,_stamp(os.stat(key,dir_fd=parent,follow_symlinks=False)))
            with _at(root,relative,recheck=True) as (_,_,again,after,aliases):
                check(again==path and aliases==route,"link")
                _same(before,after)
            return path,fp,before,route


def _installed(ctx):
    installed=ctx.call("cmake-host",["/usr/bin/dpkg-query","-W",
        "-f="+chr(36)+"{Package}|"+chr(36)+"{Architecture}|"+chr(36)+"{Version}|"+
        chr(36)+"{db:Status-Status}\\n",*CM_HOST],10)
    host={}
    for line in installed.splitlines():
        fields=line.split("|")
        check(len(fields)==4,"abi-package")
        key,arch,version,status=fields
        check(key in CM_HOST and key not in host and arch=="amd64" and status=="installed","abi-package")
        check(re.fullmatch(r"[a-zA-Z0-9:+.~_-]+",version),"abi-version")
        host[key]=version
    check(set(host)==set(CM_HOST),"abi-package")
    return host


def _observe(root,relative,previous,owners,*,key=None,modes=None,denied_roots=None):
    try:
        item=_host_data(root,relative)
        if owners is not None:
            check(item[0] in owners,"package")
        if previous is not None:
            check(item[0]==previous[0] and item[3]==previous[3],"link")
            _same(previous[2],item[2])
            check(item[1]==previous[1],"digest")
        return "ok",item
    except TimeoutError:
        raise
    except Reject as err:
        check(str(err) in HOST_REASONS,"abi-internal")
        if str(err)=="mode" and modes is not None:
            check(key in HOST_KEYS and key not in modes and hasattr(err,"detail"),"abi-internal")
            modes[key]=err.detail
            if denied_roots is not None and hasattr(err,"observed"):
                denied_roots.append(err.observed)
        return str(err),None
    except FileNotFoundError:
        return "missing",None
    except PermissionError:
        return "denied",None
    except (RuntimeError,NotADirectoryError):
        return "link",None
    except OSError:
        return "io",None


def host_evidence(ctx,spec,phase):
    history=ctx.record.setdefault("host_checks",[])
    check(len(history)<len(HOST_PHASES) and phase==HOST_PHASES[len(history)],"abi-order")
    check(spec["platform"]=={k:v[0] for k,v in ABI.items()},"abi-package")
    versions=_installed(ctx)
    if phase=="early":
        for v,op,w in sorted(set(_version_edges(spec,versions))):
            ctx.call("cmake-compare",["/usr/bin/dpkg","--compare-versions",v,op,w],5)
    else:
        check(versions==ctx.host_versions,"abi-version")
    owned={}
    for key in CM_HOST:
        if key=="procps":
            continue
        listed=ctx.call("cmake-owners",["/usr/bin/dpkg-query","-L",key],10)
        # dpkg may retain pre-usrmerge names. Compare the canonical target to
        # its installed file list without opening unrelated listed files.
        owned[key]={Path("/usr"+s if s.startswith("/lib/") else s) for s in listed.splitlines()
                    if (s.startswith(str(ABIROOT)+"/") or s.startswith("/lib/")) and ".so" in s}
    ctx.step="host-files"
    checks={}
    snapshots={}
    modes={}
    denied_roots=[]
    prev={} if phase=="early" else ctx.host_snapshot
    for name in CM_HOST:
        key="notice-"+name
        checks[key],snapshots[key]=_observe(DOCROOT,Path(name)/"copyright",prev.get(key),None,
                                              key=key,modes=modes,denied_roots=denied_roots)
    for soname,(pkg,label) in ABI.items():
        key="abi-"+label
        checks[key],snapshots[key]=_observe(ABIROOT,Path(soname),prev.get(key),owned[pkg],
                                              key=key,modes=modes)
    # Bind the original binary package name and complete version without publishing either version or path.
    packages={k:digest(json.dumps(["ubuntu","24.04","amd64",k,versions[k]],
                                  separators=(",",":")).encode()) for k in CM_HOST}
    event=dict(phase=phase,checks=checks,modes=modes,packages=packages,
               versions=digest(json.dumps(versions,sort_keys=True).encode()),
               verified={k:s[1] for k,s in snapshots.items() if s is not None})
    history.append(event)
    # Record every native observation first. Do not treat notice rejection as native success.
    import engineering
    official_docs=None
    try:
        for key in HOST_KEYS:
            check(checks[key]=="ok","abi-"+checks[key])
    except Reject as err:
        if not (getattr(ctx,"engineering_only",False) and str(err)=="abi-mode"
                and engineering.eligible(event) and engineering.eligible(history[0])):
            raise
        ctx.step="eng-status"
        check(len(ctx.record.get("bound",[]))==len(history)-1,"eng-order")
        check(len(denied_roots)==4 and len(set(denied_roots))==1 and
              getattr(ctx,"denied_root",denied_roots[0])==denied_roots[0],"eng-drift")
        ctx.denied_root=denied_roots[0]
        official_docs=engineering.bind(ctx,versions,snapshots,ABI,phase)
        ctx.step="host-files"
    else:
        check(not ctx.record.get("bound"),"eng-drift")
    if phase=="early":
        ctx.host_versions=versions
        ctx.host_snapshot=snapshots
        ctx.record["deb_licenses"]={"host-"+k:(official_docs[k] if official_docs is not None else
                                                snapshots["notice-"+k][1]) for k in CM_HOST}
        ctx.cm_system={n:(snapshots["abi-"+label][0],snapshots["abi-"+label][1],versions[pkg])
                       for n,(pkg,label) in ABI.items()}


def _cmake_packages(ctx,root,spec):
    root.mkdir()
    fmt="--showformat="+"|".join(chr(36)+"{"+field+"}" for field in
                                  ("Package","Version","Architecture","Depends"))
    for name,pin in spec["packages"].items():
        file=fetch(ctx,name,pin)
        info=ctx.call("cmake-info",["/usr/bin/dpkg-deb","--show",fmt,file],15)
        _pkg_identity(name,pin,info)
        ctx.call("cmake-extract",["/usr/bin/dpkg-deb","--extract",file,root],25)
    ctx.step="cmake-notices"
    for name,pin in spec["packages"].items():
        fp=digest(read(root/pin["license"]))
        check(fp==pin["notice"],"cmake-notice")
        ctx.record["deb_licenses"][name]=fp


def _private_bytes(root,pin,code):
    path_ok(pin["path"])
    file=root/pin["path"]
    check(file.resolve()==file and file.is_file(),code)
    data=read(file,64<<20)
    check(len(data)==pin["bytes"] and digest(data)==pin["sha256"],code)
    return file


def _module_check(root,spec):
    modules=root/"usr/share/cmake-3.28/Modules"
    check(modules.resolve()==modules and modules.is_dir(),"cmake-modules")
    tree={}
    for path in modules.rglob("*"):
        if not path.is_dir():
            tree[path.relative_to(root).as_posix()]=digest(read(path,empty=True))
    fp=digest((json.dumps(tree,sort_keys=True,indent=2,ensure_ascii=False)+"\n").encode())
    check(len(tree)==spec["module_count"]==1208 and fp==spec["module_tree"]
          and all(tree.get(k)==v for k,v in spec["modules"].items()),"cmake-modules")
    return fp


def _cmake_paths(ctx,root,spec):
    import shutil
    exe=_private_bytes(root,spec["executable"],"cmake-binary")
    check(os.access(exe,os.X_OK) and shutil.which("cmake",path=ctx.env["PATH"])==str(exe)
          and ctx.env["PATH"].split(":")[0]==str(exe.parent)
          and ctx.env["LD_LIBRARY_PATH"].split(":")[0]==str(root/CM_LIB)
          and ctx.env["CXX"]=="/usr/bin/g++" and ctx.env["CC"]=="/usr/bin/gcc"
          and shutil.which("make",path=ctx.env["PATH"])=="/usr/bin/make","cmake-path")
    expected={exe:spec["executable"]["sha256"]}
    pending=list(spec["executable"]["needed"])
    seen=set()
    while pending:
        name=pending.pop()
        if name in seen:
            continue
        seen.add(name)
        if name in spec["platform"]:
            path,fp,version=ctx.cm_system[name]
            check(ctx.host_snapshot["abi-"+ABI[name][1]][:2]==(path,fp)
                  and ctx.host_versions[spec["platform"][name]]==version,"cmake-host")
        else:
            check(name in spec["libraries"],"cmake-library")
            pin=spec["libraries"][name]
            path=_private_bytes(root,pin,"cmake-library")
            check((root/CM_LIB/name).resolve()==path,"cmake-library")
            fp=pin["sha256"]
            pending+=pin["needed"]
        check(path not in expected,"cmake-library")
        expected[path]=fp
    check(seen==set(spec["libraries"])|set(spec["platform"]) and len(expected)==47,"cmake-library")
    return exe,expected


def _observed(maps,expected):
    # Read /proc/self/maps from inside the configuring cmake, including non-code ICU data.
    observed=set()
    for line in maps.splitlines():
        fields=line.split(maxsplit=5)
        check(len(fields)>=5,"cmake-load")
        if len(fields)!=6 or not fields[5].startswith("/"):
            continue
        path=Path(fields[5])
        if "x" not in fields[1] and ".so" not in path.name and path not in expected:
            continue
        check(path in expected,"cmake-load")
        st=path.stat()
        check(int(fields[4])==st.st_ino and [int(x,16) for x in fields[3].split(":")]==
              [os.major(st.st_dev),os.minor(st.st_dev)],"cmake-load")
        observed.add(path)
    check(observed==set(expected),"cmake-load")


def _cache(build,root):
    lines=read(build/"CMakeCache.txt").decode().splitlines()
    def field(key):
        matches=[line.split("=",1)[1] for line in lines if line.startswith(key+":")]
        check(len(matches)==1,"cmake-cache")
        return matches[0]
    cxx=Path(field("CMAKE_CXX_COMPILER"))
    check(field("CMAKE_COMMAND")==str(root/"usr/bin/cmake")
          and field("CMAKE_ROOT")==str(root/"usr/share/cmake-3.28")
          and field("CMAKE_GENERATOR")=="Unix Makefiles"
          and cxx.is_absolute() and cxx.samefile("/usr/bin/g++")
          and Path(field("CMAKE_MAKE_PROGRAM")).samefile("/usr/bin/make"),"cmake-cache")


def _makefile(text):
    jobs=[line for line in text.splitlines() if "NUM_JOBS" in line]
    check(jobs==["\tmake -C $(YAMLDIR)/build -j $(NUM_JOBS)",
                 "\tmake -C $(YAMLDIR)/build install -j $(NUM_JOBS)"]*2,"cmake-jobs")


def _spike_make(target):
    check(target in ("yaml-cpp-static","yaml-cpp","","install"),"cmake-jobs")
    return ["make","-j3","NUM_JOBS=3"]+([target] if target else [])


@contextlib.contextmanager
def _cmake_environment(ctx,root):
    saved=ctx.env.copy()
    check(saved["PATH"].endswith(":/usr/bin:/bin") and all(x.startswith(str(ctx.temp)+"/")
          for x in saved["PATH"].split(":")[:-2]) and
          saved["LD_LIBRARY_PATH"]==str(ctx.temp/"deb"/CM_LIB),"cmake-path")
    try:
        ctx.env.update(PATH=str(root/"usr/bin")+":"+saved["PATH"],
            LD_LIBRARY_PATH=str(root/CM_LIB)+":"+saved["LD_LIBRARY_PATH"],
            CC="/usr/bin/gcc",CXX="/usr/bin/g++",CMAKE_BUILD_PARALLEL_LEVEL="3",NUM_JOBS="3")
        yield
    finally:
        ctx.env.clear()
        ctx.env.update(saved)


def _cmake_probe(ctx,root,spec):
    host_evidence(ctx,spec,"probe")
    ctx.step="cmake-files"
    modules=_module_check(root,spec)
    exe,expected=_cmake_paths(ctx,root,spec)
    version=ctx.tool("cmake",exe,["--version"])
    check(version.splitlines()[0]=="cmake version 3.28.3","cmake-version")
    source=ctx.temp/"cmake-test"
    build=source/"build"
    # Same generator, minimum level and C++ mode as the pinned yaml-cpp.
    write_once(source/"CMakeLists.txt",br"""cmake_minimum_required(VERSION 3.4)
project(ae_probe LANGUAGES CXX)
file(STRINGS "/proc/self/maps" lines NO_HEX_CONVERSION)
file(WRITE "${CMAKE_BINARY_DIR}/loaded" "")
foreach(line IN LISTS lines)
  file(APPEND "${CMAKE_BINARY_DIR}/loaded" "${line}\n")
endforeach()
add_library(ae_probe STATIC probe.cpp)
set_target_properties(ae_probe PROPERTIES CXX_STANDARD 11 CXX_STANDARD_REQUIRED ON)
""")
    write_once(source/"probe.cpp",b'extern "C" int ae_probe(int n) { return n+1; }\n')
    ctx.call("cmake-configure",["cmake","-S",source,"-B",build],45,cwd=source)
    host_evidence(ctx,spec,"loaded")
    ctx.step="cmake-bind"
    _cache(build,root)
    _observed(read(build/"loaded",1<<20).decode(),expected)
    ctx.call("cmake-compile",["make","-C",build,"-j","3"],45,cwd=source)
    lib=build/"libae_probe.a"
    code=read(lib,1<<20)
    check(code.startswith(b"!<arch>\n"),"cmake-archive")
    members=ctx.call("cmake-archive",["/usr/bin/ar","t",lib],10)
    check(members.splitlines()==["probe.cpp.o"],"cmake-archive")
    names=ctx.call("cmake-symbol",["/usr/bin/nm","--defined-only",lib],10)
    check(len(re.findall(r"^[0-9a-fA-F]+ T ae_probe$",names,re.M))==1,"cmake-archive")
    host_evidence(ctx,spec,"compiled")
    ctx.step="cmake-bind"
    check(_cmake_paths(ctx,root,spec)==(exe,expected) and _module_check(root,spec)==modules,"cmake-bind")
    ctx.record["cmake"]={"version":CM_VERSION,"modules":modules,"archive":digest(code),
         "private":len(spec["libraries"]),"host":len(ctx.cm_system),
         "mapped":digest(json.dumps(sorted(expected.values())).encode()),
         "platform":digest(json.dumps(sorted((k,h,v) for k,(p,h,v) in ctx.cm_system.items())).encode()),
         "jobs":3}


SPIKE_TOOLS=("spike-configure","spike-build","spike-install","spike-yaml-cpp-static","spike-yaml-cpp")
SPIKE_KINDS=("missing-header","missing-library","unresolved","library-path","killed","no-space",
             "permissions","bad-option","no-rule","executable","multiple","compile","link","unknown")
SPIKE_PARTS=("dpi","vpi","boost","yaml","fdt","unwind","flex","libfl","zlib","isa","fesvr","disasm",
             "riscv","dtc","pthread","cxx","system","binutils","parser","other")
SPIKE_FILES=("spike","processor","sim","devices","decode","disasm","extension","mmu","csr",
             "memif","htif","fesvr","riscv","socketif","debug","jtag","remote_bitbang","config",
             "elfloader","regnames","cache","insn","vector","yaml","cxx","parser","other")


def spike_reason(data):
    # Only finite labels leave the job. Keep the primary exit code and full-log hash.
    kind="unknown"
    part=unit="other"
    for line in data.decode("utf8","replace").splitlines():
        t=line[:4096].lower()
        if "no space left" in t:
            kind="no-space"
        elif "killed signal" in t or "out of memory" in t or "fatal error: killed" in t:
            kind="killed"
        elif "permission denied" in t:
            kind="permissions"
        elif "no rule to make target" in t:
            kind="no-rule"
        elif "cannot find -l" in t or "cannot find /" in t:
            kind="missing-library"
        elif "undefined reference" in t or "undefined symbol" in t:
            kind="unresolved"
        elif "multiple definition of" in t:
            kind="multiple"
        elif "error while loading shared libraries" in t or ("needed by" in t and "not found" in t):
            kind="library-path"
        elif "fatal error:" in t and "no such file" in t:
            kind="missing-header"
        elif "not found" in t or "no such file or directory" in t:
            kind="executable"
        elif "unrecognized command-line option" in t or "unknown option" in t:
            kind="bad-option"
        elif "ld returned" in t or ("/ld:" in t and "error" in t):
            kind="link"
        elif "error:" in t or "fatal error" in t:
            kind="compile"
        else:
            continue
        unit=next((k for k in SPIKE_FILES[:-1] if k in t.split(":",1)[0]),"other")
        msg=t.split("error:",1)[-1]
        part=next((k for k in SPIKE_PARTS[:-1] if k in msg),"other")
        break
    return dict(kind=kind,part=part,unit=unit)


DPI_SHA="478f1b254420b06f3827df55490a729ec76e106de626d8d0135c35dc37732ff6"


def _spike_headers(ctx):
    # The pinned Spike Makefile expects an installed Verilator prefix. The
    # locked Verilator here is a source build, with its headers in include/.
    src=ctx.temp/"pkg-verilator"/("verilator-"+ctx.lock["assets"]["verilator"]["commit"])
    inc=src/"include/vltstd"
    check(ctx.env["VERILATOR_ROOT"]==str(src) and inc.resolve(strict=True)==inc
          and inc.is_relative_to(ctx.temp) and ":" not in str(inc) and not re.search(r"\s",str(inc))
          and digest(read(inc/"svdpi.h"))==DPI_SHA,"spike-header")
    return str(inc)


def _spike(ctx,root,spec,vendor,prefix):
    host_evidence(ctx,spec,"spike")
    ctx.step="cmake-before-spike"
    _cmake_paths(ctx,root,spec)
    _module_check(root,spec)
    ctx.step="spike-headers"
    inc=_spike_headers(ctx)
    check("CPPFLAGS" not in ctx.env,"spike-header")
    ctx.env["CPPFLAGS"]="-I"+inc
    ctx.inputs["spike-dpi"]=DPI_SHA
    work=vendor/"build"
    work.mkdir()
    ctx.call("spike-configure",["../configure","--prefix="+str(prefix),
             "--with-boost="+ctx.env["BOOST_INSTALL_DIR"],"--with-boost-libdir="+ctx.env["BOOST_LIBDIR"]],
             120,cwd=work)
    _makefile(read(work/"Makefile").decode())
    for target in ("yaml-cpp-static","yaml-cpp","","install"):
        ctx.call("spike-"+(target or "build"),_spike_make(target),
                 360 if target.startswith("yaml-cpp") else 840,cwd=work)
        if target.startswith("yaml-cpp"):
            _cache(vendor/"yaml-cpp/build",root)
    ctx.step="spike-headers"
    check(_spike_headers(ctx)==inc,"spike-header")
    host_evidence(ctx,spec,"installed")
    ctx.step="cmake-after-spike"
    _cmake_paths(ctx,root,spec)
    _module_check(root,spec)


def native_tools(ctx):
    root=ctx.temp/"cmake-root"
    spec=ctx.lock["cmake"]
    vendor=ctx.repo/"verif/core-v-verif/vendor/riscv/riscv-isa-sim"
    ctx.step="cmake-prerequisites"
    check(digest(read(vendor/"Makefile.in"))==spec["spike"]
          and digest(read(vendor/"yaml-cpp/CMakeLists.txt"))==spec["yaml"],"cmake-source")
    _makefile(read(vendor/"Makefile.in").decode())
    _cmake_packages(ctx,root,spec)
    with _cmake_environment(ctx,root):
        _cmake_probe(ctx,root,spec)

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
    prefix=ctx.repo/"tools/spike"
    check(not prefix.exists() and not (vendor/"build").exists(),"prebuilt-spike")
    ctx.env["SPIKE_INSTALL_DIR"]=str(prefix)
    with _cmake_environment(ctx,root):
        _spike(ctx,root,spec,vendor,prefix)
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

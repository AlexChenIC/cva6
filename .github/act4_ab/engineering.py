# SPDX-License-Identifier: Apache-2.0
"""AI6 distribution evidence. No installation, scripts or package execution."""
import datetime as dt
import http.client
import io
import json
import lzma
import re
import stat
import subprocess
import tarfile
from email.utils import parsedate_to_datetime
from pathlib import Path
from checks import check, digest, read

HOST="snapshot.ubuntu.com"
STAMP="20261129T000000Z"
KEY="F6ECB3762474EDA9D21B7022871920D1991BC93C"
EXTRA="gcc-14-base"
SHARED=("libgcc-s1","libstdc++6")
PACKAGES=("libc6",*SHARED,"procps",EXTRA)
DOCS="usr/share/doc/"
LIB="usr/lib/x86_64-linux-gnu/"
IX="main/binary-amd64/Packages.xz"
BASE="dists/noble-updates/"
STEPS=("eng-tools","eng-release","eng-gpg","eng-index","eng-install-id","eng-archive",
       "eng-control","eng-payload","eng-notice","eng-abi","eng-recheck","eng-status")
REASONS=("eng-source","eng-http","eng-length","eng-digest","eng-tool","eng-signature",
         "eng-date","eng-index","eng-identity","eng-archive","eng-member","eng-link",
         "eng-notice","eng-abi","eng-drift","eng-metadata","eng-order")
TRUSTED={
    Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg"):"ring",
    Path("/usr/bin/gpgv"):"verifier",
    Path("/usr/bin/dpkg-deb"):"reader",
}
TOOL_CODES=("path","missing","access","type","owner","privileged","group","other","both",
            "links","size","changed")
REASONS+=tuple("eng-"+role+"-"+part for role in TRUSTED.values() for part in TOOL_CODES)
REJECTION=dict(level="doc-root",point="opened",bits=["group-write","other-write"])


def fp(x):
    return digest(json.dumps(x,sort_keys=True,separators=(",",":")).encode())


def eligible(row):
    return (row["modes"]=={"notice-"+k:REJECTION for k in PACKAGES[:4]}
            and all(v==("mode" if k.startswith("notice-") else "ok") for k,v in row["checks"].items())
            and set(row["verified"])=={k for k in row["checks"] if k.startswith("abi-")}
            and len(row["verified"])==6 and len(row["checks"])==10)


def download(path,size,expected):
    check(path in (BASE+"InRelease",BASE+IX) or
          re.fullmatch(r"pool/main/[gp]/(?:gcc-14|glibc|procps)/[A-Za-z0-9+._~-]+_amd64\.deb",path),
          "eng-source")
    check(".." not in path and 0<size<=5<<20,"eng-length")
    c=http.client.HTTPSConnection(HOST,timeout=25)
    try:
        c.request("GET","/ubuntu/"+STAMP+"/"+path,headers={"Accept-Encoding":"identity"})
        r=c.getresponse()
        check(r.status==200 and r.getheader("Content-Encoding","identity")=="identity"
              and r.getheader("Content-Length",str(size))==str(size),"eng-http")
        b=r.read(size+1)
        check(len(b)==size,"eng-length")
        check(digest(b)==expected,"eng-digest")
        return b
    finally:
        c.close()


def trust_file(path):
    # Keep rejection local to one pinned object. Never project its path or mode.
    check(path in TRUSTED,"eng-tool")
    prefix="eng-"+TRUSTED[path]+"-"
    try:
        check(path.resolve(strict=True)==path,prefix+"path")
        st=path.stat()
        check(stat.S_ISREG(st.st_mode),prefix+"type")
        check(st.st_uid==0,prefix+"owner")
        check(not st.st_mode & 0o6000,prefix+"privileged")
        check(not st.st_mode & 0o6022,prefix+{0o022:"both",0o020:"group",0o002:"other"}.get(st.st_mode & 0o022,"changed"))
        check(st.st_nlink==1,prefix+"links")
        check(0<st.st_size<=16<<20,prefix+"size")
        value=digest(read(path,16<<20))
        after=path.stat(follow_symlinks=False)
        fields=("st_dev","st_ino","st_mode","st_uid","st_gid","st_size","st_nlink","st_mtime_ns","st_ctime_ns")
        check(path.resolve(strict=True)==path and all(getattr(st,k)==getattr(after,k) for k in fields),
              prefix+"changed")
        return value
    except FileNotFoundError:
        check(False,prefix+"missing")
    except PermissionError:
        check(False,prefix+"access")


def release(raw,now):
    text=raw.decode("ascii")
    def field(name):
        values=re.findall("^"+name+": (.+)$",text,re.M)
        check(len(values)==1,"eng-metadata")
        return values[0]
    check([field(x) for x in ("Origin","Label","Suite","Version","Codename")]==
          ["Ubuntu","Ubuntu","noble-updates","24.04","noble"] and
          "amd64" in field("Architectures").split() and "main" in field("Components").split(),"eng-metadata")
    issued=parsedate_to_datetime(field("Date"))
    anchor=dt.datetime.strptime(STAMP,"%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
    check(anchor-dt.timedelta(days=3)<=issued<=anchor<=now<=issued+dt.timedelta(days=45),"eng-date")
    if re.search("^Valid-Until:",text,re.M):
        check(now<=parsedate_to_datetime(field("Valid-Until")),"eng-date")
    check(text.count("\nSHA256:\n")==1,"eng-index")
    rows=[s.split() for s in text.split("\nSHA256:\n")[1].splitlines()]
    picked=[f for f in rows if len(f)==3 and f[2]==IX and re.fullmatch("[a-f0-9]{64}",f[0])]
    check(len(picked)==1 and picked[0][1].isdigit(),"eng-index")
    return int(picked[0][1]),picked[0][0]


def verify(ctx,pin):
    check((pin["snapshot"],pin["suite"],pin["arch"],pin["fingerprint"])==
          (STAMP,"noble-updates","amd64",KEY),"eng-source")
    ctx.step="eng-tools"
    keyring=Path("/usr/share/keyrings/ubuntu-archive-keyring.gpg")
    verifier=Path("/usr/bin/gpgv")
    identities=tuple(map(trust_file,(keyring,verifier)))
    ctx.step="eng-release"
    signed=download(BASE+"InRelease",126125,pin["release"])
    src=ctx.temp/"noble.signed"
    dst=ctx.temp/"noble.verified"
    with src.open("xb") as f:
        check(f.write(signed)==len(signed),"eng-length")
    rc,log=ctx.call("eng-gpg",[verifier,"--keyring",keyring,"--status-fd","1","--output",dst,src],15,expected=None)
    valid=[line.split() for line in log.splitlines() if line.startswith("[GNUPG:] VALIDSIG ")]
    check(rc==0 and len(valid)==1 and valid[0][2]==KEY and valid[0][-1]==KEY
          and not re.search(r"\[GNUPG:\] (?:BADSIG|ERRSIG|EXPSIG|EXPKEYSIG|REVKEYSIG|KEYEXPIRED|SIGEXPIRED|NO_PUBKEY|FAILURE)",log)
          and identities==tuple(map(trust_file,(keyring,verifier))),"eng-signature")
    clear=read(dst,1<<20)
    check(digest(clear)==pin["payload"] and digest(read(src))==pin["release"],"eng-signature")
    ctx.step="eng-index"
    size,stamp=release(clear,dt.datetime.now(dt.timezone.utc))
    check(stamp==pin["index"] and size==1492208,"eng-index")
    compressed=download(BASE+IX,size,stamp)
    decoder=lzma.LZMADecompressor(memlimit=64<<20)
    content=decoder.decompress(compressed,max_length=(32<<20)+1)
    check(decoder.eof and not decoder.unused_data and len(content)<=32<<20,"eng-index")
    plain=[x.split() for x in clear.decode("ascii").split("\nSHA256:\n")[1].splitlines()]
    plain=[x for x in plain if len(x)==3 and x[2]==IX[:-3] and re.fullmatch("[0-9a-f]{64}",x[0])]
    check(plain==[[digest(content),str(len(content)),IX[:-3]]],"eng-index")
    return content,fp(identities)


def fields(block):
    out={}
    for line in block.decode("utf8").split("\n"):
        if line.startswith((" ","\t")) or not line:
            continue
        key,sep,value=line.partition(":")
        check(sep and key not in out,"eng-metadata")
        out[key]=value.strip()
    return out


def select(data,versions,pin):
    selected={}
    check(set(versions)==set(PACKAGES)==set(pin["archives"]),"eng-identity")
    for block in data.split(b"\n\n"):
        if not block.startswith(b"Package: "):
            continue
        k=block.split(b"\n",1)[0][9:].decode("ascii")
        if k not in versions:
            continue
        q=fields(block)
        if q["Architecture"]!="amd64" or q["Version"]!=versions[k]:
            continue
        row=pin["archives"][k]
        check(k not in selected and q["Package"]==k and q["SHA256"]==row["sha256"]
              and int(q["Size"])==row["bytes"] and q["Filename"].split("/")[-1].startswith(k+"_"),
              "eng-index")
        selected[k]=q
    check(selected.keys()==versions.keys(),"eng-identity")
    for k in SHARED:
        check(versions[k]==versions[EXTRA] and EXTRA+" (= "+versions[EXTRA]+")" in
              [s.strip() for s in selected[k]["Depends"].split(",")],"eng-identity")
    return selected


def installed(ctx,versions):
    fmt="-f="+"|".join(chr(36)+"{"+x+"}" for x in ("Package","Architecture","Version","db:Status-Status"))+"\\n"
    text=ctx.call("eng-install-id",["/usr/bin/dpkg-query","-W",fmt,*PACKAGES],10)
    ids={}
    for line in text.splitlines():
        k,arch,v,state=line.split("|")
        check(k in PACKAGES and k not in ids and arch=="amd64" and state=="installed"
              and re.fullmatch(r"[a-zA-Z0-9:+.~_-]+",v),"eng-identity")
        ids[k]=v
    check(set(ids)==set(PACKAGES) and all(ids[k]==versions[k] for k in PACKAGES[:4]),"eng-identity")
    return ids


def tar_stream(ctx,path,control):
    # Read only one stdout stream. Do not unpack into the filesystem.
    ctx.step="eng-control" if control else "eng-payload"
    exe=Path("/usr/bin/dpkg-deb")
    check(trust_file(exe)==ctx.tools["host-dpkg-deb"]["file"],"eng-tool")
    cap=(2 if control else 32)<<20
    flag="--ctrl-tarfile" if control else "--fsys-tarfile"
    with subprocess.Popen([exe,flag,path],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,cwd=ctx.temp,env=ctx.env) as p:
        try:
            raw=p.stdout.read(cap+1)
            check(len(raw)<=cap and p.wait(timeout=15)==0,"eng-archive")
        finally:
            if p.poll() is None:
                p.kill()
    check(trust_file(exe)==ctx.tools["host-dpkg-deb"]["file"],"eng-tool")
    return raw


def members(raw,control=False):
    found={}
    with tarfile.open(fileobj=io.BytesIO(raw),mode="r:") as tf:
        for i,m in enumerate(tf):
            check(i<2048 and (m.isdir() or m.isreg() or m.issym()) and not m.sparse,"eng-member")
            if m.name=="." and m.isdir():
                continue
            name=m.name.removeprefix("./")
            check(name and len(name)<512 and name not in found and
                  all(x not in ("",".","..") for x in name.split("/")),"eng-member")
            if m.isdir():
                item=("directory",None)
            elif m.issym():
                item=("link",m.linkname)
            else:
                check(0<=m.size<=16<<20,"eng-member")
                item=("file",None)
                if (control and name=="control") or (not control and
                        (name.endswith("/copyright") or name.startswith(LIB))):
                    check(m.uid==0 and not m.mode & 0o6022 and m.size>0,"eng-member")
                    data=tf.extractfile(m).read(m.size+1)
                    check(len(data)==m.size,"eng-member")
                    item=("file",data if control else digest(data))
            found[name]=item
    return found


def inspect_deb(ctx,k,entry):
    ctx.step="eng-archive"
    expected=entry["SHA256"]
    data=download(entry["Filename"],int(entry["Size"]),expected)
    path=ctx.temp/("official-"+k+".deb")
    with path.open("xb") as f:
        check(f.write(data)==len(data),"eng-length")
    check(digest(read(path))==expected,"eng-digest")
    control=members(tar_stream(ctx,path,True),True)
    check(control.get("control",(None,))[0]=="file","eng-identity")
    actual=fields(control["control"][1])
    check(all(actual.get(key)==entry.get(key) for key in
              ("Package","Architecture","Version","Depends","Source")),"eng-identity")
    check(digest(read(path))==expected,"eng-digest")
    items=members(tar_stream(ctx,path,False))
    check(digest(read(path))==expected,"eng-digest")
    return items


def notices(files):
    out={}
    for k in PACKAGES[:4]:
        target=k
        if k in SHARED:
            check(files[k].get(DOCS+k)==("link",EXTRA)
                  and DOCS+k+"/copyright" not in files[k],"eng-link")
            target=EXTRA
        check(files[target].get(DOCS+target)==("directory",None),"eng-notice")
        typ,stamp=files[target].get(DOCS+target+"/copyright",(None,None))
        check(typ=="file" and stamp,"eng-notice")
        out[k]=stamp
    return out


def compare(files,snapshots,abi):
    out={}
    for soname,(k,label) in abi.items():
        name="abi-"+label
        path,stamp,_,links=snapshots[name]
        check(str(path.parent)=="/"+LIB[:-1] and len(links)<=1,"eng-abi")
        member=files[k].get(LIB+soname)
        if links:
            alias,_,dst=links[0]
            check(alias==soname and dst==path.name and member==("link",dst),"eng-link")
        else:
            check(soname==path.name,"eng-link")
        check(files[k].get(LIB+path.name)==("file",stamp),"eng-abi")
        out[name]=stamp
    check(len(out)==6,"eng-abi")
    return out


def bind(ctx,versions,snapshots,abi,phase):
    pin=ctx.lock["engineering"]
    installed_ids=installed(ctx,versions)
    if phase=="early":
        payload,authority=verify(ctx,pin)
        rows=select(payload,installed_ids,pin)
        packs={k:inspect_deb(ctx,k,rows[k]) for k in PACKAGES}
        ctx.official=(packs,installed_ids,authority)
    packs,prior,authority=ctx.official
    ctx.step="eng-recheck"
    check(prior==installed_ids,"eng-drift")
    for k,spec in pin["archives"].items():
        body=read(ctx.temp/("official-"+k+".deb"))
        check(len(body)==spec["bytes"] and digest(body)==spec["sha256"],"eng-drift")
    ctx.step="eng-notice"
    docs=notices(packs)
    ctx.step="eng-abi"
    aliases=compare(packs,snapshots,abi)
    if phase=="early":
        import supply
        check(installed(ctx,versions)==installed_ids,"eng-drift")
        ctx.step="eng-recheck"
        for lib,(_,label) in abi.items():
            check(supply._host_data(supply.ABIROOT,Path(lib))==snapshots["abi-"+label],"eng-drift")
    check(snapshots["abi-cpp"][3] and
          all(not snapshots["abi-"+label][3] for _,label in abi.values() if label!="cpp"),"eng-link")
    event=dict(phase=phase,packages=fp(installed_ids),pin=fp(pin),authority=authority,
               licenses=docs,abi=aliases,shared=2,archives=5)
    history=ctx.record.setdefault("bound",[])
    check(not history or dict(event,phase="early")==history[0],"eng-drift")
    history.append(event)
    return docs

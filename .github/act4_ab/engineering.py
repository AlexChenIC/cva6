# SPDX-License-Identifier: Apache-2.0
"""AI6 distribution evidence. No installation, scripts or package execution."""
import datetime as dt
import os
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
from checks import Reject, check, digest, read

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


HTTP_CODES=(301,302,303,307,308,400,401,403,404,405,408,410,413,429,451,500,502,503,504)
REASONS+=tuple("eng-http-"+str(n) for n in HTTP_CODES)+("eng-http-other","eng-encoding","eng-size-header")


def download(path,size,expected):
    check(path in (BASE+"InRelease",BASE+IX) or
          re.fullmatch(r"pool/main/[gp]/(?:gcc-14|glibc|procps)/[A-Za-z0-9+._~-]+_amd64\.deb",path),
          "eng-source")
    check(".." not in path and 0<size<=5<<20,"eng-length")
    c=http.client.HTTPSConnection(HOST,timeout=25)
    try:
        c.request("GET","/ubuntu/"+STAMP+"/"+path,headers={"Accept-Encoding":"identity"})
        r=c.getresponse()
        # No redirect, alternate origin, ignored refusal or guessed version.
        check(r.status==200,"eng-http-"+(str(r.status) if r.status in HTTP_CODES else "other"))
        check(r.getheader("Content-Encoding","identity")=="identity","eng-encoding")
        check(r.getheader("Content-Length",str(size))==str(size),"eng-size-header")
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


# Ubuntu Archive Automatic Signing Key (2018). This is only the public certificate
# (one primary key, Ubuntu archive UID and certifications), already verified offline.
# The complete byte string, including its certifications, is locked along with this module.
CERT_SHA="aff7b0bd431039349cfd2b8e97e722f360f61dd02f1c2087f911d80c5bd57614"
CERT=bytes.fromhex(
    "c6c14d045b9fc1da011000effc6c72b71fcb7125d8b8cd0cc0aa236c1c9ef35b341b59c4c7e973e95014a485199db92a"
    "7570470be770ac64bf09e78bb808cf44b53c028c44fe38ef655a7cc4518458761d925a97199fe025f3f97777c8501b59"
    "1d910997c07c9bda4c1dffc041076c0be6338b3486e6de4c867a2dc34e382d7b5d104931dade89cf4386ae1fb9228c6a"
    "5fba598aae82bf5f41a216948a828c769ec44ba4587cdee897a1d22c596b317b557e1fe28e937d8f766154655e442f24"
    "28742c2793e421b9afc4189487b48999f654c7421084d31a0c75df75900636d9e1cf335179bd45a8d2d2564ad2fcf9ec"
    "010ccc846d410e6d9539217ae2379b2977df16a3392d74504dea932ec8d46dbaea47ab3f1823bc505ee37d48fa23bb5a"
    "2f2826b073bf243e23a4a442d206e95017da889c8bbee7a9c77916a2a2f7b0dd0b865308f34f9f03b193be83b1e2da6a"
    "565ce513a4da8d8bbe8df5b74293854b97b010c74bdba873c6c660fe0799bd36c0adc3fe3ac24a46686fe24368e80c9d"
    "c8743fdd957f7f75fd993dff48f2db25aba6920a7763377ab793de06ef99424fe637958d36e6a284d115ee595bd5986f"
    "634171bbd05577f04d974af3bb1a77ac88a70764d7d920a0ef0139c579305ee43fd9e4c3134bf41e51a7b64b998c6a30"
    "0d99311d9412c5954ecdd642455697fd61052e929ad80429c39449ad0e2867f39f89f5f22733f6ee8d37c10011010001"
    "cd425562756e74752041726368697665204175746f6d61746963205369676e696e67204b657920283230313829203c66"
    "74706d6173746572407562756e74752e636f6d3ec2c1780413010a002205025b9fc1da021b03060b0908070302061508"
    "02090a0b0416020301021e01021780000a0910871920d1991bc93c2c731000a4b6727c73ff959aa0239602b7f983a507"
    "6de38281ce43066d210ae1436565afe36eda19e8b708fb8bc340c62c25d977273976a13c9af8cc94e9a600a2a58f5b86"
    "8374d809b4168d63de32704f65b9058246685c9effe8207b6d6461b75b07ce9b752d367e4980f03b027af10469ec345a"
    "665f58e908946deba1ab60d4713a1f55b0716e1adc90de19b5e2ef9befe71bd9bf722a2973ae8bc11764c6a7c9df60b2"
    "abed534b955a2090c6ec35b3886f8a6eeeaa08333840d960dcb1fba75e02ad1c406dce25be885182c578790aac21c745"
    "92e558e473cf8f62bc4eaa58e924def068746a9ac6d5157c64a6b2dca48ca67c95d5f00a9f87ccf5bca22f3400a2f0b4"
    "2d9f4c30cb2b012ff8e40bc2dc810a4928632c59f55f57510a23baffb8e6644a19b40a79de191ff12301b22efc85536b"
    "06e999c1f21d040d6fdb6f8b638c502bcab85c2a11700f46fa9bf353d6155bb7119c36591a5d2ec0ec3bcfd3e4401179"
    "2852a3583cf87c293e2baf98b46a68bc629e90605bf08ec403a529bcf82a03f41d234b752013f4374e9141cb357d4680"
    "404b73e831b2e73911851e29192667f9d1444fb3dd02310af38cbb05d638b7e5358dc488bc18f417607b2f044bef11a9"
    "4a920a8bf7a40172ecd75edbbc51da0af99460dec9569d46326545c6121dc7a0859b77f11bc42335be6d7ab7bf62a2be"
    "b8e81c5e7cb5525c2d094ce5ad268fc2c1730410010a001d162104153f1c9ef1395fbf00352e8d0bfb847f3f272f5b05"
    "025b9fc443000a09100bfb847f3f272f5b6e170ffd1a069e820bc29f5e50a650016bce8e45e2404719c0c6968bdb6de9"
    "2e48006c1600393ecf9938f0c070aa19e25918bcc042c18b73a5a44037a07b04023162e9fb5cce1e65011db64fb33dc4"
    "efa01cdfcd45017859063f0c2db7323913ac298299f4cff219eacca55c7807c58d6f93feb7db6d030c0047f94db39392"
    "de5a55e27930233bf103a5a7ab48162812fff6b73bb0bfaa59e2439d0124ab567f74d05b8085a4b43b6a7885c595d823"
    "60e5fec7544df356de2d50ed44ba0e53422442c14668e39bd28db1f3f76660cd9c5ee721346626758d99e6378b235174"
    "773091f8245410315daf4705f78512815196c82a1a1dd0014d10f97bfb8813248bd13f729bddd1341b6873d80f10d141"
    "d8048c26090c34836257cd9a94f8d862b6ecf99547b8b40881dfaac3f37acf02ed543828d8f73a157669aa64a34519ad"
    "05126ebfe5670c17803acb65d10968466e60441a7fc20b7ddc4d4087e409455b8c405ab3d273d9593c1f7066a099212e"
    "ad688a5fc9f614562488b7f2516d37df94cdf3c67df7e82f43e03248016ef11793fe543300f44f3512e3a409397b516e"
    "333418a0125c6303f4b230083b50169a0b8f23528b7e75675e7b13e4960c6c6d8308b1c8fce22f9e946af2ff79e60959"
    "e4bf5aabc6cd9cec02d812ba31552ca5b251a462d0dbd85b787f239d13ce3d0f926f06b60bcfd94a805afcbe891a5e51"
    "0da38b435cc2c0730410010a001d1621044b96e0121d08b6fc46eb2b0d7de50a8278ddc1f0050261ae911b000a09107d"
    "e50a8278ddc1f093ea0800a8f6a80eb10e85c67b31c1625c4966cee868bbc802e3d97f53e8f261a6b6c6f5cebd7f2e3d"
    "1db064965d905411ff88911ccfab1af5311f62863e9bdcd70ccbb89dedd7ac3dede352109b3f3c7fbb9c4c899a6596ef"
    "7a9951d9c5d547e0cdf031f7e6aa1b1e0d26d595c33e119250fe3443675bd629679e2d321e760014eae0b4d368fad55a"
    "8bdbfe8995c9ba802f5989b22992dc98213ec963b3d17bfad7f393b0613abeb1c3dc055aa59a09eac5508c8e165bd619"
    "6844cd7be61fdd0b0b8534152018ba6d5d720b4472062fc88e94bc391c2db22b71d811a3ba8491b13fb404b7d52444e6"
    "6bbddb4fef5e580170e0545a338dc450ffa93b30dcca21f86cfd8fc2c1730410010a001d16210410613b9b21177ff037"
    "8081babd8205930270c1a505026562a286000a0910bd8205930270c1a5c4110fff609dd009ef7be3980ac01492921e71"
    "ef20a20d82e09591ff57d5f39b78311538e59b3788266057fc3053467bca7cd3ba8f52382aa9e53d334bdf0c825d472d"
    "1bc4eafc10718269d87bdd57517a90354e4842cf9886dd0022635624fa7f206404d4d3da77742dd7c09db2350890f4a8"
    "f61cc71b5ea88d5be957e0f5c69cf0f31817cf8ec888126c0b4e87f7bf5bc711a05077f1a7694426746ba1835ba1c073"
    "ecf52425e07a82170074b54db2332be70d2ba4f20d704f73ed5e9bb7cd179b1f87cb8359b6c1d74691d1a9fe0d3815ce"
    "7f7fb23d45f6ea606eefcb4245403f63b37e184f9b95fd11449df90ffaa03394f7e2b207aacd959f9c3dc9f200fd1804"
    "c245f3845313fc1b57da5c0c574cc97b557af7e5d1ac40614a7175fef4134b2d97497117bbc325a0892fca7165361fc0"
    "cbb5a87035285f2cae901db4445cc8ace679134158f602043a0b290480d5ead908a6c04fcbca05b338ce09f384576882"
    "983fcb523c7deb22bcaa3b17eff7a9492cbb95e084cdecdc91088a09c98331d340febfcc4dcfe95afec7456633eaeed9"
    "c72839b4628d2f5a2cb56321119b8866a91766247f9164f2832fbc4ce6b4ac6a134b2d9b304753a4065ee00a54b93f3c"
    "af8198ad68fd1dd69a03178b0687ac5139f6f10f565469da2ca9d8b932d109dbe176bd8703ec79b97a764736c66a3a8f"
    "91a9982aa08e1c480cbd65aa648a39faa4c2750410160a001d162104579f594ace54c465923447ba6e0554dd11f75e0d"
    "0502659851a8000a09106e0554dd11f75e0d13d100fe330bcf1ac0d74cea939f06dd54ddd066e6f22e8202a44013057b"
    "e1da5be4082f0100dc99349f6d85f70898b77d395c659487777ad94701f400510173c1e180522309c2c1730410010800"
    "1d16210466bb2cfed5ca0c64d3063a515c0dca9250d51262050266372580000a09105c0dca9250d51262f9240fff6c35"
    "11cd2a038660ae457e8a62517e49919da0cac5ba1a04605f688f7da36c10a0e7019a37169887e795217499c9e66311cc"
    "f0f3347e79f0520cff6f086133a539b35de77d8d7957f7f5c36e0bfa076e2994e4d76527fc91e66cfc8d4ae79ac513b6"
    "e48469575469f5cd147b2fb344a55ee0521559dfdca309910205efa4f3965a692214a939e4380998222e3362e6cb8eef"
    "106073e1f4faa4d66555a42917265100f40d39854e679cfa13de1d5b7322c39d15d1ddce561da0c068d4f60e308ec039"
    "4662ccc04729c1e7d30d27829558a5e6a88f79cfdf46a355f2006ccdd1659b0d34c8613a8efb0e4911918e026791dc74"
    "6de327070e37cbc11b5ec41421d5a4c3d5a29b41120bffb904a9f39dd6f81d2367b0038011f91e3b6cbd6039799d3956"
    "2500c8968b981eb9e5e44627fc5772d84d1e2a61bc358dc7cd21968cc2e57260a894e428634778fca5411c5b0ae90fd1"
    "139e7abcdd92dc02eac140ca33af9cc987fbb5aecb0a5a6a0c1b64edd522c0decac611219fd43a89f807e6ee3b58dc8d"
    "45edf30af086dd8277142a8baea0a7b37bbec97a0e1a5dc7041be42667a6e1b3f6740409e289c6e355a3e6dc45e4c5d9"
    "2514369fc8235d3e1bfac390599c613ad9992550f286d6a362a5f0cc480fe7f941df3b669927cf0b91b78c98c06edcfc"
    "c56323eab08017899fb2f18095bc315f334a9d9e4f38526cc9abd5e9bc3bc2750410160a001d162104f0f347fa7493c0"
    "803b0cae804cc923fd4270ac5c050266391ba2000a09104cc923fd4270ac5ca91000fd17a8878ec7e6824b369d719bfe"
    "a871f31381a51e9ade80f340060c13ad6cb70d00ff5e9772cc76df81285b272548741543eb4b5afc3e4edc6582e647a1"
    "2865e9ae00"
)
REASONS+=("eng-cert","eng-cert-file","eng-cert-state")


def local_cert(path):
    st=path.lstat()
    check(stat.S_ISREG(st.st_mode) and st.st_uid==os.geteuid() and st.st_nlink==1
          and st.st_mode & 0o7777==0o600 and st.st_size==3413,"eng-cert-file")
    raw=read(path,3413)
    check(raw==CERT and digest(raw)==CERT_SHA,"eng-cert")
    return (CERT_SHA,st.st_dev,st.st_ino,st.st_ctime_ns,st.st_mtime_ns)


def signing_input(ctx,host):
    record=getattr(ctx,"record",{})
    try:
        ring=trust_file(host)
    except Reject as err:
        if str(err)!="eng-ring-both":
            raise
        record["ring"]="REJECTED_BOTH"
        # Do not read, edit or copy the untrusted file. Restrict this alternative
        # to the isolated engineering job and the exact native rejection.
        check(getattr(ctx,"engineering_only",False) and len(record.get("host_checks",[]))==1
              and eligible(record["host_checks"][0]) and not record.get("bound"),"eng-cert-state")
        folder=ctx.temp
        st=folder.lstat()
        check(folder.resolve(strict=True)==folder and stat.S_ISDIR(st.st_mode)
              and st.st_uid==os.geteuid() and not st.st_mode & 0o7077,"eng-cert-file")
        check(len(CERT)==3413 and digest(CERT)==CERT_SHA,"eng-cert")
        path=folder/"ubuntu-archive-2018.gpg"
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"wb") as stream:
            check(stream.write(CERT)==3413,"eng-cert")
        stamp=local_cert(path)
        def confirm():
            check(local_cert(path)==stamp,"eng-cert-file")
            return CERT_SHA
        return path,CERT_SHA,confirm
    record["ring"]="HOST_VERIFIED"
    return host,ring,lambda:trust_file(host)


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
    keyring,ring_id,confirm=signing_input(ctx,keyring)
    identities=(ring_id,trust_file(verifier))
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
          and identities==(confirm(),trust_file(verifier)),"eng-signature")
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

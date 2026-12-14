# SPDX-License-Identifier: Apache-2.0
"""Fail closed before uploading the complete Stage 2 artifact."""
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET

from axi24_archive import ROOT, digest, require
from manual_display import load, unique
from render import permalink

LOGO = "401717681bd4b3fa4cc9a1b9753b0a25e9682d3c642ef3a6e42ed1f0c6a0c646"
THALES = "https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/"
FORBIDDEN = re.compile(
    r"/(?:Users|private|home|opt|tmp|var|etc|root|Volumes|mnt)/|[A-Z]:\\|file:|gitlab|"
    r"[\w.+-]+@[\w.-]+\.[a-z]+\b|github_pat_|gh[pousr]_|Bearer\s|BEGIN [A-Z ]*PRIVATE KEY|"
    r"javascript:|@import|url\s*\(", re.I)


def external(value):
    return bool(re.fullmatch(
        re.escape(ROOT) + r"/(?:actions/runs/\d+(?:/(?:attempts|job|artifacts)/\d+)?|"
        r"commit/[a-f0-9]{40}|blob/[a-f0-9]{40}/config/target/[a-z0-9_]+/(?:isa|doc)\.yml)", value)
        or re.fullmatch(re.escape(THALES) + r"(?:#r=\d+|data/index\.json)?", value))


def safe(value):
    require(not FORBIDDEN.search(value), "unsafe public text")
    for link in re.findall(r"""[a-zA-Z]+://[^\s"'<>]+""", value):
        require(external(link), "external address outside reviewed scope")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.local = set(), []

    def handle_starttag(self, tag, attrs):
        require(tag not in ("script","iframe","embed","object","base","link","form","foreignobject",
                            "animate","set","video","audio","source","image"), "active tag")
        require(len(attrs)==len(dict(attrs)), "duplicate attribute")
        for key, value in attrs:
            require(not key.startswith("on") and key not in ("http-equiv","srcset","ping","poster",
                    "srcdoc","action","formaction","background","xlink:href"), "active attribute")
            if value:
                safe(value)
            if key=="id":
                require(value and value not in self.ids, "duplicate id")
                self.ids.add(value)
            if key in ("src","href"):
                require(value and value != "#", "empty link")
                if external(value):
                    require(tag=="a" and key=="href", "remote resource")
                else:
                    require(re.fullmatch(r"[a-zA-Z0-9._/-]*(?:#[a-zA-Z0-9._-]+)?",value)
                            and not value.startswith("/"), "invalid relative path")
                    self.local.append(value)


def scan(site, history_file):
    root = Path(site).resolve()
    published = root/"data/history.json"
    require(published.read_bytes()==Path(history_file).read_bytes(), "history byte drift")
    history = json.loads(published.read_bytes(),object_pairs_hook=unique)
    model, raw = load(history)
    require((root/"data/axi24.json").read_bytes()==raw, "snapshot changed")
    files = {"index.html","tier2.html","candidate.html","coverage.html","sample-failures.html",
             "failures.html","data/axi24.json","data/thales.json","data/exclusions.json",
             "data/history.json","assets/openhw-landscape.svg"}
    for r in history["runs"]:
        for ext in (".html",".json"):
            files.add(permalink(r)+ext)
        require(json.loads((root/(permalink(r)+".json")).read_bytes())==r,"run content drift")
    for r in model["runs"]:
        files.add(r["meta"]["file"])
        if r is not model["runs"][-1]:
            files.add("failures-"+r["meta"]["key"]+".html")
    paths = list(root.rglob("*"))
    require(not any(p.is_symlink() for p in paths), "symlink")
    require({str(p.relative_to(root)) for p in paths if p.is_file()}==files, "artifact inventory")
    pages = {}
    for p in paths:
        if p.is_dir():
            require(str(p.relative_to(root)) in {"assets","data","runs"}, "unexpected directory")
            continue
        if p.suffix==".svg":
            require(digest(p.read_bytes())==LOGO, "unexpected logo")
            ET.fromstring(p.read_bytes())
            continue
        text = p.read_text(encoding="utf-8")
        safe(text)
        if p.suffix == ".json":
            safe(json.dumps(json.loads(text,object_pairs_hook=unique),ensure_ascii=False))
        else:
            require("reference and exclusions" not in text.lower(), "hidden section exposed")
            require("Offline preview" not in text and "Archived C3" not in text,"review artifact")
            page=Page()
            page.feed(text)
            page.close()
            pages[p]=page
    count=0
    for p,page in pages.items():
        for link in page.local:
            name, _, fragment=link.partition("#")
            target=(p.parent/name).resolve() if name else p
            require(target.is_relative_to(root) and target.is_file() and
                    (not fragment or (target in pages and fragment in pages[target].ids)), "broken link")
            count+=1
    print(f"Verified {len(files)} public files, {len(pages)} pages, {count} local references")


if __name__=="__main__":
    scan(*sys.argv[1:])

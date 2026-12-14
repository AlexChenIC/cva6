# SPDX-License-Identifier: Apache-2.0
"""Append an independently archived full dispatch to a new local manifest."""
import argparse
import json
from pathlib import Path
import re

from axi24_archive import (Archive, BRANCH, EVENT, FLOW, REPO, catalog, digest,
                           git, match, read, require)
from offline import selection


def append(manifest, directory, handoff=None):
    """Pin one full plan; do not copy any results or alter the historical sample."""
    base = Path(directory).resolve(strict=True)
    r = read(base / "run.json")
    match(r, path=FLOW, event=EVENT, head_branch=BRANCH, status="completed")
    match(r["repository"], full_name=REPO)
    title = re.fullmatch(r"Cook AXI24 native Hello ([\w, -]+) \+ Thales 66508", r["display_title"])
    require(title, "unsupported dispatch title")
    sha = r["head_sha"]
    repo = manifest["objects"]
    header = git(repo, sha).split(b"\n\n")[0].decode()
    parents = re.findall("^parent (.+)$", header, re.M)
    require(len(parents) == 1, "review merge input separately")
    entry = dict(id=r["id"], attempt=r["run_attempt"], sha=sha,
                 parent=parents[0], tree=header.splitlines()[0].split()[1],
                 directory=str(base), batch=title[1])
    if handoff:
        path = Path(handoff).resolve(strict=True)
        entry.update(handoff=str(path), handoff_digest=digest(path.read_bytes()))
    targets, _, _ = catalog(repo, entry, Path(manifest["reference"]).read_bytes())
    require(len(selection(targets, entry["batch"])) == len(targets), "partial selection")
    require(manifest.get("sample_keys"), "missing pinned historical keys")
    Archive(entry)
    for old in manifest["runs"]:
        if (old["id"], old["attempt"]) == (entry["id"], entry["attempt"]):
            require(old == entry, "conflicting run identity")
            return manifest
    return dict(manifest, runs=[*manifest["runs"], entry])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--handoff", type=Path)
    args = parser.parse_args()
    updated = append(read(args.manifest), args.directory, args.handoff)
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(updated, out, indent=2)
        out.write("\n")

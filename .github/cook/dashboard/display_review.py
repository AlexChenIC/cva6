# SPDX-License-Identifier: Apache-2.0
"""Local exercise only. No publication entry point, archive reader or workflow changes."""
import copy
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import collect
from axi24_archive import REPO, FLOW, EVENT, ROOT, require, match
from offline import rollup, failure_counts


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def history_guard(previous, current, expected_base, floor):
    """A minimum size alone does not establish that the approved history survived."""
    require(sha(previous) == expected_base, "base digest drift")
    old, new = json.loads(previous), json.loads(current)
    collect.check_history(old, new, REPO)
    require(len(old["runs"]) >= floor, "snapshot below approved history floor")
    require(previous == current, "display-only history change")


def pack(model, names):
    """Project a verified model to a portable read-only visual fixture."""
    out = copy.deepcopy({k: model[k] for k in ("runs", "inventory", "freeze", "size")})
    out["config"] = names
    out["samples"] = model["coverage"]["contributors"]
    for r in out["runs"]:
        require(not r["issues"], "unverified run")
        for k in ("verified", "setup", "ports", "hello", "failures"):
            r.pop(k)
        for row in r["rows"]:
            for k in ("meta", "stats", "failures"):
                row.pop(k)
            for c in row["ports"]:
                c.pop("evidence", None)
    return json.dumps(out, separators=(",", ":")).encode()


def inspect(value):
    if isinstance(value, dict):
        for k, v in value.items():
            inspect(k)
            inspect(v)
    elif isinstance(value, list):
        for v in value:
            inspect(v)
    elif isinstance(value, str):
        require(not re.search(r"(^/|\\|\.\./|@|file:|data:|javascript:|github_pat_|ghp_|[\x00-\x1f])",
                              value, re.I), "private or unsafe field")
        if "://" in value:
            url = urlsplit(value)
            require(value.startswith(ROOT + "/") and not url.query and not url.fragment,
                    "external URL")


def unpack(blob, approved):
    require(sha(blob) == approved, "display digest drift")
    m = json.loads(blob)
    inspect(m)
    m["repo"] = m.pop("config")
    keys = set()
    for r in m["runs"]:
        meta = r["meta"]
        key = meta["key"]
        require(re.fullmatch(r"[1-9]\d*\.[1-9]\d*", key) and key not in keys, "key")
        keys.add(key)
        match(meta, repo=REPO, workflow=FLOW, event=EVENT, file=f"candidate-{key}.html",
              url=ROOT + "/actions/runs/" + key.split(".")[0])
        require(re.fullmatch("[0-9a-f]{40}", meta["sha"]), "commit")
        r["setup"] = []
        for row in r["rows"]:
            row.update(meta=meta, stats=rollup([row])["ports"], failures=failure_counts([row]))
            if row["setup"]:
                r["setup"].append(row)
        r.update(rollup(r["rows"]), failures=failure_counts(r["rows"]))
        require(r["state"] != "pass" or
                (meta["conclusion"] == "success" and not r["setup"] and
                 all(r[k]["passed"] == r[k]["planned"] and r[k]["planned"]
                     for k in ("hello", "ports"))), "unsupported PASS")
    samples = m.pop("samples")
    rows = [t for r in m["runs"] if r["meta"]["key"] in samples for t in r["rows"]]
    require(set(samples) <= keys and len(rows) == len({t["target"] for t in rows})
            == len(m["inventory"]), "incomplete sample")
    by_sha = []
    for rev in dict.fromkeys(t["meta"]["sha"] for t in rows):
        group = [t for t in rows if t["meta"]["sha"] == rev]
        by_sha.append(dict(sha=rev, targets=len(group), **rollup(group),
                           batches=list(dict.fromkeys(t["meta"]["batch"] for t in group))))
    m["coverage"] = dict(rows=rows, by_sha=by_sha, contributors=samples,
                         failures=failure_counts(rows), **rollup(rows))
    return m


def rehearse(payload, pin, history, thales, out, *, pending=(), logo=None):
    """Render into a new isolated directory. The caller must exercise the live floor separately."""
    import render
    output = Path(out)
    require(not output.exists(), "fresh destination required")
    model = unpack(payload, pin)
    render.render(json.loads(history), thales, output, pending=pending, logo=logo,
                  review_model=model)
    require((output / "data/history.json").read_bytes() == history, "history changed")

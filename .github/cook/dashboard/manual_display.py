# SPDX-License-Identifier: Apache-2.0
"""Decode a release-pinned, manual-only projection. No archive or network access."""
from datetime import datetime
import json
import hashlib
from pathlib import Path
import re

import collect
import offline
from axi24_archive import REPO, FLOW, EVENT, ROOT, SHA, digest, require, match
from release_pins import HISTORY, SNAPSHOT, DISPATCHES, INVENTORY

FILE = Path(__file__).with_name("manual.json")
C3 = "ba37a75fe0d1b8eeea8af00d10c42f663fd4fd56"
KEY = re.compile(r"[1-9]\d{0,19}\.[1-9]\d{0,3}")
NOTE = re.compile(
    r"Decoded exit \d+ at cycle \d+ · AXI errors: \d+ B / \d+ R|"
    r"forward_one_request_assert · cva6_hpicache_if_adapter\.sv:\d+ at tick \d+ · \$stop, no tohost exit")


def fields(obj, names):
    require(type(obj) is dict and obj.keys() == set(names.split()), "unexpected schema fields")


def unique(pairs):
    require(len(pairs) == len(dict(pairs)), "duplicate JSON key")
    return dict(pairs)


def history_gate(history):
    collect.check_history(None, history, REPO)
    require(history["schema"] == "cva6-cook-ci-history" and history["schema_version"] == 1,
            "history format")
    pins = {r["key"]: digest(json.dumps(r, sort_keys=True, separators=(",", ":")).encode())
            for r in history["runs"]}
    require(len(pins) == len(history["runs"]) and len(HISTORY) >= 30 and
            all(pins.get(k) == v for k, v in HISTORY.items()), "lost or changed official record")
    workflows = {
        ".github/workflows/cook-tier-ci-regression.yml": "tier1",
        ".github/workflows/cook-tier2-regression.yml": "tier2",
        ".github/workflows/fork-only-cook-stage2-nightly.yml": "tier2",
    }
    for r in history["runs"]:
        run = identifier(r["run_id"])
        attempt = identifier(r["attempt"])
        require(r["repository"] == REPO and r["key"] == f"{REPO}#{run}.{attempt}"
                and r["url"] == f"{ROOT}/actions/runs/{run}"
                and r["workflow"] in workflows and r["tier"] == workflows[r["workflow"]],
                "invalid official identity or workflow")
    return pins


def identifier(value):
    require(type(value) is int and 0 < value < 10**20, "bad identifier")
    return value


def config_map(configs, targets, revisions):
    require(configs.keys() == revisions | {C3}, "unexpected revision")
    out = {}
    for sha, entries in configs.items():
        expected = {t for t, spec in targets.items() if sha != C3 or spec["batch"] == "A0"}
        require(entries.keys() == expected, "config selection")
        out[sha] = {}
        for target, (name, generated, source) in entries.items():
            require(re.fullmatch(r"[a-zA-Z0-9_]{1,160}( · [a-z0-9_]{1,16})?", name)
                    and type(generated) is bool and source in ("doc.yml", "isa.yml")
                    and (source == "doc.yml" or generated), "unsafe config")
            out[sha][target] = dict(name=name, generated=generated,
                url=f"{ROOT}/blob/{sha}/config/target/{target}/{source}")
    return out


def target_row(t, spec, cfg, meta, item, used):
    fields(item, "hello ports setup results hello_result failures same")
    for field in ("hello", "ports"):
        aid = identifier(item[field])
        require(aid not in used, "duplicate artifact")
        used.add(aid)
    def artifact(field):
        return f"{meta['url']}/artifacts/{item[field]}"
    setup = None
    status = item["hello_result"]
    codes, failures, same = item["results"], item["failures"], item["same"]
    require(len(codes) == len(spec["plan"]) and re.fullmatch("[PFN]+", codes), "plan length")
    if item["setup"] is not None:
        jid, cause = item["setup"]
        identifier(jid)
        require(cause in ("prepare-tools", "apt-403-100"), "setup category")
        require(status == "not-run" and set(codes) == {"N"}, "invalid setup evidence")
        setup = dict(job=jid, url=f"{meta['url']}/job/{jid}",
                     reason="Prepare tools failed" + (" · APT index HTTP 403 · exit 100" if cause == "apt-403-100" else ""))
    else:
        require(status == "pass" and "N" not in codes, "unverified execution")
    require(failures.keys() == {str(i) for i, v in enumerate(codes) if v == "F"},
            "failure detail mismatch")
    require(isinstance(same, list) and len(same) == len(set(same)) and
            all(type(i) is int and 0 <= i < len(codes) and codes[i] == "P" for i in same),
            "invalid comparison")
    note = "Skipped after setup failure" if setup else ""
    hello = dict(id=t + "/hello-world", state=status, ran=not setup, url=artifact("hello"),
                 path="", mode="Native · no tandem", note=note)
    ports = []
    for i, (code, (key, mode, pilot)) in enumerate(zip(codes, spec["plan"], strict=True)):
        cid = t + "/" + key
        suite, test, iteration = key.split("/")
        case = dict(id=cid, mode=mode, pilot=pilot, ran=not setup, path="", note=note,
                    state={"P":"pass", "F":"fail", "N":"not-run"}[code], url=artifact("ports"))
        if code != "N":
            case["comparison"] = "same native recipe" if i in same else "approximate port"
        if code == "F":
            classification, reason = failures[str(i)]
            require(classification in ("known", "new", "changed") and NOTE.fullmatch(reason)
                    and ((classification == "new") == (pilot == "accepted")), "invalid diagnostic")
            case.update(classification=classification, category=pilot, suite=suite, test=test,
                        iteration=iteration, note=reason, anchor="case-" + digest(cid.encode())[:16])
        ports.append(case)
    return dict(target=t, meta=meta, config=cfg, setup=setup, base=[], hello=[hello],
                ports=ports, stats=offline.totals(ports), batch=spec["batch"],
                mode="Native Hello · " + " / ".join(sorted({p[1] for p in spec["plan"]})))


def fingerprint(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def decode(raw, official):
    require(len(raw) < 200000, "projection too large")
    d = json.loads(raw, object_pairs_hook=unique)
    fields(d,"schema kind repository event workflow reference targets configurations runs")
    match(d, schema=1, kind="manual-candidate", repository=REPO, event=EVENT,
          workflow=FLOW, reference=66508)
    require(type(d["schema"]) is int and type(d["reference"]) is int, "invalid version")
    targets = d["targets"]
    require(len(targets) == 24, "target count")
    for t, spec in targets.items():
        fields(spec, "batch plan")
        require(re.fullmatch("[a-z0-9_]{1,60}", t) and re.fullmatch("A[0-4]", spec["batch"]),
                "target identity")
        plan = spec["plan"]
        require(plan and len(plan) == len({p[0] for p in plan}), "duplicate test")
        for key, mode, group in plan:
            require(re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/\d+", key)
                    and mode in ("native", "live Spike", "self-check")
                    and group in ("accepted", "memory-map", "thales-config"), "invalid test")
    require(sum(len(x["plan"]) for x in targets.values()) == 1081, "inventory size")
    require(fingerprint(targets) == INVENTORY, "reviewed test ID inventory changed")
    revisions = {x["sha"] for x in d["runs"]}
    require(all(SHA.fullmatch(s) for s in revisions), "DUT")
    configs = config_map(d["configurations"], targets, revisions)
    used, keys, runs = set(), set(), []
    for source in d["runs"]:
        fields(source, "key sha created batch conclusion summary_dut rows references")
        key, sha, batch = source["key"], source["sha"], source["batch"]
        require(KEY.fullmatch(key) and key not in keys and REPO + "#" + key not in official,
                "dispatch identity")
        keys.add(key)
        created = source["created"]
        require(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", created), "time")
        datetime.fromisoformat(created)
        require(batch in ("All targets","A0","A1","A2","A3","A4"), "batch")
        full = batch == "All targets"
        selected = {t for t, v in targets.items() if full or v["batch"] == batch}
        require(selected and source["rows"].keys() == selected, "selection")
        meta = dict(key=key, sha=sha, full=full, batch=batch, created=created, repo=REPO,
                    workflow=FLOW, event=EVENT, url=ROOT + "/actions/runs/" + key.split(".")[0],
                    file="candidate-" + key + ".html", hello_summary_dut=source["summary_dut"],
                    conclusion=source["conclusion"], proven=True)
        rows = [target_row(t, targets[t], configs[sha][t], meta, x, used)
                for t, x in source["rows"].items()]
        for row in rows:
            row["failures"] = offline.failure_counts([row])
        setup = [row for row in rows if row["setup"]]
        stats = offline.rollup(rows)
        require(source["summary_dut"] == (None if setup else sha), "Hello identity")
        require(source["conclusion"] in ("success", "failure")
                and (source["conclusion"] == "failure" or
                     not setup and not stats["ports"]["failed"]), "unsupported PASS")
        refs = []
        for layer, rid, passed, total in source["references"]:
            require(layer in ("tier1","tier2") and KEY.fullmatch(rid)
                    and type(total) is int and total == (18 if layer == "tier1" else 34) and type(passed) is int
                    and 0 <= passed <= total, "invalid reference")
            refs.append(dict(layer=layer,key=rid,total=total,passed=passed,
                       url=ROOT+"/actions/runs/"+rid.replace(".", "/attempts/")))
        runs.append(dict(meta=meta, rows=rows, issues=[], unselected=configs[sha],
                         failures=offline.failure_counts(rows), setup=setup, references=refs,
                         started=len(rows)-len(setup),
                         state="fail" if source["conclusion"]=="failure" else "pass", **stats))
    require([r["meta"]["batch"] for r in runs[:5]] == ["A0","A1","A2","A3","A4"]
            and len(runs)>5 and all(r["meta"]["full"] for r in runs[5:])
            and runs == sorted(runs, key=offline.chronological), "sample isolation")
    require([(r["key"], r["sha"], fingerprint(r)) for r in d["runs"]] == DISPATCHES,
            "lost, changed or unexpected dispatch")
    rows = [t for r in runs[:5] for t in r["rows"]]
    groups = []
    for sha in dict.fromkeys(r["meta"]["sha"] for r in runs[:5]):
        subset = [row for row in rows if row["meta"]["sha"] == sha]
        groups.append(dict(sha=sha,targets=len(subset),**offline.rollup(subset),
            batches=list(dict.fromkeys(row["meta"]["batch"] for row in subset))))
    coverage = dict(rows=rows,by_sha=groups,contributors=[r["meta"]["key"] for r in runs[:5]],
                    failures=offline.failure_counts(rows),**offline.rollup(rows))
    inventory = {t:dict(target=t, batch=v["batch"],size=len(v["plan"]),
                         modes=sorted({p[1] for p in v["plan"]})) for t,v in targets.items()}
    return dict(repo=configs,runs=runs,coverage=coverage,inventory=inventory,size=1081,
                freeze=dict(anchor=dict(pipeline=d["reference"])))


def load(history):
    raw = FILE.read_bytes()
    require(digest(raw) == SNAPSHOT, "unreviewed candidate snapshot")
    return decode(raw, history_gate(history)), raw

# SPDX-License-Identifier: Apache-2.0
"""Optional independent reconciliation. The original packets supply the verdicts."""
import csv
import io
import json
from pathlib import Path

from axi24_archive import BRANCH, EVENT, FLOW, REPO, ROOT, digest, match, require, unique


def reconcile(spec, run, freeze):
    path = Path(spec["handoff"])
    raw = path.read_bytes()
    require(digest(raw) == spec["handoff_digest"], "handoff digest")
    info = json.loads(raw)
    match(info, repo=REPO, branch=BRANCH, sha=spec["sha"], tree=spec["tree"],
          parent=spec["parent"], event=EVENT, case_sha256=freeze["case_list_sha256"],
          published=False, eligible_for_production=False, eligible_for_nightly_history=False)
    m = info["runs"]["matrix"]
    match(m, run_id=spec["id"], attempt=spec["attempt"], workflow=FLOW, event=EVENT,
          sha=spec["sha"], github_conclusion=run["meta"]["conclusion"])
    root = path.parent.resolve()

    def checked(entry):
        p = (root / entry["path"]).resolve()
        require(p.is_relative_to(root), "non-local evidence")
        data = p.read_bytes()
        require(len(data) == int(entry["bytes"]) and digest(data) == entry["sha256"],
                "inconsistent handoff evidence")
        return data

    base = Path(spec["directory"]).resolve()
    for entry in (m["metadata"], m["archives"]):
        require((root / entry["path"]).resolve().parent == base, "archive binding")
        checked(entry)
    tables = {}
    for entry in info["inputs"]:
        name = Path(entry["path"]).name
        tables[name] = list(csv.DictReader(io.StringIO(checked(entry).decode()), delimiter="\t"))
    targets = unique(tables["targets-24.tsv"], "target")
    cases = unique(tables["thales-1081.tsv"], "id")
    require(targets.keys() == {r["target"] for r in run["rows"]}, "target coverage")
    require(cases.keys() == {c["id"] for r in run["rows"] for c in r["ports"]}, "case coverage")
    match(m["hello"], aggregate_dut_sha=run["meta"]["hello_summary_dut"])
    sha = spec["sha"]
    for row in run["rows"]:
        hello = row["hello"][0]
        s = row["stats"]
        target = targets[row["target"]]
        match(target, run_id=str(spec["id"]), attempt=str(spec["attempt"]),
              batch=row["batch"], checkout=sha, launcher_sha=sha,
              hello=hello["state"].upper().replace("-", "_"),
              hello_artifact=hello["url"].split("/")[-1],
              planned=str(s["planned"]), executed=str(s["ran"]),
              passed=str(s["passed"]), failed=str(s["failed"]))
        for case in row["ports"]:
            match(cases[case["id"]], run_id=str(spec["id"]), attempt=str(spec["attempt"]),
                  target=row["target"], batch=row["batch"], checkout_sha=sha, launcher_sha=sha,
                  historical_group=case["pilot"], executed=str(case["ran"]),
                  result=case["state"].upper().replace("-", "_"),
                  artifact_id=case["url"].split("/")[-1], mode=case["mode"],
                  evidence_type="execution" if case["ran"] else "setup_only",
                  log=case["path"] if case["ran"] else "")
    links = []
    for layer in ("tier1", "tier2"):
        ref = info["runs"][layer]
        match(ref, sha=sha, event=EVENT)
        meta = json.loads(checked(ref["metadata"]))
        match(meta, id=ref["run_id"], run_attempt=ref["attempt"], event=EVENT,
              path=ref["workflow"], head_sha=sha, conclusion=ref["github_conclusion"])
        match(meta["repository"], full_name=REPO)
        rows = [r for r in tables["base-tiers-52.tsv"] if r["layer"] == layer]
        require(len(rows) == ref["verified"] == len({(r["profile"], r["suite"], r["test_id"])
                                                    for r in rows}), "base tier plan")
        for r in rows:
            match(r, dut_sha=sha, launcher_sha=sha, run=str(ref["run_id"]),
                  run_attempt=str(ref["attempt"]))
        rid, attempt = int(ref["run_id"]), int(ref["attempt"])
        links.append(dict(layer=layer, key=f"{rid}.{attempt}", total=len(rows),
                          passed=sum(r["result"] == "pass" for r in rows),
                          url=f"{ROOT}/actions/runs/{rid}/attempts/{attempt}"))
    return links

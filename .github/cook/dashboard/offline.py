# SPDX-License-Identifier: Apache-2.0
"""Optional presentation layer. Never insert dispatches into the C3 history."""
from collections import Counter
from datetime import datetime
import csv
import io
from pathlib import Path

from axi24_archive import (Archive, BAD, REPO, FLOW, EVENT, ROOT, catalog, config,
                           read, require, digest, unique, match)
import render


def totals(cases):
    counts = Counter(c["state"] for c in cases)
    if counts["unknown"]:
        return dict(planned=None, passed=None, failed=None, ran=None,
                    missing=None, pending=None, not_run=None, counts=dict(counts))
    return dict(planned=len(cases), passed=counts["pass"], failed=counts["fail"],
                ran=sum(c["ran"] is True for c in cases),
                not_run=counts["not-run"], missing=counts["no-evidence"], pending=counts["unproven"],
                counts=dict(counts))


def rollup(rows):
    return {k: totals([c for row in rows for c in row[k]]) for k in ("hello", "ports")}


def missing(ids, state):
    return [dict(id=key, state=state, ran=None, mode="", url="", path="", note="")
            for key in ids]


def selection(targets, expression):
    """Mirror the pinned dispatch grammar. Target evidence keeps its registry batch."""
    batches = {item["batch"] for item in targets.values()}
    requested = {name.strip() for name in expression.split(",") if name.strip()}
    require(requested and requested <= batches | targets.keys(), "unknown selection")
    selected = [name for name, cfg in targets.items()
                if name in requested or cfg["batch"] in requested]
    require(selected and all(targets[t]["hello"] == "enabled" for t in selected), "selection")
    return selected


def candidate(spec, targets, cases, freeze):
    expression = spec["batch"]
    selected = selection(targets, expression)
    full = len(selected) == len(targets)
    batch = "All targets" if full else expression
    arc = Archive(spec)
    r = arc.run
    key = f"{r['id']}.{r['run_attempt']}"
    meta = dict(key=key, batch=batch, sha=spec["sha"], parent=spec["parent"],
                selection=expression, full=full, created=r["created_at"], url=r["html_url"], conclusion=r["conclusion"],
                file="candidate-" + key + ".html", repo=REPO, workflow=FLOW, event=EVENT)
    rows = {t: dict(target=t, meta=meta, config=targets[t]["config"], base=[]) for t in selected}
    issues = []
    for kind, field in (("hello", "hello"), ("thales", "ports")):
        try:
            summary = arc.summary(kind, selected, freeze)
        except BAD:
            issues.append(kind + " summary unavailable or inconsistent · denominator unknown")
            for row in rows.values():
                row[field] = missing([row["target"] + "/" + field], "unknown")
            continue
        for t, row in rows.items():
            try:
                row[field] = (arc.hello(t, targets[t]["batch"], summary[t]) if kind == "hello" else
                              arc.ports(t, cases[t], summary[t], freeze))
            except BAD as exc:
                job = arc.jobs.get(t + " / native Hello", {})
                state = ("cancelled" if job.get("conclusion") == "cancelled" else
                         "no-evidence" if isinstance(exc, FileNotFoundError) else "unproven")
                issues.append(f"{t} · {kind} · {state}")
                ids = [t + "/hello-world"] if kind == "hello" else cases[t]
                row[field] = missing(ids, state)
    for t, row in rows.items():
        modes = sorted({v["mode"] for v in cases[t].values()})
        row["mode"] = "Native Hello · " + " / ".join(modes)
        row["batch"] = targets[t]["batch"]
        row["setup"] = arc.setup.get(t)
        row["stats"] = totals(row["ports"])
    stats = rollup(rows.values())
    if r["conclusion"] == "failure" or any(s["failed"] for s in stats.values()):
        state = "fail"
    elif r["conclusion"] == "cancelled":
        state = "cancelled"
    elif issues or r["conclusion"] != "success" or any(
            s["passed"] != s["planned"] for s in stats.values()):
        state = "incomplete"
    else:
        state = "pass"
    meta["hello_summary_dut"] = arc.aggregate_dut
    meta["proven"] = any(c.get("url") and c.get("ran") is True for row in rows.values()
                         for c in row["ports"] + row["hello"])
    return dict(meta=meta, state=state, rows=list(rows.values()), issues=issues,
                started=sum(any(c["ran"] is True for c in row["hello"] + row["ports"])
                            for row in rows.values()),
                setup=[row for row in rows.values() if row["setup"]],
                verified=arc.verified, **stats)


def chronological(run):
    meta = run["meta"]
    created = datetime.fromisoformat(meta["created"].replace("Z", "+00:00"))
    return created, *map(int, meta["key"].split("."))


def latest_rows(runs):
    # Each selected target has an identical, complete list of IDs across the freeze.
    # A missing package also occupies its IDs. Never fall back to an older pass.
    by_target = {}
    for run in sorted(runs, key=chronological):
        for row in run["rows"]:
            t = row["target"]
            if t in by_target:
                for k in ("ports", "hello"):
                    if any(c["state"] == "unknown" for c in row[k] + by_target[t][k]):
                        continue
                    require({c["id"] for c in row[k]} == {c["id"] for c in by_target[t][k]},
                            "incompatible plans")
            by_target[t] = row
    return list(by_target.values())


def diagnostics(manifest, cases):
    # The frozen inventory defines known IDs. The handoff supplies their observed
    # diagnostic families, independently of the verdict on a subsequent dispatch.
    groups = {key: ref["pilot_group"] for entries in cases.values()
              for key, ref in entries.items() if ref["pilot_group"] != "accepted"}
    require("diagnostics" in manifest or not groups, "missing diagnostic baseline")
    if not groups:
        return {}
    raw = Path(manifest["diagnostics"]).read_bytes()
    require(digest(raw) == manifest["diagnostics_sha256"], "diagnostic digest")
    rows = unique(list(csv.DictReader(io.StringIO(raw.decode()), delimiter="\t")), "id")
    require(rows.keys() == groups.keys(), "diagnostic inventory differs from freeze")
    for key, record in rows.items():
        match(record, rev2_category=groups[key])
        require(key == "/".join(record[k] for k in ("target", "suite", "test", "iteration")),
                "diagnostic identity")
    return {key: dict(category=groups[key], mechanism=row["mechanism"])
            for key, row in rows.items()}


def failure_class(case, baseline):
    if case["id"] not in baseline:
        return "new"
    mechanism = baseline[case["id"]].get("mechanism")
    require(mechanism, "missing diagnostic mechanism")
    obs = case["evidence"]
    if mechanism == "assertion":
        same = obs["kind"] == "assertion" and obs["name"] == "forward_one_request_assert"
    elif mechanism in ("s0", "s0-h (same source, -DRVH)", "gpio"):
        signature = (1, 0, 1) if mechanism == "gpio" else (1337, 3, 1)
        same = (obs.get("code"), obs.get("writes"), obs.get("reads")) == signature
    else:
        same = False
    return "known" if same else "changed"


def annotate(rows, baseline):
    for row in rows:
        for case in row["ports"]:
            if case["state"] == "fail":
                case["classification"] = failure_class(case, baseline)
                case["category"] = baseline.get(case["id"], {}).get("category", case["suite"])
                case["anchor"] = "case-" + digest(case["id"].encode())[:16]
        row["failures"] = failure_counts([row])


def failure_counts(rows):
    counts = Counter(c["classification"] for row in rows for c in row["ports"]
                     if c["state"] == "fail")
    return {key: counts[key] for key in ("known", "new", "changed")}


def sample_runs(runs, keys):
    if keys is None:
        require(not any(r["meta"]["full"] for r in runs) or len(runs) == 1,
                "pin the historical sample before importing a full run")
        return runs
    chosen = [r for r in runs if r["meta"]["key"] in keys]
    require(keys and len(chosen) == len(keys) == len(set(keys)), "invalid sample keys")
    require(not any(r["meta"]["full"] for r in chosen), "full run in batch sample")
    return chosen


def build(path):
    manifest = read(path)
    repo = manifest["objects"]
    raw = Path(manifest["reference"]).read_bytes()
    pipeline = Path(manifest["pipeline"]).read_bytes() if "pipeline" in manifest else None
    revisions, indexed = {}, {}
    for spec in manifest["runs"]:
        identity = tuple(spec[k] for k in ("sha", "parent", "tree"))
        if identity not in revisions:
            revisions[identity] = catalog(repo, spec, raw, pipeline)
        key = (spec["id"], spec["attempt"])
        if key in indexed:
            require(indexed[key][0] == spec, "conflicting run identity")
            continue
        run = candidate(spec, *revisions[identity])
        run["unselected"] = {name: item["config"] for name, item in revisions[identity][0].items()
                             if name not in {row["target"] for row in run["rows"]}}
        run["references"] = []
        if spec.get("handoff") and not run["issues"]:
            from handoff import reconcile
            run["references"] = reconcile(spec, run, revisions[identity][2])
        indexed[key] = (spec, run)
    require(indexed, "empty archive list")
    runs = sorted((value[1] for value in indexed.values()), key=chronological)
    targets, cases, freeze = next(x for k, x in revisions.items() if k[0] == runs[-1]["meta"]["sha"])
    for ts, _, f in revisions.values():
        require({t: v["batch"] for t, v in ts.items()} ==
                {t: v["batch"] for t, v in targets.items()} and f == freeze, "freeze changed")
    baseline = diagnostics(manifest, cases)
    for run in runs:
        annotate(run["rows"], baseline)
        run["failures"] = failure_counts(run["rows"])
    # The cumulative archive and the latest single run are independent views.
    # A full dispatch replaces all target rows, including unproven evidence.
    samples = sample_runs(runs, manifest.get("sample_keys"))
    rows = latest_rows(samples)
    active = {row["meta"]["key"] for row in rows}
    contributors = [run for run in runs if run["meta"]["key"] in active]
    by_sha = []
    for sha in dict.fromkeys(r["meta"]["sha"] for r in contributors):
        subset = [row for row in rows if row["meta"]["sha"] == sha]
        group = [r for r in contributors if r["meta"]["sha"] == sha]
        by_sha.append(dict(sha=sha, batches=[r["meta"]["batch"] for r in group],
                           targets=len(subset), **rollup(subset)))
    coverage = dict(rows=rows, by_sha=by_sha, contributors=[r["meta"]["key"] for r in contributors],
                    failures=failure_counts(rows), **rollup(rows))
    return dict(repo=repo, runs=runs, coverage=coverage, freeze=freeze,
                inventory={k: dict(target=k, config=v["config"], batch=v["batch"],
                                   modes=sorted({x["mode"] for x in cases[k].values()}),
                                   size=len(cases[k])) for k, v in targets.items()},
                size=sum(map(len, cases.values())))


def official(repo, m):
    r = m["run"]
    rows = {}
    if not r or render.no_plan(r):
        return []
    for field, results in (("base", r["results"]), ("hello", r["hello_results"]),
                           ("ports", r["port_results"])):
        for result in results:
            if result["mode"] == render.DIAG_MODE:
                continue
            t = result["target"]
            if t not in rows:
                cfg = (config(repo, r["dut_sha"], t) if r.get("dut_sha")
                       else dict(name="Configuration unavailable", generated=False, url=""))
                rows[t] = dict(target=t, mode=[], config=cfg, base=[], hello=[], ports=[])
            row = rows[t]
            row["mode"].append(result["mode"])
            url = (result.get("artifact") or {}).get("url") or result.get("job_url")
            state = render.outcome(result)
            for c in result.get("cases") or []:
                row[field].append(dict(id="/".join([t, c.get("suite", field), c["test"]]),
                               state=c["verdict"] if state in ("pass", "fail") else state,
                               ran=state in ("pass", "fail"), mode=result["mode"],
                               note=" · ".join(c.get("reasons", [])), url=url, path=""))
            if not row[field]:
                row[field].append(dict(id=t + "/" + field, state=state, ran=None,
                                  mode=result["mode"], note=" · ".join(result.get("reasons", [])),
                                  url=url, path="", denominator=result.get("planned")))
    for row in rows.values():
        row["mode"] = " · ".join(row["mode"])
    return list(rows.values())


def cell(cases):
    if not cases:
        return ("absent", "Not in this run")
    counts = totals(cases)
    if counts["planned"] is None:
        return ("missing", "Plan unknown")
    if "denominator" in cases[0]:
        return ("missing", render.OUTCOMES.get(cases[0]["state"], cases[0]["state"])
                + " · plan " + str(cases[0]["denominator"] or "unknown"))
    text = f"{counts['passed']}/{counts['planned']}"
    if counts["failed"]:
        unresolved = counts["missing"] + counts["pending"]
        extra = f" · {unresolved} unresolved" if unresolved else ""
        return ("fail", f"{text} · {counts['failed']} fail" + extra)
    if len(cases) == counts["passed"]:
        return ("pass", text + " pass")
    labels = {"not-run": "not executed", "no-evidence": "missing evidence",
              "unproven": "unproven", "cancelled": "cancelled"}
    return ("missing", " · ".join(f"{n} {labels.get(k, k)}" for k, n in counts["counts"].items()))


def pages(data, model):
    tier1, tier2 = data["matrices"]
    sha = (tier1["run"] or {}).get("dut_sha")
    names = {r["target"]: config(model["repo"], sha, r["target"])
             for r in tier1["overview"]["rows"] if sha}
    standard = official(model["repo"], tier2)
    singles = [r for r in model["runs"] if r["meta"]["full"]]
    latest = (singles or model["runs"])[-1]
    views = [("index.html", "home", None), ("tier2.html", "official", None),
             ("candidate.html", "single", latest), ("coverage.html", "coverage", None),
             ("failures.html", "failures", latest),
             ("sample-failures.html", "sample-failures", None)]
    views.extend((r["meta"]["file"], "single", r) for r in model["runs"])
    views.extend((f'failures-{r["meta"]["key"]}.html', "failures", r)
                 for r in model["runs"] if r is not latest)
    for filename, tab, single in views:
        active = single or (model["coverage"] if tab in ("coverage", "sample-failures") else None)
        rows = active["rows"] if active else standard
        present = {r["target"] for r in rows}
        rest = [dict(v, config=single["unselected"][k] if single else v["config"])
                for k, v in model["inventory"].items() if k not in present] if active else []
        failures = [(row, case) for row in rows for case in row["ports"] if case.get("classification")]
        failures.sort(key=lambda pair: (pair[1]["classification"] == "known",
                                        pair[0]["target"], pair[1]["id"]))
        yield filename, dict(tab=tab, latest=latest, failure_list=failures, names=names, rows=rows, rest=rest, single=single,
                             cell=cell, commit=ROOT + "/commit/", **model)

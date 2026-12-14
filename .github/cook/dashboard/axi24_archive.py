# SPDX-License-Identifier: Apache-2.0
"""Read local AXI24 dispatch evidence. No extraction, commands from inputs or HTTP."""
import csv
import hashlib
import gzip
import io
import json
import os
from datetime import datetime
from pathlib import Path
import re
import subprocess
import zipfile
from collections import Counter, defaultdict

import yaml

REPO = "AlexChenIC/cva6"
ROOT = "https://github.com/" + REPO
FLOW = ".github/workflows/cook-axi24-hello.yml"
EVENT = "workflow_dispatch"
BRANCH = "jchen/ci/stage3-p01-axi24-regression"
SHA = re.compile("[0-9a-f]{40}")
NAME = re.compile("[A-Za-z0-9_.-]+")
BAD = (OSError, KeyError, ValueError, TypeError, zipfile.BadZipFile, EOFError)


def require(ok, label):
    if not ok:
        raise ValueError(label)


def match(data, **expected):
    for k, v in expected.items():
        require(data.get(k) == v, "unexpected " + k)


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def unique(rows, field):
    index = {x[field]: x for x in rows}
    require(len(index) == len(rows), "duplicate " + field)
    return index


def git(repo, sha, filename=""):
    require(SHA.fullmatch(sha), "invalid commit")
    ref = sha + (":" + filename if filename else "")
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-c", "protocol.allow=never", "-C", repo,
         "cat-file", "blob" if filename else "commit", ref],
        env=dict(PATH=os.environ["PATH"], GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
                 GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                 GIT_ALLOW_PROTOCOL="file"), stderr=subprocess.DEVNULL)


def config(repo, sha, target):
    if isinstance(repo, dict):
        return repo.get(sha, {}).get(target, dict(name="Configuration unavailable",
                                                   generated=False, url=""))
    require(NAME.fullmatch(target) and target not in (".", ".."), "invalid target")
    base = f"config/target/{target}/"
    try:
        doc = yaml.safe_load(git(repo, sha, base + "doc.yml")) or {}
    except subprocess.CalledProcessError:
        doc = {}
    name = (doc.get("matrix") or {}).get("description")
    generated = doc.get("category") == "cross" or not name
    filename = "doc.yml" if name else "isa.yml"
    if not name:
        try:
            isa = yaml.safe_load(git(repo, sha, base + filename))
            name = isa["march"] + " · " + isa["mabi"]
        except (subprocess.CalledProcessError, KeyError, TypeError):
            return dict(name="Configuration unavailable", generated=False, url="")
    require(re.fullmatch(r"[a-zA-Z0-9_.+ /·()\-]+", name), "unsafe config")
    return dict(name=name, generated=generated, url=f"{ROOT}/blob/{sha}/{base}{filename}")


def catalog(repo, spec, raw, pipeline=None):
    sha = spec["sha"]
    header = git(repo, sha).split(b"\n\n")[0].decode()
    require(re.findall(r"^parent (.+)$", header, re.M) == [spec["parent"]], "parent")
    require(header.startswith("tree " + spec["tree"] + "\n"), "tree")
    reg = json.loads(git(repo, sha, ".github/cook/axi24_targets.json"))
    require(raw == git(repo, sha, ".github/cook/axi24_thales_cases.tsv"), "case freeze")
    targets = reg["targets"]
    ref = next(x for x in reg["hello"]["evidence"] if x["pipeline"] == 66508)
    anchor = dict(pipeline=ref["pipeline"], commit=ref["cva6"], data_sha256=ref["data_sha256"])
    if pipeline is not None:
        require(digest(pipeline) == anchor["data_sha256"], "reference digest")
        match(json.loads(gzip.decompress(pipeline)), sha=anchor["commit"])
    cases = defaultdict(dict)
    for row in csv.DictReader(io.StringIO(raw.decode()), delimiter="\t"):
        cid = "/".join(row[k] for k in ("target", "suite", "test", "iteration"))
        require(all(NAME.fullmatch(k) for k in cid.split("/")), "unsafe case")
        group = cases[row["target"]]
        require(cid not in group, "duplicate case")
        group[cid] = dict(row, id=cid)
    require(cases.keys() == targets.keys(), "target freeze")
    for t, item in targets.items():
        item["config"] = config(repo, sha, t)
        isa = yaml.safe_load(git(repo, sha, f"config/target/{t}/isa.yml"))
        match(isa, march=item["march"], mabi=item["mabi"])
    return targets, cases, dict(anchor=anchor, case_list_sha256=digest(raw))


class Archive:
    """Bind all packages to the same run, launcher, attempt and actual revision."""

    def __init__(self, spec):
        self.base = Path(spec["directory"])
        rid, attempt, sha = spec["id"], spec["attempt"], spec["sha"]
        require(type(rid) is int and rid > 0 and type(attempt) is int and attempt > 0, "key")
        url = f"{ROOT}/actions/runs/{rid}"
        self.identity = dict(run_id=rid, run_attempt=attempt, event=EVENT)
        ref = "refs/heads/" + BRANCH
        self.launcher = dict(sha=sha, workflow_sha=sha, ref=ref, workflow_ref=f"{REPO}/{FLOW}@{ref}")
        self.source = dict(repository=REPO, launcher=self.launcher, dut_sha=sha,
                           expected_sha=sha, **self.identity)
        self.run = r = read(self.base / "run.json")
        match(r, id=rid, run_attempt=attempt, path=FLOW, event=EVENT, html_url=url,
              head_branch=BRANCH, head_sha=sha, status="completed",
              display_title=f"Cook AXI24 native Hello {spec['batch']} + Thales 66508")
        require(datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")).utcoffset() is not None,
                "time")
        match(r["repository"], full_name=REPO)
        match(r["head_commit"], id=sha)
        if spec.get("returned"):
            rec = read(spec["returned"])
            match(rec, state="RETURNED", repo=REPO, branch=BRANCH, workflow_path=FLOW,
                  sha=sha, parent=spec["parent"], tree=spec["tree"])
            row = unique(rec["runs"], "run_id")[rid]
            match(row, url=url, attempt=attempt, batch=spec["batch"],
                  inputs=dict(hello=spec["batch"], thales=True),
                  github_conclusion=r["conclusion"])
            if "archive" in row:
                match(row, archive=str(self.base))
            else:
                handoff = read(spec["input_index"])
                match(handoff, repo=REPO, workflow_path=FLOW, workflow_id=r["workflow_id"])
                entry = unique(handoff["runs"], "run_id")[rid]
                match(entry, sha=sha, attempt=attempt, batch=spec["batch"],
                      local_dir=str(self.base), event=EVENT, conclusion=r["conclusion"],
                      title=r["display_title"])
        idx = read(self.base / "archive-index.json")
        match(idx, run=rid, attempt=attempt, sha=sha, conclusion=r["conclusion"])
        self.index = unique(idx.get("entries", idx.get("artifacts")), "file")
        self.artifacts = unique(read(self.base / "artifacts.json")["artifacts"], "name")
        self.jobs = unique(read(self.base / "jobs.json")["jobs"], "name")
        for job in self.jobs.values():
            match(job, run_id=rid, run_attempt=attempt, head_sha=sha, head_branch=BRANCH)
        self.verified = {}
        require(len(self.artifacts) == len({a["id"] for a in self.artifacts.values()}),
                "duplicate artifact id")
        self.aggregate_dut = None
        self.setup = {}
        self.hellos = {}

    def preparation(self, target):
        """A missing file alone never proves that the simulation was skipped."""
        job = self.jobs[target + " / native Hello"]
        return preparation(job, self.run["html_url"], self.base)

    def package(self, name):
        filename = name + ".zip"
        blob = (self.base / filename).read_bytes()
        meta = self.index[filename]
        art = self.artifacts[name]
        h = digest(blob)
        match(meta, sha256=h, bytes=len(blob), id=art["id"])
        require(meta.get("expected", meta.get("github_digest")) == "sha256:" + h, "digest")
        match(art, size_in_bytes=len(blob), digest="sha256:" + h)
        match(art["workflow_run"], id=self.run["id"], head_sha=self.run["head_sha"],
              head_branch=BRANCH, repository_id=self.run["repository"]["id"])
        z = zipfile.ZipFile(io.BytesIO(blob))
        names = z.namelist()
        require(len(set(names)) == len(names) and
                sum(x.file_size for x in z.infolist()) < 1024**3 and
                z.testzip() is None, "invalid ZIP")
        if not name.endswith("-run-summary"):
            require(z.read("ci-results/source-revision.txt").decode().strip() ==
                    self.source["dut_sha"], "source revision")
        self.verified[filename] = h
        return z, self.run["html_url"] + "/artifacts/" + str(int(art["id"]))

    def summary(self, kind, selected, freeze):
        z, _ = self.package("axi24-" + kind + "-run-summary")
        hello = kind == "hello"
        d = json.loads(z.read("axi24-hello-run-summary.json" if hello else "result.json"))
        match(d, planned_sha=self.source["dut_sha"], launcher=self.launcher)
        match(d["run"], **self.identity)
        if hello:
            self.aggregate_dut = d["dut_sha"]
            require(self.aggregate_dut == self.source["dut_sha"] or
                    (self.aggregate_dut is None and d["verdict"] != "pass"
                     and d["counts"]["pass"] < len(selected)), "aggregate DUT")
            rows = unique(d["targets"], "target")
            counts = Counter(x["status"] for x in rows.values())
            match(d["counts"], planned=len(selected), **{s: counts[s] for s in
                  ("pass", "fail", "incomplete", "missing")})
            ok = counts["pass"] == len(selected)
        else:
            match(d, **freeze)
            match(d["run"], repository=REPO, ref=BRANCH)
            require(sorted(d["planned"]) == sorted(selected), "port plan")
            rows = d["targets"]
            require(set(rows) <= set(selected), "foreign port target")
            absent = set(selected) - rows.keys()
            require(all(any(e.startswith(t + ":") and "/result.json" in e
                            for e in d["errors"]) for t in absent), "unexplained omission")
            rows = dict(rows, **{t: None for t in absent})
            ok = not d["errors"] and all(x["counts"].get("pass") == x["planned"]
                                         for x in rows.values())
        require(set(rows) == set(selected), "summary selection")
        require((d["verdict"] == "pass") == ok, "summary verdict")
        job = self.jobs["AXI24 " + ("native Hello" if hello else "Thales 66508") + " evidence"]
        require((job["conclusion"] == "success") == ok, "job verdict")
        return rows

    def hello(self, target, batch, summary):
        z, url = self.package("axi24-hello-" + target)
        d = json.loads(z.read("ci-results/hello-summary.json"))
        match(d, target=target, test="hello-world", batch=batch)
        match(d["source"], **self.source)
        match(summary, summary=d, status=d["verdict"], artifact="axi24-hello-" + target)
        state = d["verdict"]
        if state == "missing" and "native Hello step skipped" in d["reasons"]:
            setup = self.preparation(target)
            require(not any(k.endswith("testharness.log") for k in z.namelist()),
                    "setup package contains execution")
            self.hellos[target] = d
            self.setup[target] = setup
            return [dict(id=target + "/hello-world", state="not-run", ran=False,
                         mode="Native · no tandem", url=url, path="ci-results/hello-summary.json",
                         note="Skipped after setup failure")]
        require(state in ("pass", "fail", "incomplete", "cancelled"), "hello state")
        path = f"build/{target}/simulation/sim_rtl_verilator_testharness/hello-world/testharness.log"
        if state == "pass":
            match(d["hello"]["identity"], target=target)
            match(d["hello"]["run"], status="pass")
            log = z.read(path)
            require(not d["reasons"] and log.count(b"*** SUCCESS *** (tohost = 0)") == 1
                    and log.count(b"*** SUCCESS ***") == 1 and b"*** FAILED ***" not in log
                    and b"Assertion failed" not in log and self.jobs[target + " / native Hello"]["conclusion"] == "success", "hello")
        self.hellos[target] = d
        return [dict(id=target + "/hello-world", state=state, ran=state in ("pass", "fail"),
                     mode="Native · no tandem", url=url, path=path,
                     note="" if state == "pass" else "See Hello evidence")]

    def ports(self, target, refs, summary, freeze):
        z, url = self.package("axi24-thales-" + target)
        result = f"ci-results/thales-{target}/result.json"
        embedded = json.loads(z.read("ci-results/hello-summary.json"))
        match(embedded, target=target)
        match(embedded["source"], **self.source)
        if target in self.hellos:
            require(self.hellos[target] == embedded, "different Hello evidence")
        if summary is None:
            require(target in self.setup and result not in z.namelist()
                    and not any(k.endswith("testharness.log") for k in z.namelist()),
                    "missing result without proven skip")
            return [dict(id=cid, state="not-run", ran=False, mode=ref["mode"],
                         pilot=ref["pilot_group"], note="Skipped after setup failure",
                         path="ci-results/hello-summary.json", url=url)
                    for cid, ref in refs.items()]
        require(target not in self.setup, "contradictory execution")
        d = json.loads(z.read(result))
        match(d, target=target, **freeze)
        match(d["source"], **self.source)
        require(not d["errors"] and sorted(d["plan"]) == sorted(refs), "port plan")
        cases = unique(d["cases"], "id")
        require(cases.keys() == refs.keys(), "case set")
        counts = Counter(c["status"] for c in cases.values())
        counts["executed"] = sum(c["executed"] for c in cases.values())
        match(summary, planned=len(refs), counts=dict(counts),
              cases=[{k: c[k] for k in ("id", "status", "executed")} for c in d["cases"]])
        return [port(z, url, cases[key], ref) for key, ref in refs.items()]


def failure_evidence(log):
    """Describe only observable log fields. The displayed exit code is decoded."""
    terminal = re.findall(r"\*\*\* FAILED \*\*\* \(tohost = (\d+)\) after (\d+) cycles", log)
    assertions = re.findall(r"\[(\d+)\] %Error: (\w+\.sv:\d+): Assertion failed.*?\.(\w+):", log)
    reads = log.count("R Response Errored")
    writes = log.count("B Response Errored")
    if len(terminal) == 1 and not assertions and "*** SUCCESS ***" not in log:
        code, cycle = terminal[0]
        return dict(kind="exit", code=int(code), reads=reads, writes=writes,
                    text=f"Decoded exit {code} at cycle {cycle} · AXI errors: {writes} B / {reads} R")
    if len(assertions) == 1 and "$stop" in log and "tohost =" not in log:
        tick, file, name = assertions[0]
        return dict(kind="assertion", name=name, file=file, reads=reads, writes=writes,
                    text=f"{name} · {file} at tick {tick} · $stop, no tohost exit")
    return dict(kind="other", text="Failure reported. Inspect the original harness log.")


def port(z, url, case, ref):
    require({k: str(v) for k, v in case["reference"].items()} == ref, "reference")
    state = {"failed": "fail", "pass": "pass", "not_run": "not-run",
             "unproven": "unproven", "cancelled": "cancelled"}[case["status"]]
    require(type(case["executed"]) is bool, "execution flag")
    require(state != "not-run" or not case["executed"], "unexecuted flag")
    note = ""
    evidence = None
    path = case.get("files", {}).get("log", "")
    require(re.fullmatch(r"[a-zA-Z0-9_.\-/]*", path) and not path.startswith("/")
            and ".." not in path, "log path")
    if state in ("pass", "fail"):
        require(case["executed"] is True, "execution")
        log = z.read(path).decode(errors="replace")
        require(case["terminal_lines"] and
                all(line in log for line in case["terminal_lines"]), "terminal")
        if state == "pass":
            require(case["raw_cook_status"] == "pass" and not case["errors"]
                    and log.count("*** SUCCESS *** (tohost = 0)") == 1
                    and log.count("*** SUCCESS ***") == 1 and "*** FAILED ***" not in log
                    and "Assertion failed" not in log, "port verdict")
        else:
            evidence = failure_evidence(log)
            note = evidence["text"]
    require(case.get("comparison") in (None, "approximate port", "same native recipe"),
            "comparison")
    return dict(id=case["id"], state=state, ran=case["executed"], url=url, path=path,
                mode=ref["mode"], note=note, pilot=ref["pilot_group"], evidence=evidence,
                suite=ref["suite"], test=ref["test"], iteration=ref["iteration"],
                comparison=case.get("comparison", "approximate port"))

def preparation(job, url, base):
    require(job["conclusion"] == "failure", "setup job")
    steps = unique(job["steps"], "name")
    for step, expected in (("Record source", "success"), ("Prepare tools", "failure"),
                           ("Run the native Hello", "skipped"),
                           ("Run the selected Thales cases on this model", "skipped")):
        match(steps[step], conclusion=expected)
    jid = int(job["id"])
    link = f"{url}/job/{jid}"
    match(job, html_url=link)
    reason = "Prepare tools failed"
    path = base.parent / f"job-{jid}.log"
    if path.is_file():
        log = path.read_text(errors="replace")
        if ("packages.microsoft.com/ubuntu/" in log and "403  Forbidden" in log
                and "exit code 100" in log):
            reason += " · APT index HTTP 403 · exit 100"
    return dict(job=jid, url=link, reason=reason)

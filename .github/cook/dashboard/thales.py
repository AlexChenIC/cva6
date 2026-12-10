# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Reference results of the Thales GitLab CI, from its public dashboard data.

Only the latest pipeline of the reference branch is read: its UVM testlist
jobs on the targets the tiers run, and the state of each test the tiers run.
No log is mirrored and no author or commit title is kept. The pipeline is
linked to its public report, never to the GitLab pages, which need a sign-in. Every failure to
read the data becomes an "unavailable" reference, never a failure of the
dashboard: the tiers do not depend on it.
"""

from datetime import datetime, timezone
import gzip
import io
import json
import re
import urllib.request
import zlib

DEFAULT_BASE = "https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/data"
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_PIPELINE_BYTES = 16 * 1024 * 1024
MAX_PIPELINE_JSON_BYTES = 128 * 1024 * 1024
STALE_AFTER_HOURS = 72
SHA = re.compile(r"[0-9a-f]{40}")
REF = re.compile(r"[\w./-]{1,100}")
PIPELINE_ID = re.compile(r"\d{1,12}")
TEST = re.compile(r"[A-Za-z0-9_.+-]{1,128}")
TESTLIST = re.compile(r"verif/tests/[\w.+-]{1,100}\.ya?ml")
URL = re.compile(r"https://[A-Za-z0-9.-]+(/[\w./%~+-]*)?")
STATUSES = ("pass", "fail", "skip", "warn", "cancel", "error")
NOTE = (
    "Thales runs these testlists with VCS on the UVM testbench; the programs"
    " check their own results there, without a live Spike comparison."
)


def fetch(url, limit, timeout=60):
    "Bytes of `url`, at most `limit`."
    request = urllib.request.Request(url, headers={"User-Agent": "cva6-cook-dashboard"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{url} is larger than {limit} bytes")
    return data


def gunzip(data, limit):
    "Decompressed `data`, at most `limit` bytes."
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        out = stream.read(limit + 1)
    if len(out) > limit:
        raise ValueError("pipeline data decompresses beyond the limit")
    return out


def text(value, pattern, field):
    "`value` if it is a string matching `pattern`, else ValueError."
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"unexpected {field} in the reference data")
    return value


def status(value):
    return value if value in STATUSES else "unknown"


def iso(timestamp):
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def latest_pipeline(index, branch):
    "Latest pipeline of `branch` in the dashboard index."
    pipelines = index.get("pipelines") if isinstance(index, dict) else None
    if not isinstance(pipelines, list):
        raise ValueError("no pipeline list in the reference index")
    ours = [
        p
        for p in pipelines
        if isinstance(p, dict)
        and p.get("ref") == branch
        and isinstance(p.get("timestamp"), int)
        and not isinstance(p.get("timestamp"), bool)
    ]
    if not ours:
        raise ValueError(f"no {branch} pipeline in the reference index")
    return max(ours, key=lambda p: p["timestamp"])


def test_name(row):
    "Test name of a Test results row, without its iteration suffix."
    return text(row.get("test"), TEST, "test name")


def reduce(pipeline, entry, targets, selected):
    "Per-target UVM testlist results, and the state of the selected tests."
    jobs = pipeline.get("jobs") if isinstance(pipeline, dict) else None
    if not isinstance(jobs, list):
        raise ValueError("no job list in the reference pipeline")
    out = {}
    for target in targets:
        testlists, tests = [], {}
        for job in jobs:
            context = job.get("context") if isinstance(job, dict) else None
            if not isinstance(context, dict) or context.get("target") != target:
                continue
            if job.get("recipe") != "uvm-run-testlist":
                continue
            rows = next(
                (
                    m.get("data")
                    for m in job.get("metrics") or []
                    if isinstance(m, dict) and m.get("name") == "Test results"
                ),
                None,
            )
            rows = [r for r in rows or [] if isinstance(r, dict)]
            for row in rows:
                tests[test_name(row)] = status(row.get("status"))
            testlists.append(
                {
                    "testlist": text(context.get("testlist"), TESTLIST, "testlist"),
                    "simulator": (
                        context.get("simulator")
                        if context.get("simulator") in ("vcs", "verilator", "questa")
                        else "unknown"
                    ),
                    "status": status(job.get("status")),
                    "passed": sum(r.get("status") == "pass" for r in rows),
                    "total": len(rows),
                }
            )
        testlists.sort(key=lambda t: t["testlist"])
        out[target] = {
            "testlists": testlists,
            "passed": sum(t["passed"] for t in testlists),
            "total": sum(t["total"] for t in testlists),
            "selected": [
                {"test": test, "status": tests.get(test, "absent")}
                for test in selected.get(target, [])
            ],
        }
    return {
        "pipeline": {
            "id": text(str(entry.get("id")), PIPELINE_ID, "pipeline id"),
            "ref": text(entry.get("ref"), REF, "ref"),
            "sha": text(entry.get("sha"), SHA, "SHA"),
            "started_at": iso(entry.get("timestamp")),
            "status": status(entry.get("status")),
            "jobs_passed": (
                pipeline.get("jobs_pass")
                if isinstance(pipeline.get("jobs_pass"), int)
                else None
            ),
            "jobs_total": (
                pipeline.get("jobs_total")
                if isinstance(pipeline.get("jobs_total"), int)
                else None
            ),
        },
        "targets": out,
    }


def report_url(base, pid):
    """The public report of pipeline `pid`, next to the data at `base`, or
    None when `base` is not the data folder of a public dashboard."""
    if not base.endswith("/data") or not URL.fullmatch(base):
        return None
    return f"{base[: -len('/data')]}/#r={pid}"


def unavailable(reason, base=DEFAULT_BASE, branch="main", now=None):
    "A reference that could not be read, with why."
    now = now or datetime.now(timezone.utc)
    return {
        "status": "unavailable",
        "reasons": [reason] if reason else [],
        "source": f"{base}/index.json",
        "branch": branch,
        "collected_at": now.isoformat(timespec="seconds"),
        "flow": "uvm-run-testlist",
        "note": NOTE,
        "pipeline": None,
        "targets": {},
    }


def reference(
    targets, selected, *, base=DEFAULT_BASE, branch="main", now=None, read=fetch
):
    "Thales reference for `targets`; status available, stale or unavailable."
    now = now or datetime.now(timezone.utc)
    result = unavailable(None, base, branch, now)
    try:
        index = json.loads(read(f"{base}/index.json", MAX_INDEX_BYTES))
        entry = latest_pipeline(index, branch)
        pid = text(str(entry.get("id")), PIPELINE_ID, "pipeline id")
        raw = read(f"{base}/p/{pid}.json.gz", MAX_PIPELINE_BYTES)
        pipeline = json.loads(gunzip(raw, MAX_PIPELINE_JSON_BYTES))
        if pipeline.get("sha") != entry.get("sha"):
            raise ValueError("pipeline data and index disagree on the SHA")
        reduced = reduce(pipeline, entry, targets, selected)
        reduced["pipeline"]["url"] = report_url(base, pid)
        result.update(reduced)
    except (
        OSError,
        ValueError,
        EOFError,
        KeyError,
        TypeError,
        AttributeError,
        zlib.error,
    ) as error:
        result["reasons"].append(f"reference data unavailable: {error}")
        return result
    started = datetime.fromisoformat(reduced["pipeline"]["started_at"])
    age = (now - started).total_seconds() / 3600
    result["age_hours"] = round(age, 1)
    if age > STALE_AFTER_HOURS:
        result["status"] = "stale"
        result["reasons"].append(
            f"latest {branch} pipeline is {age:.0f} h old (> {STALE_AFTER_HOURS} h)"
        )
    else:
        result["status"] = "available"
    return result

# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Collect the tier regressions of GitHub Actions runs into a small history.

A run is read from its workflow path, never its name: other workflows share
names. Only completed runs are read, and only the regression-summary.json of
their artifacts, from memory, validated before use. Each record is keyed by
repository, run and attempt: collecting again never duplicates one.

A result is PASS only when its matrix job succeeded and its evidence summary
passed. Cancelled, skipped, failed, expired or unreadable evidence is kept as
such, never shown as passing. The statuses come from regression_summary.py,
the module that judges the evidence in CI: the dashboard has no judge of its
own. A Tier 2 run also needs its tier2-run-summary, the run-level verdict of
its aggregate job, and the commit that verdict names.

Network failures that may pass (timeouts, resets, 429 and 5xx answers) are
retried; a run that still cannot be read is left out of the history, not
recorded as invalid, so that the next collection reads it. A workflow path
that does not exist yet has no runs.
"""

from datetime import datetime, timezone
import http.client
import io
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# pylint: disable=wrong-import-position
from prepare_testlists import REGRESSION_CONFIG
import regression_summary as rs
from regression_summary import SUMMARY_PATH, validate

HISTORY_SCHEMA = "cva6-cook-ci-history"
API = "https://api.github.com"
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_SUMMARY_BYTES = 2 * 1024 * 1024
JOB_NAME = re.compile(
    r"(?:^|/ )(?P<core>[a-z0-9_]+) / (?P<mode>live Spike|self-check)$"
)
TIERS = ("tier1", "tier2")
TRIGGERS = {"schedule": "nightly", "workflow_dispatch": "manual"}
TRANSIENT_HTTP = (408, 429, 500, 502, 503, 504)
RUN_SUMMARY = {"tier2": ("tier2-run-summary", "tier2-run-summary.json")}


class TransientError(Exception):
    "A read that may succeed later: its run is left for the next collection."


def transient(error):
    "Whether `error` may pass on a later attempt."
    if isinstance(error, urllib.error.HTTPError):
        return error.code in TRANSIENT_HTTP
    return isinstance(error, (OSError, http.client.HTTPException))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    "Follow artifact redirects by hand, without the token."

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    "Minimal read-only client of the GitHub REST API."

    def __init__(self, token, api=API, timeout=60, attempts=3, backoff=5):
        self.token, self.api, self.timeout = token, api.rstrip("/"), timeout
        self.attempts, self.backoff = attempts, backoff
        self.opener = urllib.request.build_opener(NoRedirect)

    def retry(self, action):
        "`action()`, tried again on transient failures, else TransientError."
        for attempt in range(self.attempts):
            try:
                return action()
            except (OSError, http.client.HTTPException) as error:
                if not transient(error):
                    raise
                if attempt + 1 == self.attempts:
                    raise TransientError(f"{type(error).__name__}: {error}") from error
                time.sleep(self.backoff * 2**attempt)
        raise AssertionError("unreachable")

    def _request(self, url, auth=True):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "cva6-cook-dashboard",
        }
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return urllib.request.Request(url, headers=headers)

    def get(self, path, **params):
        query = f"?{urllib.parse.urlencode(params)}" if params else ""

        def read():
            with self.opener.open(
                self._request(f"{self.api}{path}{query}"), timeout=self.timeout
            ) as response:
                return json.load(response)

        return self.retry(read)

    def download(self, path, limit):
        "Bytes of an API download that redirects to storage, at most `limit`."
        return self.retry(lambda: self._download(path, limit))

    def _download(self, path, limit):
        try:
            response = self.opener.open(
                self._request(f"{self.api}{path}"), timeout=self.timeout
            )
        except urllib.error.HTTPError as redirect:
            if redirect.code not in (301, 302, 303, 307, 308):
                raise
            location = redirect.headers.get("Location")
            if not location or not location.startswith("https://"):
                raise ValueError(
                    "artifact download without an https redirect"
                ) from redirect
            response = urllib.request.urlopen(  # nosec B310: https only
                self._request(location, auth=False), timeout=self.timeout
            )
        with response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("artifact larger than the collection limit")
        return data


def json_from_zip(data, name):
    "File `name` of an artifact archive, parsed, without extracting it."
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        try:
            info = archive.getinfo(name)
        except KeyError as error:
            raise ValueError(f"no {name} in the artifact") from error
        if info.file_size > MAX_SUMMARY_BYTES:
            raise ValueError(f"{name} too large")
        return json.loads(archive.read(info))


def summary_from_zip(data):
    "regression-summary.json of an artifact archive, validated."
    return validate(json_from_zip(data, SUMMARY_PATH.as_posix()))


def trigger(event):
    "How a run was started, as the dashboard names it."
    return TRIGGERS.get(event, event or "unknown")


def seconds_between(start, end):
    try:
        begin = datetime.fromisoformat(start.replace("Z", "+00:00"))
        finish = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return max(0, int((finish - begin).total_seconds()))


def light_case(case, basis):
    "The fields of a test the dashboard shows."
    keys = ("suite", "test", "verdict", "compared", "mismatches", "reasons")
    light = {key: case.get(key) for key in keys}
    light["basis"] = basis.get(case.get("suite"))
    light["end"] = case.get("end") or ("tohost" if case.get("tohost") else None)
    light["seconds"] = case.get("seconds")
    light["march"] = case.get("march")
    return light


def profile_result(gh, repo, run, attempt, tier, job, artifact):
    "One matrix job of a run, with the evidence its artifact holds."
    core = JOB_NAME.search(job["name"]).group("core")
    result = {
        "target": core,
        "mode": JOB_NAME.search(job["name"]).group("mode"),
        "job": job["name"],
        "job_conclusion": job.get("conclusion"),
        "job_url": job.get("html_url"),
        "seconds": seconds_between(job.get("started_at"), job.get("completed_at")),
        "artifact": None,
        "status": None,
        "reasons": [],
        # From the evidence summary, when it is readable.
        **dict.fromkeys(
            ("profile", "planned", "executed", "passed", "failed", "missing")
            + ("unproven", "tandem", "compared", "mismatches", "cook_jobs")
            + ("dut_sha", "tools", "suites", "cases", "evidence_version")
        ),
    }
    summary, problem = None, None
    if artifact is None:
        problem = "missing"
        result["reasons"].append("no artifact")
    elif artifact.get("expired"):
        problem = "expired"
        result["reasons"].append("artifact expired before collection")
    else:
        result["artifact"] = {
            "name": artifact["name"],
            "id": artifact["id"],
            "digest": artifact.get("digest"),
            "size": artifact.get("size_in_bytes"),
            "url": f"{run['html_url']}/artifacts/{artifact['id']}",
        }
        try:
            data = gh.download(
                f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip",
                MAX_ARTIFACT_BYTES,
            )
            summary = summary_from_zip(data)
            source = summary.get("source") or {}
            if summary["target"] != core or summary["tier"] != tier:
                raise ValueError("summary of another target or tier")
            if source.get("run_id") not in (None, run["id"]):
                raise ValueError("summary of another run")
            if source.get("run_attempt") not in (None, attempt):
                raise ValueError("summary of another attempt")
        except (OSError, ValueError, zipfile.BadZipFile) as err:
            problem = "invalid"
            summary = None
            result["reasons"].append(f"unreadable evidence: {err}")
    if summary:
        counts, totals = summary["counts"], summary.get("totals") or {}
        result.update(
            profile=summary["profile"],
            planned=counts["planned"],
            executed=counts["executed"],
            passed=counts["passed"],
            failed=counts["failed"],
            unproven=counts.get("unproven", 0),
            missing=counts["missing"],
            evidence_version=summary["schema_version"],
            tandem=summary["tandem"],
            compared=totals.get("compared"),
            mismatches=totals.get("mismatches"),
            cook_jobs=summary.get("cook_jobs"),
            dut_sha=(summary.get("source") or {}).get("dut_sha"),
            tools=summary.get("tools") or {},
            suites=summary.get("suites") or [],
            cases=[
                light_case(
                    case,
                    {
                        suite.get("name"): suite.get("basis")
                        for suite in summary.get("suites") or []
                        if isinstance(suite, dict)
                    },
                )
                for case in summary["cases"]
            ],
        )
        result["reasons"] += summary.get("reasons") or []
    result["status"] = rs.profile_status(
        result["job_conclusion"], (summary or {}).get("verdict"), problem
    )
    return result


def run_summary(gh, repo, run, tier, artifacts):
    "The run-level verdict a tier's aggregate job left, or the reason it is unusable."
    if tier not in RUN_SUMMARY:
        return None, None
    name, path = RUN_SUMMARY[tier]
    artifact = artifacts.get(name)
    if artifact is None or artifact.get("expired"):
        return None, f"no {name} artifact"
    try:
        data = gh.download(
            f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip", MAX_ARTIFACT_BYTES
        )
        result = rs.validate_run(json_from_zip(data, path))
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        return None, f"unreadable {name}: {error}"
    return {
        "verdict": result["verdict"],
        "dut_sha": result.get("dut_sha"),
        "planned_sha": result.get("planned_sha"),
        "reasons": [str(reason) for reason in result.get("reasons", [])][:20],
        "url": f"{run['html_url']}/artifacts/{artifact['id']}",
    }, None


def collect_run(gh, repo, run, tier, workflow):
    "History record of the latest attempt of a completed run."
    attempt = run.get("run_attempt") or 1
    jobs = gh.get(
        f"/repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs",
        per_page=100,
    ).get("jobs", [])
    artifacts = {
        artifact["name"]: artifact
        for artifact in gh.get(
            f"/repos/{repo}/actions/runs/{run['id']}/artifacts", per_page=100
        ).get("artifacts", [])
    }
    results = []
    for job in jobs:
        match = JOB_NAME.search(job.get("name", ""))
        if not match:
            continue
        artifact = artifacts.get(f"{tier}-regression-{match.group('core')}")
        results.append(profile_result(gh, repo, run, attempt, tier, job, artifact))
    shas = {r.get("dut_sha") for r in results if r.get("dut_sha")}
    targets = {r["target"] for r in results}
    planned = [
        REGRESSION_CONFIG["profiles"][p]["target"]
        for p in REGRESSION_CONFIG["tiers"][tier]
    ]
    problems = []
    if len(shas) > 1:
        problems.append("targets tested different commits")
    aggregate, problem = run_summary(gh, repo, run, tier, artifacts)
    if problem:
        problems.append(problem)
    elif aggregate:
        if aggregate["verdict"] != "pass":
            problems.append(f"run summary {aggregate['verdict']}")
        elif shas != {aggregate["dut_sha"]}:
            problems.append("run summary names another commit than the targets")
    dut_sha = next(iter(shas)) if len(shas) == 1 else None
    if aggregate and aggregate["dut_sha"] and aggregate["dut_sha"] != dut_sha:
        dut_sha = None
    status = rs.run_status(
        run.get("conclusion"), [r["status"] for r in results], problems
    )
    return {
        "status": status,
        "problems": problems,
        "aggregate": aggregate,
        "matrix": "full" if targets >= set(planned) else "subset",
        "key": f"{repo}#{run['id']}.{attempt}",
        "repository": repo,
        "workflow": workflow,
        "workflow_name": run.get("name"),
        "run_id": run["id"],
        "attempt": attempt,
        "url": run.get("html_url"),
        "event": run.get("event"),
        "trigger": trigger(run.get("event")),
        "tier": tier,
        "branch": run.get("head_branch"),
        "head_sha": run.get("head_sha"),
        "dut_sha": dut_sha,
        "created_at": run.get("created_at"),
        "updated_at": run.get("updated_at"),
        "conclusion": run.get("conclusion"),
        "runner_seconds": sum(r["seconds"] or 0 for r in results) or None,
        "results": sorted(
            results,
            key=lambda r: (
                planned.index(r["target"]) if r["target"] in planned else len(planned),
                r["target"],
            ),
        ),
    }


def parse_source(spec):
    "TIER:WORKFLOW_PATH[@BRANCH] -> (tier, path, branch or None)."
    tier, _, rest = spec.partition(":")
    path, _, branch = rest.partition("@")
    if tier not in TIERS or not re.fullmatch(
        r"\.github/workflows/[\w.-]+\.ya?ml", path
    ):
        raise ValueError(
            f"bad source {spec!r}, expected tier1|tier2:.github/workflows/x.yml[@branch]"
        )
    return tier, path, branch or None


def collect(gh, repo, sources, history, since=None, max_runs=30):
    "Add the completed runs of `sources` missing from `history`."
    known = {record["key"] for record in history["runs"]}
    added = 0
    for spec in sources:
        tier, path, branch = parse_source(spec)
        params = {"status": "completed", "per_page": max_runs}
        if branch:
            params["branch"] = branch
        if since:
            params["created"] = f">={since}"
        workflow = urllib.parse.quote(Path(path).name)
        try:
            runs = gh.get(f"/repos/{repo}/actions/workflows/{workflow}/runs", **params)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            print(f"warning: no workflow {path} in {repo} yet", file=sys.stderr)
            continue
        except TransientError as error:
            print(f"warning: runs of {path} not listed: {error}", file=sys.stderr)
            continue
        for run in runs.get("workflow_runs", []):
            if run.get("path", path).split("@")[0] != path:
                continue  # same file name in another directory: not ours
            if run.get("repository", {}).get("full_name", repo) != repo:
                continue
            key = f"{repo}#{run['id']}.{run.get('run_attempt') or 1}"
            if key in known:
                continue
            try:
                record = collect_run(gh, repo, run, tier, path)
            except TransientError as error:
                print(f"warning: run {key} left for later: {error}", file=sys.stderr)
                continue
            history["runs"].append(record)
            known.add(key)
            added += 1
    history["runs"].sort(
        key=lambda r: (r.get("created_at") or "", r["key"]), reverse=True
    )
    history["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return added


def empty_history(repo, sources):
    return {
        "schema": HISTORY_SCHEMA,
        "schema_version": 1,
        "source": {
            "repository": repo,
            "collector": ".github/cook/dashboard/collect.py",
            "sources": list(sources),
            "note": "Completed GitHub Actions runs of these workflow paths;"
            " one record per run attempt, from its regression-summary.json.",
        },
        "updated_at": None,
        "runs": [],
    }


def load_history(path, repo, sources):
    "History from `path`, checked; a new one when there is none."
    history = empty_history(repo, sources)
    if path is None or not Path(path).is_file():
        return history
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != HISTORY_SCHEMA or data.get("schema_version") != 1:
        raise ValueError("unknown history schema")
    if (data.get("source") or {}).get("repository") != repo:
        raise ValueError("history of another repository")
    keys = set()
    for record in data.get("runs", []):
        if not isinstance(record, dict) or record.get("key") in keys:
            raise ValueError("duplicate or malformed history record")
        if not str(record.get("key", "")).startswith(f"{repo}#"):
            raise ValueError("history record of another repository")
        keys.add(record["key"])
    history["runs"] = data.get("runs", [])
    history["updated_at"] = data.get("updated_at")
    history["source"]["sources"] = sorted(
        set(history["source"]["sources"]) | set(data["source"].get("sources", []))
    )
    return history

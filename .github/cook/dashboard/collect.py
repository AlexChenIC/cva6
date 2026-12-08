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
recorded as invalid, so that the next collection reads it. So is a run whose
evidence GitHub does not serve yet: an artifact its job uploaded (the upload
step succeeded, and it fails when there is nothing to upload) but that is not
listed or not downloadable, while its retention has not passed. Records are
never rewritten, so recording such a run as missing would be final. After
the retention, the artifact is recorded as expired. An artifact whose upload
step failed or never ran is missing, and a refused read (401, 403) stops the
collection. A workflow path that does not exist yet has no runs; a source
whose runs cannot be listed stops the collection.

A run is checked against its plan: the fixed matrix of Tier 1, or the
profiles the aggregate job of a Tier 2 run planned (a manual run may choose
some of them). While some planned matrix jobs of a run are listed and others
are not yet, the run is left for later, as above, so that it is never kept
as a partial matrix; after the retention, the jobs never listed are missing.

A Tier 2 run may also run native Hello smokes (job `TARGET / native Hello`,
artifact tier2-hello-TARGET): the original hello-world on a target's
TestHarness, RTL only. They are kept apart from the regressions, by target
and mode, so that the native Hello of a target never stands for its
regression; `matrix` (full or subset) is about the regressions only, and the
record's `hello` names the native Hello targets the run planned.

A Tier 2 run may also run Thales ports (artifact tier2-port-TARGET, or
tier2-diag-TARGET for diagnostic items), in a job `TARGET / Thales port` or,
with the target's native Hello, in the job `TARGET / native Hello + Thales
port`. Such a job gives two results, each judged from its own artifact,
summary and check step, never from the job's conclusion, which either can
fail; its runner time is split between them by their steps. The record's
`ports` names the port targets the run planned; diagnostic items are never
counted in it.

A publisher that keeps the history on a branch reads it with seed(): only a
branch that does not exist, in a repository that can be read, starts a new
history; any other failure to read it stops the publication. check_history()
then proves that the new history keeps every earlier record unchanged and,
for a publication triggered by a run, that it holds that run.
"""

# pylint: disable=too-many-lines
from datetime import datetime, timedelta, timezone
import http.client
import io
import ipaddress
import json
import os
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
from prepare_testlists import (
    DIAG_KIND,
    DIAG_MODE,
    NATIVE_HELLO,
    NATIVE_HELLO_KIND,
    NATIVE_HELLO_MODE,
    PORT_KIND,
    PORT_KINDS,
    PORT_MODE,
    REGRESSION_CONFIG,
    THALES_PORT,
)
import regression_summary as rs
from regression_summary import SUMMARY_PATH, validate

HISTORY_SCHEMA = "cva6-cook-ci-history"
API = "https://api.github.com"
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_SUMMARY_BYTES = 2 * 1024 * 1024
JOB_NAME = re.compile(
    r"(?:^|/ )(?P<core>[a-z0-9_]+)"
    r" / (?P<mode>live Spike|self-check|native Hello|Thales port|Thales diagnostic)"
    r"(?: \+ (?P<port>Thales port|Thales diagnostic))?$"
)
# Kind of the evidence of a mode, and the prefix of its artifact.
MODE_KIND = {
    NATIVE_HELLO_MODE: NATIVE_HELLO_KIND,
    PORT_MODE: PORT_KIND,
    DIAG_MODE: DIAG_KIND,
}
ARTIFACT_PREFIX = {
    NATIVE_HELLO_KIND: "hello",
    PORT_KIND: "port",
    DIAG_KIND: "diag",
    "regression": "regression",
}
# The steps of a job of a native Hello and a Thales port: the port's start
# with setting the Hello's evidence aside; each part has its own check.
PORT_STEPS_FROM = "Set the native Hello evidence aside"
CHECK_STEPS = {"hello": "Check evidence", "port": "Check the port evidence"}
TIERS = ("tier1", "tier2")
TRIGGERS = {"schedule": "nightly", "workflow_dispatch": "manual"}
TRANSIENT_HTTP = (408, 429, 500, 502, 503, 504)
RUN_SUMMARY = {"tier2": ("tier2-run-summary", "tier2-run-summary.json")}
MAX_HISTORY_BYTES = 64 * 1024 * 1024
HISTORY_PATH = "data/history.json"
CONCLUSIONS = ("success", "failure", "cancelled", "skipped", "timed_out")
CONCLUSIONS += ("action_required", "neutral", "stale", "startup_failure")
# The steps that upload the evidence, as the tier workflows name them, and how
# long their artifacts are kept (retention-days).
UPLOAD_STEPS = {
    "bundle": "Upload available evidence, including failures",
    "port-bundle": "Upload the port evidence, including failures",
    "run-summary": "Upload the run summary",
}
RETENTION_DAYS = {"bundle": 14, "port-bundle": 14, "run-summary": 90}
EVIDENCE_JOB = re.compile(r"(?:^|/ )Tier 2 evidence$")


class TransientError(Exception):
    "A read that may succeed later: its run is left for the next collection."


class AccessError(Exception):
    "The token may not read what it must: nothing may be published."


class HistoryError(Exception):
    "The history cannot be trusted: nothing may be published from it."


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

    def __init__(self, token, api=None, timeout=60, attempts=3, backoff=5):
        # GITHUB_API_URL names the API of the server a workflow runs on.
        api = (api or os.environ.get("GITHUB_API_URL") or API).rstrip("/")
        url = urllib.parse.urlsplit(api)
        if url.scheme != "https" and not loopback(url.hostname):
            raise ValueError(f"API URL {api!r} is not https")
        self.token, self.api, self.timeout = token, api, timeout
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

    def _request(self, url, auth=True, accept="application/vnd.github+json"):
        headers = {
            "Accept": accept,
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

    def raw(self, path, limit, **params):
        "Raw content of a repository file, at most `limit` bytes."
        query = f"?{urllib.parse.urlencode(params)}" if params else ""

        def read():
            request = self._request(
                f"{self.api}{path}{query}", accept="application/vnd.github.raw+json"
            )
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError(f"{path} is larger than {limit} bytes")
            return data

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


def loopback(host):
    "Whether `host` is this machine, where plain http is acceptable."
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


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


def moment(value):
    "A GitHub time stamp as an aware datetime, or None."
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def upload_step(job, kind):
    "Conclusion of the step of `job` that uploads `kind` evidence, or None."
    for step in (job or {}).get("steps") or []:
        if isinstance(step, dict) and step.get("name") == UPLOAD_STEPS[kind]:
            return step.get("conclusion") or step.get("status")
    return None


def retained(run, kind, now):
    "Whether an artifact of `run` may still be served."
    ended = moment(run.get("updated_at") or run.get("created_at"))
    return ended is not None and now - ended < timedelta(days=RETENTION_DAYS[kind])


def absent(run, job, kind, name, now):
    """(problem, reason) of an artifact the run does not list, or
    TransientError while an artifact that was uploaded may still appear."""
    step = upload_step(job, kind)
    stopped = ("cancelled", "skipped")  # their status needs no evidence
    if (
        step == "success"
        and (job or {}).get("conclusion") not in stopped
        and run.get("conclusion") not in stopped
    ):
        if retained(run, kind, now):
            raise TransientError(f"{name} was uploaded but is not listed yet")
        return "expired", (
            f"{name} not listed after its {RETENTION_DAYS[kind]}-day retention"
        )
    return "missing", f"no artifact {name} (upload step {step or 'not run'})"


def refused(error, run, kind, name, now):
    """(problem, reason) of a listed artifact whose download was answered
    with an HTTP error; AccessError or TransientError when that is not final."""
    if error.code in (401, 403):
        raise AccessError(f"cannot read {name}: HTTP {error.code}")
    if error.code == 410 or (error.code == 404 and not retained(run, kind, now)):
        return "expired", f"{name} expired: HTTP {error.code}"
    if error.code == 404:
        raise TransientError(f"{name} is listed but not served yet (HTTP 404)")
    return "invalid", f"unreadable evidence: HTTP {error.code}"


def kind_of(mode):
    "Kind of the evidence of a result of `mode`."
    return MODE_KIND.get(mode, "regression")


def artifact_of(tier, core, mode):
    "Name of the evidence artifact of the matrix job `core / mode`."
    return f"{tier}-{ARTIFACT_PREFIX[kind_of(mode)]}-{core}"


def step_seconds(step):
    "Runner seconds of a step of a job, 0 when its times are not known."
    return seconds_between(step.get("started_at"), step.get("completed_at")) or 0


def job_part(job, part):
    """(conclusion, seconds) of one part of a job that ran a native Hello and
    a Thales port: the conclusion of the part's own check step (the job's
    when that step has none), and the runner time of its own steps."""
    steps = [s for s in (job.get("steps") or []) if isinstance(s, dict)]
    split = next(
        (i for i, s in enumerate(steps) if s.get("name") == PORT_STEPS_FROM),
        len(steps),
    )
    mine = steps[:split] if part == "hello" else steps[split:]
    check = next((s for s in mine if s.get("name") == CHECK_STEPS[part]), {})
    conclusion = check.get("conclusion") or job.get("conclusion")
    total = seconds_between(job.get("started_at"), job.get("completed_at"))
    port = sum(step_seconds(s) for s in steps[split:])
    if total is None:
        return conclusion, None
    return conclusion, (max(0, total - port) if part == "hello" else min(port, total))


def light_hello(hello):
    "What a native Hello case compiled, built and ran, as the dashboard shows it."
    compiled, elf = hello.get("compile") or {}, hello.get("elf") or {}
    return {
        "batch": hello.get("batch"),
        "compiler": compiled.get("compiler"),
        "march": compiled.get("march"),
        "mabi": compiled.get("mabi"),
        "elf_class": elf.get("class"),
        "elf_rvc": elf.get("rvc"),
        "elf_float_abi": elf.get("float_abi"),
        "elf_sha256": elf.get("sha256"),
        "testharness_sha256": hello.get("testharness_sha256"),
        "cycles": (hello.get("run") or {}).get("cycles"),
    }


def light_case(case, basis):
    "The fields of a test the dashboard shows."
    keys = ("suite", "test", "verdict", "compared", "mismatches", "reasons")
    light = {key: case.get(key) for key in keys}
    light["basis"] = basis.get(case.get("suite"))
    light["end"] = case.get("end") or ("tohost" if case.get("tohost") else None)
    light["seconds"] = case.get("seconds")
    light["march"] = case.get("march")
    if isinstance(case.get("hello"), dict):
        light["hello"] = light_hello(case["hello"])
    if case.get("mode"):
        # A Thales port case: its own mode and the Thales result it is
        # compared with, for reference only.
        thales = case.get("thales") if isinstance(case.get("thales"), dict) else {}
        light["mode"] = case["mode"]
        light["stage"] = case.get("stage")
        light["cycles"] = case.get("cycles")
        light["thales"] = {
            "status": thales.get("status"),
            "cycles": thales.get("cycles"),
        }
    return light


def read_bundle(
    gh, repo, run, scope, artifact, now
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """(summary, problem, reason) of a listed evidence artifact of `scope`,
    (tier, target, mode): the summary it holds, or why it cannot be used."""
    tier, core, mode = scope
    name = artifact_of(tier, core, mode)
    kind = kind_of(mode)
    try:
        data = gh.download(
            f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip",
            MAX_ARTIFACT_BYTES,
        )
    except urllib.error.HTTPError as error:
        return (None, *refused(error, run, "bundle", name, now))
    try:
        summary = summary_from_zip(data)
        source = summary.get("source") or {}
        if summary["target"] != core or summary["tier"] != tier:
            raise ValueError("summary of another target or tier")
        if rs.summary_kind(summary) != kind:
            raise ValueError(f"summary of a {rs.summary_kind(summary)} profile")
        if source.get("run_id") not in (None, run["id"]):
            raise ValueError("summary of another run")
        if source.get("run_attempt") not in (None, run.get("run_attempt") or 1):
            raise ValueError("summary of another attempt")
    except (OSError, ValueError, zipfile.BadZipFile) as err:
        return None, "invalid", f"unreadable evidence: {err}"
    return summary, None, None


def profile_result(
    gh, repo, run, tier, job, artifact, now, part=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """One matrix job of a run, with the evidence its artifact holds; or one
    `part` ("hello" or "port") of a job that ran a native Hello and a port."""
    match = JOB_NAME.search(job["name"])
    core = match.group("core")
    mode = match.group("port") if part == "port" else match.group("mode")
    name = artifact_of(tier, core, mode)
    conclusion = job.get("conclusion")
    seconds = seconds_between(job.get("started_at"), job.get("completed_at"))
    if part:
        conclusion, seconds = job_part(job, part)
    result = {
        "target": core,
        "mode": mode,
        "kind": kind_of(mode),
        "job": job["name"],
        "job_conclusion": conclusion,
        "job_url": job.get("html_url"),
        "seconds": seconds,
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
    upload = "port-bundle" if part == "port" else "bundle"
    if artifact is None:
        problem, reason = absent(run, job, upload, name, now)
        result["reasons"].append(reason)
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
        summary, problem, reason = read_bundle(
            gh, repo, run, (tier, core, mode), artifact, now
        )
        if reason:
            result["reasons"].append(reason)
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
            target_info=summary.get("target_info"),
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
        if result["kind"] in PORT_KINDS:
            result.update(
                stage=summary.get("stage"),
                batch=summary.get("batch"),
                thales=summary.get("thales"),
                by_mode=summary.get("by_mode"),
            )
    result["status"] = rs.profile_status(
        result["job_conclusion"], (summary or {}).get("verdict"), problem
    )
    return result


def run_summary(
    gh, repo, run, tier, artifacts, jobs, now
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    "The run-level verdict a tier's aggregate job left, or the reason it is unusable."
    if tier not in RUN_SUMMARY:
        return None, None
    name, path = RUN_SUMMARY[tier]
    artifact = artifacts.get(name)
    if artifact is None:
        job = next(
            (j for j in jobs if EVIDENCE_JOB.search(str(j.get("name", "")))), None
        )
        if (
            job is None
            and run.get("conclusion") == "success"
            and retained(run, "bundle", now)
        ):
            # A successful run ran its summary job: neither that job nor its
            # artifact is listed yet, like matrix jobs listed late.
            raise TransientError(f"the run summary job and {name} are not listed yet")
        return None, absent(run, job, "run-summary", name, now)[1]
    if artifact.get("expired"):
        return None, f"{name} expired before collection"
    try:
        data = gh.download(
            f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip", MAX_ARTIFACT_BYTES
        )
    except urllib.error.HTTPError as error:
        return None, refused(error, run, "run-summary", name, now)[1]
    try:
        result = rs.validate_run(json_from_zip(data, path))
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        return None, f"unreadable {name}: {error}"
    profiles = result.get("profiles")
    readable = (
        isinstance(profiles, list)
        and profiles
        and all(
            isinstance(entry, dict) and isinstance(entry.get("target"), str)
            for entry in profiles
        )
    )
    # Summaries before the native Hello name no kind: all regressions.
    targets = hello = ports = None
    if readable:
        targets = [
            e["target"]
            for e in profiles
            if e.get("kind", "regression") not in (NATIVE_HELLO_KIND, *PORT_KINDS)
        ]
        hello = [e["target"] for e in profiles if e.get("kind") == NATIVE_HELLO_KIND]
        ports = {
            e["target"]: PORT_MODE if e.get("kind") == PORT_KIND else DIAG_MODE
            for e in profiles
            if e.get("kind") in PORT_KINDS
        }
    return {
        "verdict": result["verdict"],
        "dut_sha": result.get("dut_sha"),
        "planned_sha": result.get("planned_sha"),
        # The targets the plan of the run gave its matrix, as aggregate saw it.
        "targets": targets,
        **({"hello_targets": hello} if hello else {}),
        # The Thales port targets the run planned, and the mode of each:
        # a port, or diagnostic items.
        **({"port_targets": list(ports), "port_modes": ports} if ports else {}),
        "reasons": [str(reason) for reason in result.get("reasons", [])][:20],
        "url": f"{run['html_url']}/artifacts/{artifact['id']}",
    }, None


def unlisted_result(target, tier, hello=False, mode=None):
    """A planned target whose matrix job was never listed: no evidence.
    `mode` names a Thales port's."""
    profiles = REGRESSION_CONFIG["profiles"]
    profile = next(
        (
            p
            for p in REGRESSION_CONFIG["tiers"][tier]
            if profiles[p]["target"] == target
        ),
        None,
    )
    tandem = profile is not None and profiles[profile]["tandem_enabled"]
    regression_mode = "live Spike" if tandem else "self-check"
    # The fields of profile_result(), without a job, an artifact or evidence.
    mode = mode or (NATIVE_HELLO_MODE if hello else regression_mode)
    return {
        "target": target,
        "mode": mode,
        "kind": kind_of(mode),
        "status": "missing",
        "reasons": ["planned, but no matrix job of this target was listed"],
        **dict.fromkeys(
            ("job", "job_conclusion", "job_url", "seconds", "artifact")
            + ("profile", "planned", "executed", "passed", "failed", "missing")
            + ("unproven", "tandem", "compared", "mismatches", "cook_jobs")
            + ("dut_sha", "tools", "suites", "cases", "evidence_version")
        ),
    }


def matrix_plan(tier, planned, aggregate, problems):
    """Targets the matrix of a run had to run: Tier 1's fixed matrix, or the
    targets the aggregate job of a Tier 2 run planned, which a manual run may
    choose. None when that plan cannot be read, and such a run never passes."""
    if tier not in RUN_SUMMARY:
        return list(planned)
    if aggregate is None:
        return None  # the run summary is missing or unreadable: a problem already
    if not any(aggregate.get(k) for k in ("targets", "hello_targets", "port_targets")):
        problems.append("the run summary names no planned target")
        return None
    # A run of native Hello smokes alone plans no regression.
    return list(aggregate.get("targets") or [])


def job_results(
    gh, repo, run, tier, listed, now
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """The results of the matrix jobs of a run, from `listed`, its (jobs,
    artifacts by name): one per job, and one of each part of a job that ran
    a native Hello and a Thales port."""
    jobs, artifacts = listed
    results = []
    for job in jobs:
        match = JOB_NAME.search(job.get("name", ""))
        if not match:
            continue
        core, mode, port = match.group("core", "mode", "port")
        for part, part_mode in (
            (("hello", mode), ("port", port)) if port else ((None, mode),)
        ):
            artifact = artifacts.get(artifact_of(tier, core, part_mode))
            results.append(
                profile_result(gh, repo, run, tier, job, artifact, now, part=part)
            )
    return results


def collect_run(
    gh, repo, run, tier, workflow, now=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """History record of the latest attempt of a completed run; TransientError
    while its evidence cannot be read yet."""
    now = now or datetime.now(timezone.utc)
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
    results = job_results(gh, repo, run, tier, (jobs, artifacts), now)
    if (
        not results
        and run.get("conclusion") == "success"
        and retained(run, "bundle", now)
    ):
        raise TransientError("a successful run without matrix jobs listed yet")
    shas = {r.get("dut_sha") for r in results if r.get("dut_sha")}
    # Regressions, native Hello smokes and Thales ports, each by target.
    targets = {r["target"] for r in results if kind_of(r["mode"]) == "regression"}
    hello_seen = {r["target"] for r in results if r["mode"] == NATIVE_HELLO_MODE}
    port_seen = {r["target"] for r in results if kind_of(r["mode"]) in PORT_KINDS}
    planned = [
        REGRESSION_CONFIG["profiles"][p]["target"]
        for p in REGRESSION_CONFIG["tiers"][tier]
    ]
    problems = []
    if len(shas) > 1:
        problems.append("targets tested different commits")
    if len(results) != len({(r["target"], r["mode"]) for r in results}):
        problems.append("duplicate matrix jobs")
    aggregate, problem = run_summary(gh, repo, run, tier, artifacts, jobs, now)
    if problem:
        problems.append(problem)
    elif aggregate:
        if aggregate["verdict"] != "pass":
            problems.append(f"run summary {aggregate['verdict']}")
        elif shas != {aggregate["dut_sha"]}:
            problems.append("run summary names another commit than the targets")
    plan = matrix_plan(tier, planned, aggregate, problems)
    hello_plan = port_plan = None
    port_modes = (aggregate or {}).get("port_modes") or {}
    if plan is not None:
        hello_plan = list((aggregate or {}).get("hello_targets") or [])
        port_plan = list((aggregate or {}).get("port_targets") or [])
        for what, wanted, seen in (
            ("matrix job", plan, targets),
            ("native Hello job", hello_plan, hello_seen),
            ("Thales port job", port_plan, port_seen),
        ):
            unseen = [target for target in wanted if target not in seen]
            extra = sorted(seen - set(wanted))
            if extra:
                problems.append(f"{what}(s) outside the plan: {', '.join(extra)}")
            if (
                results
                and unseen
                and run.get("conclusion") not in ("cancelled", "skipped")
            ):
                # Its other jobs are listed: these jobs exist but are not
                # listed yet, and recording the run now would keep it partial
                # for good.
                if retained(run, "bundle", now):
                    raise TransientError(
                        f"planned {what}(s) not listed yet: {', '.join(unseen)}"
                    )
                problems.append(
                    f"no {what} listed for planned target(s) {', '.join(unseen)}"
                )
                results += [
                    unlisted_result(
                        t,
                        tier,
                        what == "native Hello job",
                        (
                            port_modes.get(t, PORT_MODE)
                            if what == "Thales port job"
                            else None
                        ),
                    )
                    for t in unseen
                ]
                seen |= set(unseen)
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
        "matrix": (
            "full"
            if set(plan if plan is not None else targets) >= set(planned)
            else "subset"
        ),
        "planned_targets": plan,
        **hello_record(results, hello_plan, hello_seen),
        **port_record(results, port_plan, port_seen),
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
        "results": sorted(results, key=lambda r: result_order(r, planned)),
    }


def result_order(result, planned):
    """Regressions in the order of the tier, then native Hello, then Thales
    ports and diagnostic items, each in batch order."""
    group = {NATIVE_HELLO_KIND: 1, PORT_KIND: 2, DIAG_KIND: 3}.get(
        kind_of(result["mode"])
    )
    if group:
        order = list(NATIVE_HELLO)
        index = order.index(result["target"]) if result["target"] in order else 99
        return (group, index, result["target"])
    index = (
        planned.index(result["target"]) if result["target"] in planned else len(planned)
    )
    return (0, index, result["target"])


def hello_record(results, plan, seen):
    """The `hello` field of a run that planned or ran native Hello smokes:
    the targets it planned (None when its plan is unreadable), whether that
    is all of them, and their runner time. Nothing for any other run."""
    if not plan and not seen:
        return {}
    hello = [r for r in results if r["mode"] == NATIVE_HELLO_MODE]
    return {
        "hello": {
            "planned": plan,
            "scope": "all" if plan and set(plan) >= set(NATIVE_HELLO) else "subset",
            "of": len(NATIVE_HELLO),
            "passed": sum(r["status"] == "pass" for r in hello),
            "runner_seconds": sum(r["seconds"] or 0 for r in hello) or None,
        }
    }


def port_record(results, plan, seen):
    """The `ports` field of a run that planned or ran Thales ports: the
    targets it planned (None when its plan is unreadable), whether that is
    the full required set (all 24 targets, all stages), the profiles and
    tests that passed, by mode, and the runner time of the port steps.
    Diagnostic items are listed apart and never counted. Nothing for any
    other run."""
    if not plan and not seen:
        return {}
    ports = [r for r in results if r.get("kind") == PORT_KIND]
    diagnostic = [r for r in results if r.get("kind") == DIAG_KIND]
    stages = {r.get("stage") for r in ports}
    full = (
        bool(plan)
        and {r["target"] for r in ports} >= set(THALES_PORT["targets"])
        and stages == {"all"}
    )
    by_mode = {}
    for result in ports:
        for name, value in (result.get("by_mode") or {}).items():
            total = by_mode.setdefault(name, {"planned": 0, "passed": 0})
            total["planned"] += value.get("planned", 0)
            total["passed"] += value.get("passed", 0)
    return {
        "ports": {
            "planned": plan,
            "scope": "all" if full else "subset",
            "of": len(THALES_PORT["targets"]),
            "passed": sum(r["status"] == "pass" for r in ports),
            "profiles": len(ports),
            "tests_planned": sum(r.get("planned") or 0 for r in ports),
            "tests_passed": sum(r.get("passed") or 0 for r in ports),
            "by_mode": by_mode,
            "stages": sorted(s for s in stages if s),
            "revision": THALES_PORT["revision"],
            "required_sha256": THALES_PORT["required_sha256"],
            "diagnostic": [r["target"] for r in diagnostic],
            "runner_seconds": sum(r["seconds"] or 0 for r in ports + diagnostic)
            or None,
        }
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


def collect(
    gh, repo, sources, history, since=None, max_runs=30, now=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Add the completed runs of `sources` missing from `history`.

    Returns {"added": count, "deferred": runs left for later, with why,
    "unlisted": sources whose runs could not be listed}.
    """
    known = {record["key"] for record in history["runs"]}
    added, deferred, unlisted = 0, [], []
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
            print(f"::error::runs of {path} not listed: {error}", file=sys.stderr)
            unlisted.append(spec)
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
                record = collect_run(gh, repo, run, tier, path, now)
            except TransientError as error:
                print(f"warning: run {key} left for later: {error}", file=sys.stderr)
                deferred.append(
                    {
                        "key": key,
                        "tier": tier,
                        "run_id": run["id"],
                        "attempt": run.get("run_attempt") or 1,
                        "trigger": trigger(run.get("event")),
                        "conclusion": run.get("conclusion"),
                        "created_at": run.get("created_at"),
                        "url": run.get("html_url"),
                        "reason": str(error),
                    }
                )
                continue
            history["runs"].append(record)
            known.add(key)
            added += 1
    history["runs"].sort(
        key=lambda r: (r.get("created_at") or "", r["key"]), reverse=True
    )
    if added:
        # Only when runs were added: collecting the same runs again leaves the
        # history as it was, byte for byte, so that nothing is committed.
        history["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {"added": added, "deferred": deferred, "unlisted": unlisted}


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


def parse_history(data, repo, sources):
    "History from its JSON text, checked; ValueError when it cannot be trusted."
    data = json.loads(data)
    if not isinstance(data, dict):
        raise ValueError("history is not a mapping")
    if data.get("schema") != HISTORY_SCHEMA or data.get("schema_version") != 1:
        raise ValueError("unknown history schema")
    if (data.get("source") or {}).get("repository") != repo:
        raise ValueError("history of another repository")
    runs = data.get("runs")
    if not isinstance(runs, list):
        raise ValueError("history without a list of runs")
    keys = set()
    for record in runs:
        if not isinstance(record, dict) or record.get("key") in keys:
            raise ValueError("duplicate or malformed history record")
        if not str(record.get("key", "")).startswith(f"{repo}#"):
            raise ValueError("history record of another repository")
        keys.add(record["key"])
    history = empty_history(repo, sources)
    history["runs"] = runs
    history["updated_at"] = data.get("updated_at")
    history["source"]["sources"] = sorted(
        set(history["source"]["sources"]) | set(data["source"].get("sources", []))
    )
    return history


def load_history(path, repo, sources):
    "History from `path`, checked; a new one when there is none."
    if path is None or not Path(path).is_file():
        return empty_history(repo, sources)
    return parse_history(Path(path).read_text(encoding="utf-8"), repo, sources)


def seed(gh, repo, branch, path=HISTORY_PATH):
    """The history published so far on `branch`, and the commit it was read at.

    (None, None) only when the repository can be read and has no such branch:
    a first publication. Any other failure, such as a refused or failed read,
    a branch without the history file, or a history that is not valid, raises
    HistoryError: publishing then would replace the history with a new one.
    """

    def get(url, **params):
        try:
            return gh.get(url, **params)
        except (urllib.error.HTTPError, TransientError, ValueError) as error:
            raise HistoryError(f"cannot read {url}: {error}") from error

    get(f"/repos/{repo}")
    try:
        found = gh.get(f"/repos/{repo}/branches/{urllib.parse.quote(branch, safe='')}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None, None
        raise HistoryError(f"cannot read branch {branch}: {error}") from error
    except (TransientError, ValueError) as error:
        raise HistoryError(f"cannot read branch {branch}: {error}") from error
    sha = (found.get("commit") or {}).get("sha") if isinstance(found, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise HistoryError(f"branch {branch} without a commit")
    try:
        data = gh.raw(
            f"/repos/{repo}/contents/{urllib.parse.quote(path)}",
            MAX_HISTORY_BYTES,
            ref=sha,
        )
    except urllib.error.HTTPError as error:
        raise HistoryError(
            f"branch {branch} exists but {path} cannot be read at {sha}: {error}"
        ) from error
    except (TransientError, ValueError) as error:
        raise HistoryError(f"cannot read {path} at {sha}: {error}") from error
    try:
        history = parse_history(data, repo, [])
    except (ValueError, UnicodeDecodeError) as error:
        raise HistoryError(
            f"{path} at {sha} is not a valid history: {error}"
        ) from error
    return history, sha


def check_history(previous, new, repo, expect_run=None, expect_conclusion=None):
    """Raise HistoryError unless `new` may replace `previous`.

    The new history holds at least one run, and every earlier record is still
    there, unchanged: a record is never removed or rewritten to resolve a
    duplicate. For a publication triggered by
    a run, `expect_run` ("RUN_ID.ATTEMPT") must be in the new history with the
    conclusion GitHub gave it (`expect_conclusion`), and only a successful run
    of the full matrix may be shown as passing. Returns the expected record.
    """
    try:
        new = parse_history(json.dumps(new), repo, [])
    except ValueError as error:
        raise HistoryError(f"new history is not valid: {error}") from error
    if not new["runs"]:
        raise HistoryError("the history holds no run: nothing to publish")
    records = {record["key"]: record for record in new["runs"]}
    for record in (previous or {}).get("runs", []):
        key = record.get("key")
        if key not in records:
            raise HistoryError(f"the new history lost {key}")
        if records[key] != record:
            raise HistoryError(f"the new history changed {key}")
    if not expect_run:
        return None
    if not re.fullmatch(r"\d{1,20}\.\d{1,4}", expect_run):
        raise HistoryError(f"bad expected run {expect_run!r}")
    key = f"{repo}#{expect_run}"
    record = records.get(key)
    if record is None:
        raise HistoryError(
            f"{key} is not in the history yet: not publishing it as updated"
        )
    if expect_conclusion not in CONCLUSIONS:
        raise HistoryError(f"bad expected conclusion {expect_conclusion!r}")
    if record.get("conclusion") != expect_conclusion:
        raise HistoryError(
            f"{key} concluded {record.get('conclusion')!r}, not {expect_conclusion!r}"
        )
    if record.get("status") == "pass" and (
        expect_conclusion != "success" or record.get("matrix") != "full"
    ):
        raise HistoryError(f"{key} would be shown as passing")
    return record

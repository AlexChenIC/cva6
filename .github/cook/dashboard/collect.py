# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Collect the tier regressions of GitHub Actions runs into a small history.

A run is read from its workflow path, never its name: other workflows share
names. Only completed runs are read, and only the regression-summary.json of
their artifacts, from memory, validated before use. Each record is keyed by
repository, run and attempt: collecting again never duplicates one.

A result is PASS only when its matrix job succeeded and its evidence summary
passed. Cancelled, skipped, failed, expired or unreadable evidence is kept as
such, never shown as passing. The verdicts come from regression_summary.py,
the module that judges the evidence in CI: the dashboard only combines them
with the conclusions GitHub gave the jobs and the run. A Tier 2 run also
needs its tier2-run-summary, the run-level verdict of its aggregate job, and
the commit that verdict names. A summary binds its evidence to one run,
attempt and event: evidence of another one is never this run's. A run lists
the artifacts of all its attempts, under the same names: of an artifact
name, every artifact is read, and only the one whose content names this run
attempt and event is used, whatever their order. None, or more than one, is a
problem of the run, which then never passes.

GitHub lists a run at its latest attempt. The earlier attempts of a run that
the history does not hold yet are read too, each from its own jobs and its
own evidence: a first attempt that failed is kept even when the run was run
again and passed before it was collected.

The tested commit (DUT) is the one the evidence names, never the commit of
the workflow run: a scheduled launcher on the default branch tests a commit
it names, and its own commit (head_sha) and the launcher block of the
evidence are kept apart from the DUT.

Runs of an earlier implementation, whose evidence has an older schema or
whose jobs ran native Hello smokes or Thales ports, are not recorded: this
collector cannot judge them, and a record is final. They are named in the
`skipped` list of collect(). Their records, written by the collector of that
implementation, stay in the history as they are, and the site still shows
them.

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

A run left for later is followed even when newer runs push it off the first
page of the run listing: the listing is read page after page while its runs
are younger than TRACK_DAYS, the retention of the longest-kept evidence and
a margin, and at most MAX_PAGES pages. A run is thus read again by every
collection until it is recorded, at the latest as expired once its evidence
retention passed: any collection in the margin records it. A listing that
cannot be read, or that has more runs in that window than MAX_PAGES pages,
stops the collection: the runs it could not reach are never taken for none.
Nothing of this is kept between collections: a new runner finds the same
runs.

A run is checked against its plan: the fixed matrix of Tier 1, or the
profiles the aggregate job of a Tier 2 run planned (a manual run may choose
some of them). While some planned matrix jobs of a run are listed and others
are not yet, the run is left for later, as above, so that it is never kept
as a partial matrix; after the retention, the jobs never listed are missing.

A publisher that keeps the history on a branch reads it with seed(): only a
branch that does not exist, in a repository that can be read, starts a new
history; any other failure to read it stops the publication. check_history()
then proves that the new history keeps every earlier record unchanged and,
for a publication triggered by a run, that it holds that run.
"""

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
from prepare_testlists import REGRESSION_CONFIG
import regression_summary as rs
from regression_summary import RUN_SCHEMA, SCHEMA, SCHEMA_VERSION, SUMMARY_PATH, validate

HISTORY_SCHEMA = "cva6-cook-ci-history"
API = "https://api.github.com"
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_SUMMARY_BYTES = 2 * 1024 * 1024
JOB_NAME = re.compile(
    r"(?:^|/ )(?P<core>[a-z0-9_]+) / (?P<mode>live Spike|self-check)$"
)
# Jobs of an earlier implementation that this collector does not judge.
LEGACY_JOB = re.compile(
    r"(?:^|/ )[a-z0-9_]+ / (?:native Hello|Thales port|Thales diagnostic)"
)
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
    "run-summary": "Upload the run summary",
}
RETENTION_DAYS = {"bundle": 14, "run-summary": 90}
# How long a run is followed in the run listing after its creation: the
# longest retention, then a margin for collections that did not happen.
TRACK_DAYS = RETENTION_DAYS["run-summary"] + 30
# Pages of the run listing read per source and collection, at most.
MAX_PAGES = 30
EVIDENCE_JOB = re.compile(r"(?:^|/ )Tier 2 evidence$")


class TransientError(Exception):
    "A read that may succeed later: its run is left for the next collection."


class AccessError(Exception):
    "The token may not read what it must: nothing may be published."


class HistoryError(Exception):
    "The history cannot be trusted: nothing may be published from it."


class LegacyRun(Exception):
    "A run of an earlier implementation: not judged, never recorded here."


def legacy_version(data, schema):
    "Whether `data` is evidence of `schema` with an earlier schema version."
    if not isinstance(data, dict):
        return False
    version = data.get("schema_version")
    return (
        data.get("schema") == schema
        and type(version) is int  # pylint: disable=unidiomatic-typecheck
        and 0 < version < SCHEMA_VERSION
    )


def profile_status(job_conclusion, verdict, problem=None):
    """Status of one matrix job: PASS only for a successful job whose summary
    passed. `problem` names evidence that could not be used (missing, expired,
    invalid); `verdict` is the summary's verdict."""
    if job_conclusion in ("cancelled", "skipped"):
        return job_conclusion
    if problem:
        return problem
    if verdict != "pass":
        return verdict
    return "pass" if job_conclusion == "success" else "fail"


def run_status(conclusion, statuses, problems=()):
    "Status of a completed workflow run, from GitHub's conclusion and the evidence."
    conclusion = conclusion or "unknown"
    if not statuses:
        # No matrix job ran: whatever the run concluded, nothing was proven.
        return "fail" if conclusion in ("success", "failure") else conclusion
    if conclusion in ("failure", "timed_out", "startup_failure"):
        # GitHub's red stays red, whatever evidence the run could not leave.
        return "fail"
    if conclusion != "success":
        problems = [*problems, f"run concluded {conclusion}"]
    status = rs.combine(statuses, problems)
    if status == "incomplete" and conclusion in ("cancelled", "skipped"):
        return conclusion
    return status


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
    """regression-summary.json of an artifact archive, validated; LegacyRun
    for the summary of an earlier implementation."""
    found = json_from_zip(data, SUMMARY_PATH.as_posix())
    if legacy_version(found, SCHEMA):
        raise LegacyRun(f"evidence schema version {found['schema_version']}")
    return validate(found)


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


def light_case(case, basis):
    "The fields of a test the dashboard shows."
    keys = ("suite", "test", "verdict", "compared", "mismatches", "reasons")
    light = {key: case.get(key) for key in keys}
    light["basis"] = basis.get(case.get("suite"))
    light["end"] = case.get("end") or ("tohost" if case.get("tohost") else None)
    light["seconds"] = case.get("seconds")
    light["march"] = case.get("march")
    return light


def read_bundle(
    gh, repo, run, scope, artifact, now, attempts=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """(summary, problem, reason) of a listed evidence artifact of `scope`,
    (tier, target): the summary it holds, or why it cannot be used. The
    problem is "sibling" for valid evidence of another of the `attempts`
    attempts of the run."""
    tier, core = scope
    name = f"{tier}-regression-{core}"
    try:
        data = gh.download(
            f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip",
            MAX_ARTIFACT_BYTES,
        )
    except urllib.error.HTTPError as error:
        return (None, *refused(error, run, "bundle", name, now))
    try:
        summary = summary_from_zip(data)
        if summary["target"] != core or summary["tier"] != tier:
            raise ValueError("summary of another target or tier")
        wrong = binding_problem(summary.get("source"), run)
        if wrong:
            if other_attempt(summary.get("source"), run, attempts):
                return None, "sibling", f"unreadable evidence: summary {wrong}"
            raise ValueError(f"summary {wrong}")
    except (OSError, ValueError, zipfile.BadZipFile) as err:
        return None, "invalid", f"unreadable evidence: {err}"
    return summary, None, None


def binding_problem(named, run):
    """Why the run identity `named` ({run_id, run_attempt, event}, as evidence
    names it) is not that of the attempt `run` being collected, or None."""
    named = named if isinstance(named, dict) else {}
    want = {
        "run_id": run["id"],
        "run_attempt": run.get("run_attempt") or 1,
        "event": run.get("event"),
    }
    unnamed = [key for key in want if named.get(key) is None]
    if unnamed:
        return f"names no run attempt ({', '.join(unnamed)})"
    wrong = [
        f"{key} {named[key]!r}, not {value!r}"
        for key, value in want.items()
        if named[key] != value
    ]
    return f"is of another run attempt: {', '.join(wrong)}" if wrong else None


def other_attempt(named, run, attempts):
    """Whether the run identity `named` is that of another attempt the run
    has: the same run and event, and an attempt GitHub lists for it, from 1
    to `attempts`. Evidence that only names another attempt proves nothing:
    a run of one attempt has no sibling."""
    named = named if isinstance(named, dict) else {}
    other = named.get("run_attempt")
    return (
        named.get("run_id") == run["id"]
        and named.get("event") is not None
        and named.get("event") == run.get("event")
        and isinstance(other, int)
        and not isinstance(other, bool)
        and other != (run.get("run_attempt") or 1)
        and 1 <= other <= (attempts or 1)
    )


def pick(name, candidates, read):
    """(artifact, value, problem, reason) of the one artifact of this run
    attempt among `candidates`, the listed artifacts named `name`.

    A run lists the artifacts of all its attempts under the same names, in
    no promised order: each is read with `read(artifact)`, which gives
    (value, problem, reason) and a value only for evidence of this attempt,
    so that their order changes nothing. No artifact of this attempt, or more
    than one, is a problem, and no artifact is chosen. When every one is valid
    evidence of another attempt of the run ("sibling"), each of a different
    one, the artifact of this attempt is not listed: the problem is
    "sibling", for the caller to treat as an artifact the run does not list
    yet. Two of one attempt are not a rerun, and are invalid."""
    readable = sorted(
        (a for a in candidates if not a.get("expired")), key=lambda a: a["id"]
    )
    outcomes = [(artifact, *read(artifact)) for artifact in readable]
    good = [outcome for outcome in outcomes if outcome[1] is not None]
    if len(good) == 1:
        return good[0]
    if good:
        return None, None, "invalid", (
            f"{len(good)} artifacts {name} name this run attempt: none is used"
        )
    siblings = {o[3] for o in outcomes if o[2] == "sibling"}  # each names its attempt
    if outcomes and len(siblings) == len(outcomes) == len(candidates):
        return None, None, "sibling", (
            f"only artifacts {name} of other attempts of the run are listed"
        )
    if len(candidates) == 1:
        return outcomes[0] if outcomes else (
            candidates[0], None, "expired", "artifact expired before collection"
        )
    if len(readable) < len(candidates) or (
        outcomes and all(outcome[2] == "expired" for outcome in outcomes)
    ):
        return None, None, "expired", (
            f"no readable {name} of this run attempt among {len(candidates)};"
            " some expired before collection"
        )
    return None, None, "invalid", (
        f"none of the {len(candidates)} artifacts {name} is of this run attempt"
        f" ({outcomes[0][3]})"
    )


def profile_result(
    gh, repo, run, tier, job, candidates, now, attempts=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """One matrix job of a run, with the evidence its artifact holds: the one
    of `candidates`, the run's artifacts of its name, that is of this attempt.
    When they are only those of its other `attempts`, its own is not listed."""
    core = JOB_NAME.search(job["name"]).group("core")
    name = f"{tier}-regression-{core}"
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
    summary, problem, artifact = None, None, None
    if not candidates:
        problem, reason = absent(run, job, "bundle", name, now)
    else:
        artifact, summary, problem, reason = pick(
            name,
            candidates,
            lambda found: read_bundle(
                gh, repo, run, (tier, core), found, now, attempts
            ),
        )
        if problem == "sibling":
            problem, reason = absent(run, job, "bundle", name, now)
    if artifact is not None and not artifact.get("expired"):
        result["artifact"] = {
            "name": artifact["name"],
            "id": artifact["id"],
            "digest": artifact.get("digest"),
            "size": artifact.get("size_in_bytes"),
            "url": f"{run_page(run)}/artifacts/{artifact['id']}",
        }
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
            dut_sha=(summary.get("source") or {}).get("dut_sha"),
            launcher=launcher_of(summary),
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
    result["status"] = profile_status(
        result["job_conclusion"], (summary or {}).get("verdict"), problem
    )
    return result


def launcher_of(summary):
    """What launched the run that left `summary`: the commit and the workflow
    of its event, never the tested commit."""
    launcher = (summary.get("source") or {}).get("launcher")
    if not isinstance(launcher, dict):
        return None
    sha = launcher.get("sha")
    ref = launcher.get("workflow_ref")
    return {
        "sha": sha if isinstance(sha, str) and rs.is_commit(sha) else None,
        "workflow_ref": ref if isinstance(ref, str) and len(ref) < 300 else None,
    }


def run_summary(
    gh, repo, run, tier, artifacts, jobs, now, attempts=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """The run-level verdict a tier's aggregate job left, or the reason it is
    unusable. It must name this run, attempt and event: a summary of another
    one, or of none, is unusable, whatever its targets' evidence. Valid
    summaries of its other `attempts` only mean that its own is not listed."""
    if tier not in RUN_SUMMARY:
        return None, None
    name, path = RUN_SUMMARY[tier]
    candidates = artifacts.get(name) or []

    def unlisted():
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

    if not candidates:
        return unlisted()

    def read(artifact):
        try:
            data = gh.download(
                f"/repos/{repo}/actions/artifacts/{artifact['id']}/zip",
                MAX_ARTIFACT_BYTES,
            )
        except urllib.error.HTTPError as error:
            return (None, *refused(error, run, "run-summary", name, now))
        try:
            found = json_from_zip(data, path)
            if legacy_version(found, RUN_SCHEMA):
                raise LegacyRun(
                    f"run summary schema version {found['schema_version']}"
                )
            result = rs.validate_run(found)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            return None, "invalid", f"unreadable {name}: {error}"
        wrong = binding_problem(result.get("run"), run)
        if wrong:
            if other_attempt(result.get("run"), run, attempts):
                return None, "sibling", f"{name} {wrong}"
            return None, "invalid", f"{name} {wrong}"
        return result, None, None

    artifact, result, problem, reason = pick(name, candidates, read)
    if problem == "sibling":
        return unlisted()
    if not isinstance(result, dict):
        if artifact is not None and artifact.get("expired"):
            reason = f"{name} expired before collection"
        return None, reason
    profiles = result.get("profiles")
    targets = (
        [entry["target"] for entry in profiles]
        if isinstance(profiles, list)
        and profiles
        and all(
            isinstance(entry, dict) and isinstance(entry.get("target"), str)
            for entry in profiles
        )
        else None
    )
    return {
        # pylint: disable-next=unsubscriptable-object  # a dict: checked above
        "verdict": result["verdict"],
        "dut_sha": result.get("dut_sha"),
        "planned_sha": result.get("planned_sha"),
        # The targets the plan of the run gave its matrix, as aggregate saw it.
        "targets": targets,
        "reasons": [str(reason) for reason in result.get("reasons", [])][:20],
        "url": f"{run_page(run)}/artifacts/{artifact['id']}",
    }, None


def unlisted_result(target, tier):
    "A planned target whose matrix job was never listed: no evidence."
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
    # The fields of profile_result(), without a job, an artifact or evidence.
    return {
        "target": target,
        "mode": "live Spike" if tandem else "self-check",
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
    if not aggregate.get("targets"):
        problems.append("the run summary names no planned target")
        return None
    return list(aggregate["targets"])


def collect_run(
    gh, repo, run, tier, workflow, now=None, attempts=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """History record of one attempt of a completed run, `run` as GitHub
    describes that attempt, of a run GitHub lists with `attempts` attempts;
    TransientError while its evidence cannot be read yet."""
    now = now or datetime.now(timezone.utc)
    attempt = run.get("run_attempt") or 1
    attempts = max(attempts or 1, attempt)
    jobs = gh.get(
        f"/repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs",
        per_page=100,
    ).get("jobs", [])
    if any(LEGACY_JOB.search(str(job.get("name", ""))) for job in jobs):
        raise LegacyRun("native Hello or Thales port jobs")
    artifacts = {}
    for artifact in gh.get(
        f"/repos/{repo}/actions/runs/{run['id']}/artifacts", per_page=100
    ).get("artifacts", []):
        # Every artifact of a name, such as those of two attempts: the one of
        # this attempt is chosen by its content, never by its rank.
        artifacts.setdefault(artifact["name"], []).append(artifact)
    results = []
    for job in jobs:
        match = JOB_NAME.search(job.get("name", ""))
        if not match:
            continue
        candidates = artifacts.get(f"{tier}-regression-{match.group('core')}") or []
        results.append(
            profile_result(gh, repo, run, tier, job, candidates, now, attempts)
        )
    if (
        not results
        and run.get("conclusion") == "success"
        and retained(run, "bundle", now)
    ):
        raise TransientError("a successful run without matrix jobs listed yet")
    shas = {r.get("dut_sha") for r in results if r.get("dut_sha")}
    targets = {r["target"] for r in results}
    planned = [
        REGRESSION_CONFIG["profiles"][p]["target"]
        for p in REGRESSION_CONFIG["tiers"][tier]
    ]
    problems = []
    if len(shas) > 1:
        problems.append("targets tested different commits")
    aggregate, problem = run_summary(
        gh, repo, run, tier, artifacts, jobs, now, attempts
    )
    if problem:
        problems.append(problem)
    elif aggregate:
        if aggregate["verdict"] != "pass":
            problems.append(f"run summary {aggregate['verdict']}")
        elif shas != {aggregate["dut_sha"]}:
            problems.append("run summary names another commit than the targets")
    plan = matrix_plan(tier, planned, aggregate, problems)
    if plan is not None:
        unseen = [target for target in plan if target not in targets]
        extra = sorted(targets - set(plan))
        if extra:
            problems.append(f"matrix job(s) outside the plan: {', '.join(extra)}")
        if results and unseen and run.get("conclusion") not in ("cancelled", "skipped"):
            # Its other jobs are listed: these jobs exist but are not listed
            # yet, and recording the run now would keep it partial for good.
            if retained(run, "bundle", now):
                raise TransientError(
                    f"planned matrix job(s) not listed yet: {', '.join(unseen)}"
                )
            problems.append(
                f"no matrix job listed for planned target(s) {', '.join(unseen)}"
            )
            results += [unlisted_result(target, tier) for target in unseen]
            targets |= set(unseen)
    dut_sha = next(iter(shas)) if len(shas) == 1 else None
    if aggregate and aggregate["dut_sha"] and aggregate["dut_sha"] != dut_sha:
        dut_sha = None
    status = run_status(
        run.get("conclusion"), [r["status"] for r in results], problems
    )
    launchers = [r["launcher"] for r in results if r.get("launcher")]
    return {
        "status": status,
        "problems": problems,
        "aggregate": aggregate,
        # "unknown" when no plan can be read and no matrix job ran, such as
        # a run whose plan job failed: not a subset of the matrix.
        "matrix": (
            "full"
            if set(plan if plan is not None else targets) >= set(planned)
            else "unknown" if plan is None and not targets else "subset"
        ),
        "planned_targets": plan,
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
        # The commit the plan of a Tier 2 run froze, whatever its verdict.
        "planned_sha": (aggregate or {}).get("planned_sha"),
        "launcher": launchers[0] if launchers else None,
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


def listed_runs(
    gh, repo, path, params, now
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """The runs of the workflow at `path` that GitHub lists, newest first: the
    first page, then the next pages while their runs are younger than
    TRACK_DAYS, so that a run left for later is still read once newer runs
    pushed it off the first page. TransientError when a page cannot be read,
    or when that window holds more than MAX_PAGES pages: the runs it holds
    beyond them are not known, and must not be taken for none. Only an HTTP
    404 of the first page means that the workflow has no runs yet: once the
    first page was read, any error of a later one is a failed read."""
    cutoff = now - timedelta(days=TRACK_DAYS)
    url = f"/repos/{repo}/actions/workflows/{urllib.parse.quote(Path(path).name)}/runs"
    out, seen = [], set()
    for page in range(1, MAX_PAGES + 1):
        try:
            runs = gh.get(url, **params, page=page).get("workflow_runs", [])
        except urllib.error.HTTPError as error:
            if page == 1:
                raise
            if error.code in (401, 403):
                raise AccessError(
                    f"cannot read page {page} of the runs of {path}: HTTP {error.code}"
                ) from error
            raise TransientError(
                f"page {page} of the run listing not read: HTTP {error.code}"
            ) from error
        new = [run for run in runs if run.get("id") not in seen]
        seen.update(run.get("id") for run in new)
        if page > 1:
            # Beyond the first page, only the runs that may still wait.
            new = [
                run
                for run in new
                if (moment(run.get("created_at")) or cutoff) > cutoff
            ]
        out += new
        oldest = moment(runs[-1].get("created_at")) if runs else None
        if (
            len(runs) < params["per_page"]
            or not new  # nothing unseen, or nothing young enough: the end
            or oldest is None
            or oldest <= cutoff
        ):
            return out
    raise TransientError(
        f"more than {MAX_PAGES} pages of runs younger than {TRACK_DAYS} days"
    )


def attempt_of(gh, repo, run, attempt):
    """GitHub's description of an earlier attempt of `run`, with its own
    conclusion and times. TransientError while it cannot be read; AccessError
    when the read is refused."""
    try:
        found = gh.get(f"/repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}")
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise AccessError(
                f"cannot read attempt {attempt} of run {run['id']}: HTTP {error.code}"
            ) from error
        raise TransientError(
            f"attempt {attempt} of the run not served: HTTP {error.code}"
        ) from error
    if (
        not isinstance(found, dict)
        or found.get("id") != run["id"]
        or (found.get("run_attempt") or 1) != attempt
        or found.get("status", "completed") != "completed"
    ):
        raise TransientError(f"attempt {attempt} of the run not described yet")
    # The listing names the workflow path and repository of the run: the
    # same for every attempt.
    for field in ("path", "repository"):
        found.setdefault(field, run.get(field))
    return found


def run_page(run):
    "The Actions page of a run, without the attempt an attempt's URL names."
    return re.sub(r"/attempts/\d+$", "", str(run.get("html_url") or ""))


def collect_attempt(
    gh, repo, source, run, attempt, now
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """("record", record) of one attempt of a listed `run`, of `source`
    (tier, workflow path); ("skipped", why) for a run of an earlier
    implementation; ("deferred", what) while its evidence, or GitHub's
    description of that attempt, cannot be read yet."""
    tier, path = source
    key = f"{repo}#{run['id']}.{attempt}"
    about = run if attempt == (run.get("run_attempt") or 1) else None
    try:
        if about is None:
            about = attempt_of(gh, repo, run, attempt)
        return "record", collect_run(
            gh, repo, about, tier, path, now, run.get("run_attempt") or 1
        )
    except LegacyRun as error:
        print(f"warning: run {key} of an earlier implementation"
              f" not recorded: {error}", file=sys.stderr)
        return "skipped", {"key": key, "url": run.get("html_url"), "reason": str(error)}
    except TransientError as error:
        print(f"warning: run {key} left for later: {error}", file=sys.stderr)
        about = about or {}
        return "deferred", {
            "key": key,
            "tier": tier,
            "run_id": run["id"],
            "attempt": attempt,
            "trigger": trigger(run.get("event")),
            # GitHub's conclusion of this attempt; None while even that
            # could not be read.
            "conclusion": about.get("conclusion"),
            "created_at": run.get("created_at"),
            "url": about.get("html_url") or run.get("html_url"),
            "reason": str(error),
        }


def collect(
    gh, repo, sources, history, since=None, max_runs=30, now=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """Add the completed runs of `sources` missing from `history`, and the
    earlier attempts of those runs it misses. `max_runs` is the page size of
    the run listing, which is read over the tracking window.

    Returns {"added": count, "deferred": runs left for later, with why,
    "unlisted": sources whose runs could not be listed, "skipped": runs of
    an earlier implementation, not recorded}.
    """
    now = now or datetime.now(timezone.utc)
    known = {record["key"] for record in history["runs"]}
    added, deferred, unlisted, skipped = 0, [], [], []
    for spec in sources:
        tier, path, branch = parse_source(spec)
        params = {"status": "completed", "per_page": max_runs}
        if branch:
            params["branch"] = branch
        if since:
            params["created"] = f">={since}"
        try:
            runs = listed_runs(gh, repo, path, params, now)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            print(f"warning: no workflow {path} in {repo} yet", file=sys.stderr)
            continue
        except TransientError as error:
            print(f"::error::runs of {path} not listed: {error}", file=sys.stderr)
            unlisted.append(spec)
            continue
        for run in runs:
            if run.get("path", path).split("@")[0] != path:
                continue  # same file name in another directory: not ours
            if run.get("repository", {}).get("full_name", repo) != repo:
                continue
            # The earlier attempts first: GitHub lists only the latest one.
            for attempt in range(1, (run.get("run_attempt") or 1) + 1):
                if f"{repo}#{run['id']}.{attempt}" in known:
                    continue
                kind, found = collect_attempt(gh, repo, (tier, path), run, attempt, now)
                if kind == "skipped":
                    skipped.append(found)
                elif kind == "deferred":
                    deferred.append(found)
                else:
                    history["runs"].append(found)
                    known.add(found["key"])
                    added += 1
    history["runs"].sort(
        key=lambda r: (r.get("created_at") or "", r["key"]), reverse=True
    )
    if added:
        # Only when runs were added: collecting the same runs again leaves the
        # history as it was, byte for byte, so that nothing is committed.
        history["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {
        "added": added,
        "deferred": deferred,
        "unlisted": unlisted,
        "skipped": skipped,
    }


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

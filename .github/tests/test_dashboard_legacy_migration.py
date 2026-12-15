#!/usr/bin/env python3
# Copyright 2026 OpenHW Group
# SPDX-License-Identifier: Apache-2.0
"""Offline migration checks: mocked gh, real collectors/generators, no CI runs."""

import copy
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/scripts/dashboard_legacy_migration.py"
REFERENCE = Path(os.environ.get("CVA6_DASHBOARD_REFERENCE", ROOT / "candidate-dashboard-source"))
spec = importlib.util.spec_from_file_location("migration", SCRIPT)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)
NEW_SHA = "a" * 40
FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['FAKE_GH_LOG'], 'a') as stream:
    stream.write(json.dumps(args) + '\n')
endpoint = next((arg for arg in args if arg.startswith(('repos/', '/repos/'))), '')
if '/git/ref/' in endpoint:
    print(os.environ['FAKE_SHA'])
elif '/contents/' in endpoint:
    print('{}')
elif '/dispatches' in endpoint:
    pass
elif '/workflows/' in endpoint and '/runs?' in endpoint:
    print(json.dumps({'workflow_runs': json.loads(os.environ['FAKE_RUNS'])}))
elif '/jobs?' in endpoint:
    print(json.dumps({'jobs': [{'name': 'RV32 Tier2 cv32a60x_axi / base-rv32-p', 'conclusion': 'success'}]}))
elif '/artifacts?' in endpoint:
    print(json.dumps({'artifacts': []}))
else:
    raise SystemExit('unexpected gh endpoint: ' + endpoint)
'''


def run_record(identifier, branch, sha=migration.LEGACY_SHA):
    return {"id": identifier, "head_branch": branch, "head_sha": sha[:8],
            "head_sha_full": sha, "event": "workflow_dispatch", "status": "completed",
            "conclusion": "success", "run_number": identifier,
            "created_at": f"2026-10-09T00:{identifier % 60:02d}:00Z",
            "html_url": f"https://github.com/AlexChenIC/cva6/actions/runs/{identifier}",
            "total_jobs": 1, "passed_jobs": 1, "failed_jobs": 0, "skipped_jobs": 0,
            "duration_seconds": 0,
            "environment": {"available": False},
            "jobs": [{"config": "cv32a60x_axi", "testcase": "base-rv32-p",
                      "conclusion": "success"}]}


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


LAUNCHER = ".github/workflows/fork-only-cook-stage2-nightly.yml"
PUBLISHER = "fork-only-master-candidate-dashboard-overlay.yml"
LEGACY_BRANCHES = {"gh-pages": "legacy-data", "gh-pages-cva6-tier-dashboard-data": "tier-data",
                   "gh-pages-master-candidate-dashboard-data": "master-candidate-data"}


def step(job, name):
    return next(s for s in workflow(PUBLISHER)["jobs"][job]["steps"] if s.get("name") == name)


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@localhost", *args],
                   cwd=cwd, check=True, capture_output=True)


def legacy_history(root, runs=None):
    "Data directories shaped like the published data branches."
    runs = runs if runs is not None else [run_record(1, migration.DEVELOPMENT_BRANCH)]
    for dataset, names in migration.REQUIRED.items():
        directory = root / dataset
        directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            body = runs if name.startswith("runs_") else {"repo": "AlexChenIC/cva6"}
            (directory / name).write_text(json.dumps(body))


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.log = self.directory / "gh.log"
        fake = self.directory / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)
        self.environment = {**os.environ, "PATH": f"{self.directory}:{os.environ['PATH']}",
                            "FAKE_GH_LOG": str(self.log), "FAKE_SHA": migration.LEGACY_SHA,
                            "GITHUB_REPOSITORY": "AlexChenIC/cva6",
                            "GITHUB_STEP_SUMMARY": str(self.directory / "summary")}

    def write_runs(self, directory, runs, name="runs_tier2.json"):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(json.dumps(runs))

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_nightly_dispatches_only_the_frozen_legacy_target(self):
        wf = workflow("fork-only-master-candidate-tier2-nightly.yml")
        self.assertEqual(wf["env"]["TIER_BRANCH"], migration.LEGACY_BRANCH)
        self.assertEqual(wf["env"]["LEGACY_SHA"], migration.LEGACY_SHA)
        steps = wf["jobs"]["dispatch"]["steps"]
        script = "\n".join(step["run"] for step in steps)
        env = {**self.environment, **wf["env"]}
        result = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        posts = [call for call in self.calls() if "POST" in call]
        self.assertEqual(len(posts), 1)
        self.assertIn(f"ref={migration.LEGACY_BRANCH}", posts[0])
        self.log.unlink()
        result = subprocess.run(["bash", "-euo", "pipefail", "-c", script],
                                env={**env, "FAKE_SHA": NEW_SHA}, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any("POST" in call for call in self.calls()))

    def test_dashboard_event_gate_rejects_new_source_and_moved_legacy(self):
        wf = workflow("fork-only-master-candidate-dashboard-overlay.yml")
        trigger = wf["on"]["workflow_run"]
        # The frozen legacy branch, and master for the Stage 2 nightly launcher.
        self.assertEqual(trigger["branches"], [migration.LEGACY_BRANCH, "master"])
        self.assertEqual(set(trigger["workflows"]),
                         {"openhw-cva6-ci-tier1", "openhw-cva6-ci-tier2", "fork-only-cook-stage2-nightly"})
        self.assertEqual(wf["env"]["DASHBOARD_SOURCE_SHA"], migration.DASHBOARD_SOURCE_SHA)
        for job in ("stage2-site", "build"):
            expression = wf["jobs"][job]["if"].replace("&&", "and").replace("||", "or")
            def accepted(branch, sha, event="workflow_run", path=".github/workflows/openhw-cva6-ci-tier2.yml"):
                run = SimpleNamespace(head_branch=branch, head_sha=sha, path=path)
                github = SimpleNamespace(repository="AlexChenIC/cva6", event_name=event,
                                         event=SimpleNamespace(workflow_run=run))
                return eval(expression, {"__builtins__": {}}, {"github": github})
            with self.subTest(job=job):
                self.assertTrue(accepted(migration.LEGACY_BRANCH, migration.LEGACY_SHA))
                self.assertFalse(accepted(migration.DEVELOPMENT_BRANCH, migration.LEGACY_SHA))
                self.assertFalse(accepted(migration.DEVELOPMENT_BRANCH, NEW_SHA))
                self.assertFalse(accepted(migration.LEGACY_BRANCH, NEW_SHA))
                self.assertFalse(accepted("master", NEW_SHA))
                self.assertTrue(accepted("master", NEW_SHA, path=LAUNCHER))
                self.assertTrue(accepted("master", NEW_SHA, "schedule"))
        self.assertEqual(wf["concurrency"]["cancel-in-progress"], "false")

    def test_real_pinned_collector_preserves_history_beyond_50_records(self):
        history = self.directory / "history"
        old = [run_record(i, migration.DEVELOPMENT_BRANCH) for i in range(1, 61)]
        self.write_runs(history, old)
        fresh = run_record(90001, migration.LEGACY_BRANCH)
        foreign = run_record(90002, migration.DEVELOPMENT_BRANCH, NEW_SHA)
        # GitHub's API returns the full SHA in head_sha (stored data uses a short SHA).
        fresh["head_sha"] = fresh["head_sha_full"]
        foreign["head_sha"] = foreign["head_sha_full"]
        env = {**self.environment, "FAKE_RUNS": json.dumps([fresh, foreign])}
        command = [sys.executable, str(SCRIPT), "collect", "--collector",
                   str(REFERENCE / ".github/scripts/dashboard_tiers/collect_data.py"),
                   "--repo", "AlexChenIC/cva6", "--history-dir", str(history),
                   "--fetch-count", "20", "--branch", migration.LEGACY_BRANCH,
                   "--expected-sha", migration.LEGACY_SHA]
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        stored = {run["id"]: run for run in migration.read_runs(history / "runs_tier2.json")}
        self.assertEqual(len(stored), 61)
        for run in old:
            self.assertEqual(stored[run["id"]], run)
        self.assertEqual(stored[90001]["head_branch"], migration.LEGACY_BRANCH)
        self.assertEqual(stored[90001]["head_sha_full"], migration.LEGACY_SHA)
        self.assertNotIn(90002, stored)
        self.assertTrue(any("branch=jchen%2Fpr3480-legacy-ci-e7-20261009" in " ".join(call)
                            for call in self.calls()))
        before = (history / "runs_tier2.json").read_bytes()
        moved = run_record(90003, migration.LEGACY_BRANCH, NEW_SHA)
        moved["head_sha"] = NEW_SHA
        result = subprocess.run(command, env={**env, "FAKE_RUNS": json.dumps([
            moved])}, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((history / "runs_tier2.json").read_bytes(), before)

    def test_persistence_keeps_records_added_after_build_snapshot(self):
        current = self.directory / "current"
        snapshot = self.directory / "snapshot"
        original = run_record(1, migration.DEVELOPMENT_BRANCH)
        late = run_record(2, "master", NEW_SHA)
        fresh = run_record(3, migration.LEGACY_BRANCH)
        self.write_runs(current, [original, late])
        (current / "unrelated.txt").write_text("keep")
        self.write_runs(snapshot, [original, fresh])
        migration.merge_directory(snapshot, current)
        self.assertEqual({run["id"] for run in migration.read_runs(current / "runs_tier2.json")}, {1, 2, 3})
        self.assertEqual((current / "unrelated.txt").read_text(), "keep")
        with self.assertRaises(ValueError):
            migration.merge_history([original], [run_record(1, migration.LEGACY_BRANCH)])
        (current / "runs_tier2.json").write_text("broken JSON")
        with self.assertRaises(json.JSONDecodeError):
            migration.merge_directory(snapshot, current)
        self.assertEqual((current / "runs_tier2.json").read_text(), "broken JSON")

    def test_real_generators_separate_summary_from_full_history(self):
        history, views, site = [self.directory / name for name in ("history", "views", "site")]
        runs = [run_record(1, migration.LEGACY_BRANCH), run_record(2, migration.DEVELOPMENT_BRANCH),
                run_record(3, migration.DEVELOPMENT_BRANCH, NEW_SHA),
                run_record(4, migration.LEGACY_BRANCH, NEW_SHA), run_record(5, "master", NEW_SHA)]
        short = run_record(6, migration.DEVELOPMENT_BRANCH)
        short.pop("head_sha_full")
        runs.append(short)
        for run in runs[2:]:
            run["jobs"][0]["testcase"] = "NEW_OR_UNVERIFIED_SUITE"
        for dataset in migration.DATASETS:
            self.write_runs(history / dataset, runs)
        original = copy.deepcopy(runs)
        migration.prepare_views(history, views)
        self.assertEqual({run["id"] for run in migration.read_runs(views / "master-candidate-data/runs_tier2.json")}, {1})
        for dataset in migration.DATASETS[:2]:
            self.assertEqual({run["id"] for run in migration.read_runs(views / dataset / "runs_tier2.json")}, {5})
        generators = [ROOT / ".github/scripts/dashboard/generate_dashboard.py",
                      ROOT / ".github/scripts/dashboard_tiers/generate_dashboard.py",
                      REFERENCE / ".github/scripts/dashboard_tiers/generate_dashboard.py"]
        for generator, dataset, output in zip(generators, migration.DATASETS, (site, site / "tier", site / "master_candidate")):
            result = subprocess.run([sys.executable, str(generator), "--data-dir", str(views / dataset),
                                     "--output-dir", str(output), "--repo", "AlexChenIC/cva6"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        migration.label_site(site, history, "AlexChenIC/cva6", NEW_SHA)
        candidate = (site / "master_candidate/index.html").read_text()
        self.assertIn("CVA6 legacy e7 Cook CI Dashboard", candidate)
        self.assertNotIn("NEW_OR_UNVERIFIED_SUITE", candidate)
        self.assertIn(migration.LEGACY_BRANCH, candidate)
        self.assertIn(migration.DEVELOPMENT_BRANCH, candidate)
        self.assertIn("legacy PASS does not validate this SHA", candidate)
        self.assertIn(NEW_SHA, candidate)
        archive = (site / "master_candidate/history.html").read_text()
        self.assertIn(NEW_SHA, archive)
        self.assertIn(migration.DEVELOPMENT_BRANCH, archive)
        for dataset in migration.DATASETS:
            stored = migration.read_runs(history / dataset / "runs_tier2.json")
            self.assertEqual(stored, original)
        scope = json.loads((history / "master-candidate-data/legacy_scope.json").read_text())
        self.assertEqual(scope["run_counts"]["runs_tier2"], {"legacy": 1, "original_branch_e7": 1})

    def test_historical_pass_does_not_claim_migrated_scheduler_validation(self):
        history = self.directory / "history"
        site = self.directory / "site"
        for dataset, relative in zip(migration.DATASETS, ("", "tier", "master_candidate")):
            self.write_runs(history / dataset, [run_record(1, migration.DEVELOPMENT_BRANCH)])
            (site / relative).mkdir(parents=True, exist_ok=True)
            (site / relative / "index.html").write_text("<html><body>historical PASS</body></html>")
        migration.label_site(site, history, "AlexChenIC/cva6", NEW_SHA)
        self.assertIn("No completed legacy-branch run has been collected", (site / "master_candidate/index.html").read_text())

    def test_first_legacy_setup_failure_cannot_borrow_original_branch_pass_matrix(self):
        history, views, site = [self.directory / name for name in ("history", "views", "site")]
        old_pass = run_record(1, migration.DEVELOPMENT_BRANCH)
        failure = run_record(2, migration.LEGACY_BRANCH)
        failure.update(conclusion="failure", jobs=[], total_jobs=0, passed_jobs=0)
        for dataset in migration.DATASETS:
            self.write_runs(history / dataset, [failure, old_pass])
        migration.prepare_views(history, views)
        result = subprocess.run([sys.executable, str(REFERENCE / ".github/scripts/dashboard_tiers/generate_dashboard.py"),
                                 "--data-dir", str(views / "master-candidate-data"), "--output-dir", str(site)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("base-rv32-p", (site / "index.html").read_text())
        self.assertEqual(migration.read_runs(history / "master-candidate-data/runs_tier2.json"), [failure, old_pass])


class RestoreTest(unittest.TestCase):
    "No published history may be skipped, emptied or created again from nothing."

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_verify_accepts_the_published_shape(self):
        legacy_history(self.directory)
        self.assertEqual(migration.verify_history(self.directory), [])

    def test_verify_refuses_what_cannot_be_published(self):
        cases = {
            "missing": lambda d: (d / "tier-data/runs_tier2.json").unlink(),
            "corrupt": lambda d: (d / "legacy-data/runs_ci.json").write_text("[{"),
            "duplicate": lambda d: (d / "legacy-data/runs_ci.json").write_text(
                json.dumps([run_record(1, "master")] * 2)),
            "metadata": lambda d: (d / "master-candidate-data/metadata.json").write_text("[]"),
            "thales": lambda d: (d / "master-candidate-data/thales_reference.json").write_text("{"),
        }
        for name, damage in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as root:
                legacy_history(Path(root))
                damage(Path(root))
                self.assertEqual(len(migration.verify_history(Path(root))), 1)
        with tempfile.TemporaryDirectory() as root:
            legacy_history(Path(root), runs=[])
            self.assertEqual(len(migration.verify_history(Path(root))), 3)
        result = subprocess.run([sys.executable, str(SCRIPT), "verify", "--history-root",
                                 str(self.directory)], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("::error::Restored dashboard data: legacy-data: missing", result.stdout)

    def fork(self, skip=(), damage=None):
        "A bare origin with the three data branches and a checkout of its master."
        origin, seed, checkout = (self.directory / n for n in ("origin.git", "seed", "checkout"))
        git("init", "-q", "--bare", "-b", "master", str(origin), cwd=self.directory)
        git("init", "-q", "-b", "master", str(seed), cwd=self.directory)
        (seed / "README.md").write_text("master\n")
        git("add", ".", cwd=seed)
        git("commit", "-qm", "master", cwd=seed)
        git("push", "-q", str(origin), "master", cwd=seed)
        legacy_history(self.directory / "histories")
        for branch, dataset in LEGACY_BRANCHES.items():
            if branch in skip:
                continue
            git("checkout", "-q", "--orphan", branch, cwd=seed)
            git("rm", "-rqf", ".", cwd=seed)
            shutil.copytree(self.directory / "histories" / dataset, seed / "data")
            if damage:
                damage(branch, seed / "data")
            git("add", ".", cwd=seed)
            git("commit", "-qm", branch, cwd=seed)
            git("push", "-q", str(origin), branch, cwd=seed)
        git("clone", "-q", "--depth", "1", f"file://{origin}", str(checkout), cwd=self.directory)
        return checkout

    def run_step(self, job, name, checkout, env=None):
        script = re.sub(r"/tmp\b", f"{self.directory}/tmp", step(job, name)["run"])
        script = script.replace("python3 .github/scripts/dashboard_legacy_migration.py",
                                f'"{sys.executable}" "{SCRIPT}"')
        (self.directory / "tmp").mkdir(exist_ok=True)
        return subprocess.run(["bash", "-e", "-c", script], cwd=checkout, capture_output=True, text=True,
                              env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", **(env or {})})

    def test_restore_reads_every_branch_or_stops(self):
        result = self.run_step("build", "Restore published dashboard data", self.fork())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(migration.verify_history(self.directory / "tmp"), [])

    def test_restore_stops_on_an_absent_branch(self):
        checkout = self.fork(skip={"gh-pages-cva6-tier-dashboard-data"})
        result = self.run_step("build", "Restore published dashboard data", checkout)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.directory / "tmp/tier-data/runs_tier1.json").exists())

    def test_restore_stops_on_an_unreachable_origin(self):
        checkout = self.fork()
        git("remote", "set-url", "origin", str(self.directory / "gone.git"), cwd=checkout)
        result = self.run_step("build", "Restore published dashboard data", checkout)
        self.assertNotEqual(result.returncode, 0)

    def test_restore_stops_on_a_missing_or_corrupt_file(self):
        def missing(branch, data):
            if branch == "gh-pages-master-candidate-dashboard-data":
                (data / "thales_reference.json").unlink()

        def corrupt(branch, data):
            if branch == "gh-pages":
                (data / "runs_ci.json").write_text("not json")

        for damage in (missing, corrupt):
            with self.subTest(damage.__name__):
                shutil.rmtree(self.directory)
                self.directory.mkdir()
                result = self.run_step("build", "Restore published dashboard data", self.fork(damage=damage))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::Restored dashboard data", result.stdout)

    def test_persist_never_creates_a_legacy_branch_again(self):
        checkout = self.fork(skip={"gh-pages"})
        (checkout / ".github/scripts").mkdir(parents=True)
        shutil.copy(SCRIPT, checkout / ".github/scripts")
        result = self.run_step("persist-data", "Prepare data branch", checkout,
                               {"DATA_BRANCH": "gh-pages", "DATA_LABEL": "Legacy dashboard"})
        self.assertNotEqual(result.returncode, 0)
        head = subprocess.run(["git", "symbolic-ref", "HEAD"], cwd=checkout, capture_output=True, text=True)
        self.assertEqual(head.stdout.strip(), "refs/heads/master")


class PublicationOrderTest(unittest.TestCase):
    "Pages goes live only after every history it shows is saved."

    def setUp(self):
        self.jobs = workflow(PUBLISHER)["jobs"]

    def needs(self, job):
        value = self.jobs[job].get("needs", [])
        return [value] if isinstance(value, str) else list(value)

    def ancestors(self, job):
        found, todo = set(), self.needs(job)
        while todo:
            parent = todo.pop()
            if parent not in found:
                found.add(parent)
                todo += self.needs(parent)
        return found

    def test_deploy_waits_for_both_persist_jobs(self):
        self.assertTrue({"build", "persist-data", "persist-stage2-data"} <= self.ancestors("deploy"))
        for job in ("persist-data", "persist-stage2-data"):
            self.assertNotIn("deploy", self.ancestors(job))
        self.assertIn("stage2-site", self.ancestors("persist-stage2-data"))
        for name, job in self.jobs.items():
            self.assertNotIn("always()", job.get("if", ""), name)
            self.assertNotIn("failure()", job.get("if", ""), name)
            self.assertNotIn("continue-on-error", job, name)
            for each in job.get("steps", []):
                self.assertNotIn("continue-on-error", each, f"{name}: {each.get('name')}")

    def test_no_legacy_history_is_skipped_or_started_again(self):
        restore = step("build", "Restore published dashboard data")["run"]
        self.assertNotIn("ls-remote", restore)
        self.assertNotIn("if ", restore)
        self.assertIn("verify --history-root /tmp", restore)
        for branch in LEGACY_BRANCHES:
            self.assertIn(f"restore {branch} ", restore)
        for each in self.jobs["persist-data"]["steps"]:
            self.assertNotIn("--orphan", each.get("run", ""))
            self.assertNotIn("ls-remote", each.get("run", ""))

    def test_stage2_persists_the_deployed_history(self):
        add = step("build", "Add the Stage 2 site under /stage2/")
        self.assertEqual(self.jobs["build"]["outputs"]["stage2-history-sha256"],
                         "${{ steps.%s.outputs.history-sha256 }}" % add["id"])
        commit = step("persist-stage2-data", "Commit the Stage 2 history")
        self.assertEqual(commit["env"]["HISTORY_SHA256"], "${{ needs.build.outputs.stage2-history-sha256 }}")
        self.assertIn('"$actual" != "$HISTORY_SHA256"', commit["run"])
        self.assertIn('"$remote" != "$BASE"', commit["run"])
        self.assertNotIn("--force", commit["run"])
        self.assertNotIn("+HEAD", commit["run"])

    # Separate reviewed versions. Never infer the expected identity from the
    # workflow under test. Pin changes require review of this file as well.
    LAUNCHER_DUT = "ba37a75fe0d1b8eeea8af00d10c42f663fd4fd56"
    DISPLAY_VERSION = "0869f1a441bfe0439c417b0710a512b7b3c51c1e"

    def check_stage2_versions(self, jobs, launcher):
        self.assertNotEqual(self.DISPLAY_VERSION, self.LAUNCHER_DUT)
        for expected in (self.LAUNCHER_DUT, self.DISPLAY_VERSION):
            self.assertRegex(expected, r"^[0-9a-f]{40}\Z")
        root = "AlexChenIC/cva6/.github/workflows/"
        self.assertEqual(launcher["uses"], root + "cook-tier2-regression.yml@" + self.LAUNCHER_DUT)
        self.assertEqual(launcher["with"]["ref"], self.LAUNCHER_DUT)
        site = jobs["stage2-site"]
        self.assertEqual(site["uses"], root + "cook-ci-dashboard.yml@" + self.DISPLAY_VERSION)
        self.assertEqual(site["with"]["ref"], self.DISPLAY_VERSION)
        checks = [s for s in jobs["persist-stage2-data"]["steps"]
                  if s.get("with", {}).get("path") == "stage2-code"]
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["uses"], "actions/checkout@v7")
        self.assertNotIn("repository", checks[0]["with"])
        self.assertEqual(checks[0]["with"]["persist-credentials"], "false")
        self.assertEqual(checks[0]["with"]["ref"], self.DISPLAY_VERSION)
        self.assertEqual(site["with"]["history-branch"], "gh-pages-cook-stage2-data")
        self.assertEqual(site["with"]["manual-snapshot"], "true")
        self.assertEqual(site["with"]["sources"].split(), [
            "tier1:.github/workflows/cook-tier-ci-regression.yml@jchen/ci/stage2-p01-tier2-regression",
            "tier2:.github/workflows/cook-tier2-regression.yml@jchen/ci/stage2-p01-tier2-regression",
            "tier1:.github/workflows/cook-tier-ci-regression.yml@jchen/ci/stage2-p02-dashboard",
            "tier2:.github/workflows/cook-tier2-regression.yml@jchen/ci/stage2-p02-dashboard",
            "tier2:.github/workflows/fork-only-cook-stage2-nightly.yml@master",
        ])

    def test_stage2_code_is_one_full_commit(self):
        launcher = workflow("fork-only-cook-stage2-nightly.yml")["jobs"]["tier2"]
        self.check_stage2_versions(self.jobs, launcher)

    def test_each_pin_and_both_reviewed_identities(self):
        launcher = workflow("fork-only-cook-stage2-nightly.yml")["jobs"]["tier2"]
        for position in range(7):
            for wrong in ("master", "a" * 39, "C" * 40, "a" * 40,
                          self.LAUNCHER_DUT if position in (2, 3, 4, 6) else self.DISPLAY_VERSION):
                ops, run = copy.deepcopy(self.jobs), copy.deepcopy(launcher)
                site = ops["stage2-site"]
                checkout = next(s["with"] for s in ops["persist-stage2-data"]["steps"]
                                if s.get("with", {}).get("path") == "stage2-code")
                if position in (0, 5):
                    run["uses"] = run["uses"].split("@")[0] + "@" + wrong
                if position in (1, 5):
                    run["with"]["ref"] = wrong
                if position in (2, 6):
                    site["uses"] = site["uses"].split("@")[0] + "@" + wrong
                if position in (3, 6):
                    site["with"]["ref"] = wrong
                if position in (4, 6):
                    checkout["ref"] = wrong
                with self.subTest(position=position, value=wrong), self.assertRaises(AssertionError):
                    self.check_stage2_versions(ops, run)

    def test_stage2_foreign_repository_or_duplicate_checkout(self):
        launcher = workflow("fork-only-cook-stage2-nightly.yml")["jobs"]["tier2"]
        for mutation in ("repo", "duplicate", "workflow", "version-swap", "sources", "switch"):
            ops = copy.deepcopy(self.jobs)
            steps = ops["persist-stage2-data"]["steps"]
            c = next(s for s in steps if s.get("with", {}).get("path") == "stage2-code")
            if mutation == "sources":
                ops["stage2-site"]["with"]["sources"] += " tier2:.github/workflows/cook-axi24-hello.yml@master"
            elif mutation == "switch":
                del ops["stage2-site"]["with"]["manual-snapshot"]
            elif mutation == "repo":
                c["with"]["repository"] = "other/repo"
            elif mutation == "duplicate":
                steps.append(copy.deepcopy(c))
            elif mutation == "workflow":
                ops["stage2-site"]["uses"] = "other/repo/workflow.yml@" + self.DISPLAY_VERSION
            else:
                ops["stage2-site"]["uses"] = launcher["uses"]
            with self.subTest(mutation=mutation), self.assertRaises((AssertionError, KeyError)):
                self.check_stage2_versions(ops, launcher)


if __name__ == "__main__":
    unittest.main()

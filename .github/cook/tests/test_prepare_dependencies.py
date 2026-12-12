# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""prepare_dependencies.py: a dependency counts only once it is checked.

Local Git repositories stand for the remote ones and fakes for Cook: nothing
is fetched from a network here.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
import prepare_dependencies as pd

GIT = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
PATCHED = {"verif/core-v-verif": True, "core/cache_subsystem/hpdcache": True}


def git(directory, *args):
    return subprocess.run(
        [*GIT, *args], cwd=directory, check=True, capture_output=True, text=True
    ).stdout.strip()


def tree_digest(path):
    """{relative path: what it is} of `path` and all under it, .git included,
    without following symbolic links: a file's mode, mtime and SHA-256, a
    directory's mode and mtime, a link's target. Equal digests: nothing was
    written, removed, added or renamed."""
    path = Path(path)
    digest = {}

    def entry(item, name):
        status = item.lstat()
        if stat.S_ISLNK(status.st_mode):
            digest[name] = ("link", os.readlink(item))
        elif stat.S_ISDIR(status.st_mode):
            digest[name] = ("dir", stat.S_IMODE(status.st_mode), status.st_mtime_ns)
        else:
            content = hashlib.sha256(item.read_bytes()).hexdigest()
            digest[name] = (
                "file",
                stat.S_IMODE(status.st_mode),
                status.st_mtime_ns,
                content,
            )

    entry(path, ".")
    if path.is_dir() and not path.is_symlink():
        for directory, dirs, files in os.walk(path):
            for name in dirs + files:
                item = Path(directory) / name
                entry(item, item.relative_to(path).as_posix())
    return digest


@contextlib.contextmanager
def no_removal():
    """Refuse, and record, every removal or rename made through Python while
    the block runs: the list of calls, which must stay empty."""
    calls = []

    def refuse(name):
        def call(*args, **kwargs):
            calls.append((name, args, kwargs))
            raise AssertionError(f"{name} called with {args}")

        return call

    with contextlib.ExitStack() as stack:
        for module, name in (
            (shutil, "rmtree"),
            (shutil, "move"),
            (os, "remove"),
            (os, "unlink"),
            (os, "rmdir"),
            (os, "removedirs"),
            (os, "rename"),
            (os, "renames"),
            (os, "replace"),
        ):
            stack.enter_context(
                mock.patch.object(module, name, refuse(f"{module.__name__}.{name}"))
            )
        yield calls


def recorded(fx, act, seen, result=None):
    """A fake clone attempt that runs act(fx), then keeps in `seen` the digest
    of what is at the destination and, when act() returns a path, of what is
    there. It returns `result`, or what act() returned when that is None."""

    def attempt():
        returned = act(fx)
        seen["here"] = tree_digest(fx.destination)
        linked = returned if isinstance(returned, Path) else None
        seen["linked"] = linked, linked and tree_digest(linked)
        return returned if result is None else result

    return attempt


class Fixture:
    """A tree with its dependencies.yml: `dep` pinned on the first commit of
    a local repository, with one patch; `other` never needed."""

    def __init__(self, root):
        self.root = root
        self.upstream = root.parent / f"{root.name}-upstream"
        self.upstream.mkdir()
        git(self.upstream, "init", "-q")
        (self.upstream / "file.txt").write_text("one\n")
        git(self.upstream, "add", "file.txt")
        git(self.upstream, "commit", "-q", "-m", "one")
        self.pinned = git(self.upstream, "rev-parse", "HEAD")
        (self.upstream / "file.txt").write_text("two\n")
        git(self.upstream, "commit", "-q", "-am", "two")
        self.later = git(self.upstream, "rev-parse", "HEAD")
        patch = root / "patches" / "dep.patch"
        patch.parent.mkdir(parents=True)
        patch.write_text(
            "--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-one\n+one, patched\n"
        )
        config = {
            "submodule_patches": {"verif/core-v-verif": {"patches": []}},
            "dep": {
                "repo": str(self.upstream),
                "commit": self.pinned,
                "destination": "tools/dep",
                "patches": ["patches/dep.patch"],
            },
            "other": {
                "repo": "https://example.invalid/other.git",
                "commit": "f" * 40,
                "destination": "tools/other",
                "patches": [],
            },
        }
        path = root / "flows" / "repo_config" / "dependencies.yml"
        path.parent.mkdir(parents=True)
        path.write_text(yaml.safe_dump(config))
        self.calls = []
        self.pauses = []

    @property
    def destination(self):
        return self.root / "tools" / "dep"

    def clone(self, commit=None, patch=True):
        "Clone and patch `dep` as Cook would; return like cook_clone."
        subprocess.run(
            ["git", "clone", "-q", str(self.upstream), str(self.destination)],
            check=True,
            capture_output=True,
        )
        git(self.destination, "checkout", "-q", commit or self.pinned)
        if patch:
            git(self.destination, "apply", str(self.root / "patches" / "dep.patch"))
        return 0, False

    def prepare(self, selection, clones, **kwargs):
        "Run prepare() with the clone attempts `clones`, one callable each."
        attempts = iter(clones)

        def clone(root, name, timeout, log):
            self.calls.append((name, timeout, self.destination.exists()))
            return next(attempts)()

        options = {
            "attempts": 3,
            "timeout": 5,
            "log": self.root / "prepare.log",
            "clone": clone,
            "patch": lambda root, log: True,
            "state": lambda root: dict(PATCHED),
            "pause": self.pauses.append,
        }
        options.update(kwargs)
        return pd.prepare(self.root, selection, **options)


class PrepareTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        root = self.tmp / "tree"
        root.mkdir()
        self.fx = Fixture(root)

    def tearDown(self):
        self._tmp.cleanup()

    def fresh(self, name):
        path = self.tmp / name
        path.mkdir()
        return path

    def test_none_clones_nothing_and_checks_the_patches(self):
        record = self.fx.prepare("none", [])
        self.assertEqual(record["status"], "ready", record["problems"])
        self.assertEqual(record["requested"], [])
        self.assertEqual(record["not_requested"], ["dep", "other"])
        self.assertEqual(record["submodule_patches"], PATCHED)
        self.assertEqual(self.fx.calls, [])

    def test_none_fails_when_a_submodule_is_not_patched(self):
        cases = {
            "cook failed": {"patch": lambda root, log: False},
            "not in place": {
                "state": lambda root: {**PATCHED, "verif/core-v-verif": False}
            },
            "nothing to check": {"state": lambda root: {}},
            "cook missing": {
                "patch": lambda root, log: (_ for _ in ()).throw(ImportError("no Cook"))
            },
        }
        for name, change in cases.items():
            with self.subTest(name):
                record = self.fx.prepare("none", [], **change)
                self.assertEqual(record["status"], "failed")
                self.assertTrue(record["problems"])

    def test_clone_logged_as_success_but_absent_is_retried_then_fails(self):
        # Nightly 48360086907: Cook said "Successfully cloned" after its
        # timeout, with no clone on disk.
        record = self.fx.prepare("dep", [lambda: (0, False)] * 3)
        self.assertEqual(record["status"], "failed")
        attempts = record["repos"]["dep"]["attempts"]
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all("no clone in tools/dep" in a["problems"] for a in attempts))
        self.assertEqual(self.fx.pauses, [30, 60])
        self.assertIn("dep: not prepared after 3 attempts", record["problems"])

    def test_timed_out_partial_clone_is_left_and_not_retried(self):
        # r01 and r02 removed the partial clone and retried: what a failed
        # attempt leaves cannot be told from another program's work.
        left = {}

        def partial():
            (self.fx.destination / "half").mkdir(parents=True)
            left.update(tree_digest(self.fx.destination))
            return None, True

        with no_removal() as removals:
            record = self.fx.prepare("dep", [partial, self.fx.clone])
        self.assertEqual(removals, [])
        self.assertEqual(record["status"], "failed")
        attempts = record["repos"]["dep"]["attempts"]
        self.assertEqual([a["timed_out"] for a in attempts], [True])
        self.assertEqual(attempts[0]["problems"][0], "timed out")
        # One attempt, on a free destination; no pause, no second attempt.
        self.assertEqual([call[2] for call in self.fx.calls], [False])
        self.assertEqual(self.fx.pauses, [])
        self.assertEqual(tree_digest(self.fx.destination), left)
        self.assertNotIn("head", record["repos"]["dep"])
        self.assertIn(
            "dep: tools/dep is taken after the failed attempt 1, by this attempt or"
            " by another program, which cannot be told apart: left as it is,"
            " nothing more tried; remove it by hand once nothing uses it",
            record["problems"],
        )

    def test_clone_of_another_commit_or_unpatched_fails(self):
        cases = {
            "other commit": lambda fx: fx.clone(commit=fx.later, patch=False),
            "unpatched": lambda fx: fx.clone(patch=False),
        }
        for name, clone in cases.items():
            with self.subTest(name):
                fx = Fixture(self.fresh(name.replace(" ", "-")))
                seen = {}
                with no_removal() as removals:
                    record = fx.prepare("dep", [recorded(fx, clone, seen)], attempts=1)
                self.assertEqual(removals, [])
                self.assertEqual(record["status"], "failed")
                problems = record["repos"]["dep"]["attempts"][0]["problems"]
                self.assertTrue(problems)
                # r01 and r02 removed the failed clone: it is left as the
                # attempt made it, with the reason.
                self.assertEqual(tree_digest(fx.destination), seen["here"])
                self.assertTrue(any("left as it is" in p for p in record["problems"]))

    def test_valid_clone_is_reused_and_invalid_one_left_untouched(self):
        # r01 replaced the invalid clone (status ready, not reused): a
        # directory that was there before is now refused and kept as it is.
        self.fx.clone()
        before = tree_digest(self.fx.destination)
        record = self.fx.prepare("dep", [])
        self.assertEqual(record["status"], "ready")
        self.assertTrue(record["repos"]["dep"]["reused"])
        self.assertEqual(tree_digest(self.fx.destination), before, "only read")
        git(self.fx.destination, "checkout", "-q", "--", "file.txt")
        before = tree_digest(self.fx.destination)
        record = self.fx.prepare("dep", [self.fx.clone])
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("reused", record["repos"]["dep"])
        self.assertEqual(self.fx.calls, [])
        self.assertEqual(tree_digest(self.fx.destination), before)
        self.assertIn("patch patches/dep.patch is not applied", record["problems"][0])
        self.assertTrue(any("left as it is" in p for p in record["problems"]))

    def test_existing_destinations_that_cannot_be_used_are_left_untouched(self):
        def plain(fx):
            fx.destination.mkdir(parents=True)
            (fx.destination / "sentinel.txt").write_text("not a clone\n")

        def local_work(fx):
            fx.clone()
            (fx.destination / "file.txt").write_text("local edit\n")
            (fx.destination / "notes.txt").write_text("untracked\n")
            (fx.destination / "staged.txt").write_text("staged\n")
            git(fx.destination, "add", "staged.txt")

        def other_commit(fx):
            fx.clone(commit=fx.later, patch=False)

        def link_to_a_valid_clone(fx):
            elsewhere = Fixture(self.fresh("elsewhere"))
            elsewhere.clone()
            fx.destination.parent.mkdir(parents=True)
            fx.destination.symlink_to(elsewhere.destination, target_is_directory=True)
            return elsewhere.destination

        def link_to_another_fixture(fx):
            elsewhere = self.fresh("another-fixture")
            (elsewhere / "sentinel.txt").write_text("another fixture\n")
            fx.destination.parent.mkdir(parents=True)
            fx.destination.symlink_to(elsewhere, target_is_directory=True)
            return elsewhere

        def dangling_link(fx):
            fx.destination.parent.mkdir(parents=True)
            fx.destination.symlink_to(fx.root / "nowhere")

        def a_file(fx):
            fx.destination.parent.mkdir(parents=True)
            fx.destination.write_text("a file\n")

        for setup in (
            plain,
            local_work,
            other_commit,
            link_to_a_valid_clone,
            link_to_another_fixture,
            dangling_link,
            a_file,
        ):
            with self.subTest(setup.__name__):
                fx = Fixture(self.fresh(setup.__name__))
                linked = setup(fx)
                before = tree_digest(fx.destination)
                linked_before = tree_digest(linked) if linked else None
                record = fx.prepare("dep", [fx.clone])
                self.assertEqual(record["status"], "failed")
                self.assertTrue(record["repos"]["dep"]["preexisting"])
                self.assertNotIn("reused", record["repos"]["dep"])
                self.assertEqual(fx.calls, [], "nothing cloned")
                self.assertTrue(any("left as it is" in p for p in record["problems"]))
                self.assertEqual(tree_digest(fx.destination), before)
                if linked:
                    self.assertEqual(tree_digest(linked), linked_before)

    def test_nothing_is_cloned_when_an_existing_destination_cannot_be_used(self):
        self.fx.destination.mkdir(parents=True)
        (self.fx.destination / "sentinel.txt").write_text("not a clone\n")
        record = self.fx.prepare("other,dep", [self.fx.clone])
        self.assertEqual(record["status"], "failed")
        self.assertEqual(self.fx.calls, [])
        self.assertEqual(record["repos"]["other"]["status"], "not attempted")
        self.assertIn("other: not cloned: dep cannot be used", record["problems"])
        self.assertEqual(
            (self.fx.destination / "sentinel.txt").read_text(), "not a clone\n"
        )

    def test_what_an_attempt_finds_or_leaves_is_never_removed(self):
        # r02 removed what it took for the residue of its own attempt.
        elsewhere = self.fresh("elsewhere")
        (elsewhere / "sentinel.txt").write_text("keep\n")
        kept = tree_digest(elsewhere)

        def swap(_seconds):
            # Between two attempts, another program puts a link there.
            self.fx.destination.parent.mkdir(parents=True, exist_ok=True)
            self.fx.destination.symlink_to(elsewhere, target_is_directory=True)

        with no_removal() as removals:
            record = self.fx.prepare(
                "dep", [lambda: (1, False), self.fx.clone], pause=swap
            )
        self.assertEqual(removals, [])
        self.assertEqual(record["status"], "failed")
        self.assertEqual(len(self.fx.calls), 1)
        self.assertEqual(os.readlink(self.fx.destination), str(elsewhere))
        self.assertEqual(tree_digest(elsewhere), kept)
        self.assertIn(
            "dep: tools/dep was taken before attempt 2, not by this run: left as"
            " it is, nothing more tried",
            record["problems"],
        )

        # A clone that leaves a link, even to a clone valid for the
        # dependency and with exit code 0: not ready, and left with what it
        # points to.
        def valid_clone(fx):
            "A clone of fx's upstream, elsewhere, on the pinned commit, patched."
            path = fx.root.parent / f"{fx.root.name}-valid-clone"
            git(fx.root.parent, "clone", "-q", str(fx.upstream), str(path))
            git(path, "checkout", "-q", fx.pinned)
            git(path, "apply", str(fx.root / "patches" / "dep.patch"))
            return path

        for index, (name, make) in enumerate(
            (
                ("another fixture", lambda fx: elsewhere),
                ("a clone valid for the dependency", valid_clone),
            )
        ):
            with self.subTest(name):
                fx = Fixture(self.fresh(f"link-left-by-the-clone-{index}"))
                target = make(fx)
                before = tree_digest(target)

                def link(fx=fx, target=target):
                    fx.destination.parent.mkdir(parents=True)
                    fx.destination.symlink_to(target, target_is_directory=True)
                    return 0, False

                with no_removal() as removals:
                    record = fx.prepare("dep", [link, fx.clone])
                self.assertEqual(removals, [])
                self.assertEqual(record["status"], "failed")
                self.assertEqual(len(fx.calls), 1)
                self.assertEqual(os.readlink(fx.destination), str(target))
                self.assertEqual(tree_digest(target), before)
                self.assertEqual(
                    record["repos"]["dep"]["attempts"][0]["problems"],
                    ["tools/dep is a symbolic link"],
                )
                self.assertTrue(any("left as it is" in p for p in record["problems"]))
                if make is valid_clone:
                    # Through the link, the clone itself passes every check
                    # (r02 counted it ready): only the link is refused.
                    spec = pd.declared(fx.root)["dep"]
                    self.assertEqual(pd.clone_problems(fx.root, spec), [])

    def test_a_destination_taken_during_a_failed_attempt_is_left_untouched(self):
        """Another program takes the free destination while an attempt runs,
        and the attempt fails: at the first attempt, a retry or the last one,
        what that program put there stays as it is, and nothing more is
        tried."""

        def valid_checkout(fx):
            fx.clone()

        def invalid_checkout(fx):
            fx.clone()
            (fx.destination / "file.txt").write_text("local edit\n")
            (fx.destination / "notes.txt").write_text("untracked\n")

        def plain_directory(fx):
            fx.destination.mkdir(parents=True)
            (fx.destination / "sentinel.txt").write_text("another program\n")

        def link(fx):
            elsewhere = self.fresh(f"{fx.root.name}-elsewhere")
            (elsewhere / "sentinel.txt").write_text("another program\n")
            fx.destination.parent.mkdir(parents=True)
            fx.destination.symlink_to(elsewhere, target_is_directory=True)
            return elsewhere

        for occupant in (valid_checkout, invalid_checkout, plain_directory, link):
            for moment, attempt in (("first", 1), ("retry", 2), ("last", 3)):
                with self.subTest(occupant=occupant.__name__, attempt=moment):
                    fx = Fixture(self.fresh(f"{occupant.__name__}-{moment}"))
                    seen = {}
                    taken = recorded(fx, occupant, seen, result=(1, False))
                    clones = [lambda: (1, False)] * (attempt - 1) + [taken]
                    with no_removal() as removals:
                        record = fx.prepare("dep", clones + [fx.clone] * (3 - attempt))
                    self.assertEqual(removals, [])
                    self.assertEqual(record["status"], "failed")
                    self.assertEqual(len(fx.calls), attempt, "nothing more tried")
                    self.assertEqual(fx.pauses, [30 * n for n in range(1, attempt)])
                    self.assertEqual(tree_digest(fx.destination), seen["here"])
                    linked, digest = seen["linked"]
                    if linked:
                        self.assertEqual(tree_digest(linked), digest)
                    self.assertIn(
                        f"dep: tools/dep is taken after the failed attempt {attempt},"
                        " by this attempt or by another program, which cannot be"
                        " told apart: left as it is, nothing more tried; remove it"
                        " by hand once nothing uses it",
                        record["problems"],
                    )

    def test_bad_selections_are_refused(self):
        for selection in ("", "none,dep", "zephyr", "dep,nothere", "submodule_patches"):
            with self.subTest(selection):
                with self.assertRaises(ValueError):
                    self.fx.prepare(selection, [])

    def test_cli_records_a_refused_selection(self):
        record = self.tmp / "record.json"
        cwd = os.getcwd()
        os.chdir(self.fx.root)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = pd.main(["--repos", "zephyr", "--record", str(record)])
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 1)
        data = json.loads(record.read_text())
        self.assertEqual(data["status"], "failed")
        self.assertIn("not in dependencies.yml: zephyr", data["problems"][0])
        self.assertIn("::error::Dependencies:", out.getvalue())


class RepositoryTest(unittest.TestCase):
    def test_the_native_hello_needs_none_of_the_declared_repositories(self):
        repos = pd.declared(ROOT)
        self.assertEqual(
            sorted(repos),
            [
                "riscv-arch-test",
                "riscv-compliance",
                "riscv-pk",
                "riscv-tests",
                "zephyr",
            ],
        )
        self.assertEqual(pd.requested("none", repos), [])
        workflow = (ROOT / ".github" / "workflows" / "cook-axi24-hello.yml").read_text()
        self.assertIn("prepare_dependencies.py --repos none", workflow)
        self.assertNotIn("git-dependencies", workflow)
        self.assertNotIn("prepare-job", workflow)


if __name__ == "__main__":
    unittest.main()

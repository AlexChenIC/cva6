#!/usr/bin/env python3
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""Prepare the verification dependencies a job needs, and only those.

    prepare_dependencies.py --repos none|NAME[,NAME...] [--record PATH]

`cook.py git-dependencies` with no --repo clones every repository of
flows/repo_config/dependencies.yml, Zephyr included, then patches the Git
submodules. A clone it stops after its 300 s limit is still logged
"Successfully cloned": nightly 48360086907 lost all its native Hello and
port runs to one Zephyr clone that the AXI24 programs do not use.

Here each repository named in --repos is prepared on its own by
`cook.py git-dependencies --repo NAME`, within --timeout seconds, at most
--attempts times. An attempt counts only when its result is checked: the
clone is on the commit dependencies.yml pins and each patch declared for it
is applied. `none` names no repository: the submodule patches alone, which
need no network since the submodules come with the checkout.

This program never removes, empties, resets or renames anything at a
destination. What is there before the call is judged first: the pinned,
patched clone is reused and only read; anything else, a symbolic link
included, is reported and left as it is, and nothing is cloned. Cook clones
into the destination itself, where another program may put something while
an attempt runs: a destination that was free before an attempt and is not
free after it proves nothing about who made what is there. So an attempt that
fails and leaves the destination taken, by its own partial clone or by
anything else, ends the preparation with that left as it is and a reason; an
attempt is retried only while the destination stays free.

Both end with the check that cook.py makes before any recipe: every patch
series of a Git submodule is in place. The exit code is 0 only when all of
it is; --record keeps every attempt, a failed one too, as JSON.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import yaml

GIT_ENV = {"LC_ALL": "C"}
SCHEMA = "cva6-cook-prepared-dependencies"


def declared(root):
    "The clonable repositories of flows/repo_config/dependencies.yml."
    path = Path(root) / "flows" / "repo_config" / "dependencies.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {
        name: spec
        for name, spec in data.items()
        if name != "submodule_patches" and isinstance(spec, dict)
    }


def requested(selection, repos):
    "The repositories `selection` names: `none`, or comma-separated names."
    names = [item.strip() for item in (selection or "").split(",") if item.strip()]
    if names == ["none"]:
        return []
    if not names or "none" in names:
        raise ValueError("--repos is `none` or a list of repository names")
    unknown = sorted(set(names) - set(repos))
    if unknown:
        raise ValueError(
            f"not in dependencies.yml: {', '.join(unknown)}"
            f" (declared: {', '.join(repos)})"
        )
    return list(dict.fromkeys(names))


def git(directory, *args, timeout=60):
    "Output of a git command, or None when it fails."
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=directory,
            env={**os.environ, **GIT_ENV},
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def clone_problems(root, spec):
    "Why the clone of a dependency is not the pinned, patched one."
    destination = Path(root) / spec["destination"]
    if not (destination / ".git").exists():
        return [f"no clone in {spec['destination']}"]
    head = git(destination, "rev-parse", "HEAD")
    pinned = spec.get("commit")
    if not head:
        return [f"{spec['destination']} has no readable HEAD"]
    problems = []
    if pinned and head != pinned:
        problems.append(f"{spec['destination']} is on {head}, not the pinned {pinned}")
    for patch in spec.get("patches") or []:
        patch_file, _, subdir = patch.partition(":")
        directory = destination / subdir if subdir else destination
        applied = subprocess.run(
            ["git", "apply", "--reverse", "--check", str(Path(root) / patch_file)],
            cwd=directory if directory.is_dir() else destination,
            env={**os.environ, **GIT_ENV},
            capture_output=True,
            timeout=60,
            check=False,
        )
        if not directory.is_dir() or applied.returncode != 0:
            problems.append(f"patch {patch} is not applied")
    return problems


def cook_clone(root, name, timeout, log):
    """Run `cook.py git-dependencies --repo NAME`: (exit code, timed out).
    The command applies the submodule patches too, which is idempotent."""
    command = [sys.executable, "cook.py", "git-dependencies", "--repo", name]
    with log.open("a", encoding="utf-8") as stream:
        stream.write(f"$ {' '.join(command)}\n")
        stream.flush()
        try:
            done = subprocess.run(
                command,
                cwd=root,
                env={**os.environ, **GIT_ENV},
                stdout=stream,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, True
    return done.returncode, False


def occupied(path):
    "Whether something is at `path`, a dangling symbolic link included."
    return path.exists() or path.is_symlink()


def found_problems(root, spec):
    "Why what is at the destination is not the pinned, patched clone."
    destination = Path(root) / spec["destination"]
    if destination.is_symlink():
        return [f"{spec['destination']} is a symbolic link"]
    if destination.exists() and not destination.is_dir():
        return [f"{spec['destination']} is not a directory"]
    return clone_problems(root, spec)


def new_record(spec):
    return {
        "repo": spec.get("repo"),
        "commit": spec.get("commit"),
        "destination": spec.get("destination"),
        "attempts": [],
        "problems": [],
        "status": "failed",
    }


def reuse(root, spec):
    """The record of what is at the destination before anything is done:
    None when it is free. The pinned, patched clone is ready and only read;
    anything else fails, and is left as it is."""
    destination = Path(root) / spec["destination"]
    if not occupied(destination):
        return None
    record = new_record(spec)
    record["preexisting"] = True
    problems = found_problems(root, spec)
    if not problems:
        record.update(status="ready", reused=True)
        return record
    record["problems"] = problems + [
        f"{spec['destination']} was there before this run: left as it is,"
        " nothing cloned; repair or remove it by hand"
    ]
    return record


def prepare_repo(
    root, name, spec, *, attempts, timeout, log, clone=cook_clone, pause=time.sleep
):
    """Prepare one repository; its record, with status ready or failed.
    Nothing at the destination is ever removed: see the module."""
    found = reuse(root, spec)
    if found is not None:
        return found
    record = new_record(spec)
    destination = Path(root) / spec["destination"]
    for attempt in range(1, attempts + 1):
        if occupied(destination):
            # Free after the last attempt, taken now: not this run's work.
            record["problems"].append(
                f"{spec['destination']} was taken before attempt {attempt},"
                " not by this run: left as it is, nothing more tried"
            )
            return record
        started = time.monotonic()
        code, timed_out = clone(root, name, timeout, log)
        problems = found_problems(root, spec)
        if code != 0 or timed_out:
            problems.insert(0, "timed out" if timed_out else f"exit code {code}")
        record["attempts"].append(
            {
                "attempt": attempt,
                "exit_code": code,
                "timed_out": timed_out,
                "seconds": round(time.monotonic() - started, 1),
                "problems": problems,
            }
        )
        if not problems:
            record["status"] = "ready"
            record["head"] = git(destination, "rev-parse", "HEAD")
            return record
        if occupied(destination):
            # A partial clone of this attempt, or another program's work:
            # nothing tells them apart, so it is neither removed nor retried on.
            record["problems"].append(
                f"{spec['destination']} is taken after the failed attempt"
                f" {attempt}, by this attempt or by another program, which"
                " cannot be told apart: left as it is, nothing more tried;"
                " remove it by hand once nothing uses it"
            )
            return record
        if attempt < attempts:
            pause(30 * attempt)
    record["problems"].append(f"not prepared after {attempts} attempts")
    return record


def cook_patch_submodules(root, log):
    """Apply the declared submodule patch series with Cook's own code, the
    last step of `cook.py git-dependencies`, without cloning anything.
    True when Cook reports success."""
    sys.path.insert(0, str(Path(root).resolve()))
    # pylint: disable=import-outside-toplevel
    from flows.recipes import git_dependencies
    from flows.utils.recipe_report import RecipeReport

    # Not quiet: what Cook applied, or why it could not, goes to the job log.
    report = RecipeReport("submodule-patches", quiet=False)
    with log.open("a", encoding="utf-8") as stream:
        stream.write("Patching the Git submodules (no clone)\n")
    # pylint: disable-next=protected-access
    return bool(git_dependencies._patch_submodules(report, Path(root).resolve()))


def cook_patch_state(root):
    "{submodule: applied} as cook.py checks it before any recipe."
    sys.path.insert(0, str(Path(root).resolve()))
    # pylint: disable=import-outside-toplevel
    from flows.recipes.git_dependencies import patches_applied, submodule_patch_series
    from flows.utils.recipe_report import RecipeReport

    report = RecipeReport("submodule-patches", quiet=True)
    return {
        path: bool(patches_applied(Path(root).resolve(), path, patches, report))
        for path, patches in submodule_patch_series(Path(root).resolve()).items()
    }


def prepare(
    root,
    selection,
    *,
    attempts=3,
    timeout=900,
    log,
    clone=cook_clone,
    patch=cook_patch_submodules,
    state=cook_patch_state,
    pause=time.sleep,
):
    "Prepare what `selection` names; the record of all of it."
    repos = declared(root)
    names = requested(selection, repos)
    record = {
        "schema": SCHEMA,
        "schema_version": 1,
        "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "requested": names,
        "not_requested": [name for name in repos if name not in names],
        "repos": {},
        "submodule_patches": {},
        "problems": [],
    }
    # What is already there is judged first: when anything there cannot be
    # used, nothing is cloned at all.
    found = {name: reuse(root, repos[name]) for name in names}
    blocked = [n for n, r in found.items() if r is not None and r["status"] != "ready"]
    for name in names:
        if found[name] is not None:
            result = found[name]
        elif blocked:
            result = {
                **new_record(repos[name]),
                "status": "not attempted",
                "problems": [f"not cloned: {', '.join(blocked)} cannot be used"],
            }
        else:
            result = prepare_repo(
                root,
                name,
                repos[name],
                attempts=attempts,
                timeout=timeout,
                log=log,
                clone=clone,
                pause=pause,
            )
        record["repos"][name] = result
        record["problems"] += [f"{name}: {problem}" for problem in result["problems"]]
    try:
        if not names and not patch(root, log):
            record["problems"].append("Cook did not apply the submodule patches")
        record["submodule_patches"] = state(root)
    except (ImportError, OSError, ValueError, subprocess.SubprocessError) as error:
        record["problems"].append(f"submodule patches: {error}")
    missing = [path for path, ok in record["submodule_patches"].items() if not ok]
    if missing:
        record["problems"].append(f"patches not in place: {', '.join(missing)}")
    if not record["submodule_patches"] and not record["problems"]:
        record["problems"].append("no submodule patch series found to check")
    record["status"] = "failed" if record["problems"] else "ready"
    record["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repos", required=True, help="`none` or names, comma-separated"
    )
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=900, help="seconds per attempt")
    parser.add_argument(
        "--record", type=Path, default=Path("ci-results/prepare-dependencies.json")
    )
    parser.add_argument(
        "--log", type=Path, default=Path("ci-results/prepare-dependencies.log")
    )
    args = parser.parse_args(argv)
    if args.attempts < 1 or args.timeout < 1:
        parser.error("--attempts and --timeout must be positive")
    args.record.parent.mkdir(parents=True, exist_ok=True)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    try:
        record = prepare(
            Path.cwd(),
            args.repos,
            attempts=args.attempts,
            timeout=args.timeout,
            log=args.log,
        )
    except (OSError, ValueError, yaml.YAMLError) as error:
        record = {
            "schema": SCHEMA,
            "schema_version": 1,
            "status": "failed",
            "problems": [str(error)],
        }
    args.record.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    for problem in record["problems"]:
        print(f"::error::Dependencies: {problem}")
    print(
        f"Dependencies {record['status']}: repositories"
        f" {', '.join(record.get('requested') or []) or 'none'};"
        f" submodule patches {record.get('submodule_patches') or 'unchecked'}"
    )
    return 0 if record["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())

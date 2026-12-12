# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
"""The GCC 15.2.0 of the AXI24 native Hello: its spec, its cache key, the
check of an installed build and its declaration to Cook. Fake installs only:
nothing is built here.

Run from the repository root:
    python3 -m unittest discover -s .github/cook/tests
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

COOK = Path(__file__).resolve().parents[1]
ROOT = COOK.parents[1]
sys.path.insert(0, str(COOK))

# pylint: disable=wrong-import-position
import gcc15

BANNER = "riscv-none-elf-gcc (GCC) 15.2.0"
XPACK_BANNER = "riscv-none-elf-gcc (xPack GNU RISC-V Embedded GCC x86_64) 15.2.0"
# The multilibs of the GCC 15.2.0 the pilot built and ran 24/24 native Hellos
# with (run 47812985203, its BUILD-INFO.json).
PILOT_MULTILIBS = [
    "rv32im_zicsr_zifencei-ilp32--",
    "rv32imac_zicsr_zifencei-ilp32--",
    "rv32imafc_zicsr_zifencei-ilp32f--",
    "rv32imc_zicsr_zifencei-ilp32--",
    "rv32imf_zicsr_zifencei-ilp32f--",
    "rv32imfc_zicsr_zifencei-ilp32f--",
    "rv64ima_zicsr_zifencei-lp64--",
    "rv64imac_zicsr_zifencei-lp64--",
    "rv64imafd_zicsr_zifencei-lp64d--",
    "rv64imafdc_zicsr_zifencei-lp64d--",
    "rv64imc_zicsr_zifencei-lp64--",
    "rv64imfd_zicsr_zifencei-lp64d--",
]


def tool(path, first_line):
    "An executable that prints `first_line` for --version."
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho '{first_line}'\necho 'Copyright'\n")
    path.chmod(0o755)
    return path


def install(root, banner=BANNER, info=True, **changes):
    "A fake GCC15 install under `root`, with the tools prepare_toolchains reads."
    for name in ("gcc", "objdump", "nm"):
        tool(root / "bin" / f"riscv-none-elf-{name}", banner if name == "gcc" else name)
    if info:
        record = {"spec": gcc15.spec(), "banner": BANNER, "tls": "native"}
        record.update(changes)
        (root / "BUILD-INFO.json").write_text(json.dumps(record), encoding="utf-8")
    return root


class Gcc15Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_multilibs_are_those_the_pilot_ran(self):
        self.assertEqual(gcc15.multilibs(), PILOT_MULTILIBS)
        spec = gcc15.spec()
        self.assertEqual(spec["multilib_generator"], ";".join(PILOT_MULTILIBS))
        self.assertEqual(spec["banner"], BANNER)
        for source in spec["sources"].values():
            self.assertRegex(source["sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(source["url"].startswith("https://"))

    def test_multilibs_cover_every_registered_target(self):
        registry = gcc15.axi24.load()
        for target, spec in registry["targets"].items():
            with self.subTest(target):
                base = spec["march"].split("_")[0]
                isa = base[4:].replace("g", "imafd")
                letters = "".join(c for c in "imafdc" if c in isa)
                self.assertIn(
                    f"{base[:4]}{letters}_zicsr_zifencei-{spec['mabi']}--",
                    gcc15.multilibs(registry),
                )

    def test_cache_key_follows_spec_inputs_and_image(self):
        root = self.tmp / "tree"
        for name in gcc15.INPUTS:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, root / name)
        text = gcc15.spec_text()
        key = gcc15.cache_key(root, text, "ubuntu24")
        self.assertRegex(key, r"^cook-gcc-15\.2\.0-source-ubuntu24-[0-9a-f]{20}$")
        self.assertEqual(key, gcc15.cache_key(root, text, "ubuntu24"))
        self.assertNotEqual(key, gcc15.cache_key(root, text, "ubuntu22"))
        self.assertNotEqual(key, gcc15.cache_key(root, text + " ", "ubuntu24"))
        for name in gcc15.INPUTS:
            with self.subTest(name):
                saved = (root / name).read_bytes()
                (root / name).write_bytes(saved + b"\n# changed\n")
                self.assertNotEqual(key, gcc15.cache_key(root, text, "ubuntu24"))
                (root / name).write_bytes(saved)

    def test_verify_accepts_the_build_of_this_spec(self):
        self.assertEqual(gcc15.verify(install(self.tmp / "ok")), [])

    def test_verify_refuses_other_builds(self):
        spec = gcc15.spec()
        cases = {
            "no gcc": lambda root: (root / "bin" / "riscv-none-elf-gcc").unlink(),
            "not executable": lambda root: (root / "bin" / "riscv-none-elf-gcc").chmod(
                0o644
            ),
            "xpack": lambda root: tool(
                root / "bin" / "riscv-none-elf-gcc", XPACK_BANNER
            ),
            "no build info": lambda root: (root / "BUILD-INFO.json").unlink(),
            "other multilibs": lambda root: (root / "BUILD-INFO.json").write_text(
                json.dumps({"spec": {**spec, "multilibs": spec["multilibs"][:-1]}})
            ),
            "other sources": lambda root: (root / "BUILD-INFO.json").write_text(
                json.dumps(
                    {
                        "banner": BANNER,
                        "spec": json.loads(
                            json.dumps(spec).replace(
                                spec["sources"]["gcc"]["sha256"], "0" * 64
                            )
                        ),
                    }
                )
            ),
            "other banner recorded": lambda root: (root / "BUILD-INFO.json").write_text(
                json.dumps({"spec": spec, "banner": XPACK_BANNER})
            ),
        }
        for name, change in cases.items():
            with self.subTest(name):
                root = install(self.tmp / re.sub(r"\W", "_", name))
                change(root)
                self.assertNotEqual(gcc15.verify(root), [])

    def test_build_script_checks_what_it_downloads(self):
        text = (COOK / "build-gcc15.sh").read_text(encoding="utf-8")
        self.assertIn("sha256sum --check --strict", text)
        self.assertIn("--max-time", text)
        self.assertIn("--connect-timeout", text)
        self.assertRegex(text, r"for attempt in 1 2 3")
        # The toolchain build clones nothing and runs no Cook command.
        self.assertNotIn("git clone", text)
        self.assertNotIn("cook.py", text)
        self.assertTrue(os.access(COOK / "build-gcc15.sh", os.X_OK))


class DeclarationTest(unittest.TestCase):
    """prepare_toolchains.py: unchanged without --gcc15; with it, gcc-15 as the
    targets' default_toolchain, next to the regressions' toolchain."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        riscv = self.tmp / "riscv"
        for name in ("gcc", "objdump", "nm"):
            tool(
                riscv / "bin" / f"riscv32-unknown-elf-{name}", f"riscv32 {name} 13.2.0"
            )
        tool(self.tmp / "verilator" / "bin" / "verilator", "Verilator 5.050")
        tool(self.tmp / "spike" / "bin" / "spike-dasm", "spike-dasm")
        self.env = {
            **os.environ,
            "RISCV": str(riscv),
            "CV_SW_PREFIX": "riscv32-unknown-elf-",
            "VERILATOR_INSTALL_DIR": str(self.tmp / "verilator"),
            "SPIKE_INSTALL_DIR": str(self.tmp / "spike"),
        }

    def tearDown(self):
        self._tmp.cleanup()

    def prepare(self, output, *extra):
        done = subprocess.run(
            [
                sys.executable,
                str(COOK / "prepare_toolchains.py"),
                "--output-dir",
                str(output),
                *extra,
            ],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        return done

    def read(self, output):
        return (
            yaml.safe_load((output / "compiler.yml").read_text()),
            yaml.safe_load((output / "environment.yml").read_text()),
        )

    def test_without_gcc15_nothing_changes(self):
        done = self.prepare(self.tmp / "plain")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            done.stdout.splitlines(),
            [
                f"Prepared github_actions_gcc in {(self.tmp / 'plain').resolve()}",
                "riscv32 gcc 13.2.0",
            ],
        )
        compiler, environment = self.read(self.tmp / "plain")
        self.assertEqual(list(compiler), ["github_actions_gcc"])
        self.assertEqual(list(environment["toolchains"]), ["github_actions_gcc"])
        self.assertEqual(environment["validation_mode"], "rtl-only")

    def test_gcc15_is_the_default_toolchain(self):
        gcc = install(self.tmp / "gcc15")
        done = self.prepare(self.tmp / "hello", "--gcc15", str(gcc))
        self.assertEqual(done.returncode, 0, done.stderr)
        compiler, environment = self.read(self.tmp / "hello")
        plain, _ = (self.prepare(self.tmp / "plain"), None)
        self.assertEqual(plain.returncode, 0, plain.stderr)
        before, _ = self.read(self.tmp / "plain")
        self.assertEqual(compiler["github_actions_gcc"], before["github_actions_gcc"])
        self.assertEqual(compiler["gcc-15"], compiler["default_toolchain"])
        self.assertEqual(compiler["gcc-15"]["GCC"], "riscv-none-elf-gcc")
        self.assertEqual(compiler["gcc-15"]["TOOLS_PATH"], str(gcc.resolve()))
        entry = environment["toolchains"]["gcc-15"]
        self.assertEqual(entry["version"], BANNER)
        self.assertEqual(entry["build"], "source")
        self.assertEqual(entry["multilibs"], PILOT_MULTILIBS)
        self.assertEqual(
            entry["sources"],
            {
                name: {"version": s["version"], "sha256": s["sha256"]}
                for name, s in gcc15.GCC15["sources"].items()
            },
        )
        self.assertEqual(environment["required_toolchain"], "github_actions_gcc")

    def test_gcc15_of_another_build_is_refused(self):
        gcc = install(self.tmp / "xpack", banner=XPACK_BANNER)
        done = self.prepare(self.tmp / "hello", "--gcc15", str(gcc))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("GCC 15.2.0", done.stderr)
        self.assertFalse((self.tmp / "hello" / "compiler.yml").exists())


if __name__ == "__main__":
    unittest.main()

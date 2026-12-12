#!/usr/bin/env bash
# Copyright 2026 OpenHW Foundation
# SPDX-License-Identifier: Apache-2.0
#
# Build the GCC 15.2.0 of the AXI24 native Hello into INSTALL_DIR, once: the
# workflow caches the result under the key `gcc15.py spec` prints.
#
#   build-gcc15.sh SPEC INSTALL_DIR WORK_DIR
#
# SPEC is the JSON `gcc15.py spec` writes. The build is the one of
# util/toolchain-builder for riscv-none-elf (binutils, then GCC for C, then
# newlib), with the configure options of its config/global.sh and the newlib
# CFLAGS_FOR_TARGET of its build-toolchain.sh, on the release tarballs SPEC
# pins (each checked against its SHA-256), with one addition: GCC's
# --with-multilib-generator, the multilibs of SPEC. INSTALL_DIR/BUILD-INFO.json
# records the sources, the commands, the host and the result; the logs of the
# three builds are in WORK_DIR/logs.

set -euo pipefail

if [[ $# -ne 3 ]]; then
  echo "usage: $0 SPEC INSTALL_DIR WORK_DIR" >&2
  exit 2
fi
spec=$(realpath "$1")
install=$(realpath -m "$2")
work=$(realpath -m "$3")
repo=$(realpath "$(dirname "$0")/../..")
if [[ -n "$(ls -A "$install" 2>/dev/null)" ]]; then
  echo "$install is not empty" >&2
  exit 1
fi
mkdir -p "$install" "$work/download" "$work/src" "$work/build" "$work/logs"
started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
start_seconds=$SECONDS

field() {
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["sources"][sys.argv[2]][sys.argv[3]])' "$spec" "$1" "$2"
}

# Sources: the pinned release tarballs, nothing else. Each download is
# bounded (connection, transfer, attempts) and retried on any error, a
# truncated or corrupt file included: its SHA-256 decides, not curl.
download() {
  local url=$1 archive=$2 sha=$3 attempt
  for attempt in 1 2 3; do
    rm -f "$archive"
    if curl --fail --location --silent --show-error --connect-timeout 30 \
      --max-time 1200 --retry 2 --retry-delay 10 --retry-all-errors \
      "$url" -o "$archive" &&
      echo "$sha  $archive" | sha256sum --check --strict; then
      return 0
    fi
    echo "::warning::Download $attempt of $url failed or did not match its SHA-256"
    sleep $((attempt * 20))
  done
  echo "::error::No verified download of $url after 3 attempts" >&2
  return 1
}

for name in binutils gcc newlib; do
  url=$(field "$name" url)
  archive="$work/download/$(basename "$url")"
  download "$url" "$archive" "$(field "$name" sha256)"
  mkdir -p "$work/src/$name"
  tar -xf "$archive" -C "$work/src/$name" --strip-components=1
done

# The options of util/toolchain-builder: BINUTILS_, GCC_ and
# NEWLIB_CONFIGURE_OPTS read INSTALL_DIR.
export INSTALL_DIR="$install" BUILD_DIR="$work/build" SRC_DIR="$work/src"
NUM_JOBS=$(nproc)
# shellcheck source=/dev/null
. "$repo/util/toolchain-builder/config/global.sh"
generator=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["multilib_generator"])' "$spec")
newlib_cflags="-O2 -mcmodel=medany -Wno-unused-command-line-argument -Wno-implicit-function-declaration -Wno-int-conversion"
read -r -a binutils_opts <<<"$(BINUTILS_CONFIGURE_OPTS riscv-none-elf)"
read -r -a gcc_opts <<<"$(GCC_CONFIGURE_OPTS)"
gcc_opts+=("--with-multilib-generator=$generator")
read -r -a newlib_opts <<<"$(NEWLIB_CONFIGURE_OPTS riscv-none-elf)"

build_binutils() {
  mkdir -p "$BUILD_DIR/binutils/gas/doc"
  cd "$BUILD_DIR/binutils"
  CFLAGS="-O2" CXXFLAGS="-O2" "$SRC_DIR/binutils/configure" "${binutils_opts[@]}"
  make -j"$NUM_JOBS"
  make install
}

build_gcc() {
  mkdir -p "$BUILD_DIR/gcc"
  cd "$BUILD_DIR/gcc"
  CFLAGS="-O2" CXXFLAGS="-O2" "$SRC_DIR/gcc/configure" "${gcc_opts[@]}"
  make -j"$NUM_JOBS"
  make install
}

build_newlib() {
  export PATH="$INSTALL_DIR/bin:$PATH"
  mkdir -p "$BUILD_DIR/newlib"
  cd "$BUILD_DIR/newlib"
  CFLAGS_FOR_TARGET="$newlib_cflags" "$SRC_DIR/newlib/configure" "${newlib_opts[@]}"
  make -j"$NUM_JOBS"
  make install
}

# One step: its output in a log, the end of the log on failure.
step() {
  local name=$1 status
  echo "::group::Build $name"
  local begin=$SECONDS
  set +e
  (set -e; "build_$name") >"$work/logs/$name.log" 2>&1
  status=$?
  set -e
  echo "::endgroup::"
  if [[ $status -ne 0 ]]; then
    tail -n 100 "$work/logs/$name.log"
    echo "::error::Building $name failed (exit $status); its log is $work/logs/$name.log"
    exit "$status"
  fi
  echo "$name built in $((SECONDS - begin)) s"
}

step binutils
step gcc
step newlib

# The record of the build, kept with the toolchain.
gcc="$install/bin/riscv-none-elf-gcc"
probe_dir=$(mktemp -d)
printf '__thread int counter;\nint next(void) { return ++counter; }\n' >"$probe_dir/tls.c"
"$gcc" -march=rv32imac_zicsr_zifencei -mabi=ilp32 -O2 -S -o "$probe_dir/tls.s" "$probe_dir/tls.c"
GENERATOR="$generator" NEWLIB_CFLAGS="$newlib_cflags" STARTED="$started" \
  SECONDS_TAKEN=$((SECONDS - start_seconds)) NPROC="$NUM_JOBS" \
  BINUTILS_OPTS="${binutils_opts[*]}" GCC_OPTS="${gcc_opts[*]}" NEWLIB_OPTS="${newlib_opts[*]}" \
  python3 - "$spec" "$install" "$gcc" "$probe_dir/tls.s" <<'EOF'
import json, os, platform, subprocess, sys
from datetime import datetime, timezone

spec, install, gcc, tls = sys.argv[1:]

def run(*command):
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    return (done.stdout + done.stderr).strip()

def package(name):
    return run("dpkg-query", "-W", "-f=${Version}", name) or None

verbose = run(gcc, "-v").splitlines()
info = {
    "spec": json.load(open(spec)),
    "banner": run(gcc, "--version").splitlines()[0],
    "configured_with": next((l for l in verbose if l.startswith("Configured with:")), None),
    "thread_model": next((l for l in verbose if l.startswith("Thread model:")), None),
    "multi_lib": run(gcc, "-print-multi-lib").splitlines(),
    # Diagnosis only: how this compiler implements __thread.
    "tls": "emulated" if "__emutls" in open(tls).read() else "native",
    "commands": {
        "binutils": "CFLAGS=-O2 CXXFLAGS=-O2 configure " + os.environ["BINUTILS_OPTS"],
        "gcc": "CFLAGS=-O2 CXXFLAGS=-O2 configure " + os.environ["GCC_OPTS"],
        "newlib": f"CFLAGS_FOR_TARGET='{os.environ['NEWLIB_CFLAGS']}' configure "
        + os.environ["NEWLIB_OPTS"],
        "make": f"make -j{os.environ['NPROC']} && make install",
    },
    "host": {
        "system": platform.platform(),
        "image": f"{os.environ.get('ImageOS')} {os.environ.get('ImageVersion')}",
        "cc": run("gcc", "--version").splitlines()[0],
        "packages": {p: package(p) for p in ("libgmp-dev", "libmpfr-dev", "libmpc-dev")},
        "nproc": int(os.environ["NPROC"]),
    },
    "started": os.environ["STARTED"],
    "finished": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "seconds": int(os.environ["SECONDS_TAKEN"]),
}
with open(os.path.join(install, "BUILD-INFO.json"), "w", encoding="utf-8") as stream:
    json.dump(info, stream, indent=2)
    stream.write("\n")
print(json.dumps({k: info[k] for k in ("banner", "thread_model", "tls", "seconds")}))
print("\n".join(info["multi_lib"]))
EOF

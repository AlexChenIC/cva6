#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Cold job only. No cache restore or save. Never echo the private logs.
set +x
set -euo pipefail
marker="$PWD/private/stage"
stage() { printf '%s\n' "$1" > "$marker"; }
stage HOST
umask 077
export GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https PIP_NO_CACHE_DIR=1
export PYTHONDONTWRITEBYTECODE=1 NO_COLOR=1 TERM=dumb NUM_JOBS=2
export PIP_DISABLE_PIP_VERSION_CHECK=1
export CV_SW_PREFIX=riscv32-unknown-elf-
D=12a9aeaf78a0fed077862faf6b1aadd7a7b6bd14
T=cd75e2d44df62a3547e5e6c630a1708df01ce0f4
test "$HOST_TYPE" = github-hosted
test "$RUNNER_ARCH" = X64
test "$RUNNER_OS" = Linux
test "$GITHUB_SHA" = "$WF_SHA"
test "$GITHUB_RUN_ATTEMPT" = 1
test "$SELECTED" = fpga_linux_cv32a6
test "$(git -C launcher show -s --format=%P HEAD)" = "$D"
test "$(git -C dut rev-parse HEAD)" = "$D"
test "$(git -C dut rev-parse 'HEAD^{tree}')" = "$T"
test "$(git -C dut rev-parse HEAD:.github/workflows/cook-axi24-hello.yml)" = 56cb7658657b3ac9a048797b1e29d453d36c20a5
git -C launcher diff --name-only "$D" HEAD > changed.txt
diff -u <(printf '%s\n' .github/cook/wpri_diag.py .github/cook/wpri_receipt.py .github/cook/wpri_setup.sh .github/workflows/cook-axi24-hello.yml) changed.txt
logs="$PWD/private/provenance"
mkdir "$logs"
printf '%s\n' "$GITHUB_SHA" "$D" "$T" "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" > "$logs/identity"
# Record the minimum observed free bytes during the job. Stop the sampler on exit.
(
  while true; do
    printf '%s ' "$(date -u +%s)"
    df -B1 --output=avail . | tail -1
    sleep 5
  done
) > "$logs/available.tsv" &
sampler=$!
finish_sampling() {
  kill "$sampler" 2>/dev/null || true
  wait "$sampler" || true
  awk 'NR==1 || $2<min {min=$2} END {print min}' "$logs/available.tsv" > "$logs/minimum-free-bytes"
}
trap finish_sampling EXIT
df -B1 . > "$logs/initial-disk.txt"
test "$(df -B1 --output=avail . | tail -1)" -ge 10737418240
prefix="$RUNNER_TOOL_CACHE/Python/3.12.16/x64"
if [[ ! -x "$prefix/bin/python3.12" ]]; then
  prefix="$RUNNER_TEMP/wpri-python"
  mkdir "$prefix"
  curl --proto '=https' --fail --location --silent --show-error --max-time 240 \
    https://github.com/actions/python-versions/releases/download/3.12.16-40260402378/python-3.12.16-linux-24.04-x64.tar.gz \
    -o "$RUNNER_TEMP/wpri-python.tar.gz"
  echo "dec61ed20cd3e71143f1642ef9966945dea8ae4f3e96b306205a710da4f2191a  $RUNNER_TEMP/wpri-python.tar.gz" | sha256sum -c -
  tar -xzf "$RUNNER_TEMP/wpri-python.tar.gz" -C "$prefix"
fi
py="$prefix/bin/python3.12"
test -x "$py"
export LD_LIBRARY_PATH="$prefix/lib"
sha256sum "$py" > "$logs/python.sha256"
"$py" -I -c 'import sys; sys.exit(sys.version_info[:3] != (3,12,16))'
"$py" -m venv python-env
export PATH="$PWD/python-env/bin:$PATH"
cd dut
stage MODULES
git -c url.https://github.com/.insteadOf=git@github.com: submodule update --init --recursive --depth 1
git submodule status --recursive > "$logs/submodules"
test "$(wc -l < "$logs/submodules")" -eq 23
if grep -qv '^ ' "$logs/submodules"; then exit 2; fi
awk '{print $2, $1}' "$logs/submodules" | LC_ALL=C sort > "$logs/module_ids"
echo "206e1d5474837d9bfc27adf26f6a34e4615f2689f3cf1d550db9095d6ad84289  $logs/module_ids" | sha256sum -c -
test -z "$(git status --porcelain)"
test "$(git -C verif/core-v-verif rev-parse HEAD)" = b137fd2518df92b5101c9229a59aee9d7bdf1e92
test "$(git -C core/cache_subsystem/hpdcache rev-parse HEAD)" = 40d2897eda70644df2eb857efd9fa573eaacafab
stage SYSTEM
# Only Ubuntu archives are needed. Do not query unrelated runner package feeds.
apt_src=(-o Dir::Etc::sourcelist=sources.list.d/ubuntu.sources -o Dir::Etc::sourceparts=-)
sudo apt-get "${apt_src[@]}" update -q
sudo apt-get "${apt_src[@]}" install -y --no-install-recommends autoconf automake autotools-dev curl git libmpc-dev libmpfr-dev libgmp-dev gawk build-essential bison flex libfl-dev texinfo gperf libtool patchutils bc zlib1g-dev device-tree-compiler libboost-regex-dev libboost-system-dev help2man
dpkg-query -W > "$logs/system.tsv"
stage PYTHON
cat > "$logs/extra.txt" <<'PINS'
alabaster==1.0.0
babel==2.19.0
certifi==2026.11.20
charset-normalizer==3.5.3
commonmark==0.9.2
docutils==0.22.4
idna==3.22
imagesize==2.0.1
pyserial==3.5
recommonmark==0.7.1
requests==2.34.2
roman-numerals==4.1.0
snowballstemmer==3.2.1
sphinx==9.1.1
sphinx-rtd-theme==3.1.0
sphinxcontrib-applehelp==2.0.0
sphinxcontrib-devhelp==2.0.0
sphinxcontrib-htmlhelp==2.1.0
sphinxcontrib-jquery==4.1
sphinxcontrib-jsmath==2.0.0
sphinxcontrib-qthelp==2.0.0
sphinxcontrib-serializinghtml==2.0.0
typing-extensions==4.16.0
urllib3==2.8.0
PINS
python3 -m pip install --disable-pip-version-check --no-cache-dir -c "$logs/extra.txt" --report "$logs/pip.json" -c .github/cook/constraints.txt -r flows/requirements.txt
python3 -m pip freeze > "$logs/pip.txt"
python3 -m pip check
stage PATCHES
env -u CONFIG_DIR python3 .github/cook/prepare_dependencies.py --repos none --record "$logs/dependencies.json"
git submodule status --recursive > "$logs/prepared"
cmp "$logs/submodules" "$logs/prepared"
git diff --submodule=diff | sha256sum > "$logs/prepared.diff.sha256"
stage GCC13
export RISCV="$PWD/tools/riscv-toolchain"
export VERILATOR_INSTALL_DIR="$PWD/tools/verilator-5.050"
export SPIKE_INSTALL_DIR="$PWD/tools/spike"
mkdir -p "$RISCV"
curl --fail --location --silent --show-error --max-time 600 --proto '=https' \
  https://buildbot.embecosm.com/job/riscv32-gcc-ubuntu2204-release/10/artifact/riscv32-embecosm-ubuntu2204-gcc13.2.0.tar.gz -o "$RUNNER_TEMP/riscv-gcc.tar.gz"
echo "63feda7d4c6f1cd396367f9555da90bc57c9938235b531763fb6424f097dd28d  $RUNNER_TEMP/riscv-gcc.tar.gz" | sha256sum -c -
tar -xf "$RUNNER_TEMP/riscv-gcc.tar.gz" --strip-components=1 -C "$RISCV"
"$RISCV/bin/riscv32-unknown-elf-gcc" --version > "$logs/gcc13"
grep -q '13.2.0' "$logs/gcc13"
stage GCC15
key=$(python3 .github/cook/gcc15.py spec --output "$RUNNER_TEMP/gcc15-spec.json")
test "$key" = cook-gcc-15.2.0-source-ubuntu24-e4af2e3da001de24fd1e
cp "$RUNNER_TEMP/gcc15-spec.json" "$logs/spec.json"
bash .github/cook/build-gcc15.sh "$RUNNER_TEMP/gcc15-spec.json" tools/gcc15 "$RUNNER_TEMP/gcc15-work"
python3 .github/cook/gcc15.py verify --install tools/gcc15
stage VERILATOR
unset VERILATOR_ROOT
vsrc="$RUNNER_TEMP/verilator-5.050"
git clone --branch v5.050 --depth 1 https://github.com/verilator/verilator.git "$vsrc"
git -C "$vsrc" rev-parse HEAD > "$logs/verilator.commit"
test "$(cat "$logs/verilator.commit")" = 848d926ebd4addacacd294dc84e35d9d4ae8078c
(cd "$vsrc" && autoconf && ./configure --prefix="$VERILATOR_INSTALL_DIR" && make -j2 && make install)
export PATH="$VERILATOR_INSTALL_DIR/bin:$SPIKE_INSTALL_DIR/bin:$PATH"
verilator --version > "$logs/verilator"
grep -q '^Verilator 5.050 ' "$logs/verilator"
stage SPIKE
export SPIKE_SRC_DIR="$PWD/verif/core-v-verif/vendor/riscv/riscv-isa-sim"
export BOOST_INSTALL_DIR='' BOOST_LIBDIR=''
# shellcheck disable=SC1091
source verif/regress/install-spike.sh
export LD_LIBRARY_PATH="$SPIKE_INSTALL_DIR/lib:$RISCV/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
test -x "$SPIKE_INSTALL_DIR/bin/spike-dasm"
verilator --version > "$logs/verilator"
"$RISCV/bin/riscv32-unknown-elf-gcc" --version > "$logs/gcc13"
tools/gcc15/bin/riscv-none-elf-gcc --version > "$logs/gcc15"
for lib in fesvr riscv disasm yaml-cpp; do
  test -s "$SPIKE_INSTALL_DIR/lib/lib$lib.so" || test -s "$SPIKE_INSTALL_DIR/lib/lib$lib.a"
done
stage CONFIG
find tools -type f -print0 | sort -z | xargs -0 sha256sum > "$logs/tools.sha256"
export CONFIG_DIR="$PWD/ci-results/cook-config"
python3 .github/cook/prepare_toolchains.py --output-dir "$CONFIG_DIR" --gcc15 tools/gcc15
cd ..
stage MODEL
python3 -IB launcher/.github/cook/wpri_diag.py
stage FINAL

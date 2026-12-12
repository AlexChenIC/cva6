# SPDX-License-Identifier: Apache-2.0
# Run only from the detached DUT checkout on an Ubuntu Actions runner.
set -euo pipefail

modules=(verif/core-v-verif core/cache_subsystem/hpdcache core/cvfpu)
git submodule update --init --depth 1 -- "${modules[@]}"
git -C core/cvfpu submodule update --init --depth 1 -- src/fpu_div_sqrt_mvp
check_gitlink() {
  local repo=$1 path=$2 pinned=$3
  test "$(git -C "$repo" rev-parse "HEAD:$path")" = "$pinned"
  test "$(git -C "$repo/$path" rev-parse HEAD)" = "$pinned"
  printf '%s %s\n' "$pinned" "$repo/$path"
}
{
  check_gitlink . verif/core-v-verif b137fd2518df92b5101c9229a59aee9d7bdf1e92
  check_gitlink . core/cache_subsystem/hpdcache 40d2897eda70644df2eb857efd9fa573eaacafab
  check_gitlink . core/cvfpu 3eb6afeab2cb33f7d8689222955d0171aeb3a801
  check_gitlink core/cvfpu src/fpu_div_sqrt_mvp 86e1f558b3c95e91577c41b2fc452c86b04e85ac
} > "$EVIDENCE/gitlinks.txt"

python3.12 -m venv "$RUNNER_TEMP/obi-venv"
source "$RUNNER_TEMP/obi-venv/bin/activate"
export PIP_CONFIG_FILE=/dev/null PIP_INDEX_URL=https://pypi.org/simple PIP_EXTRA_INDEX_URL=''
python -m pip install --no-cache-dir -c .github/cook/constraints.txt -r flows/requirements.txt --report "$RUNNER_TEMP/obi-pip.json"
python - "$RUNNER_TEMP/obi-pip.json" > "$EVIDENCE/pip-hashes.txt" <<'PY'
import json, sys
with open(sys.argv[1]) as f:
    for package in json.load(f)["install"]:
        meta = package["metadata"]
        print(meta["name"], meta["version"], package["download_info"]["archive_info"]["hashes"]["sha256"])
PY
python -m pip freeze > "$EVIDENCE/pip-freeze.txt"
./cook.py git-dependencies --repo riscv-pk 2>&1 | tee "$EVIDENCE/git-dependencies.log"
git -C tools/riscv-pk rev-parse HEAD > "$EVIDENCE/riscv-pk.txt"
test "$(cat "$EVIDENCE/riscv-pk.txt")" = e5563d1044bd6790325c4602c49f89e1182fa91a
# The frozen full-index diff includes the ordered patches and Cook's witness in .gitignore.
for sub in verif/core-v-verif core/cache_subsystem/hpdcache; do
  git -C "$sub" diff --full-index --binary --no-color --no-ext-diff HEAD > "$EVIDENCE/${sub##*/}.patch"
done
(
  cd "$EVIDENCE"
  sha256sum -c <<'DIGESTS'
89531e51d05c073cb9f80f9022025920c27d78b5d645be9ce314547d3563b429  core-v-verif.patch
d4ba4a0c3157451603aff2593bf243922bff0c5146406e18533cf81e7bc27b16  hpdcache.patch
DIGESTS
)
echo "$RUNNER_TEMP/obi-venv/bin" >> "$GITHUB_PATH"

# The version-only baseline cache cannot authenticate the complete source SHA.
sudo apt-get -q update
sudo apt-get -qy install autoconf bison flex help2man libfl-dev g++ make strace
verilator_sha=848d926ebd4addacacd294dc84e35d9d4ae8078c
git init -q "$RUNNER_TEMP/verilator-src"
(
  cd "$RUNNER_TEMP/verilator-src"
  git fetch -q --depth=1 https://github.com/verilator/verilator.git "$verilator_sha"
  git checkout -q --detach FETCH_HEAD
  git rev-parse HEAD > "$EVIDENCE/verilator-source.txt"
  test "$(cat "$EVIDENCE/verilator-source.txt")" = "$verilator_sha"
  autoconf
  ./configure --prefix="$RUNNER_TEMP/obi-verilator"
  make -j2
  make install
)
"$RUNNER_TEMP/obi-verilator/bin/verilator" --version | tee "$EVIDENCE/verilator-version.txt"
grep -Eq '^Verilator 5\.050([[:space:]]|$)' "$EVIDENCE/verilator-version.txt"
echo "$RUNNER_TEMP/obi-verilator/bin" >> "$GITHUB_PATH"

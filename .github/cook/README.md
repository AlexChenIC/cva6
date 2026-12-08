# Cook CI on GitHub Actions

Verilator TestHarness regressions of CVA6, run with the Cook recipes of
`cook.py`, in two tiers that share one runner and one evidence gate, plus a
static dashboard that shows them next to the Thales GitLab CI reference.

| Workflow | Runs on | What it runs |
|---|---|---|
| `cook-tier-ci-regression.yml` (Tier 1) | pull requests and pushes to `main` | a small selection on each target |
| `cook-tier2-regression.yml` (Tier 2) | `workflow_dispatch`, `workflow_call` | the Tier 1 tests and more upstream tests, on the same targets |
| `cook-ci-dashboard.yml` | `workflow_dispatch`, `workflow_call` | builds the dashboard site as an artifact; it never deploys |

## Targets and modes

Each tier runs one profile per target, defined in `prepare_testlists.py`
(`REGRESSION_CONFIG`). The workflows take their matrices from it, and a unit
test checks that the static Tier 1 matrix agrees with it.

| Target | Mode | Tier 1 tests | Tier 2 tests |
|---|---|---|---|
| `fpga_linux_cv32a6` | live Spike | 8 | 12 |
| `summit_titlis` | live Spike | 8 | 11 |
| `profile_rva20s64` | self-check | 2 | 11 |

- **live Spike**: Spike runs in tandem with the RTL and compares every retired
  instruction. A test passes only with a positive compared-instruction count,
  zero mismatches, a `SUCCESS` tandem end and the program's own `tohost` result,
  in Cook's report and in the native `testharness.log.yaml` alike.
- **self-check**: the program checks its own results and reports them through
  `tohost`. Cook does not trust tandem results on 64-bit or F/D targets with
  its Spike version (`flows/utils/tandem.py`), so `profile_rva20s64` stays
  self-checking; the dashboard shows "tandem N/A".

## Native Hello smoke

Tier 2 can also run, on request, the native Verilator TestHarness
`hello-world` that the Thales pipeline 66508 (CVA6 `c6ef9a6b`) ran on 24 AXI
targets: the original program of `flows/patterns/hello_world.py`, compiled
for each target's own `march`/`mabi` (its `isa.yml`), run on the target's
TestHarness built RTL only, without trace, with the `sim_timeout` of 300 s of
`flows/macros/full_regression.py`. It shows that the configuration builds and
runs the program to a `tohost` success; it does not verify the target's
extensions (H, MMU, PMP), and it is never a Spike comparison.

- **Targets**: `NATIVE_HELLO` in `prepare_testlists.py`, in five batches
  (A0: 3, A1: 4, A2: 6, A3: 5, A4: 6, 24 in all); each profile
  `hello-TARGET` is listed in `REGRESSION_CONFIG["smoke"]["tier2"]`, never in
  `tiers`, so "all profiles" still means the three regressions. Preview a
  selection with `prepare_testlists.py hello-plan --select A1`.
- **Running**: the `hello` input of `cook-tier2-regression`: batches, `all` or
  target names, comma-separated; with `profiles: none` a run has native Hello
  only. Each target is a job `TARGET / native Hello` with its own artifact
  `tier2-hello-TARGET`, apart from the regression of the same target.
- **Toolchain**: GCC 15.2.0, the release Thales used (`riscv-none-elf-gcc
  (GCC) 15.2.0`), not its binary. `build-gcc15.sh` builds it from the
  release tarballs of binutils 2.45, GCC 15.2.0 and newlib 4.5.0, pinned with
  their SHA-256 in `native_hello.py` (`GCC15`), with the configure options of
  `util/toolchain-builder` and one addition: a multilib for each base ISA and
  ABI of the targets (`multilibs()`, 12), since GCC's default list has none
  for e.g. `rv32imf/ilp32f`, and the `-nostartfiles` link of hello-world
  skips GCC's check for that. The job `GCC 15.2.0 for native Hello` builds it
  only when the cache has no build of its key (`native_hello.py gcc15-spec`:
  the spec, the script, the toolchain-builder options and the runner OS),
  about an hour, then every job restores that build. It is declared as
  `gcc-15` and as the targets' `default_toolchain` for native Hello jobs
  only; the regressions keep their GCC 13.2 and an unchanged `compiler.yml`.
  Before any native Hello runs, that job compiles and links `hello-world` for
  the planned targets, or all 24 with `hello_compile_check: all`
  (`native_hello.py probe`, artifact `native-hello-compile-probe`): a
  toolchain check, never a smoke result. The prebuilt xPack GCC 15.2.0-1 was
  tried first and does not fit: it implements `__thread` with emulated TLS,
  whose `malloc` reaches the `ecall` of libgloss's `_sbrk`, and hello-world
  ends in the trap handler (`tohost = 1337`).
- **Evidence** (`native_hello.py`, evidence gate v4): a pass needs Cook's
  `sw-compile` report of this target with its `march`/`mabi` and the pinned
  compiler; an ELF of the target's XLEN whose C and float-ABI flags are the
  target's (a library of another ISA shows there); a TestHarness built for
  this target, RTL, without trace or tandem; one passing `Run hello-world`
  step with `sim_timeout` 300; one `tohost` success line naming this target's
  ELF with a cycle count; and the ELF and model digests the runner recorded.
  The program prints no line, so no UART text is expected. A timeout, a
  signal, a success line alone or a missing piece of evidence is never a pass.
- **Counts**: the run summary counts regressions and native Hello smokes
  apart; the dashboard shows the smokes in their own table and keeps them out
  of pass rates, trends and the coverage matrix.

## AXI24 Thales ports

Tier 2 can also run, per AXI target, the tests Thales pipeline 66508 ran and
passed on that target through its UVM testlists (VCS), on this fork's
Verilator TestHarness of the same target. Thales results stay references:
another simulator and flow, never a fork result.

- **Frozen set**: `thales_port.json`, generated from a per-target inventory of
  66508 before any port ran and fixed by `required_sha256`. Per target it
  lists the suites (testlist, stage generic or specific, mode) and the test
  instances with their Thales status and cycles, plus pk-hello-world on the
  two FPGA targets. A test is required only if it passed on that target, is a
  self-checking program that needs nothing the TestHarness lacks, and is not
  already run by the original Tier 1/2 there. Not reproduced, with a reason:
  tests that need the UVM interrupt agent, the KPI window of a benchmark, an
  address the TestHarness maps elsewhere, tests Thales failed and tests added
  after 66508 (`thales_coverage.json`, shown by the dashboard). Diagnostic
  items (`mcause_warl`, which ends with `tohost = 1337` on the TestHarness)
  are never required. A later revision may only remove an item, with the run
  that failed and a diagnosis; modes never change after a failure.
- **Running**: the `ports` input: `all`, batches A0..A4 or targets,
  optionally `@generic` or `@specific`, or `diag:TARGET`. A port whose
  target's native Hello is also planned runs in the same job, after it,
  `TARGET / native Hello + Thales port`; else `TARGET / Thales port`. Preview
  with `prepare_testlists.py port-plan --select A0@generic`.
- **What a port does** (`run-tier-regression.py`): compiles each testlist
  with the GCC 15.2.0 of the native Hello at the target's ISA (with F added to
  the `_v` testlists, as `full_regression.py` does, checked with
  `riscv-isa-modify`); runs them on the target's notrace TestHarness, the
  model of the native Hello, never rebuilt; builds a live Spike model only for
  a live suite; builds pk and its Hello world for the target and runs them
  through HTIF with a 1200 s timeout.
- **No masking**: the native Hello is summarized, uploaded
  (`tier2-hello-TARGET`) and checked before its evidence is set aside; the
  port has its own steps, unified report, summary, artifact
  (`tier2-port-TARGET`, or `tier2-diag-TARGET`) and check. The dashboard judges
  each from its own artifact and check step, never from the job.
- **Evidence** (`port_evidence.py`, schema 5): per case, Cook's pass, the
  program's own `tohost` success line, ELF and model digests, the Spike
  checks for a live case, the pk build (riscv-pk commit, pk and
  `libpk_dtm.so` digests); the cases must be exactly the frozen plan of the
  stage. Unplanned runs leave a port incomplete.

## The evidence gate

`regression_summary.py` turns the Cook reports a profile leaves into
`ci-results/regression-summary.json`, which travels in the profile artifact:

- `summarize` reads the runner report, the batch and per-test Cook reports and
  the simulation logs, and records the DUT commit, the submodule commits and
  the tool versions. It never reads author data. Each live Spike test is also
  checked against its native `testharness.log.yaml` (instructions, mismatches,
  end cause), which must agree with Cook's tandem report.
- The unified pipeline report (`artifacts/reports/pipeline_report.html` and
  `.yml`) is judged, not only found. Cook writes it pass exactly when every job
  passed. Its `sha` (and `env.cva6.sha`) must be the tested commit, its counts
  must match its jobs, every `build/**/cook_report.yml` must be listed in it
  once (as a job or a child) and must agree with the status listed. A
  consistent report that says `fail` fails the profile even if every test
  looked clean; a missing, unreadable, contradictory or incomplete one makes
  it incomplete, never green. Summaries from before this check (schema 1 and
  2) are labelled as such.
- A test is `fail` on any failure signal, `unproven` when nothing failed but
  its evidence is missing, unreadable or contradictory, and `missing` when it
  did not run; only `pass` counts as passed. With `--expect-sha` the checked
  out commit must be that one.
- `gate` writes the step summary and fails the job unless every planned test
  ran and passed with the evidence of its mode. Cook's verdict decides; the log
  banner only confirms it. A failed, cancelled or missing step is never green.
- `aggregate` (Tier 2) checks that each planned profile left a passing summary
  of this run, of the profile's target and mode, tested at the commit the plan
  job froze (`--expect-sha`): summaries that agree on another commit, or name
  none, do not pass. It writes `tier2-run-summary.json`, the verdict of the run
  that the dashboard shows; the dashboard uses the same functions to judge.

"Tests" are program executions. Cook job counts, shown separately, also count
the compilations. Tier 1 runs 18 (8 + 8 + 2). Tier 2 runs 34: the same 18 and
16 more target/test pairs, which use 13 test names Tier 1 does not run. The 6
`integer-extra` tests the RV32 targets inherit from Tier 1 have the basis
`project-added`: they are not among the tests observed in the Thales CI. Tier 2
adds no tandem comparison on RV64.

## Adding a test to Tier 2

1. Find the test in an upstream testlist (`verif/tests/*.yaml`) and check that
   it needs nothing the TestHarness lacks (UVM agents, interrupts, ECC
   injection) and that the target implements what it uses.
2. Add a suite to the target's Tier 2 profile in `REGRESSION_CONFIG`, with its
   `source` testlist, its `tests`, `enabled` set to their count and a `basis`:
   - `thales-observed`: it passes on that target in the Thales CI;
   - `target-mapped`: the target's configuration supports it, not yet observed;
   - `project-added`: chosen for this CI, for example for coverage.
   A suite may set its own `march`, for example to compile atomics for a target
   that implements A when the profile ISA does not have it.
3. Run the unit tests, then the profile on its own:

   ```sh
   python3 -m unittest discover -s .github/cook/tests
   gh workflow run cook-tier2-regression.yml -f profiles=tier2-rv64
   ```

Never relax a target's mode or edit a test to make it pass. A test that passes
in the Thales CI but not here goes to `TIER2_EXCLUSIONS`, for the targets where
it fails only, with what the evidence shows, whether the cause is `confirmed`
or still `pending`, and when to try it again. Thales runs its testlists on the
UVM testbench without live Spike, so live Spike can expose reference model
gaps, and the TestHarness answers fewer addresses than the UVM memory model.

## Running Tier 2

- Manually: run `cook-tier2-regression` with no input for all profiles, or with
  `profiles` (comma-separated) to localize a problem. Such a run is shown as a
  subset on the dashboard, and it passes when the profiles it chose pass.
  `hello` adds native Hello smokes and `ports` Thales ports (see above).
- Nightly: add a schedule to `cook-tier2-regression.yml` on the default branch,

  ```yaml
  on:
    schedule:
      - cron: "41 3 * * *"   # UTC
  ```

  or call it from a scheduled workflow with `uses:` and the `ref` to test.

Runs are never cancelled by newer ones nor retried automatically.

Artifacts: each target's evidence bundle (Cook reports, logs, native tandem
YAML, regression summary) is kept 14 days, `tier2-run-summary` 90 days and the
`cook-ci-site` dashboard build 14 days. The dashboard history keeps the
figures of every collected run after its artifacts expire.

## The dashboard

`dashboard/dashboard.py` has three steps, which `cook-ci-dashboard.yml` runs:

```sh
GITHUB_TOKEN=... python3 .github/cook/dashboard/dashboard.py collect \
    --repository OWNER/REPO --history history.json --pending pending.json \
    --source tier1:.github/workflows/cook-tier-ci-regression.yml@main \
    --source tier2:.github/workflows/cook-tier2-regression.yml@main
python3 .github/cook/dashboard/dashboard.py thales --output thales.json
python3 .github/cook/dashboard/dashboard.py render --history history.json \
    --thales thales.json --pending pending.json --output site
```

- `collect` reads completed runs of the given workflow paths and branches,
  downloads each profile artifact into memory, validates its summary and keeps
  one record per run attempt. Collecting again adds nothing. Runs are kept with
  their evidence, so a record outlives its artifact. Timeouts, resets, 429 and
  5xx answers are retried; a run that still cannot be read is left for the next
  collection instead of being recorded as broken, and a workflow path that
  does not exist yet simply has no runs.
- Evidence GitHub does not serve yet is read later, not recorded as missing.
  When the step that uploads an artifact succeeded but the artifact is not
  listed yet, or its download answers 404, within its retention (14 days for a
  target bundle, 90 for `tier2-run-summary`), the run is left out and named in
  `--pending` (a note on the page, never a record) and recorded once by a
  later build. When the upload step failed, was skipped or did not run, the
  artifact is missing and the run shows red or incomplete, as GitHub ended it.
  An artifact listed as expired, answering 410, or absent after its retention
  is recorded as `expired` and blocks nothing. A cancelled run is recorded as
  cancelled. A 401 or 403 stops the build: a refused read is not evidence. A
  source that cannot be listed fails `collect`, so the page is never silently
  stale.
- A run is checked against its plan: the fixed matrix of Tier 1, or the
  profiles its aggregate job planned for Tier 2 (from `tier2-run-summary`), so
  a manual run of two profiles is a complete subset. While some planned matrix
  jobs are listed and others are not yet, or a successful Tier 2 run lists
  neither its summary job nor `tier2-run-summary` yet, the run is left for
  later in the same way; it is never kept as a partial or incomplete run. A
  failed run is recorded as failed at once. After the 14-day retention,
  a planned target whose job was never listed is recorded as missing. A job
  outside the plan, or a run summary that names no plan, is never a pass.
- `thales` reads the latest pipeline of `main` from the public Thales dashboard
  data: per target, the UVM testlist results and the state of each tier test.
  Thales runs them with VCS on the UVM testbench without a live Spike
  comparison. If the data cannot be read the section says so; data older
  than 72 h is marked stale. No log, author or commit title is copied.
- `render` writes `index.html`, titled "CVA6 Github Action Tier CI Dashboard"
  and laid out like the earlier engineering board:
  - three cards, **Tier 1**, **Tier 2** (the latest nightly; without one it
    says so and names the latest manual run, never in its place) and **Thales
    Reference** (whether its data could be read apart from whether its
    pipeline passed), each with one badge and the targets that did not pass;
  - the coverage matrix of each tier: targets by the test groups the run
    selected, each cell the worst state of its tests with passed/planned and
    a link to the target, and the per-test matrix below it; the legend of
    each table lists the states its cells show;
  - the trends of the last 20 full-matrix runs, one chart per tier: pass rate
    (passed over planned tests, left axis) and wall clock (minutes, right
    axis). Only a run that gave every planned test a verdict has a rate; a
    cancelled or incomplete run is a grey mark that breaks the line, never 0%.
    Nightly and manual Tier 2 runs are separate series behind a switch. Each
    point links to its run; runner minutes are in the table below the chart;
  - the run history, one line per run.

  Each run has a page and a JSON record under `runs/`. The site has no script, loads nothing from elsewhere and
  escapes every value. A Thales test reported "not observed" was not seen in
  that reference pipeline for that target, which does not mean Thales never
  runs it.

The history can live in `data/history.json` on a branch:

- `seed` reads it. It starts a new history only when the repository can be
  read and the branch does not exist; a refused, limited or failed read, a
  branch without the file or a file that is not a valid history stops the
  build. It reports the branch commit it read (`history-base`).
- `check-history` compares the new history with that one: every earlier
  record must be there unchanged, and a build started for a run (for example a
  finished nightly, `expected-run`) must hold that run with the conclusion
  GitHub gave it, so a failed nightly is published as failed and an unreadable
  one stops the build for a later retry. Only a successful full-matrix run may
  show as passing. A history with no run is refused: there is nothing to
  publish.

`cook-ci-dashboard.yml` runs these steps with read permissions and uploads the
`cook-ci-site` artifact; it never deploys and never writes the branch. To
publish, a maintainer can add a job that downloads the artifact and runs
`actions/deploy-pages`, and a job that commits `data/history.json` on top of
`history-base` only, with a plain push, so a concurrent write is refused
rather than overwritten. The Thales reference never stops the build.

## Tests

```sh
python3 -m unittest discover -s .github/cook/tests
```

They cover the registry and the workflow matrices (including that the two
tiers share their steps and evidence paths), the evidence gate on synthetic
Cook reports and native tandem YAML (zero comparisons, mismatches, missing,
malformed or contradictory evidence, cancelled steps, other targets, other
commits, the unified report), the collection (deduplication, attempts, every
non-green state, retries, evidence not served yet, expiry), the history (first
publication, failed reads, lost or changed records, the expected run, an empty
history) and the rendering (cards, overview, trend gaps and series, escaping,
links, nothing loaded from elsewhere).
The Tier 2 plan job runs them before any simulation.

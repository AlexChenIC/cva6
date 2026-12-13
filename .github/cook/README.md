# Cook CI on GitHub Actions

Verilator TestHarness regressions of CVA6, run with the Cook recipes of
`cook.py`, in two tiers that share one runner and one evidence gate, plus a
static dashboard that shows them next to the Thales GitLab CI reference.

| Workflow | Runs on | What it runs |
|---|---|---|
| `cook-tier-ci-regression.yml` (Tier 1) | pull requests and pushes to `main`, `workflow_dispatch` | a small selection on each target |
| `cook-tier2-regression.yml` (Tier 2) | `workflow_dispatch`, `workflow_call` | the Tier 1 tests and more upstream tests, on the same targets |
| `cook-ci-dashboard.yml` | `workflow_dispatch`, `workflow_call` | builds the dashboard site as an artifact; it never deploys nor writes |
| `cook-axi24-hello.yml` (AXI24 native Hello) | `workflow_dispatch` | the original `hello-world` on the enabled AXI targets; not part of either tier nor of the dashboard |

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
  self-checking.

"Tests" are program executions. Cook job counts, shown separately, also count
the compilations. Tier 1 runs 18 (8 + 8 + 2). Tier 2 runs 34: the same 18 and
16 more target/test pairs, which use 13 test names Tier 1 does not run. The 6
`integer-extra` tests the RV32 targets inherit from Tier 1 have the basis
`project-added`: they are not among the tests observed in the Thales CI. Tier 2
adds no tandem comparison on RV64.

## The evidence gate

`regression_summary.py` turns the Cook reports a profile leaves into
`ci-results/regression-summary.json`, which travels in the profile artifact.

- `summarize` reads the runner report, the batch and per-test Cook reports and
  the simulation logs. It never reads author data. Each suite must report
  exactly one batch row per planned test. Duplicate rows invalidate the
  evidence, and a failed row fails the profile in either order. For live
  Spike tests, the instruction count, mismatches and end cause in the native
  `testharness.log.yaml` must agree with Cook's tandem report. A numeric
  exit code recorded by either report must be zero.
- The unified pipeline report (`artifacts/reports/pipeline_report.html` and
  `.yml`) is judged, not only found. Its `sha` (and `env.cva6.sha`) must be the
  tested commit, its counts must match its jobs, and every
  `build/**/cook_report.yml` must be listed in it once and agree with the
  status listed. A failure recorded in the unified report or a delivered
  recipe fails the profile. A missing, unreadable or contradictory report
  leaves the profile incomplete when the other evidence shows no failure.
- A test is `fail` on any failure signal, `unproven` when nothing failed but
  its evidence is incomplete, and `missing` when execution is unconfirmed.
  An explicit TestHarness failure marker takes precedence over a successful
  tohost banner anywhere in the same log. A missing batch row without other
  execution evidence counts toward `planned` and `missing` only. Failures
  recorded by the runner, a batch or another test still fail the profile.
  Only `pass` counts as passed. A profile is `pass`, `fail` or
  `incomplete`; a known failure stays `fail`, and missing evidence is never
  `pass`.
- The tested commit is the one the job checked out, recorded by
  `prepare-job` before anything else (`ci-results/source-revision.txt`). It
  must be the commit given with `--expect-sha`: `github.sha` in Tier 1, which
  for a pull request is the merge commit GitHub made (the summary also records
  the base and head), and in Tier 2 the commit the plan job froze. The
  launcher (the event's commit and ref and the workflow file) is recorded
  apart and never stands for the tested commit.
- Each summary names its GitHub run, run attempt and event. Without them it
  cannot pass.
- `gate` requires `--expect-profile`, `--expect-target` and `--expect-sha`
  from the calling job. It checks these values and the current GitHub run,
  attempt and event before accepting the summary. Both `gate` and `aggregate`
  require the exact planned tests, successful per-test evidence for their
  mode and totals that agree with the individual tests.
- `aggregate` (Tier 2) checks the plan against the registry (each entry once,
  one tier) and that each planned profile left a passing summary of this run
  attempt and event, of the profile's target, mode and planned tests, tested
  at the commit the plan froze. A summary that agrees on another commit, or
  names none, does not pass. It writes `tier2-run-summary.json`, the verdict of
  the run. A re-run attempt has to produce the summaries of every profile
  again: summaries of an earlier attempt do not count.

A failed, cancelled or skipped step is never green, and a passing workflow run
is no certification of the core: it says that the planned tests passed with
the evidence above, on the commit recorded.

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
3. Run the unit tests, then the profile on its own.

Never relax a target's mode or edit a test to make it pass. A test that passes
in the Thales CI but not here goes to `TIER2_EXCLUSIONS`, for the targets where
it fails only, with what the evidence shows, whether the cause is `confirmed`
or still `pending`, and when to try it again. Thales runs its testlists on the
UVM testbench without live Spike, so live Spike can expose reference model
gaps, and the TestHarness answers fewer addresses than the UVM memory model.

## Running Tier 2

Run `cook-tier2-regression` with no input for all profiles, or with `profiles`
(comma-separated) to localize a problem; a subset passes when the profiles it
chose pass. `workflow_dispatch` needs the workflow on the default branch.
Another workflow can call it with `uses:`, the `ref` to test and a `trigger`
label. Tier 2 has no schedule of its own. Runs are never cancelled by newer
ones nor retried automatically.

Artifacts: each target's evidence bundle (Cook reports, logs, native tandem
YAML, regression summary) is kept 14 days, `tier2-run-summary` 90 days and the
`cook-ci-site` dashboard build 14 days. The dashboard history keeps the
figures of every collected run after its artifacts expire.

## AXI24 native Hello

`axi24_targets.json` registers the 24 targets of `config/target` whose
`testbench_cfg.yml` says `hier: axi`, in five batches (A0 to A4), with the
march/mabi of their `isa.yml` and the XLEN and RVH of their `rtl_cfg_pkg.sv`;
`axi24.py check` fails when the tree no longer agrees. Only `enabled` targets
can be planned. The default input selects `fpga_linux_cv32a6` alone. Pass a
comma-separated list of enabled target names or a fully enabled batch to run more.

`cook-axi24-hello.yml` runs, for each target its `hello` input names, the jobs
`sw-compile`, `verilator-testharness-comp` and `verilator-testharness-run` of
`flows/macros/full_regression.py`: the `hello-world` of
`flows/patterns/hello_world.py`, compiled for the target's ISA with GCC 15.2.0
(the `riscv-none-elf-gcc (GCC) 15.2.0` of the Thales pipelines), on the RTL
TestHarness without trace or tandem, judged by its `tohost` result. One
program execution per target; no Spike comparison.

- GCC 15.2.0 is built once from pinned release tarballs (`build-gcc15.sh`,
  each download bounded, retried and checked against its SHA-256) and cached
  under the key `gcc15.py spec` prints. That job runs no Cook command.
- The Hello jobs clone none of `flows/repo_config/dependencies.yml`:
  `prepare_dependencies.py --repos none` applies the submodule patches only,
  offline, and records it. Asked for repositories, it clones each on its own,
  within a time limit, retried, and counts a clone only once it is on its
  pinned commit with its patches.
- `native_hello.py summarize` and `gate` judge one target, `aggregate` the
  run: a target without a valid summary, or whose toolchain or dependencies
  were not ready, is `missing` and fails the run.

### Thales pipeline 66508

The optional `thales` dispatch input runs the cases for each selected target
after its original Hello passes. The target reuses its RTL TestHarness. Only
the live Spike case also builds a tandem model. The default runs Hello alone.

`axi24_thales_cases.tsv` freezes 1,081 target and program instances against
pipeline 66508 at `c6ef9a6b53272c1e708ef2ba85229a57eb4a4f4f`. Each row names
its source report, testlist entry, program digest, ISA, ABI and execution mode.
The archived pilot accepted 1,043 of these instances and diagnosed 38. Both
groups run on the candidate. A job archives each application ELF, the model
digest, Cook reports, raw exits and input identities in `axi24-thales-<target>`.
The run aggregate checks the frozen IDs and rereads the archived evidence.
It fails if any selected case fails or lacks evidence. VCS/UVM self-checks
ported to Verilator retain their original reference and their ported status.

## The dashboard

`dashboard/dashboard.py` has these steps, which `cook-ci-dashboard.yml` runs
with read permissions only:

```sh
GITHUB_TOKEN=... python3 .github/cook/dashboard/dashboard.py collect \
    --repository OWNER/REPO --history history.json --pending pending.json \
    --source tier1:.github/workflows/cook-tier-ci-regression.yml@main \
    --source tier2:.github/workflows/cook-tier2-regression.yml@main
python3 .github/cook/dashboard/dashboard.py thales --output thales.json
python3 .github/cook/dashboard/dashboard.py render --history history.json \
    --thales thales.json --pending pending.json --output site
```

- `collect` reads the completed runs of the given workflow paths and branches
  (a workflow that calls Tier 2 with `uses:` is a source too), validates each
  profile summary with `regression_summary.py` and keeps one record per run
  attempt. The verdicts are the evidence gate's: the dashboard only combines
  them with the conclusions GitHub gave the jobs. Each record names the
  repository, workflow path, run, attempt, event, the tested commit from the
  evidence and, apart, the launcher; the commit of the workflow run is never
  taken for the tested one. Collecting again adds nothing.
- A run lists the artifacts of all its attempts under the same names. Every
  artifact of a name is read, and only the one whose summary names this run,
  attempt and event is used, whatever the order of the listing. The Tier 2
  run summary is bound the same way: a summary of another run, attempt or
  event, or of none, never lets the run pass, whatever its targets' evidence.
- GitHub lists a run at its latest attempt. Earlier attempts the history
  lacks are read from their own jobs and evidence (`/attempts/N`), so a first
  attempt that failed before a rerun passed is still recorded.
- Evidence GitHub does not serve yet is read later, never recorded as
  missing: the run is named in `--pending` (a note on the page) and recorded
  once by a later build. A run whose upload step failed, was skipped or did
  not run is recorded as GitHub ended it. An artifact past its retention is
  `expired`. A refused read (401, 403) or a source that cannot be listed stops
  the build.
- Such a run is found again by every build, even after newer runs push it
  off the first page of the listing: `collect` reads the listing page after
  page while its runs are younger than 120 days (the 90-day retention of the
  run summary and a 30-day margin), at most 30 pages per source. Nothing is
  kept between builds for this. A run left for later is thus recorded by the
  first build after its evidence comes, or as `expired` by the first build
  after its retention; a build in that 30-day margin is needed. A page that
  cannot be read, or more pages of young runs than that, stops the build.
- Runs of an earlier implementation (summaries of an older schema, or the
  jobs of the native Hello and Thales port pilots) are skipped and named,
  never recorded. Records already in a history, of any earlier version, are
  read as they are.
- A run is checked against its plan: the fixed matrix of Tier 1, or the
  profiles the Tier 2 plan froze (`tier2-run-summary`).
- `thales` reads the latest pipeline of `main` from the public Thales
  dashboard data. Only the public report
  (`https://riscv-ci.pages.thales-invia.fr/cva6-dashboard/`) is linked; no
  page that needs a sign-in, no log, author or commit title is copied.
- `render` writes `index.html`, titled "CVA6 Github Action Tier CI Dashboard":
  - three cards, **Tier 1**, **Tier 2** and **Thales Reference**. Tier 2 shows
    the latest nightly; without one it says so and names the latest manual run,
    never in its place. A first attempt of a scheduled run whose evidence is
    not readable yet still stands for its night: shown as GitHub concluded it
    (red stays red, otherwise pending), with no test count, never green;
  - the test coverage matrix of each tier, of the run its card shows, never
    of another one. A run that left no plan (its plan job failed) shows its
    failure and reasons and no table: it has no denominator. An earlier
    full-matrix run is then only named, as a reference. For Tier 2 it first
    gives the verdict of the run (run, attempt, event, tested and planned
    commit, the reasons), then one group per kind of test the run planned: **Base
    regression** (targets by test groups, then per test), and, for records
    that have them, **Native Hello** and **AXI24 Thales Port**. Each group is
    counted against its own plan only and is never mixed with another. A
    group the run did not plan is "not selected" and counts nothing.
    Failed after execution, not executed, ran without complete evidence, no
    readable evidence, cancelled and not selected are different states. Each
    target shows its configuration name and mode; a name derived from the
    configuration files is marked so. Each legend lists only the states its
    table shows;
  - the trends of the last 20 full-matrix runs: pass rate and wall clock. A
    cancelled or incomplete run breaks the line, never 0%. Nightly and manual
    Tier 2 runs are separate series; the nightly one has a point for every
    window, a gap for one without a plan or with its evidence pending. Each
    point links to its run;
  - the run history, one line per run.

  A later attempt of a scheduled run is a rerun: it is shown, marked so, but
  the nightly card and trend keep attempt 1, the natural result of that night.
  The Tier 2 exclusions and the Thales reference are published as data
  (`data/exclusions.json`, `data/thales.json`), not as a section of the page.
  Each run has a page and a JSON record under `runs/`. The site has no script,
  loads nothing from elsewhere and escapes every value.

The history can live in `data/history.json` on a branch:

- `seed` reads it. It starts a new history only when the repository can be
  read and the branch does not exist; a refused or failed read, a branch
  without the file or a file that is not a valid history stops the build.
- `check-history` requires every earlier record unchanged and, for a build
  started for a run (`expected-run`), that run with the conclusion GitHub gave
  it. Only a successful full-matrix run may show as passing.

`cook-ci-dashboard.yml` uploads the `cook-ci-site` artifact; it never deploys
and never writes the branch. Publishing is the repository maintainers' choice.

## Tests

```sh
python3 -m unittest discover -s .github/cook/tests
```

They cover the registry and the workflow matrices (including that the two
tiers share their steps and evidence paths) and the evidence gate on synthetic
Cook reports and native tandem YAML: zero comparisons, mismatches, missing,
malformed or contradictory evidence, cancelled steps, other targets, modes,
tests, commits, runs, attempts or events, the plan of a run and the unified
report. They are fixtures: no simulation runs. The AXI24 tests check the
registry against `config/target`, the GCC 15.2.0 spec and its check, the
dependency preparation on local repositories, and the native Hello evidence
and runner on fixtures modelled on the pilot's reports. The Tier 2 plan job runs them
before any simulation. The dashboard tests play collections and renders on
fake GitHub answers and on records of real runs
(`tests/data/dashboard-samples.json`), including summaries of another run
attempt, a first attempt found behind a rerun, a nightly whose plan failed
and a run pushed off the first page of a paged listing
(`tests/test_dashboard_windows.py`).

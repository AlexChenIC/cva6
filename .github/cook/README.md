# Cook CI on GitHub Actions

Verilator TestHarness regressions of CVA6, run with the Cook recipes of
`cook.py`, in two tiers that share one runner and one evidence gate.

| Workflow | Runs on | What it runs |
|---|---|---|
| `cook-tier-ci-regression.yml` (Tier 1) | pull requests and pushes to `main`, `workflow_dispatch` | a small selection on each target |
| `cook-tier2-regression.yml` (Tier 2) | `workflow_dispatch`, `workflow_call` | the Tier 1 tests and more upstream tests, on the same targets |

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
YAML, regression summary) is kept 14 days and `tier2-run-summary` 90 days.

## Tests

```sh
python3 -m unittest discover -s .github/cook/tests
```

They cover the registry and the workflow matrices (including that the two
tiers share their steps and evidence paths) and the evidence gate on synthetic
Cook reports and native tandem YAML: zero comparisons, mismatches, missing,
malformed or contradictory evidence, cancelled steps, other targets, modes,
tests, commits, runs, attempts or events, the plan of a run and the unified
report. They are fixtures: no simulation runs. The Tier 2 plan job runs them
before any simulation.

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
  zero mismatches, a `SUCCESS` tandem end and the program's own `tohost` result.
- **self-check**: the program checks its own results and reports them through
  `tohost`. Cook does not trust tandem results on 64-bit or F/D targets with
  its Spike version (`flows/utils/tandem.py`), so `profile_rva20s64` stays
  self-checking; the dashboard shows "tandem N/A".

## The evidence gate

`regression_summary.py` turns the Cook reports a profile leaves into
`ci-results/regression-summary.json`, which travels in the profile artifact:

- `summarize` reads the runner report, the batch and per-test Cook reports and
  the simulation logs, and records the DUT commit, the submodule commits and
  the tool versions. It never reads author data.
- `gate` writes the step summary and fails the job unless every planned test
  ran and passed with the evidence of its mode. Cook's verdict decides; the log
  banner only confirms it. A failed, cancelled or missing step is never green.
- `aggregate` (Tier 2) checks that each planned profile left a passing summary
  of the same commit.

"Tests" are program executions. Cook job counts, shown separately, also count
the compilations.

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
in the Thales CI but not here goes to `TIER2_EXCLUSIONS`, with the cause found
in the evidence: Thales runs its testlists on the UVM testbench without live
Spike, so live Spike can expose reference model gaps, and the TestHarness
answers fewer addresses than the UVM memory model.

## Running Tier 2

- Manually: run `cook-tier2-regression` with no input for all profiles, or with
  `profiles` (comma-separated) to localize a problem. A partial run is shown as
  a subset on the dashboard.
- Nightly: add a schedule to `cook-tier2-regression.yml` on the default branch,

  ```yaml
  on:
    schedule:
      - cron: "41 3 * * *"   # UTC
  ```

  or call it from a scheduled workflow with `uses:` and the `ref` to test.

Runs are never cancelled by newer ones nor retried automatically.

## The dashboard

`dashboard/dashboard.py` has three steps, which `cook-ci-dashboard.yml` runs:

```sh
GITHUB_TOKEN=... python3 .github/cook/dashboard/dashboard.py collect \
    --repository OWNER/REPO --history history.json \
    --source tier1:.github/workflows/cook-tier-ci-regression.yml@main \
    --source tier2:.github/workflows/cook-tier2-regression.yml@main
python3 .github/cook/dashboard/dashboard.py thales --output thales.json
python3 .github/cook/dashboard/dashboard.py render \
    --history history.json --thales thales.json --output site
```

- `collect` reads completed runs of the given workflow paths and branches,
  downloads each profile artifact into memory, validates its summary and keeps
  one record per run attempt. Collecting again adds nothing. Runs are kept with
  their evidence, so a record outlives its artifact. Timeouts, resets, 429 and
  5xx answers are retried; a run that still cannot be read is left for the next
  collection instead of being recorded as broken, and a workflow path that
  does not exist yet simply has no runs.
- `thales` reads the latest pipeline of `main` from the public Thales dashboard
  data: per target, the UVM testlist results and the state of each tier test.
  Thales runs them with VCS on the UVM testbench without a live Spike
  comparison. If the data cannot be read the section says so; data older
  than 72 h is marked stale. No log, author or commit title is copied.
- `render` writes `index.html` with the sections **Tier 1**, **Tier 2** and
  **Thales Reference**, one page and JSON record per run under `runs/`, and the
  data under `data/`. The site has no script and escapes every value.

`cook-ci-dashboard.yml` only uploads the `cook-ci-site` artifact, with read
permissions. To publish it, a maintainer can add a job that downloads it and
runs `actions/deploy-pages` with `pages: write` and `id-token: write`, and keep
the history between runs, for example by seeding the next build with the
previous `data/history.json` through the `history-artifact` input.

## Tests

```sh
python3 -m unittest discover -s .github/cook/tests
```

They cover the registry and the workflow matrices, the evidence gate on
synthetic Cook reports (zero comparisons, mismatches, missing or malformed
reports, cancelled steps, other targets), the collection (deduplication,
attempts, every non-green state, retries) and the rendering (labels, escaping,
links).
The Tier 2 plan job runs them before any simulation.

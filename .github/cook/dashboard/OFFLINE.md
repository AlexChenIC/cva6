# Local AXI24 dashboard review

Use the C3 renderer, a separate local history snapshot, a local Thales reference
and a fresh output directory. No collection or publication is required. Standard
rendering leaves out the candidate layer unless explicitly requested.

```sh
python3 -B .github/cook/dashboard/dashboard.py render \
  --history /local/history.json --thales /local/thales.json \
  --offline-axi24 /local/manifest.json --output /local/new-site
```

Open index.html for the archived C3 snapshot. candidate.html and failures.html
are the newest full dispatch and its failures. coverage.html and
sample-failures.html show the pinned historical sample. Each dispatch has a
permanent local page keyed by run and attempt. The original C3 history, scheduled
windows, pending evidence and trends never include the manual AXI24 data.
The archived public Thales card may contain only an abbreviated commit and a
snapshot_selected aggregate. It does not provide any fork results.

## Add a full run

```sh
python3 -B .github/cook/dashboard/add_matrix.py \
  /local/manifest.json /local/matrix/run-ID-attempt-N /local/next.json
```

The archive directory must contain run.json, jobs.json, artifacts.json,
archive-index.json and the original Hello and Thales result ZIPs. Supply
`--handoff /local/P02_INPUTS.json` for the optional v1 independent cross-check,
including the separate base tiers. Then render into a fresh output using
next.json. The helper infers the full selection from the recorded dispatch title,
checks the local commit, single parent, tree and registry, and refuses a partial
selection or conflicting identity. It creates a new file exclusively. A manifest
entry alone is not validation. Check the rendered evidence, verdicts and issues
against the original packets. Do not copy a previous output into a fresh site.

The manifest uses absolute paths for objects (a local Git object store),
reference (frozen TSV), pipeline (original gzip), diagnostics (v2 TSV) and
diagnostics_sha256. Each entry in runs identifies directory, id, attempt, batch,
sha, parent and tree. The handoff and handoff_digest pair binds the independent
tables. Earlier receipts may instead use returned and input_index. sample_keys
pins the original run.attempt identities for the historical sample. The newest
full dispatch is selected by timestamp, run and attempt even if it failed.
Each target stays on the same recorded revision. A different freeze, workflow,
branch, title schema or diagnostic inventory needs another review.

## Evidence contract

Only the existing judged results and explicit step status drive the display.
Never run commands from a ZIP. Metadata, digest, CRC, source, plan and case
identities are checked. An invalid identity or inconsistent handoff stops the
build. Missing evidence and unproven evidence are distinct from an unknown
denominator. For a tool preparation failure, both simulation steps must be
explicitly skipped and both setup-only packages must corroborate the absence
of results before the port IDs are shown as NOT_RUN. The aggregate Hello DUT
can be null. Preserve it and check each target independently. Never promote
a checkout alone to execution. A prior diagnostic label does not waive a FAIL.

Configuration names use matrix.description in doc.yml at the appropriate
revision. Generated cross configurations and ISA/ABI fallbacks are marked.
Expand a target for its source and original result links.

display_review.py is an isolated rehearsal helper. Its compact snapshot model
contains no production history. The display digest must come from an independent
approval in any future integration. The live history base, manifest, publishing
paths, runtime, privacy checks and authorization must be reviewed separately.
No workflow invokes this helper. Never use any preview as a production seed.

## Manual candidate projection

The optional workflow_call input manual-snapshot defaults to false. In a release
rehearsal the enabled path reads only manual.json, validates its pinned SHA-256,
inventory, dispatch fingerprints and official record floor, and runs public_gate.py
before upload. Local manifest paths and archives are never site inputs. Keep each
full attempt in a separate page. The five historical batches are a fixed sample.
A complete run can have a failing verdict. Never replace a missing result with an
older pass or add these manual dispatches to the collector sources.

The reviewed projection and its digests must change together after independent
verification of a new handoff. Do not publish without separate approval of the
data and the release. Restoring the previous caller and renderer must preserve
the latest history, including records appended after this snapshot.

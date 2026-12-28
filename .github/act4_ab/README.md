# AB04 candidate only

This experiment covers only the original ACT4 rv32i/I/I-add-00.S and one separately
registered control on the AXI fpga_linux_cv32a6 TestHarness. It has no production
entry, dispatch control, cache, secrets, results import or release authority.
The Cook checks, C3 hardware configuration, native driver and source stay intact.

## Inputs

* The immutable riscv-arch-test B0 tarball supplies the licensed original, assembly
  environment and configuration templates. Verify the archive and each selected member.
  Testgen is not required on the guest. The GCC release tag comes from the same
  project's Dockerfile. Both GNU and Sail asset digests come from fixed release records.
* profile_recipe.json contains parameters and edits against B0 templates for this one
  target. Rebuild all five files, verify the five hashes, read the convention text
  from the Gemfile.lock-pinned udb-gen 0.1.15 source, and reproduce the locked UDB
  header. This limited renderer requires the original header digest and does not
  perform general UDB schema validation. Keep the hardware ISA and the per-test
  march separate. B0 drives TEST_FLEN=32 for this assembly case.
* Verify every wheel, RECORD, native dependency, C3 Gitlink including the nested
  divider and yaml-cpp, and all eight patch inputs. Only the original C3 submodule
  patch routine is needed. C3 lacks a submodules-only CLI flag. Native cook.py
  checks the pinned revision and patch series for elaboration and both invocations.
  Rebuild Verilator and the tree's vendor Spike libraries. The hosted Ubuntu image
  and installed compiler are measured, not independently attested. Root-owned,
  non-writable system executables may be packaged with multiple links. Evidence
  and extracted files remain single-link only. Check wheel name and version,
  RECORD and each payload before allowing an empty package marker. Reject empty
  ELFs, signatures and logs.
* The adapted compilation and signature rules are from riscv/riscv-arch-test
  ffb1fffc78b264c6c0a0676532d89eaa2e8d8918, framework/src/act and tests/env
  (Apache-2.0). The CVA6 configuration source credits 10xEngineers, Harvey Mudd
  College and Eclipse Foundation, Apache-2.0 WITH SHL-2.1, and its model macros
  are Apache-2.0. The layout rules of udb-gen are BSD-3-Clause-Clear, copyright
  Jordan Carlin, Harvey Mudd College. Original notices and archive contents stay
  with the verified upstream inputs. No generated source or binary is shipped here.

## Evidence

Build a signature ELF, use Sail 0.13.1 with the exact profile, validate the entire
signature and its assembly conversion, and build the self-checking ELF. Resolve
begin_signature in a file-backed writable load segment. Change only bit zero of
the first signature byte in a second file. Keep the original unchanged. Both
cases use their own import manifest and a single newly built model.

Only an exact original PASS with 392 ordered ADD retirements and a raw FAIL
with the specific pre-test canary mismatch satisfy the pair. The latter must
write 3, decode to 1 and return 1 through both processes. The control demonstrates
rejection of a corrupted canary and does not demonstrate a faulty ADD instruction.
The publication gate checks a bounded, typed proof separately, including failures.
Failure reports carry a bounded cause label and digests only. No exception
text, logs, models, ELFs or traces are uploaded. An absent proof or an incomplete
experiment cannot pass. A green experiment would establish neither Tier 1
acceptance nor architecture certification.

Offline synthetic checks use Python 3.12 and the standard library only.
They are separate from runner results.

    python3.12 -ISB .github/act4_ab/test_ab.py

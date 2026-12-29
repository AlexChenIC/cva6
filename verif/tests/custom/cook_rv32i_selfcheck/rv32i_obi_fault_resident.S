// Copyright 2026 OpenHW Foundation
// SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
//
// Testbench self-check of the cv32a60x OBI probe, RV32I, M-mode, no libc:
// a load from 0x80100000, past the 1 MiB memory of the probe testbench but
// inside the cacheable/executable region of cv32a60x (no PMP entry). The
// probe must answer it with an error and fail the run; it must never
// return data as if the access had succeeded. If the load ever completed
// without a trap, the program would store 1 to tohost (pass), which the
// run must not report.

  .section .text.init, "ax", @progbits
  .option norvc
  .globl _start
_start:
  li    t0, 0x80100000
  lw    t1, 0(t0)
  li    a0, 1
  la    t2, tohost
  sw    a0, 0(t2)
halt:
  j     halt

  // AK C3b: 7 original words, then nine uncompressed padding words.
  // The unmodified machine trap vector at boot+0x40 parks here.
  // No GPR, memory or CSR destination. Reaching the sentinel still fails.
  .rept 9
    addi zero, zero, 0
  .endr
  .globl obi_fault_resident
obi_fault_resident:
  jal   zero, obi_fault_resident

  .section .tohost, "aw", @progbits
  .balign 64
  .globl tohost
tohost:
  .word 0, 0
  .balign 64
  .globl fromhost
fromhost:
  .word 0, 0

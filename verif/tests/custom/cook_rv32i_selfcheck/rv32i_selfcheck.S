// Copyright 2026 OpenHW Foundation
// SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
//
// Bare-metal M-mode self-check, RV32I base instructions only (no M/A/C/Zb*,
// no CSR), ILP32, no libc, no compiler-rt. Built by `./cook.py sw-compile`
// with --march rv32i --mabi ilp32 and the link.ld of the target, so the same
// program runs on cv32a60x (OBI) and on fpga_linux_cv32a6 (AXI TestHarness).
//
// Checks, in order (failure code in parentheses):
//   (1) a word initialised by the ELF .data reads back with its ELF value;
//   (2) a word stored to a cache line never read before reads back;
//   (3) a second stored word of that line reads back;
//   (4) a byte store merges into an ELF-initialised word of that line.
// End of test, riscv-tests convention: store (code << 1) | 1 to tohost,
// 1 for a pass. Built with -DSELFCHECK_NEGATIVE, check (2) compares the
// read value with a deliberately wrong expectation: the program itself
// detects the mismatch and stores (2 << 1) | 1 = 5 to tohost.

  .section .text.init, "ax", @progbits
  .globl _start
_start:
  // (1) ELF preload, read through the data bus
  la    s0, probe_preload
  lw    t0, 0(s0)
  li    t1, 0xC0DEF00D
  li    a1, 1
  bne   t0, t1, fail

  // (2)-(4) store, then load back, on a line not read before
  la    s1, probe_rw
  li    t2, 0x5A5AC3C3
  sw    t2, 0(s1)
  li    t3, 0x0F1E2D3C
  sw    t3, 4(s1)
  li    t4, 0xA5
  sb    t4, 9(s1)

  lw    t5, 0(s1)
#ifdef SELFCHECK_NEGATIVE
  li    t6, 0x5A5AC3C2      // deliberately wrong expectation
#else
  mv    t6, t2
#endif
  li    a1, 2
  bne   t5, t6, fail

  lw    t5, 4(s1)
  li    a1, 3
  bne   t5, t3, fail

  lw    t5, 8(s1)
  li    t6, 0x1122A544      // 0x11223344 with byte 1 replaced by 0xA5
  li    a1, 4
  bne   t5, t6, fail

  li    a0, 1
  j     write_tohost

fail:
  slli  a0, a1, 1
  ori   a0, a0, 1

write_tohost:
  la    t0, tohost
  sw    a0, 0(t0)
halt:
  j     halt

  .section .tohost, "aw", @progbits
  .balign 64
  .globl tohost
tohost:
  .word 0, 0
  .balign 64
  .globl fromhost
fromhost:
  .word 0, 0

  .section .data, "aw", @progbits
  .balign 64
probe_preload:
  .word 0xC0DEF00D
  .balign 64
probe_rw:
  .word 0xDEADBEEF, 0xDEADBEEF, 0x11223344, 0x00000000

// Copyright 2026 OpenHW Foundation
// SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
//
// C++ driver of the cv32a60x OBI probe testbench: clocks the model, stops on
// done_o (store of the DUT to tohost, responses drained) or after
// +max_cycles, and decodes the raw tohost value (riscv-tests convention:
// (code << 1) | 1, 1 for a pass). The verdict line keeps the TestHarness
// format; the exit code is 0 only for a pass.

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <string>

#include "Vcva6_obi_probe_tb.h"
#include "verilated.h"

int main(int argc, char **argv) {
  Verilated::commandArgs(argc, argv);
  uint64_t max_cycles = 200000;
  const char *arg = Verilated::commandArgsPlusMatch("max_cycles=");
  if (arg && *arg) max_cycles = std::strtoull(arg + std::string("+max_cycles=").size(), nullptr, 0);

  auto *top = new Vcva6_obi_probe_tb;
  top->clk_i = 0;
  top->rst_ni = 0;
  top->eval();

  const uint64_t reset_cycles = 10;
  uint64_t cycle = 0;
  while (!Verilated::gotFinish() && cycle < max_cycles + reset_cycles && !top->done_o) {
    if (cycle == reset_cycles) top->rst_ni = 1;
    top->clk_i = 1;
    top->eval();
    top->clk_i = 0;
    top->eval();
    cycle++;
  }
  top->final();

  const bool done = top->done_o;
  const uint32_t raw = top->tohost_o;
  const uint32_t cycles = top->cycles_o;
  const uint32_t errors = top->errors_o;
  std::printf("[obi-probe] driver: %llu clock cycles (%llu in reset), DUT cycles after reset %u\n",
              (unsigned long long)cycle, (unsigned long long)reset_cycles, cycles);
  std::printf("[obi-probe] driver: OBI address phases fetch %u load %u store %u, testbench errors %u\n",
              top->n_fetch_o, top->n_load_o, top->n_store_o, errors);

  int ret;
  if (Verilated::gotFinish() && !done) {
    std::fprintf(stderr, "*** FAILED *** (obi-probe: $finish/$fatal before tohost) after %u cycles\n", cycles);
    ret = 4;
  } else if (!done) {
    std::fprintf(stderr, "*** FAILED *** (obi-probe: no tohost write within %llu cycles) after %u cycles\n",
                 (unsigned long long)max_cycles, cycles);
    ret = 2;
  } else {
    std::printf("[obi-probe] driver: raw tohost value written by the DUT 0x%08x, decoded code %u\n", raw,
                raw >> 1);
    if (errors != 0) {
      std::fprintf(stderr, "*** FAILED *** (obi-probe: %u testbench error(s), tohost = %u) after %u cycles\n",
                   errors, raw >> 1, cycles);
      ret = 3;
    } else if (raw == 1) {
      std::fprintf(stderr, "*** SUCCESS *** (tohost = 0) after %u cycles\n", cycles);
      ret = 0;
    } else {
      std::fprintf(stderr, "*** FAILED *** (tohost = %u) after %u cycles\n", raw >> 1, cycles);
      ret = (raw >> 1) ? (int)(raw >> 1) : 1;
    }
  }
  delete top;
  return ret;
}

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
#ifdef N_OBI_60X
#include <unistd.h>
static std::string n_field(int argc, char **argv, const std::string& field) {
  const std::string prefix = "+n_" + field + "=";
  std::string value;
  for (int i = 1; i < argc; ++i) {
    const std::string arg(argv[i]);
    if (arg.compare(0, prefix.size(), prefix) != 0) continue;
    if (!value.empty()) return "UNKNOWN";
    value = arg.substr(prefix.size());
    if (value.empty() || value.size() > 128 ||
        value.find_first_not_of("abcdefghijklmnopqrstuvwxyz0123456789_-") != std::string::npos)
      return "UNKNOWN";
  }
  return value.empty() ? "UNKNOWN" : value;
}
#endif

#include "Vcva6_obi_probe_tb.h"
#include "verilated.h"

int main(int argc, char **argv) {
  Verilated::commandArgs(argc, argv);
  uint64_t max_cycles = 200000;
  const char *arg = Verilated::commandArgsPlusMatch("max_cycles=");
  if (arg && *arg) max_cycles = std::strtoull(arg + std::string("+max_cycles=").size(), nullptr, 0);

#ifdef N_OBI_60X
  const auto n_id = n_field(argc, argv, "run");
  const auto n_case = n_field(argc, argv, "case");
  const bool n_long = n_case == "dhrystone_0" || n_case == "coremark_0";
  const auto n_pid = static_cast<unsigned long>(::getpid());
  std::printf("N1 %s RUN OBSERVED %s %s %s %s %s %lx %llx\n", n_id.c_str(),
              n_field(argc, argv, "target").c_str(), n_field(argc, argv, "case").c_str(),
              n_field(argc, argv, "model").c_str(), n_field(argc, argv, "elf").c_str(),
              n_field(argc, argv, "hex").c_str(), n_pid, static_cast<unsigned long long>(max_cycles));
#endif
  auto *top = new Vcva6_obi_probe_tb;
  top->clk_i = 0;
  top->rst_ni = 0;
  top->eval();

  const uint64_t reset_cycles = 10;
  uint64_t cycle = 0;
  while (!Verilated::gotFinish() && cycle < max_cycles + reset_cycles && !top->done_o) {
    if (cycle == reset_cycles) top->rst_ni = 1;
#ifdef N_OBI_60X
    if (!n_long || cycle < reset_cycles) std::printf("N1 %s RISE %llx %x\n", n_id.c_str(),
                static_cast<unsigned long long>(cycle), unsigned(top->rst_ni));
#endif
    top->clk_i = 1;
    top->eval();
#ifdef N_OBI_60X
    if (!n_long || cycle < reset_cycles) std::printf("N1 %s FALL %llx\n", n_id.c_str(), static_cast<unsigned long long>(cycle));
#endif
    top->clk_i = 0;
    top->eval();
#ifdef N_OBI_60X
    if (!n_long || cycle < reset_cycles) std::printf("N1 %s CLOSE %llx %x %x %x %x\n", n_id.c_str(),
                static_cast<unsigned long long>(cycle), unsigned(top->cycles_o),
                unsigned(top->done_o), unsigned(top->tohost_o), unsigned(top->errors_o));
#endif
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
#ifdef N_OBI_60X
  std::printf("N1 %s STOP %lx %llx %x %x %x %x %x %x\n", n_id.c_str(), n_pid,
              static_cast<unsigned long long>(cycle), unsigned(cycles), unsigned(done),
              unsigned(raw), unsigned(errors), unsigned(Verilated::gotFinish()), unsigned(ret));
#endif
  delete top;
  return ret;
}

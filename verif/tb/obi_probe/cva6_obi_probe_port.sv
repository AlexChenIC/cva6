// Copyright 2026 OpenHW Foundation
//
// Licensed under the Solderpad Hardware Licence, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// SPDX-License-Identifier: Apache-2.0 WITH SHL-2.0
// You may obtain a copy of the License at https://solderpad.org/licenses/
//
// Description: one OBI subordinate port of the cv32a60x OBI probe memory.
//
// Verification-side model, not product RTL. It serves the OBI configuration
// of the core as built by build_config_pkg (UseRReady = 1, CombGnt = 0,
// Integrity = 0):
// - gnt depends only on the response queue and on a fixed cycle pattern,
//   never combinationally on req (CombGnt = 0);
// - an address phase is accepted on req && gnt, its response is queued in
//   order and presented from the next cycle on;
// - rvalid, rdata, rid and err stay stable until rready (R-4.1.2).
// An access the model does not support (port not expected to be used,
// address outside the memory, atomic, write on a read-only port) is
// accepted and answered with err = 1, never with a silent success, and is
// reported on violation_o so that the testbench fails the run.
// The manager side is checked too: once req is raised without gnt, req and
// the address phase must stay stable until gnt (A-2).

module cva6_obi_probe_port #(
    parameter type                   req_t          = logic,
    parameter type                   rsp_t          = logic,
    parameter int unsigned           AddrWidth      = 34,
    parameter int unsigned           IdWidth        = 1,
    parameter bit                    Enabled        = 1'b1,
    parameter bit                    WriteAllowed   = 1'b1,
    // 0: gnt never dropped; N > 0: gnt dropped one cycle out of N
    parameter int unsigned           GntStallPeriod = 0,
    parameter int unsigned           Depth          = 4,
    parameter logic [AddrWidth-1:0]  MemBase        = '0,
    parameter int unsigned           MemWords       = 1,
    localparam int unsigned          IdxWidth       = $clog2(MemWords)
) (
    input  logic                 clk_i,
    input  logic                 rst_ni,
    input  logic [31:0]          cycle_i,
    input  logic                 delay_i, inject_error_i,
    input  req_t                 req_i,
    output rsp_t                 rsp_o,
    // Address phase accepted this cycle, and what it asks
    output logic                 acc_o,
    output logic                 acc_ok_o,
    output logic                 acc_we_o,
    output logic [AddrWidth-1:0] acc_addr_o,
    output logic [3:0]           acc_be_o,
    output logic [31:0]          acc_wdata_o,
    output logic [IdxWidth-1:0]  idx_o,
    input  logic [31:0]          rdata_i,
    // Response phase completed this cycle
    output logic                 resp_hs_o,
    output logic [31:0]          resp_rdata_o,
    output logic                 resp_err_o,
    output logic                 empty_o,
    // req held while gnt is low, rvalid held while rready is low
    output logic                 a_wait_o,
    output logic                 r_wait_o,
    output logic                 violation_o
);

  typedef struct packed {
    logic [31:0]        rdata;
    logic [IdWidth-1:0] rid;
    logic               err;
  } entry_t;

  localparam int unsigned PtrWidth = (Depth > 1) ? $clog2(Depth) : 1;

  entry_t                 queue_q [Depth];
  logic   [PtrWidth-1:0]  rd_ptr_q, wr_ptr_q;
  logic   [PtrWidth:0]    count_q;

  logic stall, full, gnt, rvalid, in_mem, supported;
  logic [AddrWidth-1:0] offset;

  assign stall = (delay_i && (GntStallPeriod != 0) && (cycle_i % 5 < 2)) || (GntStallPeriod != 0) && ((cycle_i % GntStallPeriod) == GntStallPeriod - 1);
  assign full = (count_q == (PtrWidth + 1)'(Depth));
  assign gnt = !full && !stall;
  assign rvalid = (count_q != '0);

  assign offset = req_i.a.addr - MemBase;
  assign in_mem = (req_i.a.addr >= MemBase) && (offset < AddrWidth'(MemWords) * 4);
  assign supported = Enabled && in_mem && (req_i.a.a_optional.atop == '0) &&
                     (!req_i.a.we || WriteAllowed);

  assign acc_o = req_i.req && gnt;
  assign acc_ok_o = acc_o && supported;
  assign acc_we_o = req_i.a.we;
  assign acc_addr_o = req_i.a.addr;
  assign acc_be_o = req_i.a.be;
  assign acc_wdata_o = req_i.a.wdata;
  assign idx_o = IdxWidth'(offset >> 2);

  always_comb begin
    rsp_o = '0;
    rsp_o.gnt = gnt;
    rsp_o.gntpar = !gnt;
    rsp_o.rvalid = rvalid;
    rsp_o.rvalidpar = !rvalid;
    rsp_o.r.rdata = queue_q[rd_ptr_q].rdata;
    rsp_o.r.rid = queue_q[rd_ptr_q].rid;
    rsp_o.r.err = queue_q[rd_ptr_q].err;
  end

  assign resp_hs_o = rvalid && req_i.rready;
  assign resp_rdata_o = queue_q[rd_ptr_q].rdata;
  assign resp_err_o = queue_q[rd_ptr_q].err;
  assign empty_o = !rvalid;
  assign a_wait_o = req_i.req && !gnt;
  assign r_wait_o = rvalid && !req_i.rready;

  // Manager side: address phase held until gnt
  logic waiting_q;
  req_t held_q;
  logic hold_broken;
  assign hold_broken = waiting_q && (!req_i.req || (req_i.a != held_q.a));
  assign violation_o = (acc_o && !supported) || hold_broken;

  always_ff @(posedge clk_i or negedge rst_ni) begin
    if (!rst_ni) begin
      rd_ptr_q <= '0;
      wr_ptr_q <= '0;
      count_q <= '0;
      waiting_q <= 1'b0;
      held_q <= '0;
    end else begin
      if (acc_o) begin
        queue_q[wr_ptr_q].rdata <= (req_i.a.we || !supported || inject_error_i) ? 32'h0 : rdata_i;
        queue_q[wr_ptr_q].rid <= req_i.a.aid;
        queue_q[wr_ptr_q].err <= !supported || inject_error_i;
        wr_ptr_q <= (wr_ptr_q == PtrWidth'(Depth - 1)) ? '0 : wr_ptr_q + 1'b1;
      end
      if (resp_hs_o) begin
        rd_ptr_q <= (rd_ptr_q == PtrWidth'(Depth - 1)) ? '0 : rd_ptr_q + 1'b1;
      end
      count_q <= count_q + (PtrWidth + 1)'(acc_o) - (PtrWidth + 1)'(resp_hs_o);
      waiting_q <= req_i.req && !gnt;
      held_q <= req_i;
    end
  end

endmodule

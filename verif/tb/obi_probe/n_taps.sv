// Passive verification taps, scoped by the dedicated cv32a60x recipe define.
`ifdef N_OBI_60X
`define N_CLOCK \
  string n_mode; \
  logic n_long; \
  initial begin \
    if (!$value$plusargs("n_case=%s", n_mode)) n_mode = ""; \
    n_long = n_mode == "dhrystone_0" || n_mode == "coremark_0"; \
  end \
  string token; \
  longint unsigned tick; \
  initial if (!$value$plusargs("n_run=%s", token)) token = "UNKNOWN"; \
  always @(posedge clk) if (!rst_n) tick <= 0; else tick <= tick + 1;

module n_pipe_tap (
    input logic clk, rst_n, raw_ack, macro_ack, we,
    input logic [4:0] rd, input logic [31:0] data,
    input int unsigned iw, cw, expected_iw, expected_cw
);
  `N_CLOCK
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s PIPE %h %h %h %h %h %h %h %h %h %h", token, tick,
             raw_ack, macro_ack, we, rd, data, iw, cw, expected_iw, expected_cw);
endmodule
bind cva6_pipeline n_pipe_tap i_n_pipe (
    .clk(clk_i), .rst_n(rst_ni), .raw_ack(commit_ack_commit_id[0]),
    .macro_ack(commit_macro_ack[0]), .we(we_gpr_commit_id[0]),
    .rd(waddr_commit_id[0]), .data(wdata_commit_id[0]),
    .iw($bits(rvfi_probes_o.instr)), .cw($bits(rvfi_probes_o.csr)),
    .expected_iw($bits(rvfi_probes_instr_t)), .expected_cw($bits(rvfi_probes_csr_t))
);

module n_fetch_tap (
    input logic clk, rst_n, pending, give_up, useful, replay, lost, rv,
    input logic inflight, flushing, waiting, internal_ready
);
  `N_CLOCK
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s FRONT %h %h %h %h %h %h %h %h %h %h %h", token, tick,
             pending, give_up, useful, replay, lost, rv, inflight, flushing,
             waiting, internal_ready);
endmodule
bind frontend_fetch_phys n_fetch_tap i_n_fetch (
    .clk(clk_i), .rst_n(rst_ni), .pending(dropped_pending_q),
    .give_up(give_up_useful), .useful(rsp_useful), .replay(replay),
    .lost(rsp_dropped), .rv(ypb_rvalid), .inflight(inflight_valid_q),
    .flushing(flush_any), .waiting(stall_preq), .internal_ready(rsp_ready_i)
);

module n_load_tap (
    input logic clk, rst_n, index, occupied, flushed, effective, valid, except,
    input logic [1:0] slot, output_id, input logic [31:0] cause
);
  `N_CLOCK
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s LSU %h %h %h %h %h %h %h %h %h %h", token, tick, index,
             occupied, flushed, effective, valid, except, slot, output_id, cause);
endmodule
bind load_unit n_load_tap i_n_load (
    .clk(clk_i), .rst_n(rst_ni), .index(ldbuf_rindex),
    .occupied(ldbuf_valid_q[ldbuf_rindex]), .flushed(ldbuf_flushed_q[ldbuf_rindex]),
    .effective(data_rvalid), .valid(valid_o), .except(ex_o.valid),
    .slot(ldbuf_rdata.trans_id), .output_id(trans_id_o), .cause(ex_o.cause)
);

// 09P: raw events only. A buffer write is not itself an external OBI grant.
// Record both sides so a future calibrated decoder can check same-index reuse.
module p_buffer_tap (
    input logic clk, rst_n, wr, wi, rd, ri, flush_req,
    input logic [1:0] wr_tid, rd_tid, active_mask, flushed_mask,
    input logic out_v, out_ex,
    input logic [1:0] out_tid,
    input logic [31:0] out_value,
    input int unsigned wi_bits, tid_bits, depth, value_bits
);
  `N_CLOCK
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s P_BUF %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h",
             token, tick, wr, wi, wr_tid, rd, ri, rd_tid, active_mask, flushed_mask,
             flush_req, out_v, out_ex, out_tid, out_value, wi_bits, tid_bits, depth, value_bits);
endmodule
bind load_unit p_buffer_tap i_p_buffer (
    .clk(clk_i), .rst_n(rst_ni), .wr(ldbuf_w), .wi(ldbuf_windex),
    .wr_tid(lsu_ctrl_i.trans_id), .rd(ldbuf_r), .ri(ldbuf_rindex),
    .rd_tid(ldbuf_rdata.trans_id), .active_mask(ldbuf_valid_q),
    .flushed_mask(ldbuf_flushed_q), .flush_req(flush_i), .out_v(valid_o),
    .out_ex(ex_o.valid), .out_tid(trans_id_o), .out_value(result_o),
    .wi_bits($bits(ldbuf_windex)), .tid_bits($bits(trans_id_o)),
    .depth($bits(ldbuf_valid_q)), .value_bits($bits(result_o))
);

// These are simultaneous samples, not a declaration of producer identity.
// Keep issue acceptance distinct from the decode-side pointer.
module p_operand_tap (
    input logic clk, rst_n, issue_ack,
    input logic [1:0] ptr,
    input logic [31:0] operand_a, operand_b, forwarding_a, forwarding_b,
    input int unsigned ptr_bits, operand_bits, forwarding_bits
);
  `N_CLOCK
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s P_OPERAND %h %h %h %h %h %h %h %h %h %h",
             token, tick, issue_ack, ptr, operand_a, operand_b, forwarding_a,
             forwarding_b, ptr_bits, operand_bits, forwarding_bits);
endmodule
bind issue_stage p_operand_tap i_p_operand (
    .clk(clk_i), .rst_n(rst_ni), .issue_ack(issue_ack_iro_sb[0]),
    .ptr(rvfi_issue_pointer_o[0]), .operand_a(rvfi_rs1_o[0]),
    .operand_b(rvfi_rs2_o[0]), .forwarding_a(rs1_forwarding_o[0]),
    .forwarding_b(rs2_forwarding_o[0]), .ptr_bits($bits(rvfi_issue_pointer_o[0])),
    .operand_bits($bits(rvfi_rs1_o[0])), .forwarding_bits($bits(rs1_forwarding_o[0]))
);
// R: correlate physical delivery, the accepted scoreboard entry, and the
// LSU commit signal. Never join issue to a simultaneous fetch instruction.
module r_delivery (
    input logic clk, rst_n, valid, ready, fault,
    input logic [31:0] pc, data,
    input int unsigned width
);
  `N_CLOCK
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s R_FETCH %h %h %h %h %h %h %h", token, tick, valid, ready,
             fault, pc, data, width);
endmodule
bind frontend_fetch_phys r_delivery i_r_delivery (
    .clk(clk_i), .rst_n(rst_ni), .valid(rsp_valid_o), .ready(rsp_ready_i),
    .fault(rsp_ex_valid_o), .pc(rsp_vaddr_o), .data(rsp_data_o),
    .width($bits(rsp_data_o))
);

module r_dispatch (
    input logic clk, rst_n, valid, ack, flush, kill, st_commit,
    input logic [31:0] pc, original,
    input logic compressed,
    input logic [1:0] tid, st_tid,
    input int unsigned width, depth
);
  `N_CLOCK
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s R_ISSUE %h %h %h %h %h %h %h %h %h %h %h", token, tick,
             valid, ack, flush, kill, pc, tid, st_commit, st_tid, width, depth);
  always @(posedge clk) if (rst_n && !n_long)
    $display("N1 %s R_SLOT %h %h %h %h %h", token, tick, pc, tid, original, compressed);
endmodule
bind cva6_pipeline r_dispatch i_r_dispatch (
    .clk(clk_i), .rst_n(rst_ni),
    .valid(issue_stage_i.i_scoreboard.issue_instr_valid_o[0]),
    .ack(issue_stage_i.i_scoreboard.issue_ack_i[0]),
    .flush(flush_ctrl_id), .kill(flush_unissued_instr_ctrl_id),
    .pc(issue_stage_i.i_scoreboard.issue_instr_o[0].pc),
    .tid(issue_stage_i.i_scoreboard.issue_instr_o[0].trans_id),
    .original(issue_stage_i.i_scoreboard.orig_instr_o[0]),
    .compressed(issue_stage_i.i_scoreboard.issue_instr_o[0].is_compressed),
    .st_commit(lsu_commit_commit_ex), .st_tid(lsu_commit_trans_id),
    .width($bits(issue_stage_i.i_scoreboard.issue_instr_o[0].trans_id)),
    .depth(CVA6Cfg.NR_SB_ENTRIES)
);
`undef N_CLOCK
`endif

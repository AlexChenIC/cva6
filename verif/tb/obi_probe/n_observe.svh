// Inside cva6_obi_probe_tb. Sample old state at the active edge and
// registered state at the existing falling edge. No drivers or new clocks.
  string n_token;
  initial if (!$value$plusargs("n_run=%s", n_token)) n_token = "UNKNOWN";

`define N_PORT(Name, Q, R) \
  $display("N1 %s %s %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h", \
    n_token, Name, cycle_q, Q.req, R.gnt, Q.a.addr, Q.a.we, Q.a.be, \
    Q.a.wdata, Q.a.aid, R.rvalid, Q.rready, R.r.rdata, R.r.rid, R.r.err, \
    $bits(Q.a), Q.a, $bits(R.r), R.r);

  always @(posedge clk_i) if (rst_ni && !an_bench) begin
    $display("N1 %s STIM %h %h %h %h %h %h %h", n_token, cycle_q,
             an_load_case, an_irq_case, an_inject, an_once, an_mei, an_done);
    `N_PORT("F", noc_req.obi_fetch_req, noc_resp.obi_fetch_rsp)
    `N_PORT("L", noc_req.obi_load_req, noc_resp.obi_load_rsp)
    `N_PORT("S", noc_req.obi_store_req, noc_resp.obi_store_rsp)
    `N_PORT("A", noc_req.obi_amo_req, noc_resp.obi_amo_rsp)
    `N_PORT("P", noc_req.obi_mmu_ptw_req, noc_resp.obi_mmu_ptw_rsp)
    `N_PORT("Z", noc_req.obi_zcmt_req, noc_resp.obi_zcmt_rsp)
    // PRE state: sample the same read input as the port queue, before S byte NBAs.
    // l_ok and s_ok qualify the respective address phases. Never read a wrapped
    // out-of-range location as positive load evidence.
    $display("N1 %s P_MEM %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h",
             n_token, cycle_q, l_acc, l_ok, l_addr, l_be, l_idx,
             (l_ok && !l_we) ? l_rdata : 32'b0, s_acc, s_ok, s_we, s_addr,
             s_be, s_idx, s_wdata, (s_ok && s_we) ? mem[s_idx] : 32'b0);
    $display("N1 %s P_SRC %h %h %h %h %h %h",
             n_token, cycle_q, n_probe.instr.commit_instr_rs1[0],
             n_probe.instr.commit_instr_rs2[0], n_probe.instr.commit_instr_result[0],
             $bits(n_probe.instr.commit_instr_rs1[0]), $bits(n_probe.instr.commit_instr_result[0]));
    $display("N1 %s SIDE %h %h %h %h %h %h %h %h %h %h %h %h", n_token,
        cycle_q, noc_req.obi_fetch_flush.inflight, noc_req.obi_fetch_flush.presented,
        f_viol, l_viol, s_viol, a_viol, p_viol, z_viol, dcls_alarm,
        tohost_addr_arg, tohost_seen_q);
    $display("N1 %s FULL %h %h %h %h %h", n_token, cycle_q,
        $bits(n_probe.instr), n_probe.instr, $bits(n_probe.csr), n_probe.csr);
    $display("N1 %s COM %h %h %h %h %h %h %h %h %h %h %h %h %h %h", n_token,
        cycle_q, n_probe.instr.commit_pointer[0], n_probe.instr.commit_instr_valid[0],
        n_probe.instr.commit_ack[0], n_probe.instr.commit_drop[0],
        n_probe.instr.commit_instr_pc[0], n_probe.instr.commit_instr_op[0],
        n_probe.instr.commit_instr_rd[0], n_probe.instr.wdata[0],
        n_probe.instr.ex_commit_valid, n_probe.instr.ex_commit_cause,
        n_probe.csr.mepc_q, n_probe.csr.mcause_q, n_probe.csr.mtvec_q);
    $display("N1 %s ISSUE %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h %h", n_token,
        cycle_q, n_probe.instr.issue_pointer[0], n_probe.instr.decoded_instr_valid[0],
        n_probe.instr.decoded_instr_ack[0], n_probe.instr.flush,
        n_probe.instr.flush_unissued_instr, n_probe.instr.fetch_entry_valid[0],
        n_probe.instr.instruction[0], n_probe.instr.is_compressed[0],
        n_probe.instr.rs1[0], n_probe.instr.rs2[0], n_probe.instr.branch_valid,
        n_probe.instr.branch_trans_id, n_probe.instr.is_taken,
        n_probe.instr.lsu_ctrl_trans_id, n_probe.instr.mem_paddr);
  end
`undef N_PORT

  always @(negedge clk_i) if (rst_ni && !an_bench)
    $display("N1 %s POST %h %h %h %h %h %h %h %h", n_token, cycle_q,
        n_probe.csr.mepc_q, n_probe.csr.mcause_q, n_probe.csr.mtvec_q,
        tohost_seen_q, tohost_q, done_q,
        mem[IdxWidth'((tohost_addr - MemBase) >> 2)]);

  // Long benchmark records use one fixed-size sample every active edge.
  // Active grants, return IDs and payloads are replayed against the bus file.
`define AN_PORT(Q,R) {Q.req,R.gnt,34'(Q.a.addr),Q.a.we,Q.a.be,Q.a.wdata, \
                       8'(Q.a.aid),R.rvalid,Q.rready,R.r.rdata,8'(R.r.rid),R.r.err}
  always @(posedge clk_i) if (rst_ni && an_bench) begin
    $display("N1 %s BENCH %h %h %h %h %h", n_token, cycle_q,
        {n_probe.instr.commit_instr_valid[0],n_probe.instr.commit_ack[0],
         n_probe.instr.commit_drop[0],n_probe.instr.ex_commit_valid,
         32'(n_probe.instr.commit_instr_pc[0]),5'(n_probe.instr.commit_instr_rd[0]),
         32'(n_probe.instr.wdata[0]),viol,|dcls_alarm,an_mei,an_inject,an_delay},
        `AN_PORT(noc_req.obi_fetch_req,noc_resp.obi_fetch_rsp),
        `AN_PORT(noc_req.obi_load_req,noc_resp.obi_load_rsp),
        `AN_PORT(noc_req.obi_store_req,noc_resp.obi_store_rsp));
  end
`undef AN_PORT

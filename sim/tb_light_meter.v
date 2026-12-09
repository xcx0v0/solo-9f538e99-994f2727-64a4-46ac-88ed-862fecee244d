//==============================================================================
// tb_light_meter.v
// Icarus Verilog 仿真 testbench
// 激励由 run_sim.py 生成的 stim_include.vh 提供 (localparam + 数组)
// 每个上升沿采样 DUT 输出, 逐拍写入 trace.csv
//==============================================================================
`timescale 1ns/1ps

// 宏定义(N_CYC, TRACE_FILE)在模块外, 数组/initial 在模块内
`include "stim_current_macros.vh"

module tb_light_meter;
    reg         clk = 0;
    reg         rst_n;
    reg         valid;
    reg [7:0]   pixel;
    reg         line_start;

    wire        rvalid;
    wire [15:0] r_line_no;
    wire [4:0]  r_bin1;
    wire [4:0]  r_bin2;

    light_meter #(
        .PIXELS_PER_LINE(`PPL),
        .RANK1(`RANK1),
        .RANK2(`RANK2)
    ) dut (
        .clk(clk), .rst_n(rst_n),
        .valid(valid), .pixel(pixel), .line_start(line_start),
        .rvalid(rvalid), .r_line_no(r_line_no),
        .r_bin1(r_bin1), .r_bin2(r_bin2)
    );

    always #5 clk = ~clk;   // 100 MHz

    `include "stim_current.vh"

    integer fd, k, tc;
    initial begin
        fd = $fopen(`TRACE_FILE, "w");
        if (fd == 0) begin
            $display("ERROR: cannot open trace file");
            $finish;
        end
        $fdisplay(fd, "cycle,rst_n,valid,line_start,pixel,rvalid,r_line_no,r_bin1,r_bin2");

        // 初始空闲 + 复位(不计入 trace 的 cycle 编号)
        rst_n = 1'b0; valid = 1'b0; line_start = 1'b0; pixel = 8'd0;
        repeat (4) @(posedge clk);
        rst_n = 1'b1;
        repeat (2) @(posedge clk);

        tc = 0;
        for (k = 0; k < `N_CYC; k = k + 1) begin
            // 下降沿驱动, 上升沿采样
            @(negedge clk);
            valid      = cyc_valid[k];
            line_start = cyc_start[k];
            pixel      = cyc_pixel[k];
            rst_n      = cyc_rst_n[k];
            @(posedge clk);
            #1;
            $fdisplay(fd, "%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d",
                      tc, rst_n, valid, line_start, pixel,
                      rvalid, r_line_no, r_bin1, r_bin2);
            tc = tc + 1;
        end

        // 收尾观察
        repeat (12) begin
            @(negedge clk);
            valid = 0; line_start = 0;
            @(posedge clk); #1;
            $fdisplay(fd, "%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d,%0d",
                      tc, rst_n, valid, line_start, pixel,
                      rvalid, r_line_no, r_bin1, r_bin2);
            tc = tc + 1;
        end

        $fclose(fd);
        $finish;
    end
endmodule

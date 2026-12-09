//==============================================================================
// light_meter.v
// 单时钟、同步复位、可综合的线阵相机测光模块
//
// 功能:
//   - 每行 PIXELS_PER_LINE 个 8 位像素(默认 256, 短行可配 4..8), 每拍收一个,
//     行首像素 line_start=1
//   - 取像素高 5 位作为亮度档 (0..31), 统计 32 档直方图
//   - 求从暗到亮第 RANK1、RANK2 个像素所在档(默认 128/244, 短行常配 2/4)
//   - 末像素之后 1..8 拍内, 以单拍 rvalid 脉冲上报行号与两档, 每行一次,
//     严格按采集顺序 (作业 FIFO + 定长流水结算)
//   - 下一行可紧接前一行, 行间无空拍也照常收数
//   - 同步复位: 清掉残行、FIFO 中待发回报, 行号归零, 等新行首再收
//
// 时序 (末像素位于 T 拍, 结算流水线固定 4 拍, 因此 T+4 上报):
//   T+1 LOAD   弹出队首作业, 当拍从作业槽快照算 8 个 4 档组和(寄存器打拍)
//   T+2 SCAN   一拍扫完 8 组: 前缀树 + 两个名次并行定位命中组及组前累计
//   T+3 RES    在命中组 4 档内定位最终档位, 锁存档位与行号
//   T+4 REPORT rvalid 单拍脉冲
//
// 关键: 结算吞吐 = 每 4 拍 1 行, 因此每行 4 个像素、行间零空拍时 FIFO 也不会
//       积压/溢出 (旧实现固定 6 拍/行, 4 像素行会在数行后开始丢回报)。
//
// 组合深度控制: 每拍内关键路径为前缀树/组内"基址 + 至多三级加法" + 比较/选择,
//               映射 4-LUT 后见 synth/check_depth.py 实测, 限制 24 级。
//==============================================================================

module light_meter #(
    parameter integer DATA_WIDTH      = 8,
    parameter integer BIN_BITS        = 5,
    parameter integer NUM_BINS        = 1 << BIN_BITS,          // 32
    parameter integer PIXELS_PER_LINE = 256,
    parameter integer RANK1           = 128,
    parameter integer RANK2           = 244,
    parameter integer LINE_W          = 16,
    parameter integer CNT_W           = 9,
    parameter integer FIFO_DEPTH      = 4
) (
    input  wire                  clk,
    input  wire                  rst_n,       // 同步复位, 低有效

    input  wire                  valid,
    input  wire [DATA_WIDTH-1:0] pixel,
    input  wire                  line_start,

    output reg                   rvalid,
    output reg  [LINE_W-1:0]     r_line_no,
    output reg  [BIN_BITS-1:0]   r_bin1,      // 第 RANK1 个像素所在档
    output reg  [BIN_BITS-1:0]   r_bin2       // 第 RANK2 个像素所在档
);

    localparam integer NUM_GROUPS = NUM_BINS / 4;                // 8
    localparam integer SUM_W      = CNT_W + 2;                   // 组和/累计位宽
    localparam integer PIX_W      = (PIXELS_PER_LINE <= 1)
                                    ? 1 : $clog2(PIXELS_PER_LINE);

    localparam [SUM_W-1:0] R1 = RANK1;
    localparam [SUM_W-1:0] R2 = RANK2;

    localparam [1:0] S_IDLE   = 2'd0,
                     S_SCAN   = 2'd1,
                     S_RES    = 2'd2,
                     S_REPORT = 2'd3;

    integer i;
    integer j;

    //--------------------------------------------------------------------------
    // 双直方图采集库: cap_sel 指向正在采集的库
    // 行末入队时把整库 32 个计数拷进作业槽自带内存, 采集库随后即可安全复用,
    // 因此复位把 cap_sel 归零也不会与待结算作业冲突。
    //--------------------------------------------------------------------------
    reg [CNT_W-1:0] hist [0:1][0:NUM_BINS-1];
    reg             cap_sel;

    wire [BIN_BITS-1:0] pixel_bin = pixel[DATA_WIDTH-BIN_BITS +: BIN_BITS];
    wire [CNT_W-1:0]    cur_count = hist[cap_sel][pixel_bin];

    //--------------------------------------------------------------------------
    // 采集侧
    //--------------------------------------------------------------------------
    reg              in_line;
    reg [PIX_W-1:0]  pix_idx;
    reg [LINE_W-1:0] line_no;

    wire last_pixel = in_line && (pix_idx == PIXELS_PER_LINE - 1);

    //--------------------------------------------------------------------------
    // 结算作业 FIFO: 每个槽自带一份 32 档快照 + 行号, 自包含不依赖采集库
    // 结算吞吐 4 拍/行; 采集速率再快也是 4 拍/行, 深度 4 足够吸收抖动
    //--------------------------------------------------------------------------
    reg [CNT_W-1:0]   job_hist [0:FIFO_DEPTH-1][0:NUM_BINS-1];
    reg [LINE_W-1:0]  job_line_r [0:FIFO_DEPTH-1];
    reg [2:0]         fifo_count;
    reg [1:0]         fifo_head, fifo_tail;

    wire fifo_full  = (fifo_count == FIFO_DEPTH[2:0]);
    wire fifo_empty = (fifo_count == 3'd0);

    // 同一拍可能同时入队/出队: 用统一事件更新计数, 避免同一 always 块内
    // 对 fifo_count 的两次非阻塞赋值互相覆盖(旧实现在极短行时会丢计数)
    wire push = valid && in_line && !line_start && last_pixel && !fifo_full;
    wire pop  = (state == S_IDLE) && !fifo_empty;

    //--------------------------------------------------------------------------
    // 结算流水线寄存器
    //--------------------------------------------------------------------------
    reg [1:0]              state;
    reg [LINE_W-1:0]       job_line;
    reg [CNT_W-1:0]        snap [0:NUM_BINS-1];     // 作业槽快照副本
    reg [SUM_W-1:0]        gsum [0:NUM_GROUPS-1];   // 每 4 档之和, 8 组

    // 两档与行号随 RES 一起锁存; 每个作业的最终输出都在其 REPORT 拍锁存,
    // 因此 r_* 在报告前保持稳定(旧实现只在 RES1/RES2 锁存 bin, 行号残留旧值)
    reg [LINE_W-1:0]       rep_line_r;

    reg [2:0]              grp1, grp2;              // 命中的 4 档组 0..7
    reg [SUM_W-1:0]        base1, base2;            // 命中组之前的累计

    //--------------------------------------------------------------------------
    // 组合: 组和。LOAD 当拍就从队首槽自带快照计算, 打一拍进 gsum
    //--------------------------------------------------------------------------
    reg [SUM_W-1:0] gsum_c [0:NUM_GROUPS-1];
    always @(*) begin
        for (i = 0; i < NUM_GROUPS; i = i + 1)
            gsum_c[i] = job_hist[fifo_head][i*4] + job_hist[fifo_head][i*4+1]
                      + job_hist[fifo_head][i*4+2] + job_hist[fifo_head][i*4+3];
    end

    //--------------------------------------------------------------------------
    // SCAN: 8 组的平衡前缀树。e_i = 前 i+1 组累计(含本组), p_i = 本组之前累计
    // 只依赖已打拍的 gsum, 一拍内完成定位; 树形结构控制组合深度
    //--------------------------------------------------------------------------
    wire [SUM_W-1:0] g0 = gsum[0];
    wire [SUM_W-1:0] g1 = gsum[1];
    wire [SUM_W-1:0] g2 = gsum[2];
    wire [SUM_W-1:0] g3 = gsum[3];
    wire [SUM_W-1:0] g4 = gsum[4];
    wire [SUM_W-1:0] g5 = gsum[5];
    wire [SUM_W-1:0] g6 = gsum[6];
    wire [SUM_W-1:0] g7 = gsum[7];

    wire [SUM_W-1:0] s01   = g0 + g1;
    wire [SUM_W-1:0] s23   = g2 + g3;
    wire [SUM_W-1:0] s45   = g4 + g5;
    wire [SUM_W-1:0] s67   = g6 + g7;
    wire [SUM_W-1:0] s0123 = s01 + s23;
    wire [SUM_W-1:0] s4567 = s45 + s67;

    wire [SUM_W-1:0] p0 = {SUM_W{1'b0}};
    wire [SUM_W-1:0] p1 = g0;
    wire [SUM_W-1:0] p2 = s01;
    wire [SUM_W-1:0] p3 = s01 + g2;
    wire [SUM_W-1:0] p4 = s0123;
    wire [SUM_W-1:0] p5 = s0123 + g4;
    wire [SUM_W-1:0] p6 = s0123 + s45;
    wire [SUM_W-1:0] p7 = s0123 + s45 + g6;

    wire [SUM_W-1:0] e0 = g0;
    wire [SUM_W-1:0] e1 = s01;
    wire [SUM_W-1:0] e2 = s01 + g2;
    wire [SUM_W-1:0] e3 = s0123;
    wire [SUM_W-1:0] e4 = s0123 + g4;
    wire [SUM_W-1:0] e5 = s0123 + s45;
    wire [SUM_W-1:0] e6 = s0123 + s45 + g6;
    wire [SUM_W-1:0] e7 = s0123 + s4567;

    reg [2:0]       hit_grp1_c, hit_grp2_c;
    reg [SUM_W-1:0] hit_base1_c, hit_base2_c;

    // 命中组 = 第一个累计 >= 名次 的组; 名次在 1..行像素数 内必命中
    always @(*) begin
        if (e0 >= R1) begin hit_grp1_c = 3'd0; hit_base1_c = p0; end
        else if (e1 >= R1) begin hit_grp1_c = 3'd1; hit_base1_c = p1; end
        else if (e2 >= R1) begin hit_grp1_c = 3'd2; hit_base1_c = p2; end
        else if (e3 >= R1) begin hit_grp1_c = 3'd3; hit_base1_c = p3; end
        else if (e4 >= R1) begin hit_grp1_c = 3'd4; hit_base1_c = p4; end
        else if (e5 >= R1) begin hit_grp1_c = 3'd5; hit_base1_c = p5; end
        else if (e6 >= R1) begin hit_grp1_c = 3'd6; hit_base1_c = p6; end
        else begin             hit_grp1_c = 3'd7; hit_base1_c = p7; end
    end

    always @(*) begin
        if (e0 >= R2) begin hit_grp2_c = 3'd0; hit_base2_c = p0; end
        else if (e1 >= R2) begin hit_grp2_c = 3'd1; hit_base2_c = p1; end
        else if (e2 >= R2) begin hit_grp2_c = 3'd2; hit_base2_c = p2; end
        else if (e3 >= R2) begin hit_grp2_c = 3'd3; hit_base2_c = p3; end
        else if (e4 >= R2) begin hit_grp2_c = 3'd4; hit_base2_c = p4; end
        else if (e5 >= R2) begin hit_grp2_c = 3'd5; hit_base2_c = p5; end
        else if (e6 >= R2) begin hit_grp2_c = 3'd6; hit_base2_c = p6; end
        else begin             hit_grp2_c = 3'd7; hit_base2_c = p7; end
    end

    //--------------------------------------------------------------------------
    // RES: 命中组 4 档内定位。组号(3bit) + 组内偏移(2bit) = 5bit 档号
    //--------------------------------------------------------------------------
    wire [BIN_BITS-1:0] idx1_0 = {grp1, 2'd0};
    wire [BIN_BITS-1:0] idx1_1 = {grp1, 2'd1};
    wire [BIN_BITS-1:0] idx1_2 = {grp1, 2'd2};
    wire [BIN_BITS-1:0] idx1_3 = {grp1, 2'd3};
    wire [BIN_BITS-1:0] idx2_0 = {grp2, 2'd0};
    wire [BIN_BITS-1:0] idx2_1 = {grp2, 2'd1};
    wire [BIN_BITS-1:0] idx2_2 = {grp2, 2'd2};
    wire [BIN_BITS-1:0] idx2_3 = {grp2, 2'd3};

    wire [SUM_W-1:0] q1_0 = base1 + snap[idx1_0];
    wire [SUM_W-1:0] q1_1 = q1_0 + snap[idx1_1];
    wire [SUM_W-1:0] q1_2 = q1_1 + snap[idx1_2];

    wire [SUM_W-1:0] q2_0 = base2 + snap[idx2_0];
    wire [SUM_W-1:0] q2_1 = q2_0 + snap[idx2_1];
    wire [SUM_W-1:0] q2_2 = q2_1 + snap[idx2_2];

    reg [BIN_BITS-1:0] bin1_c, bin2_c;
    always @(*) begin
        if (q1_0 >= R1)      bin1_c = idx1_0;
        else if (q1_1 >= R1) bin1_c = idx1_1;
        else if (q1_2 >= R1) bin1_c = idx1_2;
        else                 bin1_c = idx1_3;
    end
    always @(*) begin
        if (q2_0 >= R2)      bin2_c = idx2_0;
        else if (q2_1 >= R2) bin2_c = idx2_1;
        else if (q2_2 >= R2) bin2_c = idx2_2;
        else                 bin2_c = idx2_3;
    end

    //--------------------------------------------------------------------------
    // 主时序逻辑
    //--------------------------------------------------------------------------
    always @(posedge clk) begin
        if (!rst_n) begin
            cap_sel    <= 1'b0;
            in_line    <= 1'b0;
            pix_idx    <= {PIX_W{1'b0}};
            line_no    <= {LINE_W{1'b0}};
            fifo_count <= 3'd0;
            fifo_head  <= 2'd0;
            fifo_tail  <= 2'd0;
            state      <= S_IDLE;
            grp1 <= 3'd0; grp2 <= 3'd0;
            base1 <= 0; base2 <= 0;
            job_line <= 0;
            rvalid   <= 1'b0;
            r_line_no <= {LINE_W{1'b0}};
            rep_line_r <= {LINE_W{1'b0}};
            r_bin1 <= 0; r_bin2 <= 0;
            for (i = 0; i < NUM_BINS; i = i + 1) begin
                hist[0][i] <= {CNT_W{1'b0}};
                hist[1][i] <= {CNT_W{1'b0}};
                snap[i]    <= {CNT_W{1'b0}};
            end
            for (i = 0; i < NUM_GROUPS; i = i + 1) gsum[i] <= 0;
            for (i = 0; i < FIFO_DEPTH; i = i + 1) begin
                job_line_r[i]  <= {LINE_W{1'b0}};
                for (j = 0; j < NUM_BINS; j = j + 1)
                    job_hist[i][j] <= {CNT_W{1'b0}};
            end
        end else begin
            rvalid <= 1'b0;   // 默认拉低, 仅 S_REPORT 拍拉高一次

            //==================================================================
            // 采集通道
            //==================================================================
            if (valid && line_start) begin
                // 新行首: 交换库, 新库整库清零并写入首像素(清0优先于+1)
                cap_sel <= ~cap_sel;
                for (i = 0; i < NUM_BINS; i = i + 1)
                    hist[~cap_sel][i] <= {CNT_W{1'b0}};
                hist[~cap_sel][pixel_bin] <= {{(CNT_W-1){1'b0}}, 1'b1};
                in_line <= 1'b1;
                pix_idx <= {{(PIX_W-1){1'b0}}, 1'b1};
            end else if (valid && in_line) begin
                // 当前像素计数 +1 (末像素也要先计入)
                hist[cap_sel][pixel_bin] <= cur_count + 1'b1;
                if (last_pixel) begin
                    // 整行结束: 行号+1, 等待下面的 push 把整行快照写进队尾
                    in_line   <= 1'b0;
                    pix_idx   <= {PIX_W{1'b0}};
                    line_no   <= line_no + 1'b1;
                end else begin
                    pix_idx <= pix_idx + 1'b1;
                end
            end

            // 整行快照入队: 命中档取递增后的新值(cur_count+1), 其余照抄,
            // 采集库此后即可被后续行安全复用
            if (push) begin
                for (i = 0; i < NUM_BINS; i = i + 1) begin
                    if (i == pixel_bin)
                        job_hist[fifo_tail][i] <= cur_count + 1'b1;
                    else
                        job_hist[fifo_tail][i] <= hist[cap_sel][i];
                end
                job_line_r[fifo_tail] <= line_no;
                fifo_tail <= fifo_tail + 1'b1;
            end

            //==================================================================
            // 结算流水线 (与采集完全解耦, 行首/行间零空拍均不影响其运行)
            //==================================================================
            case (state)
            S_IDLE: begin
                // T+1: 弹出作业, 当拍从队首槽快照载入 snap/gsum
                if (pop) begin
                    job_line  <= job_line_r[fifo_head];
                    fifo_head <= fifo_head + 1'b1;
                    for (i = 0; i < NUM_BINS; i = i + 1)
                        snap[i] <= job_hist[fifo_head][i];
                    for (i = 0; i < NUM_GROUPS; i = i + 1)
                        gsum[i] <= gsum_c[i];
                    state <= S_SCAN;
                end
            end

            S_SCAN: begin
                // T+2: 一拍扫完 8 组, 两个名次并行定位
                grp1  <= hit_grp1_c;
                base1 <= hit_base1_c;
                grp2  <= hit_grp2_c;
                base2 <= hit_base2_c;
                state <= S_RES;
            end

            S_RES: begin
                // T+3: 命中组 4 档内定位, 锁存档位与行号
                r_bin1 <= bin1_c;
                r_bin2 <= bin2_c;
                rep_line_r <= job_line;
                state <= S_REPORT;
            end

            S_REPORT: begin
                // T+4: 行号/两档与本拍 rvalid 一起输出(同一拍锁存, trace 同拍可见)
                r_line_no <= rep_line_r;
                rvalid    <= 1'b1;    // 单拍脉冲
                state     <= S_IDLE;
            end

            default: state <= S_IDLE;
            endcase

            // FIFO 计数统一更新: 同一拍入队+出队时净变化为 0
            if (push && !pop)
                fifo_count <= fifo_count + 1'b1;
            else if (pop && !push)
                fifo_count <= fifo_count - 1'b1;
        end
    end

endmodule

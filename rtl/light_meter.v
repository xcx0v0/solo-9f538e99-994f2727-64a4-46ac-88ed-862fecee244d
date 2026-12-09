//==============================================================================
// light_meter.v
// 单时钟、同步复位、可综合的线阵相机测光模块
//
// 功能:
//   - 每行 256 个 8 位像素, 每拍收一个, 行首像素 line_start=1
//   - 取像素高 5 位作为亮度档 (0..31), 统计 32 档直方图
//   - 求从暗到亮第 128、第 244 个像素所在档
//   - 末像素之后 8 拍内, 以单拍 rvalid 脉冲上报行号与两档, 每行一次
//   - 下一行可紧接前一行: 结算期间照常收数 (双直方图库 ping-pong + 作业 FIFO)
//   - 同步复位: 清掉残行、FIFO 中待发回报, 行号归零, 等新行首再收
//
// 时序 (末像素位于 T 拍, 实测在 T+6 拍上报, 落在"8 拍内"窗口):
//   T+1 IDLE/SNAP 弹出队首作业, 载入 32 档快照并算 8 个 4 档组和
//   T+2..T+3 SCAN  两拍扫 8 组(每拍 4 组), 两个名次并行定位命中组与组前累计
//   T+4 RES1       在命中组前 2 档判定, 拆短加法链
//   T+5 RES2       在命中组后 2 档定位, 锁存最终档位与行号
//   T+6 REPORT     rvalid 单拍脉冲
//
// 组合深度控制: 每拍内关键路径为基址 + 至多两级加法 + 比较/选择,
//               映射 4-LUT 后实测最长 16 级 (限制 24), 见 synth/check_depth.py。
//==============================================================================

module light_meter #(
    parameter integer DATA_WIDTH      = 8,
    parameter integer BIN_BITS        = 5,
    parameter integer NUM_BINS        = 1 << BIN_BITS,          // 32
    parameter integer PIXELS_PER_LINE = 256,
    parameter integer RANK1           = 128,
    parameter integer RANK2           = 244,
    parameter integer LINE_W          = 16,
    parameter integer CNT_W           = 9,                       // 256 -> 9 bit
    parameter integer FIFO_DEPTH      = 4
) (
    input  wire                  clk,
    input  wire                  rst_n,       // 同步复位, 低有效

    input  wire                  valid,
    input  wire [DATA_WIDTH-1:0] pixel,
    input  wire                  line_start,

    output reg                   rvalid,
    output reg  [LINE_W-1:0]     r_line_no,
    output reg  [BIN_BITS-1:0]   r_bin1,      // 第 128 像素所在档
    output reg  [BIN_BITS-1:0]    r_bin2       // 第 244 像素所在档
);

    localparam integer NUM_GROUPS = NUM_BINS / 4;                // 8
    localparam integer SUM_W      = CNT_W + 2;                   // 11, 组和/累计位宽

    localparam [2:0] S_IDLE    = 3'd0,
                     S_SCAN    = 3'd1,
                     S_RES1    = 3'd2,
                     S_RES2    = 3'd3,
                     S_REPORT  = 3'd4;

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
    reg             in_line;
    reg [8:0]       pix_idx;
    reg [LINE_W-1:0] line_no;

    wire last_pixel = in_line && (pix_idx == PIXELS_PER_LINE[8:0] - 1);

    //--------------------------------------------------------------------------
    // 结算作业 FIFO: 每个槽自带一份 32 档快照 + 行号, 自包含不依赖采集库
    // 行周期 256 拍, 结算 ≤7 拍, 深度 4 余量充裕
    //--------------------------------------------------------------------------
    reg [CNT_W-1:0]   job_hist [0:FIFO_DEPTH-1][0:NUM_BINS-1];
    reg [LINE_W-1:0]  job_line_r [0:FIFO_DEPTH-1];
    reg [2:0]         fifo_count;
    reg [1:0]         fifo_head, fifo_tail;

    wire fifo_full  = (fifo_count == FIFO_DEPTH[2:0]);
    wire fifo_empty = (fifo_count == 3'd0);

    //--------------------------------------------------------------------------
    // 结算 FSM 寄存器
    //--------------------------------------------------------------------------
    reg [2:0]              state;
    reg [LINE_W-1:0]       job_line;
    reg [CNT_W-1:0]        snap [0:NUM_BINS-1];
    reg [SUM_W-1:0]        gsum [0:NUM_GROUPS-1];   // 每 4 档之和, 8 组
    reg                    scan_half;               // 0: 组0..3  1: 组4..7

    reg                    found1, found2;
    reg [2:0]              grp1, grp2;              // 命中的 4 档组 0..7
    reg [SUM_W-1:0]        base1, base2;            // 命中组之前的累计

    // RES1 后的部分和(命中组前 2 档之和), 供 RES2 使用
    reg [SUM_W-1:0]        part1, part2;
    reg                    half1_1, half1_2;        // 名次是否在组内前 2 档命中
    reg [BIN_BITS-1:0]     halfbin1, halfbin2;

    //--------------------------------------------------------------------------
    // 组合: 组和。IDLE 弹出作业当拍就从队首槽自带快照计算
    //--------------------------------------------------------------------------
    reg [SUM_W-1:0] gsum_c [0:NUM_GROUPS-1];
    always @(*) begin
        for (i = 0; i < NUM_GROUPS; i = i + 1)
            gsum_c[i] = job_hist[fifo_head][i*4] + job_hist[fifo_head][i*4+1]
                      + job_hist[fifo_head][i*4+2] + job_hist[fifo_head][i*4+3];
    end

    // RES 阶段档索引: 组号(3bit) 左移2位 + 组内偏移(2bit) = 5bit 档号
    wire [BIN_BITS-1:0] idx1_0 = {grp1, 2'd0};
    wire [BIN_BITS-1:0] idx1_1 = {grp1, 2'd1};
    wire [BIN_BITS-1:0] idx1_2 = {grp1, 2'd2};
    wire [BIN_BITS-1:0] idx1_3 = {grp1, 2'd3};
    wire [BIN_BITS-1:0] idx2_0 = {grp2, 2'd0};
    wire [BIN_BITS-1:0] idx2_1 = {grp2, 2'd1};
    wire [BIN_BITS-1:0] idx2_2 = {grp2, 2'd2};
    wire [BIN_BITS-1:0] idx2_3 = {grp2, 2'd3};

    //--------------------------------------------------------------------------
    // SCAN 半区前缀: 当前半区 4 组, hb=半区基址(已扫半区累计), p0..p3 组前缀
    // 每拍只在"基址 + 最多两级加法"上做比较, 控制组合深度
    //--------------------------------------------------------------------------
    wire [1:0] h = scan_half;   // 半区号
    // 半区内 4 个组的完整 3 位组号
    wire [2:0] hg0 = {scan_half, 2'd0};
    wire [2:0] hg1 = {scan_half, 2'd1};
    wire [2:0] hg2 = {scan_half, 2'd2};
    wire [2:0] hg3 = {scan_half, 2'd3};
    wire [SUM_W-1:0] hb   = h ? (gsum[0]+gsum[1]+gsum[2]+gsum[3]) : 0;
    wire [SUM_W-1:0] g_h0 = gsum[hg0];
    wire [SUM_W-1:0] g_h1 = gsum[hg1];
    wire [SUM_W-1:0] g_h2 = gsum[hg2];
    wire [SUM_W-1:0] g_h3 = gsum[hg3];
    // pN = 组 N 之前的累计(base); 判定 pN + g_hN >= rank
    wire [SUM_W-1:0] p0 = hb;
    wire [SUM_W-1:0] p1 = hb + g_h0;
    wire [SUM_W-1:0] p2 = hb + g_h0 + g_h1;
    wire [SUM_W-1:0] p3 = hb + g_h0 + g_h1 + g_h2;

    //--------------------------------------------------------------------------
    // 主时序逻辑
    //--------------------------------------------------------------------------
    always @(posedge clk) begin
        if (!rst_n) begin
            cap_sel    <= 1'b0;
            in_line    <= 1'b0;
            pix_idx    <= 9'd0;
            line_no    <= {LINE_W{1'b0}};
            fifo_count <= 3'd0;
            fifo_head  <= 2'd0;
            fifo_tail  <= 2'd0;
            state      <= S_IDLE;
            scan_half  <= 1'b0;
            found1 <= 1'b0; found2 <= 1'b0;
            grp1 <= 3'd0; grp2 <= 3'd0;
            base1 <= 0; base2 <= 0;
            part1 <= 0; part2 <= 0;
            half1_1 <= 1'b0; half1_2 <= 1'b0;
            halfbin1 <= 0; halfbin2 <= 0;
            job_line <= 0;
            rvalid   <= 1'b0;
            r_line_no <= {LINE_W{1'b0}};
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
                pix_idx <= 9'd1;
            end else if (valid && in_line) begin
                // 当前像素计数 +1 (末像素也要先计入)
                hist[cap_sel][pixel_bin] <= cur_count + 1'b1;
                if (last_pixel) begin
                    // 整行结束: 把含末像素的整行快照拷进队尾作业槽, 行号入队;
                    // 命中档取递增后新值(cur_count+1), 其余档照抄,
                    // 采集库此后即可被后续行安全复用
                    in_line   <= 1'b0;
                    pix_idx   <= 9'd0;
                    line_no   <= line_no + 1'b1;
                    if (!fifo_full) begin
                        for (i = 0; i < NUM_BINS; i = i + 1) begin
                            if (i == pixel_bin)
                                job_hist[fifo_tail][i] <= cur_count + 1'b1;
                            else
                                job_hist[fifo_tail][i] <= hist[cap_sel][i];
                        end
                        job_line_r[fifo_tail]  <= line_no;
                        fifo_tail  <= fifo_tail + 1'b1;
                        fifo_count <= fifo_count + 1'b1;
                    end
                end else begin
                    pix_idx <= pix_idx + 1'b1;
                end
            end

            //==================================================================
            // 结算 FSM (与采集完全解耦, 行首不影响其运行)
            //==================================================================
            case (state)
            S_IDLE: begin
                // T+1: 弹出作业, 当拍从队首槽快照载入 snap/gsum
                if (!fifo_empty) begin
                    job_line  <= job_line_r[fifo_head];
                    fifo_head  <= fifo_head + 1'b1;
                    fifo_count <= fifo_count - 1'b1;
                    for (i = 0; i < NUM_BINS; i = i + 1)
                        snap[i] <= job_hist[fifo_head][i];
                    for (i = 0; i < NUM_GROUPS; i = i + 1)
                        gsum[i] <= gsum_c[i];
                    found1 <= 1'b0; found2 <= 1'b0;
                    grp1 <= 0; grp2 <= 0;
                    base1 <= 0; base2 <= 0;
                    scan_half <= 1'b0;
                    state <= S_SCAN;
                end
            end

            S_SCAN: begin
                // 两拍扫完 8 个 4 档组: half=0 查组0..3, half=1 查组4..7
                // 用半区前缀 p0..p3 做命中判定; 未命中的名次保持 found=0 下拍续扫,
                // 整行 256 像素、rank<=244, 累计必在最后一组前命中
                // ---- rank1 ----
                if (!found1) begin
                    if (p0 + g_h0 >= RANK1[SUM_W-1:0]) begin
                        found1 <= 1'b1; grp1 <= hg0; base1 <= p0;
                    end else if (p1 + g_h1 >= RANK1[SUM_W-1:0]) begin
                        found1 <= 1'b1; grp1 <= hg1; base1 <= p1;
                    end else if (p2 + g_h2 >= RANK1[SUM_W-1:0]) begin
                        found1 <= 1'b1; grp1 <= hg2; base1 <= p2;
                    end else if (p3 + g_h3 >= RANK1[SUM_W-1:0]) begin
                        // 本半区末组命中(覆盖名次落在组3/组7 的情形)
                        found1 <= 1'b1; grp1 <= hg3; base1 <= p3;
                    end
                    // 否则名次在更后面的半区: found1 保持 0, 下一拍继续
                end
                // ---- rank2 ----
                if (!found2) begin
                    if (p0 + g_h0 >= RANK2[SUM_W-1:0]) begin
                        found2 <= 1'b1; grp2 <= hg0; base2 <= p0;
                    end else if (p1 + g_h1 >= RANK2[SUM_W-1:0]) begin
                        found2 <= 1'b1; grp2 <= hg1; base2 <= p1;
                    end else if (p2 + g_h2 >= RANK2[SUM_W-1:0]) begin
                        found2 <= 1'b1; grp2 <= hg2; base2 <= p2;
                    end else if (p3 + g_h3 >= RANK2[SUM_W-1:0]) begin
                        found2 <= 1'b1; grp2 <= hg3; base2 <= p3;
                    end
                end

                if (scan_half)
                    state <= S_RES1;
                else
                    scan_half <= 1'b1;
            end

            S_RES1: begin
                // 命中组 4 档的前 2 档: 两级加法拆半控深度
                // ---- rank1 ----
                if (base1 + snap[idx1_0] >= RANK1[SUM_W-1:0]) begin
                    half1_1  <= 1'b1;
                    halfbin1 <= idx1_0;
                    part1    <= base1;
                end else if (base1 + snap[idx1_0] + snap[idx1_1]
                             >= RANK1[SUM_W-1:0]) begin
                    half1_1  <= 1'b1;
                    halfbin1 <= idx1_1;
                    part1    <= base1 + snap[idx1_0];
                end else begin
                    half1_1 <= 1'b0;
                    part1   <= base1 + snap[idx1_0] + snap[idx1_1];
                end
                // ---- rank2 ----
                if (base2 + snap[idx2_0] >= RANK2[SUM_W-1:0]) begin
                    half1_2  <= 1'b1;
                    halfbin2 <= idx2_0;
                    part2    <= base2;
                end else if (base2 + snap[idx2_0] + snap[idx2_1]
                             >= RANK2[SUM_W-1:0]) begin
                    half1_2  <= 1'b1;
                    halfbin2 <= idx2_1;
                    part2    <= base2 + snap[idx2_0];
                end else begin
                    half1_2 <= 1'b0;
                    part2   <= base2 + snap[idx2_0] + snap[idx2_1];
                end
                state <= S_RES2;
            end

            S_RES2: begin
                // 组内后 2 档, 名次必在本命中组内
                if (half1_1)
                    r_bin1 <= halfbin1;
                else if (part1 + snap[idx1_2] >= RANK1[SUM_W-1:0])
                    r_bin1 <= idx1_2;
                else
                    r_bin1 <= idx1_3;

                if (half1_2)
                    r_bin2 <= halfbin2;
                else if (part2 + snap[idx2_2] >= RANK2[SUM_W-1:0])
                    r_bin2 <= idx2_2;
                else
                    r_bin2 <= idx2_3;

                r_line_no <= job_line;
                state <= S_REPORT;
            end

            S_REPORT: begin
                rvalid <= 1'b1;       // 单拍脉冲
                state  <= S_IDLE;
            end

            default: state <= S_IDLE;
            endcase
        end
    end

endmodule

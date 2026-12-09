#!/usr/bin/env python3
"""light_meter 的逐拍软件参考模型 (与 RTL 的时序语义一一对应)。

用途: 随机回归中精确给出每个节拍的期望输出(含回报出现拍), 避免"复位与
回报窗口只差一两拍"这类边界上靠估算剔除期望条目的模糊。

与 RTL 对应关系:
  - 每个节拍先按当前寄存器值算组合量, 再统一在时钟沿更新寄存器;
  - 同步复位优先: rst_n=0 的拍丢弃残行/待发作业, 行号归零;
  - 采集双库 ping-pong, 行末把整库快照拷进作业槽;
  - 结算固定 4 拍(IDLE 弹出 -> SCAN -> RES -> REPORT), 与采集解耦;
  - 同一拍可同时入队与出队, FIFO 计数净变化为 0。
"""
from scenarios import BIN_BITS, NUM_BINS

NUM_GROUPS = NUM_BINS // 4
SUM_W_MASK = (1 << 11) - 1      # 计数/累计位宽 11, 与 RTL 一致


class LightMeterModel:
    def __init__(self, pixels_per_line=256, rank1=128, rank2=244, fifo_depth=4):
        self.ppl = pixels_per_line
        self.rank1 = rank1
        self.rank2 = rank2
        self.depth = fifo_depth

        self.hist = [[0] * NUM_BINS for _ in range(2)]
        self.cap_sel = 0

        self.in_line = False
        self.pix_idx = 0
        self.line_no = 0

        self.job_hist = [[0] * NUM_BINS for _ in range(fifo_depth)]
        self.job_line = [0] * fifo_depth
        self.fifo_count = 0
        self.fifo_head = 0
        self.fifo_tail = 0

        self.state = "IDLE"
        self.job_line_cur = 0
        self.snap = [0] * NUM_BINS
        self.gsum = [0] * NUM_GROUPS
        self.grp1 = self.grp2 = 0
        self.base1 = self.base2 = 0

        self.rvalid = False
        self.r_line_no = 0
        self.r_bin1 = 0
        self.r_bin2 = 0
        self.rep_line_r = 0          # 随 RES 锁存, REPORT 拍与 rvalid 同拍输出

    # -- 组合: 8 组前缀树, 返回 (组号, 组前累计) -------------------------
    def _hit(self, rank, p, e):
        for i in range(NUM_GROUPS):
            if e[i] >= rank:
                return i, p[i]
        return NUM_GROUPS - 1, p[NUM_GROUPS - 1]

    def step(self, valid, start, pixel, rst_n):
        """推进一拍, 返回该拍时钟沿之后采样到的输出 (与 testbench 的 trace 一致)。"""
        if not rst_n:
            self.hist = [[0] * NUM_BINS for _ in range(2)]
            self.cap_sel = 0
            self.in_line = False
            self.pix_idx = 0
            self.line_no = 0
            self.job_hist = [[0] * NUM_BINS for _ in range(self.depth)]
            self.job_line = [0] * self.depth
            self.fifo_count = 0
            self.fifo_head = 0
            self.fifo_tail = 0
            self.state = "IDLE"
            self.job_line_cur = 0
            self.snap = [0] * NUM_BINS
            self.gsum = [0] * NUM_GROUPS
            self.grp1 = self.grp2 = 0
            self.base1 = self.base2 = 0
            self.rvalid = False
            self.r_line_no = 0
            self.rep_line_r = 0
            self.r_bin1 = 0
            self.r_bin2 = 0
            return self._out()

        pixel_bin = pixel >> (8 - BIN_BITS)
        cur_count = self.hist[self.cap_sel][pixel_bin]
        last_pixel = self.in_line and self.pix_idx == self.ppl - 1
        push = (valid and self.in_line and not start and last_pixel
                and self.fifo_count < self.depth)
        pop = self.state == "IDLE" and self.fifo_count > 0

        # ---- 组合: 组和 + 前缀树 (来自 gsum 寄存器与队首槽) ----
        gsum_c = [sum(self.job_hist[self.fifo_head][i * 4:i * 4 + 4])
                  for i in range(NUM_GROUPS)]
        g = list(self.gsum)
        p = [0] * NUM_GROUPS
        e = [0] * NUM_GROUPS
        acc = 0
        for i in range(NUM_GROUPS):
            p[i] = acc
            acc = (acc + g[i]) & SUM_W_MASK
            e[i] = acc
        hit1 = self._hit(self.rank1, p, e)
        hit2 = self._hit(self.rank2, p, e)

        def res_bin(grp, base, rank):
            for off in range(4):
                if (base + sum(self.snap[grp * 4:grp * 4 + off + 1])) >= rank:
                    return grp * 4 + off
            return grp * 4 + 3

        bin1_c = res_bin(self.grp1, self.base1, self.rank1)
        bin2_c = res_bin(self.grp2, self.base2, self.rank2)

        # ---- 寄存器更新 ----
        was_report = self.state == "REPORT"
        self.rvalid = was_report

        # 采集
        line_no_snapshot = self.line_no   # 行末同拍 push 用递增前的行号
        if valid and start:
            new_sel = 1 - self.cap_sel
            self.hist[new_sel] = [0] * NUM_BINS
            self.hist[new_sel][pixel_bin] = 1
            self.cap_sel = new_sel
            self.in_line = True
            self.pix_idx = 1
        elif valid and self.in_line:
            self.hist[self.cap_sel][pixel_bin] = cur_count + 1
            if last_pixel:
                self.in_line = False
                self.pix_idx = 0
                self.line_no += 1
            else:
                self.pix_idx += 1

        # 行末快照入队(行号取入队时已是"下一行"的递增后行号, 与 RTL 一致)
        if push:
            for i in range(NUM_BINS):
                self.job_hist[self.fifo_tail][i] = (
                    cur_count + 1 if i == pixel_bin
                    else self.hist[self.cap_sel][i])
            self.job_line[self.fifo_tail] = line_no_snapshot
            self.fifo_tail = (self.fifo_tail + 1) % self.depth

        # 结算 FSM
        if self.state == "IDLE":
            if pop:
                # 队首槽快照/行号随出队取出; RTL 从 job_hist[fifo_head] 拷贝,
                # 但作业槽数据在入队时已写入且 head/tail 不同, 取出的是同槽
                self.job_line_cur = self.job_line[self.fifo_head]
                self.snap = list(self.job_hist[self.fifo_head])
                self.fifo_head = (self.fifo_head + 1) % self.depth
                self.gsum = gsum_c
                self.state = "SCAN"
        elif self.state == "SCAN":
            self.grp1, self.base1 = hit1
            self.grp2, self.base2 = hit2
            self.state = "RES"
        elif self.state == "RES":
            self.r_bin1 = bin1_c
            self.r_bin2 = bin2_c
            self.rep_line_r = self.job_line_cur
            self.state = "REPORT"
        elif self.state == "REPORT":
            self.r_line_no = self.rep_line_r
            self.state = "IDLE"

        # FIFO 计数净变化
        if push and not pop:
            self.fifo_count += 1
        elif pop and not push:
            self.fifo_count -= 1

        return self._out()

    def _out(self):
        return {
            "rvalid": self.rvalid,
            "r_line_no": self.r_line_no,
            "r_bin1": self.r_bin1,
            "r_bin2": self.r_bin2,
        }

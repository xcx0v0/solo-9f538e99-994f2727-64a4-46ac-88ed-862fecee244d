#!/usr/bin/env python3
"""测光模块的软件参考模型 + 两组仿真样例生成。

样例以 JSON 描述, 由 sim/run_sim.py 转成 testbench 的 include 文件。
每个节拍: {"valid":0/1, "start":0/1, "pixel":0..255, "rst_n":0/1}
"""
import json
import os

RUNS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "runs")
PIXELS_PER_LINE = 256
BIN_BITS = 5
NUM_BINS = 1 << BIN_BITS
RANK1, RANK2 = 128, 244


def bin_of(pixel: int) -> int:
    return pixel >> (8 - BIN_BITS)


def rank_bins(pixels):
    """返回 (第128名所在档, 第244名所在档), 名次从1开始按暗到亮累计。"""
    hist = [0] * NUM_BINS
    for p in pixels:
        hist[bin_of(p)] += 1
    out = []
    for rank in (RANK1, RANK2):
        cum = 0
        hit = NUM_BINS - 1
        for b, c in enumerate(hist):
            cum += c
            if cum >= rank:
                hit = b
                break
        out.append(hit)
    return tuple(out), hist


def beat(pixel=0, valid=0, start=0, rst_n=1):
    return {"valid": valid, "start": start, "pixel": pixel & 0xFF, "rst_n": rst_n}


def idle(n):
    return [beat() for _ in range(n)]


def full_line(pixels):
    assert len(pixels) == PIXELS_PER_LINE
    cyc = [beat(pixels[0], valid=1, start=1)]
    cyc += [beat(p, valid=1) for p in pixels[1:]]
    return cyc


def expected_for_line(line_no, pixels):
    (b1, b2), hist = rank_bins(pixels)
    return {"line_no": line_no, "bin1": b1, "bin2": b2, "hist": hist}


# ---------------------------------------------------------------------------
# 样例 1: 连续行(行间无空闲), 结算期照常收数
# ---------------------------------------------------------------------------
def scenario_continuous():
    line0 = [0] * 127 + [255] * 128 + [0]
    # 第二行: 渐变行, 像素值 = 下标, 覆盖全部 32 档
    line1 = list(range(PIXELS_PER_LINE))
    # 第三行: 中间亮、两边暗
    line2 = [16] * 64 + [200] * 128 + [32] * 64

    cycles = []
    cycles += idle(3)
    cycles += full_line(line0)
    cycles += full_line(line1)          # 紧接, 无空闲拍
    cycles += full_line(line2)
    cycles += idle(12)                  # 留出结算/观察窗口

    expected = [
        expected_for_line(0, line0),
        expected_for_line(1, line1),
        expected_for_line(2, line2),
    ]
    return {
        "name": "continuous",
        "title": "连续行样例（行间紧接，结算期照常收数）",
        "cycles": cycles,
        "expected_reports": expected,
    }


# ---------------------------------------------------------------------------
# 样例 2: 行中复位 —— 残行与待发回报一律丢弃, 行号重新从 0 开始
# ---------------------------------------------------------------------------
def scenario_reset_midline():
    pre = [100] * 256                      # 完整一行, 正常上报
    partial = [70] * 100                   # 收到一半被复位, 必须丢弃
    after0 = [255] * 256                   # 复位后第 0 行
    after1 = [0] * 128 + [255] * 128       # 复位后第 1 行

    cycles = []
    cycles += idle(2)
    cycles += full_line(pre)
    cycles += idle(4)
    # 残行: 行首 + 99 个像素
    cycles.append(beat(partial[0], valid=1, start=1))
    cycles += [beat(p, valid=1) for p in partial[1:]]
    # 在残行中途同步复位两拍(valid 可同时存在, 模块必须忽略)
    cycles.append(beat(partial[99], valid=1, rst_n=0))
    cycles.append(beat(partial[99], valid=1, rst_n=0))
    cycles += idle(2, )                   # 复位释放后空闲
    # 新行首重新开始计数, 行号从 0
    cycles += full_line(after0)
    cycles += idle(2)
    cycles += full_line(after1)
    cycles += idle(12)

    expected = [
        expected_for_line(0, pre),
        expected_for_line(0, after0),     # 复位后行号重新为 0
        expected_for_line(1, after1),
    ]
    return {
        "name": "reset_midline",
        "title": "行中复位样例（残行/待发回报丢弃，行号重新从 0）",
        "cycles": cycles,
        "expected_reports": expected,
    }


SCENARIOS = {
    "continuous": scenario_continuous,
    "reset_midline": scenario_reset_midline,
}


def main():
    os.makedirs(RUNS_DIR, exist_ok=True)
    for name, fn in SCENARIOS.items():
        sc = fn()
        out = os.path.join(RUNS_DIR, f"{name}.stim.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(sc, f, ensure_ascii=False, indent=1)
        print(f"wrote {out}: {len(sc['cycles'])} cycles, "
              f"{len(sc['expected_reports'])} expected reports")
        for e in sc["expected_reports"]:
            print(f"  line {e['line_no']}: bin128={e['bin1']:2d} bin244={e['bin2']:2d}")


if __name__ == "__main__":
    main()

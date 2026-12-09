#!/usr/bin/env python3
"""测光模块的软件参考模型 + 仿真样例生成。

样例以 JSON 描述, 由 sim/run_sim.py 转成 testbench 的 include 文件。
每个节拍: {"valid":0/1, "start":0/1, "pixel":0..255, "rst_n":0/1}
每个样例还带 pixels_per_line / rank1 / rank2, testbench 按此例化 DUT。

默认 256 像素行沿用第 128 / 244 名; 短行 (4..8 像素) 用第 2 / 4 名之类
"指定名次", 由具体样例给出。
"""
import json
import os

RUNS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "runs")
PIXELS_PER_LINE = 256
BIN_BITS = 5
NUM_BINS = 1 << BIN_BITS
RANK1, RANK2 = 128, 244
# 窄区短行 (4..8 像素) 观察的名次: 第 2、第 4 名
SHORT_RANK1, SHORT_RANK2 = 2, 4


def bin_of(pixel: int) -> int:
    return pixel >> (8 - BIN_BITS)


def rank_bins(pixels, rank1=RANK1, rank2=RANK2):
    """返回 (第 rank1 名所在档, 第 rank2 名所在档), 名次从1开始按暗到亮累计。"""
    hist = [0] * NUM_BINS
    for p in pixels:
        hist[bin_of(p)] += 1
    out = []
    for rank in (rank1, rank2):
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
    """一行完整像素: 首拍 start=1, 其后连续 valid (保持每拍一个像素)。"""
    if not pixels:
        return []
    cyc = [beat(pixels[0], valid=1, start=1)]
    cyc += [beat(p, valid=1) for p in pixels[1:]]
    return cyc


def expected_for_line(line_no, pixels, rank1=RANK1, rank2=RANK2):
    (b1, b2), hist = rank_bins(pixels, rank1, rank2)
    return {"line_no": line_no, "bin1": b1, "bin2": b2, "hist": hist}


def scenario_meta(name, title, cycles, expected, ppl=PIXELS_PER_LINE,
                  rank1=RANK1, rank2=RANK2):
    return {
        "name": name,
        "title": title,
        "pixels_per_line": ppl,
        "rank1": rank1,
        "rank2": rank2,
        "cycles": cycles,
        "expected_reports": expected,
    }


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
    return scenario_meta(
        "continuous", "连续行样例（行间紧接，结算期照常收数）", cycles, expected)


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
    cycles += idle(2)                     # 复位释放后空闲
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
    return scenario_meta(
        "reset_midline", "行中复位样例（残行/待发回报丢弃，行号重新从 0）",
        cycles, expected)


# ---------------------------------------------------------------------------
# 样例 3: 窄区测光 —— 每行 4 像素, 行间零空拍, 第 2 / 第 4 名
#
# 旧实现固定 6 拍/行结算, 而 4 像素行 4 拍就来一行: 结算积压使回报先变晚,
# 数行后 FIFO 被填满开始丢行(收不到回报)。本样例要求每行都在末像素后
# 1..8 拍内、按采集顺序各回报一次。
# ---------------------------------------------------------------------------
def short_line_pattern(i, ppl):
    """每行给一组可区分、且第 2/4 名档位不同的像素。"""
    base = [
        [0, 40, 200, 255],           # 第2名=档5, 第4名=档31
        [255, 255, 255, 0],          # 第2名=档31, 第4名=档31
        [0, 0, 0, 0],                # 全是档0
        [8, 8, 8, 200],              # 第2名=档1, 第4名=档25
    ]
    if ppl == 4:
        return base[i % len(base)]
    # 8 像素: 在 4 像素图案基础上补 4 个, 仍保证名次档位可区分
    extra = [
        [16, 16, 16, 255],
        [0, 0, 255, 255],
        [0, 0, 0, 0],
        [64, 128, 192, 255],
    ]
    return base[i % len(base)] + extra[i % len(extra)]


def scenario_short_continuous(ppl=4, n_lines=16):
    rank1, rank2 = SHORT_RANK1, SHORT_RANK2
    cycles = idle(2)
    expected = []
    for i in range(n_lines):
        line = short_line_pattern(i, ppl)
        cycles += full_line(line)          # 行间零空拍
        expected.append(expected_for_line(i, line, rank1, rank2))
    cycles += idle(12)
    name = f"short{ppl}_continuous"
    return scenario_meta(
        name,
        f"短行连续样例（每行 {ppl} 像素、行间零空拍，第 {rank1}/{rank2} 名）",
        cycles, expected, ppl, rank1, rank2)


def scenario_short4_continuous():
    return scenario_short_continuous(4, 16)


def scenario_short8_continuous():
    return scenario_short_continuous(8, 12)


# ---------------------------------------------------------------------------
# 样例 4: 短行 + 行中复位 —— 残行/pending 回报丢弃, 行号重新从 0
# ---------------------------------------------------------------------------
def scenario_short_reset(ppl=4):
    rank1, rank2 = SHORT_RANK1, SHORT_RANK2
    full = short_line_pattern(0, ppl)
    partial = short_line_pattern(1, ppl)[:ppl - 1]   # 差一个像素被复位
    after0 = short_line_pattern(2, ppl)
    after1 = short_line_pattern(3, ppl)

    cycles = idle(2)
    cycles += full_line(full)
    cycles += idle(2)
    # 残行: 行首 + ppl-1 个像素
    cycles.append(beat(partial[0], valid=1, start=1))
    cycles += [beat(p, valid=1) for p in partial[1:]]
    # 残行中途同步复位: 该行与待发回报必须丢弃
    cycles.append(beat(0, valid=1, rst_n=0))
    cycles.append(beat(0, valid=0, rst_n=0))
    cycles += idle(1)
    # 新行首: 行号从 0
    cycles += full_line(after0)
    cycles += idle(2)
    cycles += full_line(after1)
    cycles += idle(10)

    expected = [
        expected_for_line(0, full, rank1, rank2),
        expected_for_line(0, after0, rank1, rank2),
        expected_for_line(1, after1, rank1, rank2),
    ]
    return scenario_meta(
        f"short{ppl}_reset_midline",
        f"短行复位样例（每行 {ppl} 像素，中途复位丢残行，行号归零）",
        cycles, expected, ppl, rank1, rank2)


def scenario_short4_reset_midline():
    return scenario_short_reset(4)


SCENARIOS = {
    "continuous": scenario_continuous,
    "reset_midline": scenario_reset_midline,
    "short4_continuous": scenario_short4_continuous,
    "short8_continuous": scenario_short8_continuous,
    "short4_reset_midline": scenario_short4_reset_midline,
}


def main():
    os.makedirs(RUNS_DIR, exist_ok=True)
    for name, fn in SCENARIOS.items():
        sc = fn()
        out = os.path.join(RUNS_DIR, f"{name}.stim.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(sc, f, ensure_ascii=False, indent=1)
        print(f"wrote {out}: {len(sc['cycles'])} cycles, "
              f"ppl={sc['pixels_per_line']} ranks={sc['rank1']}/{sc['rank2']}, "
              f"{len(sc['expected_reports'])} expected reports")
        for e in sc["expected_reports"]:
            print(f"  line {e['line_no']}: bin{sc['rank1']}={e['bin1']:2d} "
                  f"bin{sc['rank2']}={e['bin2']:2d}")


if __name__ == "__main__":
    main()

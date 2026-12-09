#!/usr/bin/env python3
"""随机化回归: 用逐拍参考模型 (sim/model.py) 精确核对 DUT 全部输出。

覆盖:
  - 每行 4 / 8 / 256 像素, 第 2/4 名与第 128/244 名;
  - 行间零空拍、随机空闲;
  - 残行 + 同步复位(含"复位只差 1~2 拍就赶上回报窗口"的边界);
  - 逐拍核对 rvalid/行号/两档, 并查单拍脉冲、1..8 拍窗口。

每个配置段独立生成激励、独立编译仿真。

用法: python3 sim/random_regression.py [随机种子]
"""
import csv
import json
import os
import random
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scenarios import beat, idle, RUNS_DIR, SHORT_RANK1, SHORT_RANK2  # noqa: E402
from run_sim import write_include, IVERILOG, VVP, RUNS, SIM, RTL  # noqa: E402
from model import LightMeterModel  # noqa: E402

NAME = "random_regression"

# (每行像素, 名次1, 名次2, 行数) —— 4/8 像素用第 2/4 名, 256 用第 128/244 名
CONFIGS = [
    (4, SHORT_RANK1, SHORT_RANK2, 14),
    (8, SHORT_RANK1, SHORT_RANK2, 10),
    (256, 128, 244, 6),
]


def random_line(rng, ppl):
    kind = rng.choice(["uniform", "two_level", "clustered", "edge"])
    if kind == "uniform":
        return [rng.randrange(256) for _ in range(ppl)]
    if kind == "two_level":
        return [rng.choice([0, 255]) for _ in range(ppl)]
    if kind == "clustered":
        center = rng.randrange(0, 256, 8)
        return [min(255, max(0, center + rng.randrange(-12, 13)))
                for _ in range(ppl)]
    return [rng.choice([0, 1, 254, 255]) for _ in range(ppl)]


def build_segment(rng, ppl, n_lines, zero_gap_bias=False):
    """生成一段连续激励: 完整行之间可零空拍/空闲/残行+复位。"""
    cycles = idle(2)
    for _ in range(n_lines):
        line = random_line(rng, ppl)
        cycles.append(beat(line[0], valid=1, start=1))
        cycles += [beat(p, valid=1) for p in line[1:]]

        choice = 0.0 if zero_gap_bias else rng.random()
        if choice < 0.3:
            cycles += idle(rng.randint(1, 3))
        elif choice < 0.6:
            # 残行 + 同步复位: 残行不完整, 不产生回报; 复位丢弃待发作业
            part_len = rng.randint(1, max(1, ppl - 1))
            part = random_line(rng, part_len)
            cycles.append(beat(part[0], valid=1, start=1))
            cycles += [beat(p, valid=1) for p in part[1:]]
            cycles.append(beat(0, valid=1, rst_n=0))
            cycles.append(beat(0, valid=0, rst_n=0))
            cycles += idle(rng.randint(1, 2))
    cycles += idle(10)
    return cycles


def run_one(seed, tag, ppl, rank1, rank2, cycles):
    scenario = {
        "name": f"{NAME}_{tag}",
        "title": "随机回归",
        "pixels_per_line": ppl,
        "rank1": rank1,
        "rank2": rank2,
        "cycles": cycles,
    }
    stim = os.path.join(RUNS, f"{NAME}_{tag}.stim.json")
    inc = os.path.join(RUNS, "stim_current.vh")
    macros = os.path.join(RUNS, "stim_current_macros.vh")
    trace = os.path.join(RUNS, f"{NAME}_{tag}.trace.csv")
    vvp = os.path.join(RUNS, f"{NAME}_{tag}.vvp")
    with open(stim, "w", encoding="utf-8") as f:
        json.dump(scenario, f)
    write_include(scenario, inc, macros, trace)
    subprocess.run([IVERILOG, "-g2012", "-o", vvp, "-I", RUNS,
                    os.path.join(SIM, "tb_light_meter.v"),
                    os.path.join(RTL, "light_meter.v")], check=True)
    subprocess.run([VVP, vvp], check=True, capture_output=True, text=True)

    rows = [{k: int(v) for k, v in r.items()}
            for r in csv.DictReader(open(trace))]

    # 参考模型逐拍推演(含 testbench 收尾的 12 拍空闲观察窗口)
    m = LightMeterModel(ppl, rank1, rank2)
    exp_rows = [m.step(c["valid"], c["start"], c["pixel"], c["rst_n"])
                for c in cycles]
    exp_rows += [m.step(0, 0, 0, 1) for _ in range(12)]

    errors = []
    if len(rows) != len(exp_rows):
        errors.append(f"trace 行数 {len(rows)} 与模型 {len(exp_rows)} 不符")
    for got, exp in zip(rows, exp_rows):
        for key in ("rvalid", "r_line_no", "r_bin1", "r_bin2"):
            if got[key] != exp[key]:
                errors.append(
                    f"cycle {got['cycle']} {key}: DUT={got[key]} model={exp[key]}")
                break

    # 单拍脉冲
    widths, cur = [], 0
    for r in rows:
        if r["rvalid"]:
            cur += 1
        elif cur:
            widths.append(cur); cur = 0
    if cur:
        widths.append(cur)
    if widths and any(w != 1 for w in widths):
        errors.append(f"非单拍脉冲 {widths}")

    # 1..8 拍窗口: 每行末像素拍之后 1..8 拍内出现回报
    ends, cnt = [], 0
    for r in rows:
        if r["valid"] and r["line_start"]:
            cnt = 1
        elif r["valid"] and cnt:
            cnt += 1
            if cnt == ppl:
                ends.append(r["cycle"])
    for r in rows:
        if not r["rvalid"]:
            continue
        prior = [c for c in ends if c < r["cycle"]]
        if not prior:
            errors.append(f"回报 {r['cycle']} 找不到对应行末拍")
        else:
            d = r["cycle"] - max(prior)
            if not (1 <= d <= 8):
                errors.append(f"回报 {r['cycle']} 距行末 {d} 拍, 不在 1..8")

    return errors


def main():
    seed = int(sys.argv[1]) if len(sys.argv) > 1 else 20261208
    rng = random.Random(seed)
    all_errors = []
    for idx, (ppl, rank1, rank2, n_lines) in enumerate(CONFIGS):
        zero_gap = idx == 0          # 最短行(4 像素)强制零空拍, 压 FIFO 吞吐
        cycles = build_segment(rng, ppl, n_lines, zero_gap_bias=zero_gap)
        errors = run_one(seed, f"ppl{ppl}", ppl, rank1, rank2, cycles)
        all_errors += [f"[ppl={ppl}] {e}" for e in errors]
        print(f"seed={seed} ppl={ppl:3d} ranks={rank1}/{rank2} "
              f"cycles={len(cycles)} -> {'PASS' if not errors else 'FAIL'}")
        for e in errors[:8]:
            print("  ERROR:", e)

    print(f"seed={seed} -> {'PASS' if not all_errors else 'FAIL'}")
    sys.exit(1 if all_errors else 0)


if __name__ == "__main__":
    main()

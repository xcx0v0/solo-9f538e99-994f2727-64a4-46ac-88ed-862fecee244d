#!/usr/bin/env python3
"""随机化回归: 生成多条随机分布的行, 随机插入空闲与同步复位,
逐行用软件参考模型核对 DUT 回报 (行号/两个分位档/单拍脉冲/8拍窗口)。

用法: python3 sim/random_regression.py [随机种子]
"""
import json
import os
import random
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from scenarios import rank_bins, beat, full_line, idle, RUNS_DIR  # noqa: E402
from run_sim import write_include, IVERILOG, VVP, RUNS, SIM, RTL  # noqa: E402

NAME = "random_regression"


def build(seed):
    rng = random.Random(seed)
    cycles = []
    expected = []
    line_no = 0
    cycles += idle(2)

    n_lines = rng.randint(6, 10)
    # 记录每个完整行: (结束拍, 行号, bin1, bin2); swallowed 记录被复位吞掉者的结束拍
    line_records = []
    swallowed = set()
    for ln in range(n_lines):
        # 多种分布混合, 覆盖边界档 0 与 31
        kind = rng.choice(["uniform", "two_level", "clustered", "edge"])
        if kind == "uniform":
            line = [rng.randrange(256) for _ in range(256)]
        elif kind == "two_level":
            line = [rng.choice([0, 255]) for _ in range(256)]
        elif kind == "clustered":
            center = rng.randrange(0, 256, 8)
            line = [min(255, max(0, center + rng.randrange(-12, 13))) for _ in range(256)]
        else:
            line = [rng.choice([0, 1, 254, 255]) for _ in range(256)]

        # 完整行: 一定收完并入队, 记录其结束拍与当时行号
        cycles += full_line(line)
        (b1, b2), _ = rank_bins(line)
        end_cycle = len(cycles) - 1
        line_records.append((end_cycle, line_no, b1, b2))
        line_no += 1

        # 随机: 空闲, 或在两行间插入"残行 + 同步复位"
        # 残行不会收完, 不产生回报也不推进行号; 复位把行号归零、清空待发作业
        reset_cycle = None
        choice = rng.random()
        if choice < 0.35:
            cycles += idle(rng.randint(0, 4))
        elif choice < 0.6:
            partial = [rng.randrange(256) for _ in range(rng.randint(1, 255))]
            cycles.append(beat(partial[0], valid=1, start=1))
            cycles += [beat(p, valid=1) for p in partial[1:]]
            cycles.append(beat(0, valid=1, rst_n=0))
            reset_cycle = len(cycles) - 1     # 首个复位拍
            cycles.append(beat(0, valid=0, rst_n=0))
            cycles += idle(rng.randint(1, 3))
            line_no = 0

        if reset_cycle is not None:
            # 回报窗口(末像素后 8 拍内)被复位吞掉的完整行, 从期望剔除
            for (ec, _, _, _) in line_records:
                if 0 <= reset_cycle - ec <= 8:
                    swallowed.add(ec)

    # 期望 = 未被复位吞掉的完整行
    for (ec, ln, b1, b2) in line_records:
        if ec not in swallowed:
            expected.append({"line_no": ln, "bin1": b1, "bin2": b2})

    cycles += idle(16)
    return {"name": NAME, "title": "随机回归", "cycles": cycles,
            "expected_reports": expected}


def main():
    seed = int(sys.argv[1]) if len(sys.argv) > 1 else 20261208
    scenario = build(seed)
    with open(os.path.join(RUNS, f"{NAME}.stim.json"), "w", encoding="utf-8") as f:
        json.dump(scenario, f)

    inc = os.path.join(RUNS, "stim_current.vh")
    macros = os.path.join(RUNS, "stim_current_macros.vh")
    trace = os.path.join(RUNS, f"{NAME}.trace.csv")
    vvp = os.path.join(RUNS, f"{NAME}.vvp")
    write_include(scenario, inc, macros, trace)
    subprocess.run([IVERILOG, "-g2012", "-o", vvp, "-I", RUNS,
                    os.path.join(SIM, "tb_light_meter.v"),
                    os.path.join(RTL, "light_meter.v")], check=True)
    subprocess.run([VVP, vvp], check=True, capture_output=True, text=True)

    import csv
    rows = [{k: int(v) for k, v in r.items()}
            for r in csv.DictReader(open(trace))]
    reports = [{"cycle": r["cycle"], "line_no": r["r_line_no"],
                "bin1": r["r_bin1"], "bin2": r["r_bin2"]}
               for r in rows if r["rvalid"]]

    errors = []
    # DUT 回报严格保序, 按出现顺序与期望逐条对齐 (复位后行号可能重复)
    if len(reports) != len(scenario["expected_reports"]):
        errors.append(f"回报数 {len(reports)} != 期望 {len(scenario['expected_reports'])}")
    for i, (rep, exp) in enumerate(zip(reports, scenario["expected_reports"])):
        if (rep["line_no"] != exp["line_no"] or rep["bin1"] != exp["bin1"]
                or rep["bin2"] != exp["bin2"]):
            errors.append(f"第{i}条回报 {rep} != 期望 {exp}")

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

    # 8 拍窗口
    ends, cnt = [], 0
    for r in rows:
        if r["valid"] and r["line_start"]:
            cnt = 1
        elif r["valid"] and cnt:
            cnt += 1
            if cnt == 256:
                ends.append(r["cycle"])
    for rep in reports:
        prior = [c for c in ends if c < rep["cycle"]]
        if not prior or not (1 <= rep["cycle"] - max(prior) <= 8):
            errors.append(f"回报超窗 {rep}")

    print(f"seed={seed} lines_expected={len(scenario['expected_reports'])} "
          f"reports={len(reports)} pulses={widths} -> "
          f"{'PASS' if not errors else 'FAIL'}")
    for e in errors:
        print("  ERROR:", e)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()

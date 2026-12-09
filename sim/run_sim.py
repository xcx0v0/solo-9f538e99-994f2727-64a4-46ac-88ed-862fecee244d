#!/usr/bin/env python3
"""运行 Icarus Verilog 仿真并核对回报结果。

用法: run_sim.py <scenario_name>
输出: runs/<name>.trace.csv, runs/<name>.result.json
"""
import csv
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS = os.path.join(ROOT, "runs")
SIM = os.path.join(ROOT, "sim")
RTL = os.path.join(ROOT, "rtl")

# 允许通过环境变量覆盖工具路径(容器内走 PATH)
IVERILOG = os.environ.get("IVERILOG", "iverilog")
VVP = os.environ.get("VVP", "vvp")


def write_include(scenario, inc_path, macros_path, trace_path):
    cycles = scenario["cycles"]
    n = len(cycles)
    with open(macros_path, "w", encoding="utf-8") as f:
        f.write(f"`define N_CYC {n}\n")
        f.write(f"`define PPL {scenario.get('pixels_per_line', 256)}\n")
        f.write(f"`define RANK1 {scenario.get('rank1', 128)}\n")
        f.write(f"`define RANK2 {scenario.get('rank2', 244)}\n")
        f.write("`define TRACE_FILE \"" + trace_path.replace("\\", "\\\\") + "\"\n")
    lines = [
        f"reg [7:0] cyc_pixel [0:{n - 1}];",
        f"reg       cyc_valid [0:{n - 1}];",
        f"reg       cyc_start [0:{n - 1}];",
        f"reg       cyc_rst_n [0:{n - 1}];",
        "initial begin",
    ]
    for i, c in enumerate(cycles):
        lines.append(
            f"  cyc_pixel[{i}]={c['pixel']}; cyc_valid[{i}]={c['valid']}; "
            f"cyc_start[{i}]={c['start']}; cyc_rst_n[{i}]={c['rst_n']};"
        )
    lines.append("end")
    with open(inc_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run(name):
    with open(os.path.join(RUNS, f"{name}.stim.json"), encoding="utf-8") as f:
        scenario = json.load(f)

    inc_path = os.path.join(RUNS, "stim_current.vh")
    macros_path = os.path.join(RUNS, "stim_current_macros.vh")
    trace_path = os.path.join(RUNS, f"{name}.trace.csv")
    out_vvp = os.path.join(RUNS, f"{name}.vvp")
    write_include(scenario, inc_path, macros_path, trace_path)

    cmd_compile = [
        IVERILOG, "-g2012", "-o", out_vvp,
        "-I", RUNS,
        os.path.join(SIM, "tb_light_meter.v"),
        os.path.join(RTL, "light_meter.v"),
    ]
    subprocess.run(cmd_compile, check=True)
    subprocess.run([VVP, out_vvp], check=True, capture_output=True, text=True)

    rows = []
    with open(trace_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            rows.append({k: int(v) for k, v in row.items()})

    reports = []
    for r in rows:
        if r["rvalid"] == 1:
            reports.append({
                "cycle": r["cycle"],
                "line_no": r["r_line_no"],
                "bin1": r["r_bin1"],
                "bin2": r["r_bin2"],
            })

    # ---- 核对 ----
    expected = scenario["expected_reports"]
    PPL = scenario.get("pixels_per_line", 256)
    rank1 = scenario.get("rank1", 128)
    rank2 = scenario.get("rank2", 244)
    errors = []

    # 1) DUT 回报严格保序, 按出现顺序与期望逐条对齐 (复位后行号可能重复)
    if len(reports) != len(expected):
        errors.append(f"回报数 {len(reports)} != 期望 {len(expected)}")
    for idx, (rep, exp) in enumerate(zip(reports, expected)):
        if (rep["line_no"] != exp["line_no"]
                or rep["bin1"] != exp["bin1"] or rep["bin2"] != exp["bin2"]):
            errors.append(f"第{idx}条回报 {rep} != 期望 line={exp['line_no']} "
                          f"bin{rank1}={exp['bin1']} bin{rank2}={exp['bin2']}")

    # 2) rvalid 必须是单拍脉冲(每行只报一次)
    pulse_runs = []
    cur = 0
    for r in rows:
        if r["rvalid"]:
            cur += 1
        elif cur:
            pulse_runs.append(cur)
            cur = 0
    if cur:
        pulse_runs.append(cur)
    if any(p != 1 for p in pulse_runs):
        errors.append(f"rvalid 存在多拍脉冲: {pulse_runs}")
    if len(pulse_runs) != len(expected):
        errors.append(f"rvalid 脉冲数 {len(pulse_runs)} != 期望 {len(expected)}")

    # 3) 8 拍内回报: 找每行末像素拍(行内第 PPL 个 valid 拍), 核对间隔
    #    行末拍 = start 后第 PPL-1 个后续 valid 拍
    line_ends = {}
    count_since_start = 0
    for r in rows:
        if r["valid"] and r["line_start"]:
            count_since_start = 1
        elif r["valid"] and count_since_start:
            count_since_start += 1
            if count_since_start == PPL:
                line_ends.setdefault(r["cycle"], count_since_start)
    for rep in reports:
        # 找该回报之前最近的行末拍
        prior_ends = [c for c in line_ends if c < rep["cycle"]]
        if not prior_ends:
            errors.append(f"回报 {rep} 找不到对应行末拍")
            continue
        end_c = max(prior_ends)
        delta = rep["cycle"] - end_c
        if not (1 <= delta <= 8):
            errors.append(f"回报间隔 {delta} 拍不在 1..8 内 (行末拍 {end_c})")

    result = {
        "scenario": name,
        "title": scenario["title"],
        "n_cycles": len(rows),
        "reports": reports,
        "expected": expected,
        "pulse_widths": pulse_runs,
        "pass": not errors,
        "errors": errors,
    }
    with open(os.path.join(RUNS, f"{name}.result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)

    print(f"[{name}] cycles={len(rows)} reports={len(reports)} "
          f"expected={len(expected)} -> {'PASS' if result['pass'] else 'FAIL'}")
    for rep in reports:
        print(f"  report @cycle {rep['cycle']:4d}: line={rep['line_no']} "
              f"bin{rank1}={rep['bin1']:2d} bin{rank2}={rep['bin2']:2d}")
    for e in errors:
        print("  ERROR:", e)
    return result["pass"]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    ok = run(sys.argv[1])
    sys.exit(0 if ok else 1)

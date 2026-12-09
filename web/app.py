#!/usr/bin/env python3
"""Flask 应用: 线阵相机测光模块仿真演示。

页面选择样例 (连续行 / 行中复位), 后端调用 Icarus Verilog 仿真,
返回逐拍输入 (像素/行首/有效/复位) 与测光模块回报 (rvalid/行号/两个分位档)。
"""
import csv
import json
import os
import subprocess

from flask import Flask, jsonify, render_template, request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS = os.path.join(ROOT, "runs")
SIM = os.path.join(ROOT, "sim")
RTL = os.path.join(ROOT, "rtl")

IVERILOG = os.environ.get("IVERILOG", "iverilog")
VVP = os.environ.get("VVP", "vvp")

# 让 scenarios / run_sim 可被导入
import sys  # noqa: E402
sys.path.insert(0, SIM)
import scenarios  # noqa: E402
from run_sim import write_include  # noqa: E402

app = Flask(__name__)

SCENARIO_BUILDERS = {
    "continuous": scenarios.scenario_continuous,
    "reset_midline": scenarios.scenario_reset_midline,
    # 窄区短行: 每行 4 / 8 像素, 第 2 / 第 4 名, 行间零空拍; 逐拍可见回报
    "short4_continuous": scenarios.scenario_short4_continuous,
    "short8_continuous": scenarios.scenario_short8_continuous,
    "short4_reset_midline": scenarios.scenario_short4_reset_midline,
}


def run_simulation(name):
    """生成激励 -> iverilog 编译 -> vvp 仿真 -> 解析 trace 与核对结果。"""
    if name not in SCENARIO_BUILDERS:
        raise ValueError(f"未知样例: {name}")
    scenario = SCENARIO_BUILDERS[name]()

    stim = os.path.join(RUNS, f"web_{name}.stim.json")
    inc = os.path.join(RUNS, "stim_current.vh")
    macros = os.path.join(RUNS, "stim_current_macros.vh")
    trace = os.path.join(RUNS, f"web_{name}.trace.csv")
    vvp = os.path.join(RUNS, f"web_{name}.vvp")
    with open(stim, "w", encoding="utf-8") as f:
        json.dump(scenario, f)

    write_include(scenario, inc, macros, trace)
    subprocess.run(
        [IVERILOG, "-g2012", "-o", vvp, "-I", RUNS,
         os.path.join(SIM, "tb_light_meter.v"),
         os.path.join(RTL, "light_meter.v")],
        check=True, capture_output=True, text=True,
    )
    subprocess.run([VVP, vvp], check=True, capture_output=True, text=True)

    beats = []
    with open(trace, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            beats.append({k: int(v) for k, v in row.items()})

    # 软件参考期望
    expected = scenario["expected_reports"]
    reports = [
        {"cycle": b["cycle"], "line_no": b["r_line_no"],
         "bin1": b["r_bin1"], "bin2": b["r_bin2"]}
        for b in beats if b["rvalid"]
    ]
    return {
        "name": name,
        "title": scenario["title"],
        "pixels_per_line": scenario.get("pixels_per_line", 256),
        "rank1": scenario.get("rank1", 128),
        "rank2": scenario.get("rank2", 244),
        "beats": beats,
        "reports": reports,
        "expected": expected,
    }


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/run", methods=["POST"])
def api_run():
    name = (request.get_json(silent=True) or {}).get("scenario", "continuous")
    try:
        result = run_simulation(name)
    except subprocess.CalledProcessError as exc:
        return jsonify({"ok": False, "error": exc.stderr or str(exc)}), 500
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    # 核对
    ok = len(result["reports"]) == len(result["expected"])
    mismatches = []
    if ok:
        for got, exp in zip(result["reports"], result["expected"]):
            if (got["line_no"], got["bin1"], got["bin2"]) != \
               (exp["line_no"], exp["bin1"], exp["bin2"]):
                ok = False
                mismatches.append({"got": got, "expected": exp})
    result["ok"] = ok
    result["mismatches"] = mismatches
    result["report_deltas"] = report_deltas(result["reports"], result["beats"],
                                            result["pixels_per_line"])
    return jsonify(result)


def report_deltas(reports, beats, ppl):
    """每条回报距其行末像素拍多少拍 (用于页面展示 1..8 拍窗口)。"""
    ends, cnt = [], 0
    for b in beats:
        if b["valid"] and b["line_start"]:
            cnt = 1
        elif b["valid"] and cnt:
            cnt += 1
            if cnt == ppl:
                ends.append(b["cycle"])
    deltas = []
    for rep in reports:
        prior = [c for c in ends if c < rep["cycle"]]
        deltas.append(rep["cycle"] - max(prior) if prior else None)
    return deltas


if __name__ == "__main__":
    os.makedirs(RUNS, exist_ok=True)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)

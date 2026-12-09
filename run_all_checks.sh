#!/usr/bin/env bash
# 一键验证: 两组固定样例 + 随机回归 + Yosys 综合(LUT4/无锁存器/深度<=24)
set -euo pipefail
cd "$(dirname "$0")"

echo "================ 1. 生成样例 ================"
python3 sim/scenarios.py

echo "================ 2. Icarus 仿真: 连续行 ================"
python3 sim/run_sim.py continuous

echo "================ 3. Icarus 仿真: 行中复位 ================"
python3 sim/run_sim.py reset_midline

echo "================ 4. 随机化回归 (多种子) ================"
fail=0
for seed in 1 2 3 4 5 6 7 8 9 10 42 100 20261208; do
  python3 sim/random_regression.py "$seed" || fail=1
done
[ "$fail" -eq 0 ]

echo "================ 5. Yosys 综合到 4 输入 LUT ================"
yosys -s synth/synth_lut4.ys

echo "================ 6. 锁存器 / 组合深度核查 ================"
python3 synth/check_depth.py

echo
echo "全部检查通过。"

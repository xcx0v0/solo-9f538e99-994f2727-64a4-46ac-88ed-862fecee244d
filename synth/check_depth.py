#!/usr/bin/env python3
"""在 Yosys 生成的 LUT4 JSON 网表上估算最长纯组合逻辑级数。

模型:
  - 每个 $lut 计 1 级组合逻辑 (4 输入 LUT)
  - DFF 的 Q 与顶层输入为时序起点 (depth=0)
  - DFF 的 D 与顶层输出为时序终点
  - 沿"信号 -> 驱动它的 LUT"反向累计 LUT 深度, 取最大值
同时核查网表中不存在任何 latch 单元。
"""
import json
import sys

PATH = "synth/light_meter_lut4.json"
LIMIT = 24


def main():
    mod = json.load(open(PATH))["modules"]["light_meter"]
    cells = mod["cells"]
    ports = mod["ports"]

    latch_types = [t for t in {c["type"] for c in cells.values()}
                   if "DLATCH" in t.upper() or "LATCH" in t.upper()]
    print("锁存器单元类型:", latch_types if latch_types else "无 (0 个 latch)")
    if latch_types:
        print("FAIL: 综合结果含锁存器")
        sys.exit(1)

    # 每个信号(用 net 位 id 标识)由哪个 LUT 驱动
    driver = {}
    lut_inputs = {}
    for name, c in cells.items():
        if c["type"] == "$lut":
            out = c["connections"]["Y"][0]
            ins = list(c["connections"]["A"])
            driver[out] = name
            lut_inputs[name] = ins

    # 时序起点信号: DFF 的 Q 输出 + 顶层输入端口
    start_nets = set()
    d_inputs = set()       # 时序终点: DFF 的 D
    for name, c in cells.items():
        if c["type"] != "$lut":
            conns = c["connections"]
            if "Q" in conns:
                for n in conns["Q"]:
                    if isinstance(n, int):
                        start_nets.add(n)
            if "D" in conns:
                for n in conns["D"]:
                    if isinstance(n, int):
                        d_inputs.add(n)

    primary_inputs, primary_outputs = set(), set()
    for pname, p in ports.items():
        bits = p["bits"]
        if p["direction"] in ("input",):
            primary_inputs.update(b for b in bits if isinstance(b, int))
        if p["direction"] in ("output",):
            primary_outputs.update(b for b in bits if isinstance(b, int))
    start_nets |= primary_inputs

    # 记忆化递归: 某信号的组合深度 = 0(起点) 或 1 + max(驱动 LUT 各输入深度)
    memo = {}
    visiting = set()

    def depth(net):
        if net in memo:
            return memo[net]
        if net in start_nets:
            memo[net] = 0
            return 0
        if net not in driver:
            # 常量或未由 LUT 驱动(如直通), 视为 0
            memo[net] = 0
            return 0
        lut = driver[net]
        if lut in visiting:      # 组合环保护(正常综合不应出现)
            return 0
        visiting.add(lut)
        d = 1 + max((depth(i) for i in lut_inputs[lut]), default=0)
        visiting.discard(lut)
        memo[net] = d
        return d

    # 终点: 所有 D 端 + 顶层输出
    end_nets = set(d_inputs) | primary_outputs
    depths = {net: depth(net) for net in end_nets}
    worst_net = max(depths, key=lambda n: depths[n])
    worst = depths[worst_net]

    # 输出前若干最深路径
    top = sorted(depths.items(), key=lambda kv: -kv[1])[:8]
    n_lut = sum(1 for c in cells.values() if c["type"] == "$lut")
    n_dff = sum(1 for c in cells.values() if c["type"] != "$lut")
    print(f"LUT4 单元数: {n_lut}, 时序单元(DFF 类)数: {n_dff}")
    print("最深的 8 个终点 (信号net: LUT级数):")
    for net, dep in top:
        kind = []
        if net in d_inputs:
            kind.append("DFF.D")
        if net in primary_outputs:
            kind.append("output")
        print(f"  net {net:5d} : {dep:3d} 级  ({', '.join(kind)})")
    print(f"最长组合路径 = {worst} 级 LUT, 限制 <= {LIMIT}")
    print("RESULT:", "PASS" if worst <= LIMIT else "FAIL")
    sys.exit(0 if worst <= LIMIT else 1)


if __name__ == "__main__":
    main()

# 线阵相机测光模块 · 仿真演示

模拟线阵相机扫过金属板时逐像素输入，用 **Icarus Verilog** 仿真一个单时钟、
可综合的测光模块，并在 **Flask** 页面上逐拍查看输入像素与模块回报给补光控制器的
逐行亮度分位；再用 **Yosys** 把 RTL 综合到 4 输入 LUT，核查无锁存器与组合深度。

## 目录结构

```
rtl/light_meter.v          测光模块（单时钟、同步复位、可综合 Verilog）
sim/scenarios.py           软件参考模型 + 两组样例激励生成
sim/tb_light_meter.v       Icarus testbench，逐拍写 trace.csv
sim/run_sim.py             编译/仿真/核对（连续行、行中复位）
sim/random_regression.py   随机化回归（多种分布、背靠背、复位吞回报）
synth/synth_lut4.ys        Yosys 综合脚本（synth + abc -lut 4 + latch 断言）
synth/check_depth.py       在 LUT 网表上核查无锁存器、最长组合级数
web/app.py                 Flask 后端，调 Icarus 仿真并返回逐拍 JSON
web/templates/index.html   逐拍播放页面（播放/单步/跳转回报/波形表）
Dockerfile, docker-compose.yml   一键容器化（iverilog + yosys + flask）
run_all_checks.sh          一键跑全部仿真与综合检查
```

## 模块规格与实现

- 每行 `256` 个 8 位像素，每拍收一个，行首像素 `line_start=1`。
- 取像素 **高 5 位**（`pixel[7:3]`）分成 `0..31` 共 32 个亮度档，逐像素累计直方图。
- 求从暗到亮第 **128**、第 **244** 个像素所在档（即分位档 `r_bin1/r_bin2`）。
- 末像素收完后 **8 拍内**以单拍 `rvalid` 脉冲上报 `{行号, 第128档, 第244档}`，每行一次。
- 下一行可紧接前一行：结算期间照常收数。
- 同步复位（`rst_n=0`）：丢弃残行与 FIFO 中待发回报，行号归零，等新行首再收。

### 微结构

- **双采集直方图库** ping-pong：行首切换库并清零，采集与结算互不阻塞。
- **自包含作业 FIFO（深度 4）**：行末把整行 32 档计数快照拷进 FIFO 槽自带内存，
  采集库立即可复用；这样复位把库选择归零也不会与待结算作业冲突。
- **结算 FSM（6 拍）**：
  - `IDLE/SNAP` 弹出作业、载入快照并算 8 个“4 档组和”；
  - `SCAN` 两拍扫 8 组（每拍并行查 4 组），两个名次并行定位命中组及组前累计；
  - `RES1/RES2` 各一拍，在命中组的 4 档内分两级定位，刻意拆短加法链；
  - `REPORT` 拉高单拍 `rvalid`。
  - 实测在末像素后 **第 6 拍（T+6）** 上报，满足 8 拍内。
- 全程单一 `always @(posedge clk)` 时序逻辑 + 少量纯组合 `always @(*)`，
  所有存储均为寄存器，**无锁存器**。

## 两组样例

- **连续行 `continuous`**：首行严格为 `127 个 0 + 128 个 255 + 1 个 0`，
  其后紧跟渐变行与中间亮行，行间无空闲，验证结算期照常收数。
  - 首行期望：第 128 名在档 `0`，第 244 名在档 `31`。
- **行中复位 `reset_midline`**：完整一行后起残行并同步复位，
  残行与待发回报被丢弃，复位后行号重新从 0 开始。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

页面选择样例 → 点“交给 Icarus 仿真” → 用播放/单步/跳转回报逐拍观察，
页面同时给出与软件参考模型的核对结论。

### 本机直接运行（需 iverilog、yosys、flask）

```bash
pip install -r requirements.txt
python3 web/app.py            # 起页面，:8000

# 或只跑命令行验证
./run_all_checks.sh
```

## 实测结果（本机 Debian 12，Icarus 11.0 / Yosys 0.23）

- 两组固定样例：均 **PASS**，回报值与 Python 参考模型逐条一致；
  `rvalid` 全部为单拍脉冲；每条回报距行末 **6 拍**（≤8）。
- 随机回归：13 个种子全部 **PASS**（均匀/两电平/聚簇/边界分布，含背靠背与复位吞回报）。
- Yosys `abc -lut 4`：
  - 锁存器 **0 个**（综合日志 `No latch inferred`，网表无任何 `*DLATCH*`）；
  - LUT4 单元 **3177** 个，时序单元 2241 个；
  - 最长纯组合路径 **16 级 LUT**（限制 ≤ 24），`check_depth.py` 判 **PASS**。
  - 深度检查脚本已用注入的 30 级 LUT 链反例验证能正确报 FAIL。

## 待补事项 / 局限

- 组合深度用“LUT 级数”单位延迟估算，未代具体 FPGA/标准单元库做真实 STA；
  上板前应以目标器件的 liberty/时序模型复跑 `sta`。
- FIFO 深度固定为 4（行周期 256 拍远大于结算 6 拍，正常不会满）；
  满时当前实现丢弃新作业并保持计数，未加溢出告警，需要时可补 `overflow` 标志。
- 行号位宽固定 16 位；超长连续采集回绕行为未额外定义。
- 未做形式化证明（仅仿真 + 13 种子随机回归），关键属性可后续用 SymbiYosys 补断言。

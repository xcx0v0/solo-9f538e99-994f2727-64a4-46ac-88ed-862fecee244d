# 测光模块仿真演示: 单镜像内含 Icarus Verilog + Yosys + Flask
FROM debian:bookworm-slim

# 避免交互、精简安装
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        iverilog \
        yosys \
        python3 \
        python3-flask \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先放依赖(本机开发用 requirements; 容器内直接用系统 python3-flask)
COPY requirements.txt /app/requirements.txt

# 拷贝工程
COPY rtl /app/rtl
COPY sim /app/sim
COPY synth /app/synth
COPY web /app/web

# runs/ 为仿真运行期输出目录, 镜像内新建即可
RUN mkdir -p /app/runs && chmod -R 777 /app/runs

EXPOSE 8000

# 直接用系统 python3 (已装 flask), iverilog/vvp/yosys 在 PATH
CMD ["python3", "web/app.py"]

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WAVE_MOUNT_DIR=/data/archives \
    WAVE_SEGMENT_HISTORY=100

WORKDIR /app

# 依赖分层安装
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 服务代码、回放页、样例生成脚本
COPY app ./app
COPY web ./web
COPY scripts ./scripts

# 附带的 BGZF 录波样例（正常跨块 / 中间坏块 / 尾块截断 / 索引变体）。
# docker compose 还会把宿主机 ./mount 只读挂载到 /data/archives 覆盖此目录，
# 因此值班员也可以直接往宿主机挂载目录里放自己的归档。
COPY mount /data/archives
COPY mount /app/mount

EXPOSE 8000

# 单 worker：取段引擎自身按块有界内存，不依赖多进程共享状态
CMD ["uvicorn", "app.server:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
